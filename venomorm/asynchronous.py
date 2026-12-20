"""Async queries: the drivers, the connection pool and the transaction state behind every *Async method.

    users = await User.where('active', True).orderBy('name').getAsync()
    async with DB.transactionAsync():
        await user.saveAsync()

Nothing here builds SQL. The query builder, the grammars, hydration, casts, events, scopes and
pagination are the code the sync methods run. A query is compiled exactly as it is for get(),
and only the last step differs: the SQL goes to an async driver instead of a DB-API cursor.

    SQLite       aiosqlite      pip install venom-orm[async-sqlite]
    PostgreSQL   asyncpg        pip install venom-orm[async-pgsql]
    MySQL        aiomysql       pip install venom-orm[async-mysql]
    SQL Server   no async driver: the sync pymssql query runs on a worker thread

In a Venom app `venom install:async` installs the driver for the configured database. The
drivers are imported the first time an async query runs, so an app that never awaits a query
never needs them.
"""

from __future__ import annotations

import asyncio
import collections
import contextvars
import datetime
import decimal
import inspect
import json
import time
import uuid
import weakref
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable

from venomorm.exceptions import AsyncNotInstalled, QueryException

if TYPE_CHECKING:
    from venomorm.connection import Connection


# Small helpers the ORM uses on its own, so it needs nothing from the framework ---------------


async def settle(value: Any) -> Any:
    """The value itself, or what it resolves to when it is awaitable. Lets one code path call a
    listener, an observer or a callback that may be written with `def` or with `async def`."""
    if inspect.isawaitable(value):
        return await value
    return value


async def runSync(function: Callable[..., Any], *arguments: Any, **keywordArguments: Any) -> Any:
    """Run blocking code on a worker thread with a copy of the current context variables, so the
    event loop keeps serving other requests meanwhile."""
    return await asyncio.to_thread(function, *arguments, **keywordArguments)


