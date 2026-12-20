"""The async drivers, the pool and placeholder conversion, without database servers: PostgreSQL,
MySQL and SQL Server run against stand-in driver modules that record what they are sent."""

import asyncio
import contextvars
import datetime
import decimal
import sys
import threading
import types
import uuid

import pytest

from tests.asyncsupport import fileDatabase, run  # noqa: F401  (fixture)
from venomorm import DB, QueryException
from venomorm.asynchronous import (
    AsyncDriver,
    AsyncPool,
    AsyncResult,
    PostgresDriver,
    ThreadDriver,
    coerceForPostgres,
    numberedPlaceholders,
    poolSize,
)

# Placeholders -------------------------------------------------------------------------------------


def test_percent_placeholders_become_numbered_ones():
    """asyncpg reads what psycopg is sent on the sync side: `%s` in order, `%%` a literal percent."""
    sql = """select * from "users" where "id" = %s and "name" like %s or "code" = '100%%' and "x" = %s"""
    assert numberedPlaceholders(sql) == \
        """select * from "users" where "id" = $1 and "name" like $2 or "code" = '100%' and "x" = $3"""
    assert numberedPlaceholders("select 1") == "select 1"
    assert numberedPlaceholders("select 5 % 2") == "select 5 % 2"


def test_each_driver_converts_in_one_place():
    DB.addConnection("pg", {"driver": "pgsql"})
    DB.addConnection("pgRaw", {"driver": "pgsql"})
    DB.addConnection("my", {"driver": "mysql"})
    DB.addConnection("ms", {"driver": "sqlsrv"})
    DB.addConnection("lite", {"driver": "sqlite", "database": "x.sqlite"})
    sql = "select * from t where a = ? and b = ?"
    assert DB.connection("pg").asyncConnection().driver.statement(sql).endswith("a = $1 and b = $2")
    compiled = DB.connection("pgRaw").table("t").where("a", 1).whereRaw("b = ?", [2]).toSql()
    assert DB.connection("pgRaw").asyncConnection().driver.statement(compiled) == 'select * from "t" where "a" = $1 and b = $2'
    assert DB.connection("my").asyncConnection().driver.statement(sql).endswith("a = %s and b = %s")
    assert DB.connection("ms").asyncConnection().driver.statement(sql).endswith("a = %s and b = %s")
    assert DB.connection("lite").asyncConnection().driver.statement(sql) == sql


def test_postgres_values_are_converted_to_the_parameter_types():
    assert coerceForPostgres("2024-05-01 10:20:30", "timestamp") == datetime.datetime(2024, 5, 1, 10, 20, 30)
    assert coerceForPostgres("2024-05-01T10:20:30", "timestamptz") == datetime.datetime(2024, 5, 1, 10, 20, 30)
    assert coerceForPostgres("2024-05-01 00:00:00", "date") == datetime.date(2024, 5, 1)
    assert coerceForPostgres("12:30:00", "time") == datetime.time(12, 30)
    assert coerceForPostgres("42", "int8") == 42
    assert coerceForPostgres(3.0, "int4") == 3
    assert coerceForPostgres("9.50", "numeric") == decimal.Decimal("9.50")
    assert coerceForPostgres(1, "bool") is True and coerceForPostgres("f", "bool") is False
    assert coerceForPostgres({"a": [1]}, "jsonb") == '{"a": [1]}'
    assert coerceForPostgres(7, "text") == "7"
    assert coerceForPostgres("0b9f8c3e-2b54-4a8e-9d1c-1f2e3d4c5b6a", "uuid") == uuid.UUID("0b9f8c3e-2b54-4a8e-9d1c-1f2e3d4c5b6a")
    assert coerceForPostgres("not a date", "timestamp") == "not a date"      # left for the server to refuse
    assert coerceForPostgres(None, "int4") is None
    assert coerceForPostgres(True, "text") is True


# PostgreSQL through a stand-in asyncpg ------------------------------------------------------------


class FakeType:
    def __init__(this, name):
        this.name = name


