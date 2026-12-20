"""What the async tests share: a SQLite file database (an in-memory one would run on the sync
connection through a thread, not on aiosqlite), and run(), which awaits a test's work and closes
the async pools in the same event loop."""

import asyncio

import pytest

from venomorm import DB


def run(work):
    async def main():
        try:
            return await work
        finally:
            await DB.disconnectAsync()
    return asyncio.run(main())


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
