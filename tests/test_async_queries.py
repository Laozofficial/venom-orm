"""Async queries on the query builder and the DB facade, run for real on SQLite through aiosqlite."""

import asyncio
import contextlib
import contextvars

import pytest

from tests.asyncsupport import fileDatabase, run  # noqa: F401  (fixture)
from venomorm import DB, QueryException, Schema
from venomorm.pagination import Cursor


def makeUsers():
    with Schema.create("users") as table:
        table.id()
        table.string("name")
        table.string("email").unique()
        table.integer("votes").default(0)
        table.boolean("active").default(True)
    DB.table("users").insert([
        {"name": "Ada", "email": "ada@example.com", "votes": 10, "active": True},
        {"name": "Bob", "email": "bob@example.com", "votes": 3, "active": False},
        {"name": "Cy", "email": "cy@example.com", "votes": 7, "active": True},
    ])


@pytest.fixture
def users(fileDatabase):  # noqa: F811
    makeUsers()


# Reading -------------------------------------------------------------------------------------


def test_get_first_find_and_value(users):
    async def work():
        rows = await DB.table("users").where("active", True).orderBy("name").getAsync()
        assert [row["name"] for row in rows] == ["Ada", "Cy"]
        assert (await DB.table("users").orderByDesc("votes").firstAsync())["name"] == "Ada"
        assert (await DB.table("users").findAsync(2))["name"] == "Bob"
        assert await DB.table("users").where("id", 99).firstAsync() is None
        assert await DB.table("users").where("name", "Cy").valueAsync("votes") == 7
        assert (await DB.table("users").getAsync("name", "votes"))[0] == {"name": "Ada", "votes": 10}
        assert (await DB.table("users").where("name", "Bob").soleAsync())["votes"] == 3
        assert await DB.table("users").where("name", "Bob").soleValueAsync("email") == "bob@example.com"
        with pytest.raises(QueryException):
            await DB.table("users").where("id", 99).firstOrFailAsync()
    run(work())


def test_pluck_exists_and_aggregates(users):
    async def work():
        assert list(await DB.table("users").orderBy("id").pluckAsync("name")) == ["Ada", "Bob", "Cy"]
        assert dict(await DB.table("users").pluckAsync("votes", "name")) == {"Ada": 10, "Bob": 3, "Cy": 7}
        assert await DB.table("users").where("votes", ">", 5).existsAsync() is True
        assert await DB.table("users").where("votes", ">", 50).doesntExistAsync() is True
        assert await DB.table("users").countAsync() == 3
        assert await DB.table("users").where("active", True).countAsync() == 2
        assert await DB.table("users").sumAsync("votes") == 20
        assert await DB.table("users").where("votes", ">", 100).sumAsync("votes") == 0
        assert await DB.table("users").avgAsync("votes") == pytest.approx(20 / 3)
        assert await DB.table("users").minAsync("votes") == 3
        assert await DB.table("users").maxAsync("votes") == 10
    run(work())


def test_async_and_sync_send_the_same_sql(users):
    """One implementation: the async twin compiles exactly what the sync method does."""
    def build():
        return DB.table("users").where("active", True).whereIn("id", [1, 2, 3]).orderBy("name").limit(2)

    connection = DB.connection()
    connection.enableQueryLog()
    synced = build().get()
    syncLog = connection.getQueryLog()
    connection.flushQueryLog()
    awaited = run(build().getAsync())
    asyncLog = connection.getQueryLog()
    assert list(synced) == list(awaited)
    assert [(entry["query"], entry["bindings"]) for entry in syncLog] == [(entry["query"], entry["bindings"]) for entry in asyncLog]


def test_listeners_hear_async_queries(users):
    heard = []
    DB.listen(lambda query: heard.append(query.sql))
    run(DB.table("users").countAsync())
    assert heard and "count(*)" in heard[-1]


# Chunks, lazy iteration, cursors ---------------------------------------------------------------