def inAsyncCode() -> bool:
    """True when an event loop is running in this thread: code here must not block on a query."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


# Placeholders ----------------------------------------------------------------------------------


def numberedPlaceholders(sql: str) -> str:
    """psycopg's `%s` placeholders as asyncpg's `$1`, `$2`, ... in order, and `%%` back to `%`.
    It takes the SQL the sync side would send psycopg (the grammar's text after its
    placeholders()), so both sides read every placeholder and every percent sign the same way."""
    converted: list[str] = []
    number = 0
    index = 0
    while index < len(sql):
        character = sql[index]
        following = sql[index + 1] if index + 1 < len(sql) else ""
        if character == "%" and following == "s":
            number += 1
            converted.append(f"${number}")
            index += 2
        elif character == "%" and following == "%":
            converted.append("%")
            index += 2
        else:
            converted.append(character)
            index += 1
    return "".join(converted)


# Results ---------------------------------------------------------------------------------------


class AsyncResult:
    """What a driver hands back for one statement: the rows (dicts), the number of rows the
    statement changed, and the id the database gave a new row, when it says."""

    __slots__ = ("rows", "rowCount", "lastId")

    def __init__(this, rows: list[dict[str, Any]] | None = None, rowCount: int = 0, lastId: Any = None) -> None:
        this.rows = rows or []
        this.rowCount = rowCount
        this.lastId = lastId


# Drivers ---------------------------------------------------------------------------------------


class AsyncDriver:
    """One database's async driver. A driver connects, runs one statement and closes; the pool
    and the transactions above it are the same for every database."""

    package = ""
    extra = ""
    # True when the async side uses the sync side's one connection (in-memory SQLite)
    sharesOneConnection = False

    def __init__(this, connection: "Connection") -> None:
        this.connection = connection

    def statement(this, sql: str) -> str:
        """The SQL with its placeholders in the style this driver reads. The grammar writes `?`."""
        return sql

    async def connect(this, config: dict[str, Any]) -> Any:
        raise NotImplementedError

    async def run(this, raw: Any, statement: str, bindings: list[Any]) -> AsyncResult:
        raise NotImplementedError

    async def runUnprepared(this, raw: Any, sql: str) -> None:
        """Raw SQL as it is written: no bindings and no placeholder rewriting, as unprepared()
        sends it. A driver that can run several statements in one call does."""
        await this.run(raw, sql, [])

    async def stream(this, raw: Any, statement: str, bindings: list[Any], chunkSize: int) -> AsyncIterator[dict[str, Any]]:
        """The rows of a select one at a time. The default reads the whole result first, as
        PyMySQL and psycopg do for cursor(); a driver that can fetch in chunks does so."""
        result = await this.run(raw, statement, bindings)
        for row in result.rows:
            yield row

    async def close(this, raw: Any) -> None:
        close = getattr(raw, "close", None)
        if close is not None:
            await settle(close())

    def abandon(this, raw: Any) -> None:
        """Let go of a connection opened on an event loop that is gone, without awaiting anything."""
        terminate = getattr(raw, "terminate", None) or getattr(raw, "close", None)
        try:
            result = terminate() if terminate is not None else None
            if inspect.iscoroutine(result):
                result.close()
        except Exception:  # noqa: BLE001  (it is being thrown away)
            pass

    def _missing(this, error: ImportError) -> AsyncNotInstalled:
        return AsyncNotInstalled(this.package, this.extra, this.connection.driver, error)


class SqliteDriver(AsyncDriver):
    package = "aiosqlite"
    extra = "async-sqlite"

    def _module(this) -> Any:
        try:
            import aiosqlite
        except ImportError as missing:
            raise this._missing(missing) from missing
        return aiosqlite

    async def connect(this, config: dict[str, Any]) -> Any:
        import sqlite3
        from pathlib import Path

        aiosqlite = this._module()
        database = str(config.get("database", ":memory:"))
        usesUri = database.startswith("file:")
        if not usesUri:
            Path(database).parent.mkdir(parents=True, exist_ok=True)
        pending = aiosqlite.connect(database, isolation_level=None, uri=usesUri,
                                    timeout=float(config.get("busy_timeout", 5000)) / 1000)
        thread = getattr(pending, "_thread", None)
        if thread is not None:
            # a pool nobody closed must not keep the process alive at exit
            thread.daemon = True
        raw = await pending
        raw.row_factory = sqlite3.Row
        if config.get("foreign_key_constraints", True):
            await raw.execute("PRAGMA foreign_keys = ON")
        if config.get("journal_mode"):
            await raw.execute(f"PRAGMA journal_mode = {str(config['journal_mode']).upper()}")
        if config.get("synchronous"):
            await raw.execute(f"PRAGMA synchronous = {str(config['synchronous']).upper()}")
        return raw

    async def run(this, raw: Any, statement: str, bindings: list[Any]) -> AsyncResult:
        cursor = await raw.execute(statement, tuple(bindings))
        try:
            rows = [dict(row) for row in await cursor.fetchall()] if cursor.description else []
            return AsyncResult(rows, cursor.rowcount, cursor.lastrowid)
        finally:
            await cursor.close()

    async def runUnprepared(this, raw: Any, sql: str) -> None:
        await raw.executescript(sql)        # several statements, as the sync side's executescript

    async def stream(this, raw: Any, statement: str, bindings: list[Any], chunkSize: int) -> AsyncIterator[dict[str, Any]]:
        cursor = await raw.execute(statement, tuple(bindings))
        try:
            while True:
                rows = await cursor.fetchmany(chunkSize)
                if not rows:
                    return
                for row in rows:
                    yield dict(row)
        finally:
            await cursor.close()

    def abandon(this, raw: Any) -> None:
        stop = getattr(raw, "stop", None)
        try:
            if stop is not None:
                stop()
        except Exception:  # noqa: BLE001
            pass


class PostgresDriver(AsyncDriver):
    """asyncpg. It numbers its placeholders and checks every parameter against the column type,
    where psycopg lets the server convert text. So each statement is prepared once per
    connection, and the values are converted to the types the server asks for: the text
    timestamps a model writes become datetimes, a dict for a json column becomes JSON text."""

    package = "asyncpg"
    extra = "async-pgsql"
    statementCacheSize = 256

    def __init__(this, connection: "Connection") -> None:
        super().__init__(connection)
        this._statements: weakref.WeakKeyDictionary[Any, collections.OrderedDict] = weakref.WeakKeyDictionary()

    def _module(this) -> Any:
        try:
            import asyncpg
        except ImportError as missing:
            raise this._missing(missing) from missing
        return asyncpg

    def statement(this, sql: str) -> str:
        return numberedPlaceholders(this.connection.grammar.placeholders(sql))

    async def connect(this, config: dict[str, Any]) -> Any:
        asyncpg = this._module()
        options: dict[str, Any] = dict(
            host=config.get("host", "127.0.0.1"),
            port=int(config.get("port", 5432)),
            user=config.get("username", "postgres"),
            password=config.get("password", ""),
            database=config.get("database"),
        )
        if config.get("sslmode"):
            options["ssl"] = config["sslmode"]
        if config.get("search_path"):
            options["server_settings"] = {"search_path": str(config["search_path"])}
        if config.get("async_options"):
            options.update(config["async_options"])
        return await asyncpg.connect(**options)

    async def _prepared(this, raw: Any, statement: str) -> Any:
        try:
            cache = this._statements.setdefault(raw, collections.OrderedDict())
        except TypeError:   # a connection that cannot be weakly referenced: no cache
            return await raw.prepare(statement)
        prepared = cache.get(statement)
        if prepared is None:
            prepared = cache[statement] = await raw.prepare(statement)
            if len(cache) > this.statementCacheSize:
                cache.popitem(last=False)
        else:
            cache.move_to_end(statement)
        return prepared

    async def run(this, raw: Any, statement: str, bindings: list[Any]) -> AsyncResult:
        if not bindings and not _returnsRows(statement):
            # BEGIN, SAVEPOINT, DDL: the simple protocol, which also runs what cannot be prepared
            return AsyncResult([], _countFromStatus(await raw.execute(statement)))
        prepared = await this._prepared(raw, statement)
        types = [getattr(parameter, "name", "") for parameter in prepared.get_parameters()]
        values = [coerceForPostgres(value, typeName) for value, typeName in zip(bindings, types)]
        rows = [dict(record) for record in await prepared.fetch(*values)]
        return AsyncResult(rows, _countFromStatus(prepared.get_statusmsg()) if not rows else len(rows))

    async def runUnprepared(this, raw: Any, sql: str) -> None:
        await raw.execute(sql)              # the simple protocol: several statements in one string

    def abandon(this, raw: Any) -> None:
        terminate = getattr(raw, "terminate", None)
        try:
            if terminate is not None:
                terminate()
        except Exception:  # noqa: BLE001
            pass


class MySqlDriver(AsyncDriver):
    package = "aiomysql"
    extra = "async-mysql"

    def _module(this) -> Any:
        try:
            import aiomysql
        except ImportError as missing:
            raise this._missing(missing) from missing
        return aiomysql

    def statement(this, sql: str) -> str:
        return this.connection.grammar.placeholders(sql)       # `%s`, as PyMySQL reads them

    async def connect(this, config: dict[str, Any]) -> Any:
        aiomysql = this._module()
        options: dict[str, Any] = dict(
            host=config.get("host", "127.0.0.1"),
            port=int(config.get("port", 3306)),
            user=config.get("username", "root"),
            password=config.get("password", ""),
            db=config.get("database"),
            charset=config.get("charset", "utf8mb4"),
            cursorclass=aiomysql.DictCursor,
            autocommit=True,
        )
        if config.get("unix_socket"):
            options["unix_socket"] = config["unix_socket"]
        if config.get("async_options"):
            options.update(config["async_options"])
        return await aiomysql.connect(**options)

    async def run(this, raw: Any, statement: str, bindings: list[Any]) -> AsyncResult:
        cursor = await raw.cursor()
        try:
            await cursor.execute(statement, tuple(bindings))
            rows = [dict(row) for row in await cursor.fetchall()] if cursor.description else []
            return AsyncResult(rows, cursor.rowcount, cursor.lastrowid)
        finally:
            await settle(cursor.close())

    async def runUnprepared(this, raw: Any, sql: str) -> None:
        cursor = await raw.cursor()
        try:
            await cursor.execute(sql)       # no arguments, so a `%` in the SQL is left alone
        finally:
            await settle(cursor.close())

    async def close(this, raw: Any) -> None:
        close = getattr(raw, "ensure_closed", None) or getattr(raw, "close", None)
        if close is not None:
            await settle(close())


class ThreadDriver(AsyncDriver):
    """The sync DB-API driver on a worker thread. SQL Server has no async driver worth the name,
    so its async methods run pymssql here: each query still leaves the event loop free. The
    context variables are copied to the thread, as runSync does.

    In-memory SQLite uses this too, over the sync side's own connection: an in-memory database
    exists only inside the connection that made it, so this is how sync and async code see the
    same one."""

    def __init__(this, connection: "Connection", sharesOneConnection: bool = False) -> None:
        super().__init__(connection)
        this.sharesOneConnection = sharesOneConnection

    def statement(this, sql: str) -> str:
        return this.connection.grammar.placeholders(sql)

    async def connect(this, config: dict[str, Any]) -> Any:
        if this.sharesOneConnection:
            return this.connection.raw()
        return await runSync(this.connection._open, config)

    async def run(this, raw: Any, statement: str, bindings: list[Any]) -> AsyncResult:
        return await runSync(this._runOnThread, raw, statement, bindings)

    def _runOnThread(this, raw: Any, statement: str, bindings: list[Any]) -> AsyncResult:
        from venomorm.connection import _NO_LOCK

        with this.connection._lock if this.sharesOneConnection else _NO_LOCK:
            cursor = raw.cursor()
            cursor.execute(statement, tuple(bindings))
            rows = [dict(row) for row in cursor.fetchall()] if cursor.description else []
            return AsyncResult(rows, cursor.rowcount, getattr(cursor, "lastrowid", None))

    async def runUnprepared(this, raw: Any, sql: str) -> None:
        await runSync(this._runUnpreparedOnThread, raw, sql)

    def _runUnpreparedOnThread(this, raw: Any, sql: str) -> None:
        from venomorm.connection import _NO_LOCK, SQL_SERVER_DRIVERS

        with this.connection._lock if this.sharesOneConnection else _NO_LOCK:
            if this.connection.driver == "sqlite":
                raw.executescript(sql)
            elif this.connection.driver in SQL_SERVER_DRIVERS:
                cursor = raw.cursor()
                cursor.execute(sql)
                while cursor.nextset():     # a batch may hold several statements; run through them all
                    pass
            else:
                raw.cursor().execute(sql)

    async def close(this, raw: Any) -> None:
        if not this.sharesOneConnection:
            await runSync(raw.close)

    def abandon(this, raw: Any) -> None:
        if not this.sharesOneConnection:
            super().abandon(raw)


def driverFor(connection: "Connection") -> AsyncDriver:
    from venomorm.connection import SQL_SERVER_DRIVERS

    name = connection.driver
    if name == "sqlite":
        if connection.isSharedAcrossThreads():
            return ThreadDriver(connection, sharesOneConnection=True)
        return SqliteDriver(connection)
    if name in ("mysql", "mariadb"):
        driver = MySqlDriver(connection)
        if name == "mariadb":
            driver.extra = "async-mariadb"
        return driver
    if name in SQL_SERVER_DRIVERS:
        return ThreadDriver(connection)
    return PostgresDriver(connection)


def _returnsRows(statement: str) -> bool:
    head = statement.lstrip().split(None, 1)[0].lower() if statement.strip() else ""
    return head in ("select", "with", "values", "show", "explain") or " returning " in statement.lower()


def _countFromStatus(status: Any) -> int:
    """asyncpg's status line, `UPDATE 3` or `INSERT 0 1`, ends with the number of rows."""
    try:
        return int(str(status).rsplit(" ", 1)[-1])
    except (TypeError, ValueError):
        return 0