class FakePostgresStatement:
    def __init__(this, connection, sql):
        this.connection = connection
        this.sql = sql

    def get_parameters(this):
        return tuple(FakeType(name) for name in this.connection.parameterTypes.get(this.sql, []))

    async def fetch(this, *arguments):
        this.connection.fetched.append((this.sql, arguments))
        return this.connection.answers.pop(0) if this.connection.answers else []

    def get_statusmsg(this):
        return this.connection.status


class FakePostgresConnection:
    def __init__(this, options):
        this.options = options
        this.prepared = []
        this.fetched = []
        this.executed = []
        this.answers = []
        this.parameterTypes = {}
        this.status = "SELECT 0"
        this.closed = False

    async def prepare(this, sql):
        this.prepared.append(sql)
        return FakePostgresStatement(this, sql)

    async def execute(this, sql):
        this.executed.append(sql)
        return "BEGIN"

    async def close(this):
        this.closed = True

    def terminate(this):
        this.closed = True


@pytest.fixture
def fakeAsyncpg(monkeypatch):
    opened = []

    async def connect(**options):
        connection = FakePostgresConnection(options)
        opened.append(connection)
        return connection

    module = types.ModuleType("asyncpg")
    module.connect = connect
    monkeypatch.setitem(sys.modules, "asyncpg", module)
    DB.configure({"default": "pgsql", "connections": {"pgsql": {
        "driver": "pgsql", "host": "db", "database": "app", "username": "app", "password": "secret",
        "search_path": "public"}}})
    return opened


def test_postgres_queries_go_through_prepared_statements(fakeAsyncpg):
    async def work():
        query = DB.table("users").where("id", 1).where("created_at", ">", "2024-01-01 00:00:00")
        statement = numberedPlaceholders(query.toSql())
        assert "$2" in statement
        # open the pooled connection first, then tell the stand-in what the server would answer
        pool = DB.connection().asyncConnection().pool("write")
        raw = await pool.acquire()
        pool.release(raw)
        raw.parameterTypes[statement] = ["int8", "timestamp"]
        raw.answers.append([{"id": 1, "name": "Ada"}])
        return raw, await query.getAsync()
    raw, rows = run(work())
    assert list(rows) == [{"id": 1, "name": "Ada"}]
    statement, arguments = raw.fetched[0]
    assert statement == 'select * from "users" where "id" = $1 and "created_at" > $2'
    assert arguments == (1, datetime.datetime(2024, 1, 1))
    assert raw.options["database"] == "app" and raw.options["server_settings"] == {"search_path": "public"}


def test_postgres_writes_count_rows_return_ids_and_reuse_statements(fakeAsyncpg):
    async def work():
        pool = DB.connection().asyncConnection().pool("write")
        raw = await pool.acquire()
        pool.release(raw)
        raw.answers.append([{"id": 7}])
        newId = await DB.table("users").insertGetIdAsync({"name": "Ada"})
        raw.status = "UPDATE 2"
        first = await DB.table("users").where("active", True).updateAsync({"name": "x"})
        second = await DB.table("users").where("active", True).updateAsync({"name": "x"})
        return raw, newId, first, second
    raw, newId, first, second = run(work())
    assert newId == 7
    assert first == second == 2
    assert 'returning "id"' in raw.prepared[0]
    assert len(raw.prepared) == 2           # the update was prepared once and reused


def test_postgres_transactions_run_on_one_connection(fakeAsyncpg):
    async def work():
        async with DB.transactionAsync():
            await DB.table("users").insertAsync({"name": "Ada"})
            async with DB.transactionAsync():
                await DB.table("users").insertAsync({"name": "Bob"})
    run(work())
    assert len(fakeAsyncpg) == 1
    raw = fakeAsyncpg[0]
    assert raw.executed == ["BEGIN", "SAVEPOINT trans2", "RELEASE SAVEPOINT trans2", "COMMIT"]
    assert len(raw.fetched) == 2
    assert raw.closed is True           # run() closed the pool


def test_postgres_unprepared_goes_through_the_simple_protocol_untouched(fakeAsyncpg):
    script = "create table t (code text); insert into t values ('100%'); insert into t values ('?')"

    async def work():
        await DB.unpreparedAsync(script)
        async with DB.transactionAsync():
            await DB.connection().unpreparedAsync("update t set code = 'x'")
    run(work())
    assert len(fakeAsyncpg) == 1
    raw = fakeAsyncpg[0]
    assert raw.executed == [script, "BEGIN", "update t set code = 'x'", "COMMIT"]
    assert raw.prepared == []           # nothing was prepared or rewritten