def test_chunk_each_and_stopping(users):
    async def work():
        pages = []
        assert await DB.table("users").orderBy("id").chunkAsync(2, lambda rows, page: pages.append((page, len(rows)))) is True
        assert pages == [(1, 2), (2, 1)]

        seen = []

        async def collect(rows):
            seen.extend(row["name"] for row in rows)
            return False                       # an async callback may stop the chunking too
        assert await DB.table("users").orderBy("id").chunkAsync(1, collect) is False
        assert seen == ["Ada"]

        names = []
        await DB.table("users").orderBy("id").eachAsync(lambda row: names.append(row["name"]), 2)
        assert names == ["Ada", "Bob", "Cy"]
    run(work())


def test_chunk_by_id_lazy_and_cursor(users):
    async def work():
        pages = []
        await DB.table("users").chunkByIdAsync(2, lambda rows: pages.append([row["id"] for row in rows]))
        assert pages == [[1, 2], [3]]
        ids = []
        await DB.table("users").eachByIdAsync(lambda row: ids.append(row["id"]), 1)
        assert ids == [1, 2, 3]
        assert [row["name"] async for row in DB.table("users").orderBy("id").lazyAsync(2)] == ["Ada", "Bob", "Cy"]
        assert [row["id"] async for row in DB.table("users").lazyByIdAsync(2)] == [1, 2, 3]
        assert [row["id"] async for row in DB.table("users").lazyByIdDescAsync(2)] == [3, 2, 1]
        assert [row["name"] async for row in DB.table("users").orderBy("votes").cursorAsync()] == ["Bob", "Cy", "Ada"]
        with pytest.raises(QueryException):
            DB.table("users").lazyAsync()         # needs an orderBy, as lazy() does
    run(work())


def test_cursor_releases_its_connection_when_the_loop_stops_early(users):
    async def work():
        pool = DB.connection().asyncConnection().pool("write")
        async with contextlib.aclosing(DB.table("users").orderBy("id").cursorAsync()) as rows:
            async for row in rows:
                break
        assert pool.size == len(pool.idle) == 1
        async for row in DB.table("users").orderBy("id").cursorAsync():
            break
        for _ in range(200):                # the event loop closes an abandoned async generator soon after
            if pool.size == len(pool.idle):
                break
            await asyncio.sleep(0.01)
        assert pool.size == len(pool.idle)
        assert await DB.table("users").countAsync() == 3
    run(work())


# Pagination ---------------------------------------------------------------------------------------


def test_paginate_simple_paginate_and_cursor_paginate(users):
    async def work():
        page = await DB.table("users").orderBy("id").paginateAsync(2, page=2)
        assert page.total() == 3 and page.lastPage() == 2 and [row["name"] for row in page] == ["Cy"]
        simple = await DB.table("users").orderBy("id").simplePaginateAsync(2, page=1)
        assert simple.hasMorePages() and [row["name"] for row in simple] == ["Ada", "Bob"]
        first = await DB.table("users").orderBy("id").cursorPaginateAsync(2)
        assert [row["id"] for row in first] == [1, 2]
        second = await DB.table("users").orderBy("id").cursorPaginateAsync(2, cursor=first.nextCursor())
        assert [row["id"] for row in second] == [3]
        assert isinstance(first.nextCursor(), Cursor)
    run(work())


def test_async_pagination_matches_sync(users):
    synced = DB.table("users").orderBy("id").paginate(2, page=2).toDict()
    awaited = run(DB.table("users").orderBy("id").paginateAsync(2, page=2)).toDict()
    assert synced == awaited


# Writing -----------------------------------------------------------------------------------------