_INTEGER_TYPES = {"int2", "int4", "int8", "smallint", "integer", "bigint", "oid"}
_FLOAT_TYPES = {"float4", "float8", "real", "double precision"}
_TEXT_TYPES = {"text", "varchar", "bpchar", "char", "name", "citext", "unknown"}


def coerceForPostgres(value: Any, typeName: str) -> Any:
    """A binding converted to the Python type asyncpg wants for a parameter of this PostgreSQL
    type. Values already of the right kind, and types not listed, pass through untouched."""
    if value is None or not typeName:
        return value
    try:
        if typeName in ("timestamp", "timestamptz"):
            if isinstance(value, str):
                return datetime.datetime.fromisoformat(value.replace("T", " ", 1) if "T" in value else value)
            if isinstance(value, datetime.date) and not isinstance(value, datetime.datetime):
                return datetime.datetime(value.year, value.month, value.day)
        elif typeName == "date":
            if isinstance(value, datetime.datetime):
                return value.date()
            if isinstance(value, str):
                return datetime.date.fromisoformat(value[:10])
        elif typeName in ("time", "timetz"):
            if isinstance(value, str):
                return datetime.time.fromisoformat(value)
        elif typeName in _INTEGER_TYPES:
            if isinstance(value, str):
                return int(value)
            if isinstance(value, (float, decimal.Decimal)) and value == int(value):
                return int(value)
        elif typeName == "numeric":
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                return decimal.Decimal(str(value))
        elif typeName in _FLOAT_TYPES:
            if isinstance(value, (str, decimal.Decimal)):
                return float(value)
        elif typeName == "bool":
            if isinstance(value, str):
                return value.strip().lower() in ("1", "t", "true", "yes", "on")
            if isinstance(value, int):
                return bool(value)
        elif typeName in ("json", "jsonb"):
            if not isinstance(value, str):
                return json.dumps(value, default=str)
        elif typeName == "uuid":
            if isinstance(value, str):
                return uuid.UUID(value)
        elif typeName in _TEXT_TYPES:
            if isinstance(value, datetime.datetime):
                return value.isoformat(sep=" ")
            if isinstance(value, (int, float, decimal.Decimal, datetime.date, datetime.time, uuid.UUID)) \
                    and not isinstance(value, bool):
                return str(value)
    except (TypeError, ValueError, decimal.InvalidOperation):
        return value       # the server's own error message says more than a guess here
    return value