def test_postgres_update_from(fakeAsyncpg):
    async def work():
        pool = DB.connection().asyncConnection().pool("write")
        raw = await pool.acquire()
        pool.release(raw)
        raw.status = "UPDATE 4"
        changed = await DB.table("people").join("moves", "moves.name", "=", "people.name") \
            .where("people.active", True).updateFromAsync({"city": DB.raw('"moves"."city"')})
        return raw, changed
    raw, changed = run(work())
    assert changed == 4
    assert raw.prepared[0].startswith('update "people" set "city" = "moves"."city" from "moves" where')
    assert '"moves"."name" = "people"."name"' in raw.prepared[0] and "$1" in raw.prepared[0]


# MySQL through a stand-in aiomysql ----------------------------------------------------------------


class FakeMySqlCursor:
    def __init__(this, connection):
        this.connection = connection
        this.description = None
        this.rowcount = 0
        this.lastrowid = None
        this.rows = []

    async def execute(this, sql, arguments=None):
        this.connection.executed.append((sql, arguments))
        if sql.lstrip().lower().startswith("select"):
            this.description = [("name",)]
            this.rows = [{"name": "Ada"}]
            this.rowcount = 1
        else:
            this.rowcount = 3
            this.lastrowid = 11

    async def fetchall(this):
        return this.rows

    async def close(this):
        this.connection.cursorsClosed += 1


class FakeMySqlConnection:
    def __init__(this, options):
        this.options = options
        this.executed = []
        this.cursorsClosed = 0
        this.closed = False

    async def cursor(this):
        return FakeMySqlCursor(this)

    async def ensure_closed(this):
        this.closed = True

    def close(this):
        this.closed = True


@pytest.fixture
def fakeAiomysql(monkeypatch):
    opened = []

    async def connect(**options):
        connection = FakeMySqlConnection(options)
        opened.append(connection)
        return connection

    module = types.ModuleType("aiomysql")
    module.connect = connect
    module.DictCursor = object()
    monkeypatch.setitem(sys.modules, "aiomysql", module)
    DB.configure({"default": "mysql", "connections": {"mysql": {"driver": "mysql", "database": "app"}}})
    return opened


def test_mysql_uses_percent_placeholders_and_reports_ids_and_counts(fakeAiomysql):
    async def work():
        rows = await DB.table("users").where("name", "Ada").getAsync()
        newId = await DB.table("users").insertGetIdAsync({"name": "Bob"})
        changed = await DB.table("users").where("id", ">", 1).deleteAsync()
        return rows, newId, changed
    rows, newId, changed = run(work())
    raw = fakeAiomysql[0]
    assert list(rows) == [{"name": "Ada"}]
    assert raw.executed[0] == ("select * from `users` where `name` = %s", ("Ada",))
    assert newId == 11 and changed == 3
    assert raw.options["db"] == "app" and raw.options["autocommit"] is True
    assert raw.options["cursorclass"] is sys.modules["aiomysql"].DictCursor
    assert raw.cursorsClosed == 3 and raw.closed is True


def test_mysql_unprepared_sends_no_arguments(fakeAiomysql):
    """With no arguments PyMySQL leaves a `%` in the SQL alone, as the sync side's unprepared() does."""
    run(DB.unpreparedAsync("update users set note = '100%' where name like 'A%'"))
    raw = fakeAiomysql[0]
    assert raw.executed == [("update users set note = '100%' where name like 'A%'", None)]
    assert raw.cursorsClosed == 1


def test_mariadb_names_its_own_extra_when_the_driver_is_missing(monkeypatch):
    from venomorm import AsyncNotInstalled

    monkeypatch.setitem(sys.modules, "aiomysql", None)
    DB.configure({"default": "mariadb", "connections": {"mariadb": {"driver": "mariadb"}}})
    with pytest.raises(AsyncNotInstalled, match=r"venom-orm\[async-mariadb\]"):
        run(DB.selectAsync("select 1"))