def test_insert_update_delete_upsert_and_increment(users):
    async def work():
        assert await DB.table("users").insertAsync({"name": "Dee", "email": "dee@example.com"}) is True
        newId = await DB.table("users").insertGetIdAsync({"name": "Eve", "email": "eve@example.com"})
        assert newId == 5
        assert await DB.table("users").insertOrIgnoreAsync({"name": "Ada again", "email": "ada@example.com"}) is True
        assert await DB.table("users").countAsync() == 5
        assert await DB.table("users").where("name", "Dee").updateAsync({"votes": 4}) == 1
        assert await DB.table("users").where("name", "Dee").incrementAsync("votes", 2) == 1
        assert await DB.table("users").where("name", "Dee").decrementAsync("votes") == 1
        assert await DB.table("users").where("name", "Dee").valueAsync("votes") == 5
        await DB.table("users").where("name", "Dee").incrementEachAsync({"votes": 1}, {"active": False})
        assert await DB.table("users").where("name", "Dee").valueAsync("active") == 0
        changed = await DB.table("users").upsertAsync(
            [{"name": "Ada L", "email": "ada@example.com", "votes": 11}, {"name": "Fay", "email": "fay@example.com", "votes": 1}],
            "email", ["name", "votes"])
        assert changed >= 2
        assert await DB.table("users").where("email", "ada@example.com").valueAsync("name") == "Ada L"
        assert await DB.table("users").where("name", "Eve").deleteAsync() == 1
        assert await DB.table("users").deleteAsync(1) == 1
        await DB.table("users").updateOrInsertAsync({"email": "gil@example.com"}, {"name": "Gil"})
        await DB.table("users").updateOrInsertAsync({"email": "gil@example.com"}, {"name": "Gil B"})
        assert await DB.table("users").where("email", "gil@example.com").valueAsync("name") == "Gil B"
        assert await DB.table("users").insertAsync([]) is True
        await DB.table("users").truncateAsync()
        assert await DB.table("users").countAsync() == 0
    run(work())


def test_insert_using(users):
    with Schema.create("archived") as table:
        table.string("name")

    async def work():
        await DB.table("archived").insertUsingAsync(["name"], DB.table("users").select("name").where("active", True))
        return await DB.table("archived").orderBy("name").pluckAsync("name")
    assert list(run(work())) == ["Ada", "Cy"]


def test_raw_statements(users):
    async def work():
        rows = await DB.selectAsync("select name from users where votes > ? order by votes", [5])
        assert rows == [{"name": "Cy"}, {"name": "Ada"}]
        assert (await DB.selectOneAsync("select count(*) as total from users"))["total"] == 3
        assert await DB.scalarAsync("select max(votes) from users") == 10
        assert await DB.insertAsync("insert into users (name, email) values (?, ?)", ["Dee", "dee@example.com"]) is True
        assert await DB.updateAsync("update users set votes = ? where name = ?", [1, "Dee"]) == 1
        assert await DB.deleteAsync("delete from users where name = ?", ["Dee"]) == 1
        assert await DB.statementAsync("create table notes (body text)") is True
        assert [row["name"] async for row in DB.cursorAsync("select name from users order by id")] == ["Ada", "Bob", "Cy"]
        with pytest.raises(QueryException) as failure:
            await DB.selectAsync("select * from nowhere")
        assert "nowhere" in str(failure.value)
    run(work())


# Transactions ------------------------------------------------------------------------------------


def test_transaction_block_commits_and_rolls_back(users):
    async def work():
        async with DB.transactionAsync():
            await DB.table("users").insertAsync({"name": "Dee", "email": "dee@example.com"})
            assert DB.transactionLevelAsync() == 1
        assert DB.transactionLevelAsync() == 0
        assert await DB.table("users").countAsync() == 4

        with pytest.raises(RuntimeError):
            async with DB.transactionAsync():
                await DB.table("users").insertAsync({"name": "Eve", "email": "eve@example.com"})
                raise RuntimeError("stop")
        assert await DB.table("users").where("name", "Eve").existsAsync() is False
    run(work())