# The pool --------------------------------------------------------------------------------------


def poolSize(connectionConfig: dict[str, Any]) -> tuple[int, int]:
    """(min, max) connections. A connection's own `pool` setting wins; inside a Venom app
    config('async.pool') is used; otherwise 1 and 10."""
    configured = connectionConfig.get("pool")
    if not isinstance(configured, dict):
        configured = _venomPoolConfig() or {}
    try:
        maximum = max(1, int(configured.get("max", 10)))
        minimum = min(maximum, max(0, int(configured.get("min", 1))))
    except (TypeError, ValueError):
        return 1, 10
    return minimum, maximum


def _venomPoolConfig() -> dict[str, Any] | None:
    try:
        from venom.support.config import config
    except ImportError:
        return None
    try:
        value = config("async.pool")
    except Exception:  # noqa: BLE001  (no app is running: standalone use of a Venom install)
        return None
    return value if isinstance(value, dict) else None


class AsyncPool:
    """Connections for one side (write or read) of one configured connection, opened on first
    use and shared by the tasks of one event loop. At most `maximum` are open; a task that finds
    them all busy waits for one to come back."""

    def __init__(this, driver: AsyncDriver, config: dict[str, Any], minimum: int = 1, maximum: int = 10) -> None:
        this.driver = driver
        this.config = config
        this.minimum = minimum
        this.maximum = maximum
        this.idle: list[Any] = []
        this.size = 0
        this.loop: asyncio.AbstractEventLoop | None = None
        this.waiters: collections.deque[asyncio.Future] = collections.deque()

    def _bindToRunningLoop(this) -> None:
        """A pool belongs to the event loop its connections were opened on. Under a new loop (a
        second asyncio.run(), the next test) the old connections are let go and new ones opened."""
        loop = asyncio.get_running_loop()
        if this.loop is loop:
            return
        for raw in this.idle:
            this.driver.abandon(raw)
        this.idle, this.size, this.waiters, this.loop = [], 0, collections.deque(), loop

    async def acquire(this) -> Any:
        this._bindToRunningLoop()
        if this.size == 0 and this.minimum > 1:
            await this._openUpTo(this.minimum)       # the first use opens `min` connections
        while True:
            if this.idle:
                return this.idle.pop()
            if this.size < this.maximum:
                return await this._open()
            waiter = this.loop.create_future()
            this.waiters.append(waiter)
            try:
                handed = await waiter
            except asyncio.CancelledError:
                if waiter.done() and not waiter.cancelled() and waiter.result() is not None:
                    this.release(waiter.result())
                raise
            if handed is not None:
                return handed
            # None: a connection was dropped, so there is room to open a new one; loop again

    async def _open(this) -> Any:
        this.size += 1
        try:
            return await this.driver.connect(this.config)
        except BaseException:
            this.size -= 1
            this._wakeOne(None)
            raise

    async def _openUpTo(this, count: int) -> None:
        for _ in range(count):
            if this.size >= this.maximum:
                return
            this.idle.append(await this._open())

    def release(this, raw: Any, broken: bool = False) -> None:
        """Give a connection back. A broken one is closed and its place freed."""
        if this.loop is None or this.loop.is_closed():
            this.driver.abandon(raw)
            return
        if broken:
            this.size = max(0, this.size - 1)
            this._closeLater(raw)
            this._wakeOne(None)
            return
        if not this._wakeOne(raw):
            this.idle.append(raw)

    def _wakeOne(this, handed: Any) -> bool:
        while this.waiters:
            waiter = this.waiters.popleft()
            if not waiter.done():
                waiter.set_result(handed)
                return True
        return False

    def _closeLater(this, raw: Any) -> None:
        async def closeQuietly() -> None:
            try:
                await this.driver.close(raw)
            except Exception:  # noqa: BLE001
                this.driver.abandon(raw)
        try:
            asyncio.get_running_loop().create_task(closeQuietly())
        except RuntimeError:
            this.driver.abandon(raw)

    async def close(this) -> None:
        """Close every idle connection. One still in use is closed when it comes back."""
        idle, this.idle = this.idle, []
        sameLoop = this.loop is not None and this.loop is _runningLoop()
        for raw in idle:
            if sameLoop:
                try:
                    await this.driver.close(raw)
                except Exception:  # noqa: BLE001
                    this.driver.abandon(raw)
            else:
                this.driver.abandon(raw)
        this.size = max(0, this.size - len(idle))
        for waiter in this.waiters:
            if not waiter.done():
                waiter.cancel()
        this.waiters.clear()
        if this.size == 0:
            this.loop = None

    def abandonAll(this) -> None:
        """Let go of every idle connection without awaiting: for sync code (DB.purge) and shutdown."""
        idle, this.idle = this.idle, []
        for raw in idle:
            this.driver.abandon(raw)
        this.size, this.loop = 0, None