def test_postgres_missing_driver(monkeypatch):
    from venomorm import AsyncNotInstalled

    monkeypatch.setitem(sys.modules, "asyncpg", None)
    DB.configure({"default": "pgsql", "connections": {"pgsql": {"driver": "pgsql"}}})
    with pytest.raises(AsyncNotInstalled, match="asyncpg"):
        run(DB.table("users").getAsync())


# SQL Server: the sync driver on a worker thread ---------------------------------------------------

requestId: contextvars.ContextVar[str] = contextvars.ContextVar("requestId", default="none")


class FakeMssqlCursor:
    def __init__(this, connection):
        this.connection = connection
        this.description = None
        this.rowcount = 1
        this.lastrowid = None
        this.rows = []

    def execute(this, sql, arguments=()):
        this.connection.executed.append((sql, arguments, threading.get_ident(), requestId.get()))
        if sql.lstrip().lower().startswith("select") or "output inserted" in sql.lower():
            this.description = [("id",)]
            this.rows = [{"id": 5}]

    def fetchall(this):
        return this.rows

    def nextset(this):
        this.connection.batchesRead += 1
        return this.connection.batchesRead < 3


class FakeMssqlConnection:
    def __init__(this):
        this.executed = []
        this.batchesRead = 0
        this.closed = False

    def cursor(this):
        return FakeMssqlCursor(this)

    def close(this):
        this.closed = True


@pytest.fixture
def fakePymssql(monkeypatch):
    opened = []

    def connect(**options):
        connection = FakeMssqlConnection()
        opened.append(connection)
        return connection

    module = types.ModuleType("pymssql")
    module.connect = connect
    monkeypatch.setitem(sys.modules, "pymssql", module)
    DB.configure({"default": "sqlsrv", "connections": {"sqlsrv": {"driver": "sqlsrv", "database": "app"}}})
    return opened


def test_sql_server_runs_the_sync_driver_on_a_thread_with_the_context(fakePymssql):
    async def work():
        requestId.set("request-1")
        loopThread = threading.get_ident()
        rows = await DB.table("users").where("id", 5).getAsync()
        async with DB.transactionAsync():
            newId = await DB.table("users").insertGetIdAsync({"name": "Ada"})
        return loopThread, rows, newId
    loopThread, rows, newId = run(work())
    assert isinstance(DB.connection().asyncConnection().driver, ThreadDriver)
    raw = fakePymssql[0]
    sql, arguments, thread, seenRequest = raw.executed[0]
    assert "%s" in sql and arguments == (5,)
    assert thread != loopThread                 # the event loop never blocked on it
    assert seenRequest == "request-1"           # context variables reach the thread
    assert list(rows) == [{"id": 5}] and newId == 5
    assert [entry[0] for entry in raw.executed][1] == "begin transaction"
    assert [entry[0] for entry in raw.executed][-1] == "commit transaction"
    assert raw.closed is True


def test_sql_server_unprepared_reads_every_result_of_the_batch_on_a_thread(fakePymssql):
    async def work():
        await DB.unpreparedAsync("update users set a = 1; update users set b = 2; update users set c = 3")
        return threading.get_ident()
    loopThread = run(work())
    raw = fakePymssql[0]
    sql, arguments, thread, _ = raw.executed[0]
    assert sql == "update users set a = 1; update users set b = 2; update users set c = 3" and arguments == ()
    assert thread != loopThread
    assert raw.batchesRead == 3


# The pool -------------------------------------------------------------------------------------------


class CountingDriver(AsyncDriver):
    """A driver whose connections are numbers, for watching the pool."""

    def __init__(this, failures=0):
        this.opened = 0
        this.closed = []
        this.failures = failures
        this.active = 0
        this.mostActive = 0

    async def connect(this, config):
        this.opened += 1
        return this.opened

    async def run(this, raw, statement, bindings):
        this.active += 1
        this.mostActive = max(this.mostActive, this.active)
        try:
            await asyncio.sleep(0.01)
            if this.failures:
                this.failures -= 1
                raise RuntimeError("server has gone away")
            return AsyncResult([{"raw": raw}], 1)
        finally:
            this.active -= 1

    async def close(this, raw):
        this.closed.append(raw)

    def abandon(this, raw):
        this.closed.append(raw)