def test_transaction_callback_returns_its_value_and_takes_the_connection(users):
    async def work():
        async def addOne(connection):
            await connection.table("users").insertAsync({"name": "Dee", "email": "dee@example.com"})
            return "done"
        assert await DB.transactionAsync(addOne) == "done"
        assert await DB.transactionAsync(lambda: 42) == 42          # a sync callback works too

        async def failing():
            await DB.table("users").insertAsync({"name": "Eve", "email": "eve@example.com"})
            raise ValueError("no")
        with pytest.raises(ValueError):
            await DB.transactionAsync(failing)
        assert await DB.table("users").pluckAsync("name") == ["Ada", "Bob", "Cy", "Dee"]
    run(work())


def test_nested_transactions_use_savepoints(users):
    async def work():
        async with DB.transactionAsync():
            await DB.table("users").insertAsync({"name": "Dee", "email": "dee@example.com"})
            with pytest.raises(RuntimeError):
                async with DB.transactionAsync():
                    assert DB.transactionLevelAsync() == 2
                    await DB.table("users").insertAsync({"name": "Eve", "email": "eve@example.com"})
                    raise RuntimeError("inner only")
            assert DB.transactionLevelAsync() == 1
            # the outer transaction still sees its own row and not the rolled back one
            assert await DB.table("users").where("name", "Dee").existsAsync()
            assert not await DB.table("users").where("name", "Eve").existsAsync()
        assert await DB.table("users").orderBy("id").pluckAsync("name") == ["Ada", "Bob", "Cy", "Dee"]
    run(work())


def test_begin_commit_and_rollback_by_hand(users):
    async def work():
        await DB.beginTransactionAsync()
        await DB.table("users").insertAsync({"name": "Dee", "email": "dee@example.com"})
        await DB.rollBackAsync()
        await DB.beginTransactionAsync()
        await DB.table("users").insertAsync({"name": "Eve", "email": "eve@example.com"})
        await DB.commitAsync()
        return await DB.table("users").pluckAsync("name")
    assert list(run(work())) == ["Ada", "Bob", "Cy", "Eve"]


def test_a_transaction_holds_one_connection_that_other_tasks_do_not_see(users):
    """Inside the block every query runs on the transaction's connection; a task outside it
    reads from the pool and does not see the uncommitted row."""
    async def work():
        seenOutside = asyncio.Event()
        outsideCount = []

        async def outside():
            outsideCount.append(await DB.table("users").countAsync())
            seenOutside.set()

        async with DB.transactionAsync():
            await DB.table("users").insertAsync({"name": "Dee", "email": "dee@example.com"})
            assert await DB.table("users").countAsync() == 4
            task = asyncio.get_running_loop().create_task(outside(), context=contextvars.Context())
            await seenOutside.wait()
            await task
        assert outsideCount == [3]
        assert await DB.table("users").countAsync() == 4
    run(work())


def test_tasks_gathered_inside_a_transaction_share_it(users):
    async def work():
        with pytest.raises(RuntimeError):
            async with DB.transactionAsync():
                await asyncio.gather(*[
                    DB.table("users").insertAsync({"name": f"N{number}", "email": f"n{number}@example.com"})
                    for number in range(5)])
                assert await DB.table("users").countAsync() == 8
                raise RuntimeError("roll every one of them back")
        return await DB.table("users").countAsync()
    assert run(work()) == 3


def test_after_commit_callbacks_wait_for_the_async_transaction(users):
    async def work():
        ran = []

        async def notify():
            ran.append("async")
        async with DB.transactionAsync():
            DB.afterCommit(lambda: ran.append("sync"))
            DB.afterCommit(notify)
            assert ran == []
        assert ran == ["sync", "async"]
        with pytest.raises(RuntimeError):
            async with DB.transactionAsync():
                DB.afterCommit(lambda: ran.append("never"))
                raise RuntimeError("rolled back")
        assert "never" not in ran
    run(work())


def test_transaction_without_a_callback_is_not_awaitable(users):
    async def work():
        with pytest.raises(TypeError, match="async with"):
            await DB.transactionAsync()
    run(work())


