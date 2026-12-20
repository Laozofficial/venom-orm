"""One name for each call, sync or async, as in AdonisJS: `await User.find(1)` inside async code,
`User.find(1)` everywhere else.

A method that has an async implementation (`_findAsync` next to `find`) is made dual by
@awaitable. Called while an event loop runs in this thread, it hands back something to await;
called anywhere else, it runs the sync code and returns the result, as it always has.

Forgetting the await inside async code is an error, never a silent bug:

- using what came back (`user.name`, `if user:`, `for post in posts`) raises MissingAwait;
- a call whose result is dropped is remembered, and the next await in the same task raises
  MissingAwait naming it. Venom raises it at the end of the request too, and `venom check:async`
  finds the call before it runs.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
from typing import Any, Callable

__all__ = ["MissingAwait", "awaitable", "freshMissedAwaits", "inAsyncCode", "missedAwaits", "raiseMissedAwaits", "syncCode"]


class MissingAwait(RuntimeError):
    """An async call was made without `await`."""


# The calls dropped without an await in the current task, oldest first
_missed: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("venomormMissedAwaits", default=None)
# Set while sync code deliberately runs on the event loop's thread (see syncCode)
_forcedSync: contextvars.ContextVar[bool] = contextvars.ContextVar("venomormForcedSync", default=False)

# Others (the Venom framework) can hear about a dropped call as well
missedAwaitListeners: list[Callable[[str], Any]] = []


def inAsyncCode() -> bool:
    """True when an event loop runs in this thread, so a call should be awaited.

    A worker thread (where runSync and Starlette run sync code) has no running loop, so sync
    code there keeps getting plain results."""
    if _forcedSync.get():
        return False
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class syncCode:
    """`with syncCode(): ...` runs the calls inside as sync calls even on the event loop's thread.
    For framework code that must answer right away; application code awaits instead."""

    def __enter__(this) -> "syncCode":
        this._token = _forcedSync.set(True)
        return this

    def __exit__(this, *exc: Any) -> None:
        _forcedSync.reset(this._token)


def missedAwaits() -> list[str]:
    """The calls in this task that were made without await and never used."""
    return list(_missed.get() or [])


def freshMissedAwaits() -> None:
    """Start an empty list of missed awaits for a new request or test."""
    _missed.set([])


def raiseMissedAwaits() -> None:
    """Raise MissingAwait if a call in this task was made without await. Clears the list."""
    missed = _missed.get()
    if missed:
        names = list(dict.fromkeys(missed))
        missed.clear()
        if len(names) == 1:
            raise MissingAwait(f"{names[0]}() was called in async code without await. Write `await {names[0]}(...)`.")
        raise MissingAwait("These calls were made in async code without await: " + ", ".join(n + "()" for n in names) + ".")


def _misuse(label: str) -> MissingAwait:
    return MissingAwait(f"{label}() was called in async code without await, so this is not its result yet. "
                        f"Write `await {label}(...)`.")


class Pending:
    """What a dual method gives back in async code: await it for the result."""

    __slots__ = ("_start", "_label", "_awaited", "_missed", "__weakref__")

    def __init__(this, start: Callable[[], Any], label: str) -> None:
        this._start = start
        this._label = label
        this._awaited = False
        missed = _missed.get()
        if missed is None:
            missed = []
            _missed.set(missed)
        this._missed = missed

    def __await__(this):
        this._awaited = True
        if this._missed:
            raiseMissedAwaits()
        return this._start().__await__()

    def __del__(this) -> None:
        if not this._awaited:
            this._missed.append(this._label)
            for listener in list(missedAwaitListeners):
                try:
                    listener(this._label)
                except Exception:  # noqa: BLE001 - an exception in __del__ is lost anyway
                    pass

    def __repr__(this) -> str:
        return f"<{this._label}() not awaited yet>"

    # Using it as if it were the result is the forgotten await

    def __getattr__(this, name: str) -> Any:
        this._awaited = True
        raise _misuse(this._label)

    def __bool__(this) -> bool:
        this._awaited = True
        raise _misuse(this._label)

    def __iter__(this):
        this._awaited = True
        raise _misuse(this._label)

    def __len__(this) -> int:
        this._awaited = True
        raise _misuse(this._label)

    def __getitem__(this, key: Any) -> Any:
        this._awaited = True
        raise _misuse(this._label)

    def __eq__(this, other: Any) -> bool:
        this._awaited = True
        raise _misuse(this._label)

    def __str__(this) -> str:
        this._awaited = True
        raise _misuse(this._label)

    def __format__(this, spec: str) -> str:
        this._awaited = True
        raise _misuse(this._label)

    def __contains__(this, item: Any) -> bool:
        this._awaited = True
        raise _misuse(this._label)

    def _compare(this, other: Any) -> bool:
        this._awaited = True
        raise _misuse(this._label)

    __ne__ = __lt__ = __le__ = __gt__ = __ge__ = _compare
    __int__ = __float__ = __index__ = __str__  # type: ignore[assignment]
    __hash__ = object.__hash__


async def _resolved(value: Any) -> Any:
    return value


def _asAwaitable(result: Any, label: str) -> Any:
    """What a non-coroutine async version gave back, made something to await. An async iterator,
    a transaction or a pending dispatch is one already; a plain value is wrapped, so `await` works
    on every dual call in async code."""
    if inspect.isawaitable(result) or hasattr(result, "__aiter__") or hasattr(result, "__aenter__"):
        return result
    return Pending(lambda: _resolved(result), label)


def _label(owner: Any, name: str) -> str:
    """What the error calls the method: `User.first`, as the code wrote it, when the owner can say
    (a model query names its model), otherwise the class name."""
    describe = getattr(owner, "_awaitLabel", None)
    if describe is not None and not isinstance(owner, type):
        return f"{describe()}.{name}"
    target = owner if isinstance(owner, type) else type(owner)
    return f"{target.__name__}.{name}"


async def _onWorkerThread(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Sync code awaited from async code, on a worker thread that sees the caller's context."""
    context = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(None, functools.partial(context.run, function, *args, **kwargs))