def test_the_pool_never_opens_more_than_its_maximum():
    driver = CountingDriver()
    pool = AsyncPool(driver, {}, 1, 3)

    async def use():
        raw = await pool.acquire()
        try:
            return await driver.run(raw, "select 1", [])
        finally:
            pool.release(raw)

    async def work():
        await asyncio.gather(*[use() for _ in range(20)])
        await pool.close()
    asyncio.run(work())
    assert driver.opened == 3 and driver.mostActive == 3
    assert sorted(driver.closed) == [1, 2, 3]


def test_a_broken_connection_frees_its_place_and_a_waiter_opens_a_new_one():
    driver = CountingDriver()
    pool = AsyncPool(driver, {}, 1, 1)

    async def work():
        first = await pool.acquire()
        waiting = asyncio.ensure_future(pool.acquire())
        await asyncio.sleep(0)
        pool.release(first, broken=True)
        second = await waiting
        await asyncio.sleep(0)
        pool.release(second)
        await pool.close()
        return first, second
    first, second = asyncio.run(work())
    assert (first, second) == (1, 2)
    assert driver.closed == [1, 2]


def test_a_cancelled_waiter_does_not_lose_a_connection():
    driver = CountingDriver()
    pool = AsyncPool(driver, {}, 1, 1)

    async def work():
        first = await pool.acquire()
        waiting = asyncio.ensure_future(pool.acquire())
        await asyncio.sleep(0)
        waiting.cancel()
        await asyncio.sleep(0)
        pool.release(first)
        assert pool.idle == [first]
        again = await pool.acquire()
        pool.release(again)
        await pool.close()
        return again
    assert asyncio.run(work()) == 1


def test_a_lost_connection_is_retried_once_on_a_new_one(fileDatabase):  # noqa: F811
    connection = DB.connection()
    driver = CountingDriver(failures=1)
    connection.asyncConnection()._driver = driver
    result = run(connection.selectAsync("select 1"))
    assert result == [{"raw": 2}]
    assert 1 in driver.closed


def test_errors_that_are_not_lost_connections_are_not_retried(fileDatabase):  # noqa: F811
    class Failing(CountingDriver):
        async def run(this, raw, statement, bindings):
            this.opened += 100
            raise RuntimeError("syntax error near nothing")

    connection = DB.connection()
    driver = Failing()
    connection.asyncConnection()._driver = driver
    with pytest.raises(QueryException, match="syntax error"):
        run(connection.selectAsync("select nothing"))
    assert driver.opened == 101


def test_pool_size_settings(monkeypatch):
    fake = types.ModuleType("venom.support.config")
    fake.config = lambda key, default=None: None
    monkeypatch.setitem(sys.modules, "venom.support.config", fake)
    assert poolSize({}) == (1, 10)
    assert poolSize({"pool": {"min": 2, "max": 5}}) == (2, 5)
    assert poolSize({"pool": {"min": 9, "max": 4}}) == (4, 4)
    assert poolSize({"pool": {"min": "x"}}) == (1, 10)

    fake.config = lambda key, default=None: {"min": 3, "max": 6} if key == "async.pool" else default
    assert poolSize({}) == (3, 6)                                   # inside Venom: config('async.pool')
    assert poolSize({"pool": {"min": 1, "max": 2}}) == (1, 2)       # the connection's own setting wins

    def noApp(key, default=None):
        raise RuntimeError("no application")
    fake.config = noApp
    assert poolSize({}) == (1, 10)


def test_postgres_driver_without_weak_references_still_runs():
    DB.addConnection("pg", {"driver": "pgsql"})
    driver = PostgresDriver(DB.connection("pg"))

    class Plain:
        __slots__ = ("parameterTypes", "answers", "fetched", "status", "prepared")

        def __init__(this):
            this.parameterTypes, this.answers, this.fetched, this.status, this.prepared = {}, [], [], "DELETE 4", []

        async def prepare(this, sql):
            this.prepared.append(sql)
            return FakePostgresStatement(this, sql)

    async def work():
        return await driver.run(Plain(), "delete from t where id = $1", [1])
    assert asyncio.run(work()).rowCount == 4
