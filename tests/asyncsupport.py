"""What the async tests share: a SQLite file database (an in-memory one would run on the sync
connection through a thread, not on aiosqlite), and run(), which awaits a test's work and closes
the async pools in the same event loop."""

import asyncio
import inspect

import pytest

from venomorm import DB


def run(work):
    """Await work in a fresh event loop: a coroutine, or a callable whose calls are then made inside
    async code (`run(lambda: User.find(1))`), as an application's would be."""
    async def main():
        try:
            return await awaitIn(work)
        finally:
            await DB.disconnect()
    return asyncio.run(main())


async def awaitIn(work):
    """The result of work, called inside the running loop when it is a callable."""
    outcome = work() if callable(work) and not inspect.isawaitable(work) else work
    return await outcome if inspect.isawaitable(outcome) else outcome


@pytest.fixture
def fileDatabase(tmp_path):
    """The default connection, pointed at a SQLite file so aiosqlite runs the async queries."""
    pytest.importorskip("aiosqlite")
    DB.configure({"default": "sqlite", "connections": {"sqlite": {"driver": "sqlite", "database": str(tmp_path / "async.sqlite"),
                                                                     "synchronous": "off"}}})
    yield DB.connection()
    DB.purge()


@pytest.fixture
def asyncBlog(fileDatabase, blog):
    """The shared blog schema and models, in the SQLite file."""
    return blog