def test_deadlocks_are_retried(users):
    async def work():
        attempts = []

        async def flaky():
            attempts.append(1)
            if len(attempts) < 3:
                raise QueryException("Deadlock found when trying to get lock")
            return "ok"
        assert await DB.transactionAsync(flaky, attempts=3) == "ok"
        assert len(attempts) == 3
    run(work())


# The pool and concurrency ------------------------------------------------------------------------


def test_gathered_queries_share_the_pool(users):
    async def work():
        results = await asyncio.gather(*[DB.table("users").where("id", number % 3 + 1).valueAsync("name") for number in range(30)])
        pool = DB.connection().asyncConnection().pool("write")
        assert 1 <= pool.size <= pool.maximum
        assert len(pool.idle) == pool.size          # every connection came back
        return results
    results = run(work())
    assert results[:3] == ["Ada", "Bob", "Cy"] and len(results) == 30


def test_pool_size_comes_from_the_connection_config(tmp_path):
    pytest.importorskip("aiosqlite")
    DB.configure({"default": "sqlite", "connections": {"sqlite": {
        "driver": "sqlite", "database": str(tmp_path / "pool.sqlite"), "synchronous": "off", "pool": {"min": 2, "max": 2}}}})
    makeUsers()

    async def work():
        await asyncio.gather(*[DB.table("users").countAsync() for _ in range(10)])
        pool = DB.connection().asyncConnection().pool("write")
        return pool.minimum, pool.maximum, pool.size
    assert run(work()) == (2, 2, 2)


def test_a_new_event_loop_gets_new_connections(users):
    assert run(DB.table("users").countAsync()) == 3
    # run() closed the pool; a second asyncio.run without closing must work as well
    assert asyncio.run(DB.table("users").countAsync()) == 3
    assert asyncio.run(DB.table("users").countAsync()) == 3
    run(DB.disconnectAsync())


def test_disconnect_closes_the_pools(users):
    async def work():
        await DB.table("users").countAsync()
        pool = DB.connection().asyncConnection().pool("write")
        assert pool.size == 1
        await DB.disconnectAsync()
        assert pool.size == 0 and pool.idle == []
        assert await DB.table("users").countAsync() == 3       # reopens on demand
    run(work())


# Sync is unchanged ----------------------------------------------------------------------------------


def test_sync_methods_behave_as_before_next_to_async_ones(users):
    run(DB.table("users").insertAsync({"name": "Dee", "email": "dee@example.com"}))
    assert DB.table("users").count() == 4
    with DB.transaction():
        DB.table("users").insert({"name": "Eve", "email": "eve@example.com"})
    assert DB.transactionLevel() == 0
    assert run(DB.table("users").countAsync()) == 5
    called = []
    DB.afterCommit(lambda: called.append(1))       # no transaction: runs now, as before
    assert called == [1]


def test_in_memory_sqlite_runs_on_the_sync_connection_through_a_thread():
    """':memory:' exists only inside one connection, so async queries use the sync side's own,
    on a worker thread, and see the same database. aiosqlite is not needed for it."""
    DB.configure({"default": "sqlite", "connections": {"sqlite": {"driver": "sqlite", "database": ":memory:"}}})
    makeUsers()

    async def work():
        async with DB.transactionAsync():
            await DB.table("users").insertAsync({"name": "Dee", "email": "dee@example.com"})
        return await DB.table("users").countAsync()
    assert run(work()) == 4
    assert DB.table("users").count() == 4
    driver = DB.connection().asyncConnection().driver
    assert type(driver).__name__ == "ThreadDriver" and driver.sharesOneConnection


def test_missing_driver_names_the_package_and_the_install_command(fileDatabase, monkeypatch):  # noqa: F811
    import sys

    from venomorm import AsyncNotInstalled

    monkeypatch.setitem(sys.modules, "aiosqlite", None)
    with pytest.raises(AsyncNotInstalled) as failure:
        run(DB.selectAsync("select 1"))
    message = str(failure.value)
    assert "aiosqlite" in message and "venom install:async" in message and "venom-orm[async-sqlite]" in message
    assert isinstance(failure.value, ImportError)