def _runningLoop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


# Transactions ----------------------------------------------------------------------------------


class AsyncTransaction:
    """One open async transaction: the connection it holds from begin to commit, how deeply it is
    nested, and the after-commit callbacks of each level. The lock makes the tasks that share it
    (asyncio.gather inside a transaction) take turns on the one connection."""

    def __init__(this, pool: AsyncPool, raw: Any) -> None:
        this.pool = pool
        this.raw = raw
        this.depth = 0
        this.finished = False
        this.lock = asyncio.Lock()
        this.afterCommitCallbacks: list[list[Callable[[], Any]]] = []


# The async transactions open in the current task: {connection key: AsyncTransaction}. A context
# variable, so every task and request has its own, and the tasks a transaction starts inherit it.
_openTransactions: contextvars.ContextVar[dict[int, AsyncTransaction]] = contextvars.ContextVar(
    "venomorm_async_transactions", default={})


class AsyncConnection:
    """The async side of one configured Connection: its pools, its transactions, and the one
    method every async query ends in, run()."""

    def __init__(this, connection: "Connection") -> None:
        this.connection = connection
        this.key = id(connection)
        this._driver: AsyncDriver | None = None
        this._pools: dict[str, AsyncPool] = {}

    @property
    def driver(this) -> AsyncDriver:
        if this._driver is None:
            this._driver = driverFor(this.connection)
        return this._driver

    def pool(this, side: str = "write") -> AsyncPool:
        if side not in this._pools:
            connection = this.connection
            config = connection.readConfig if side == "read" and connection.readConfig is not None else connection.writeConfig
            minimum, maximum = poolSize(connection.config)
            if this.driver.sharesOneConnection:
                minimum, maximum = 1, 1
            this._pools[side] = AsyncPool(this.driver, config, minimum, maximum)
        return this._pools[side]

    def currentTransaction(this) -> AsyncTransaction | None:
        found = _openTransactions.get().get(this.key)
        return found if found is not None and not found.finished else None

    def _side(this, useRead: bool) -> str:
        connection = this.connection
        if not useRead or connection.readConfig is None or (connection.sticky and connection.hasModifiedRecords()):
            return "write"
        return "read"

    # Running one statement

    async def run(this, sql: str, bindings: list | tuple = (), useRead: bool = False) -> AsyncResult:
        connection = this.connection
        started = time.perf_counter()
        prepared = connection.grammar.prepareBindings(list(bindings))
        if connection._state().pretending:
            connection.queryLog.append({"query": sql, "bindings": prepared, "time": 0.0})
            return AsyncResult()
        statement = this.driver.statement(sql)
        transaction = this.currentTransaction()
        if transaction is not None:
            async with transaction.lock:
                result = await this._execute(transaction.raw, statement, prepared, sql)
        else:
            pool = this.pool(this._side(useRead))
            try:
                result = await this._executeOnPool(pool, statement, prepared, sql)
            except QueryException as error:
                if not connection._causedByLostConnection(error):
                    raise
                # the dropped connection left the pool: try once more on a new one, as the sync side does
                result = await this._executeOnPool(pool, statement, prepared, sql)
        connection._logQuery(sql, prepared, started)
        return result

    async def _executeOnPool(this, pool: AsyncPool, statement: str, prepared: list, sql: str) -> AsyncResult:
        raw = await pool.acquire()
        broken = False
        try:
            return await this._execute(raw, statement, prepared, sql)
        except QueryException as error:
            broken = this.connection._causedByLostConnection(error)
            raise
        except BaseException:
            broken = True          # cancelled mid-statement: the connection's state is unknown
            raise
        finally:
            pool.release(raw, broken)

    async def _execute(this, raw: Any, statement: str, prepared: list, sql: str) -> AsyncResult:
        try:
            return await this.driver.run(raw, statement, prepared)
        except (QueryException, AsyncNotInstalled):
            raise
        except Exception as error:
            raise QueryException(str(error), sql, prepared) from error

    async def unprepared(this, sql: str) -> None:
        """Raw SQL sent as it is, on the write side or inside the open transaction: no bindings,
        no placeholder rewriting. Logged and heard by listeners as run() is."""
        connection = this.connection
        started = time.perf_counter()
        if connection._state().pretending:
            connection.queryLog.append({"query": sql, "bindings": [], "time": 0.0})
            return
        transaction = this.currentTransaction()
        if transaction is not None:
            async with transaction.lock:
                await this._executeUnprepared(transaction.raw, sql)
        else:
            pool = this.pool("write")
            raw = await pool.acquire()
            broken = False
            try:
                await this._executeUnprepared(raw, sql)
            except QueryException as error:
                broken = connection._causedByLostConnection(error)
                raise
            except BaseException:
                broken = True
                raise
            finally:
                pool.release(raw, broken)
        connection._logQuery(sql, [], started)

    async def _executeUnprepared(this, raw: Any, sql: str) -> None:
        try:
            await this.driver.runUnprepared(raw, sql)
        except (QueryException, AsyncNotInstalled):
            raise
        except Exception as error:
            raise QueryException(str(error), sql) from error

    async def stream(this, sql: str, bindings: list | tuple = (), chunkSize: int = 1000,
                     useRead: bool = True) -> AsyncIterator[dict[str, Any]]:
        """The rows of a select one at a time. The connection stays out of the pool until the
        last row is read or the loop stops."""
        connection = this.connection
        started = time.perf_counter()
        prepared = connection.grammar.prepareBindings(list(bindings))
        if connection._state().pretending:
            connection.queryLog.append({"query": sql, "bindings": prepared, "time": 0.0})
            return
        statement = this.driver.statement(sql)
        transaction = this.currentTransaction()
        if transaction is not None:
            async with transaction.lock:
                rows = (await this._execute(transaction.raw, statement, prepared, sql)).rows
            connection._logQuery(sql, prepared, started)
            for row in rows:
                yield row
            return
        pool = this.pool(this._side(useRead))
        raw = await pool.acquire()
        rows = this.driver.stream(raw, statement, prepared, chunkSize)
        broken = False
        logged = False
        try:
            async for row in rows:
                if not logged:
                    connection._logQuery(sql, prepared, started)
                    logged = True
                yield row
            if not logged:
                connection._logQuery(sql, prepared, started)
        except (QueryException, AsyncNotInstalled):
            raise
        except GeneratorExit:
            raise
        except Exception as error:
            broken = connection._causedByLostConnection(QueryException(str(error)))
            raise QueryException(str(error), sql, prepared) from error
        finally:
            try:
                await rows.aclose()       # the driver's cursor closes before the connection goes back
            except Exception:  # noqa: BLE001
                broken = True
            pool.release(raw, broken)

    # Transactions

    async def _statement(this, raw: Any, sql: str) -> None:
        await this._execute(raw, this.driver.statement(sql), [], sql)

    async def begin(this) -> None:
        grammar = this.connection.grammar
        transaction = this.currentTransaction()
        if transaction is None:
            pool = this.pool("write")
            raw = await pool.acquire()
            transaction = AsyncTransaction(pool, raw)
            try:
                await this._statement(raw, grammar.beginStatement)
            except BaseException:
                pool.release(raw, broken=True)
                raise
            _openTransactions.set({**_openTransactions.get(), this.key: transaction})
        else:
            async with transaction.lock:
                await this._statement(transaction.raw, grammar.savepointStatement(f"trans{transaction.depth + 1}"))
        transaction.depth += 1
        transaction.afterCommitCallbacks.append([])

    async def commit(this) -> None:
        transaction = this.currentTransaction()
        if transaction is None:
            return
        grammar = this.connection.grammar
        try:
            async with transaction.lock:
                if transaction.depth == 1:
                    await this._statement(transaction.raw, grammar.commitStatement)
                else:
                    release = grammar.releaseSavepointStatement(f"trans{transaction.depth}")
                    if release:
                        await this._statement(transaction.raw, release)
        except BaseException:
            if transaction.depth == 1:
                this._finish(transaction, broken=True)
            raise
        transaction.depth -= 1
        committed = transaction.afterCommitCallbacks.pop() if transaction.afterCommitCallbacks else []
        if transaction.depth > 0:
            if transaction.afterCommitCallbacks:
                transaction.afterCommitCallbacks[-1].extend(committed)
            return
        this._finish(transaction)
        this.connection.recordsHaveBeenModified()
        for callback in committed:
            await settle(callback())

    async def rollBack(this) -> None:
        transaction = this.currentTransaction()
        if transaction is None:
            return
        grammar = this.connection.grammar
        try:
            async with transaction.lock:
                if transaction.depth == 1:
                    await this._statement(transaction.raw, grammar.rollbackStatement)
                else:
                    await this._statement(transaction.raw, grammar.rollbackToSavepointStatement(f"trans{transaction.depth}"))
        except BaseException:
            if transaction.depth == 1:
                this._finish(transaction, broken=True)
            raise
        transaction.depth -= 1
        if transaction.afterCommitCallbacks:
            transaction.afterCommitCallbacks.pop()
        if transaction.depth == 0:
            this._finish(transaction)

    def _finish(this, transaction: AsyncTransaction, broken: bool = False) -> None:
        transaction.finished = True
        transaction.depth = 0
        opened = dict(_openTransactions.get())
        opened.pop(this.key, None)
        _openTransactions.set(opened)
        transaction.pool.release(transaction.raw, broken)

    def afterCommit(this, callback: Callable[[], Any]) -> bool:
        """Queue `callback` on the open async transaction. False when there is none."""
        transaction = this.currentTransaction()
        if transaction is None or not transaction.afterCommitCallbacks:
            return False
        transaction.afterCommitCallbacks[-1].append(callback)
        return True

    def level(this) -> int:
        transaction = this.currentTransaction()
        return transaction.depth if transaction is not None else 0

    async def transaction(this, callback: Callable[..., Any], attempts: int = 1) -> Any:
        from venomorm.connection import _acceptsArgument

        lastError: Exception | None = None
        for _ in range(max(1, attempts)):
            await this.begin()
            try:
                result = await settle(callback(this.connection) if _acceptsArgument(callback) else callback())
            except BaseException as error:
                await this.rollBack()
                if isinstance(error, QueryException) and "deadlock" in str(error).lower():
                    lastError = error
                    continue
                raise
            await this.commit()
            return result
        raise lastError  # type: ignore[misc]

    async def disconnect(this) -> None:
        pools, this._pools = this._pools, {}
        for pool in pools.values():
            await pool.close()

    def abandon(this) -> None:
        pools, this._pools = this._pools, {}
        for pool in pools.values():
            pool.abandonAll()


class TransactionBlock:
    """What `async with DB.transactionAsync():` enters: commit when the block ends, roll back
    when it raises. Awaiting it instead is a mistake worth a clear message."""

    def __init__(this, asyncConnection: AsyncConnection) -> None:
        this.asyncConnection = asyncConnection

    async def __aenter__(this) -> "Connection":
        await this.asyncConnection.begin()
        return this.asyncConnection.connection

    async def __aexit__(this, kind: Any, error: Any, trace: Any) -> bool:
        if kind is None:
            await this.asyncConnection.commit()
        else:
            await this.asyncConnection.rollBack()
        return False

    def __await__(this) -> Any:
        raise TypeError("DB.transactionAsync() without a callback is a block: write `async with DB.transactionAsync():`, "
                        "or pass the work: `await DB.transactionAsync(callback)`.")