def _syncIsNewer(cls: type, name: str) -> bool:
    """True when cls (or a class between it and the async version) overrides the sync method
    without its own async version: awaiting must run that override, not the base class's async code."""
    asyncName = "_" + name + "Async"
    for base in cls.__mro__:
        if asyncName in vars(base):
            return False
        if name in vars(base):
            return True
    return False


def _dual(name: str, syncFunction: Callable[..., Any], owner: type | None = None) -> Callable[..., Any]:
    asyncName = "_" + name + "Async"

    @functools.wraps(syncFunction)
    def method(this: Any, *args: Any, **kwargs: Any) -> Any:
        if not inAsyncCode():
            return syncFunction(this, *args, **kwargs)
        target = this if isinstance(this, type) else type(this)
        if _syncIsNewer(target, name):
            # getattr, so a method patched onto the instance (a test double) is the one that runs
            return Pending(lambda: _onWorkerThread(getattr(this, name), *args, **kwargs), _label(this, name))
        implementation = getattr(this, asyncName)
        if inspect.iscoroutinefunction(implementation):
            return Pending(lambda: implementation(*args, **kwargs), _label(this, name))
        return _asAwaitable(implementation(*args, **kwargs), _label(this, name))

    method.__venomDual__ = True  # type: ignore[attr-defined]
    return method


def _wrap(cls: type) -> None:
    """Make every method of cls that has an async twin somewhere in its MRO dual."""
    for name, value in list(vars(cls).items()):
        if name.startswith("_") or not any(("_" + name + "Async") in vars(base) for base in cls.__mro__):
            continue
        if isinstance(value, classmethod):
            function = value.__func__
            if not getattr(function, "__venomDual__", False):
                setattr(cls, name, classmethod(_dual(name, function)))
        elif isinstance(value, staticmethod):
            function = value.__func__
            if not getattr(function, "__venomDual__", False):
                setattr(cls, name, staticmethod(_dualStatic(cls, name, function)))
        elif inspect.iscoroutinefunction(value):
            # `async def send(this, ...)` in a subclass is its async version; sync code runs it to the end
            setattr(cls, "_" + name + "Async", value)
            setattr(cls, name, _dual(name, _runToTheEnd(value)))
        elif inspect.isfunction(value) and not getattr(value, "__venomDual__", False):
            setattr(cls, name, _dual(name, value))


def _runToTheEnd(asyncFunction: Callable[..., Any]) -> Callable[..., Any]:
    """The sync face of an `async def` override: called where no event loop runs, it runs one."""
    @functools.wraps(asyncFunction)
    def method(this: Any, *args: Any, **kwargs: Any) -> Any:
        return asyncio.run(asyncFunction(this, *args, **kwargs))

    return method


def _dualStatic(cls: type, name: str, syncFunction: Callable[..., Any]) -> Callable[..., Any]:
    asyncName = "_" + name + "Async"

    @functools.wraps(syncFunction)
    def method(*args: Any, **kwargs: Any) -> Any:
        if not inAsyncCode():
            return syncFunction(*args, **kwargs)
        implementation = getattr(cls, asyncName)
        if inspect.iscoroutinefunction(implementation):
            return Pending(lambda: implementation(*args, **kwargs), f"{cls.__name__}.{name}")
        return _asAwaitable(implementation(*args, **kwargs), f"{cls.__name__}.{name}")

    method.__venomDual__ = True  # type: ignore[attr-defined]
    return method


def awaitable(cls: type) -> type:
    """Class decorator: `find` becomes dual next to `_findAsync`, here and in every subclass, so
    a subclass that overrides find keeps the behaviour."""
    _wrap(cls)
    original = cls.__dict__.get("__init_subclass__")

    def __init_subclass__(subclass: type, **kwargs: Any) -> None:
        if original is not None:
            original.__func__(subclass, **kwargs)
        else:
            super(cls, subclass).__init_subclass__(**kwargs)
        _wrap(subclass)

    cls.__init_subclass__ = classmethod(__init_subclass__)  # type: ignore[assignment]
    return cls
