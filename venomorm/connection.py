"""Connections and the `DB` facade.

    DB.configure({'default': 'sqlite', 'connections': {'sqlite': {'driver': 'sqlite', 'database': ':memory:'}}})
    DB.table('users').where('active', True).get()
    DB.select('select * from users where id = ?', [1])
    with DB.transaction():
        ...

Every method that runs SQL has an async twin with the same name plus Async, for async code:

    users = await DB.select('select * from users where active = ?', [True])
    async with DB.transaction():
        ...

The async twins live in venomorm.asynchronous and are opt-in: they need an async driver
(pip install venom-orm[async-sqlite], or `venom install:async` in a Venom app).

Each connection wraps a DB-API driver (sqlite3 from the standard library, PyMySQL,
psycopg) and a grammar that knows that database's SQL dialect. Every query goes
through `select`, `insert`, `update`, `delete` or `statement`, so the query log and
transaction handling live in one place.
"""

from __future__ import annotations

import contextvars
import random
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Iterator

from venomorm.exceptions import ConnectionNotConfigured, QueryException
from venomorm.query.grammar import Grammar, MySQLGrammar, PostgresGrammar, SQLiteGrammar
from venomorm.query.sqlserver import SqlServerGrammar
from venomorm.awaitable import awaitable

if TYPE_CHECKING:
    from venomorm.asynchronous import AsyncConnection
    from venomorm.query.builder import Builder

GRAMMARS: dict[str, type[Grammar]] = {
    "sqlite": SQLiteGrammar,
    "mysql": MySQLGrammar,
    "mariadb": MySQLGrammar,
    "pgsql": PostgresGrammar,
    "postgres": PostgresGrammar,
    "postgresql": PostgresGrammar,
    "sqlsrv": SqlServerGrammar,
    "sqlserver": SqlServerGrammar,
    "mssql": SqlServerGrammar,
}


class QueryExecuted:
    """What DB.listen callbacks receive: the SQL, its bindings, the time in milliseconds and the connection."""

    def __init__(this, sql: str, bindings: list, time: float, connection: "Connection") -> None:
        this.sql = sql
        this.bindings = bindings
        this.time = time
        this.connection = connection
        this.connectionName = connection.name

    def __repr__(this) -> str:
        return f"QueryExecuted({this.sql!r}, {this.bindings!r}, {this.time}ms on {this.connectionName})"


# Messages a driver gives when the server dropped the connection (MySQL's "gone away", a
# restarted PostgreSQL). Outside a transaction the query is retried once on a new connection.
SQL_SERVER_DRIVERS = ("sqlsrv", "sqlserver", "mssql")

LOST_CONNECTION_MESSAGES = (
    "server has gone away", "lost connection", "no connection to the server", "connection is closed",
    "connection already closed", "server closed the connection unexpectedly", "broken pipe",
    "connection reset by peer", "the connection is lost", "cannot operate on a closed database", "terminating connection", "ssl connection has been closed",
    "dbprocess is dead", "not connected to any mssql server", "write to the server failed", "read from the server failed",
)


@awaitable
class Connection:
    """One configured database. Each thread gets its own driver connection and its own
    transaction state, so web servers that answer requests on several threads (Flask,
    Django, FastAPI's sync endpoints, gunicorn threads) never share a transaction.

    An in-memory SQLite database exists only inside the connection that made it, so
    ':memory:' is the one case that keeps a single connection for every thread."""

    def __init__(this, name: str, config: dict[str, Any]) -> None:
        this.name = name
        this.config = dict(config)
        this.driver = str(config.get("driver", "sqlite")).lower()
        if this.driver not in GRAMMARS:
            raise ConnectionNotConfigured(name, []) from ValueError(
                f"Unknown driver [{this.driver}]. Use one of: {', '.join(sorted(GRAMMARS))}.")
        this.grammar: Grammar = GRAMMARS[this.driver](config.get("prefix", ""))
        this.queryLog: list[dict[str, Any]] = []
        this.logging = False
        this.listeners: list[Callable[[QueryExecuted], Any]] = []
        this._lock = threading.RLock()
        this._threadState = threading.local()
        this._sharedState = _ConnectionState() if this.isSharedAcrossThreads() else None
        this._openedConnections: list[Any] = []
        # 'read' and 'write' hold what differs for each side (usually the host); the rest is shared
        this.writeConfig = _sideConfig(this.config, "write")
        this.readConfig = _sideConfig(this.config, "read") if this.config.get("read") else None
        this.sticky = bool(this.config.get("sticky"))
        this._writtenKey = object()
        this._async: "AsyncConnection | None" = None     # the async side, made on the first async query

    def isSharedAcrossThreads(this) -> bool:
        """True for in-memory SQLite, which must be one connection to be one database."""
        if this.driver != "sqlite":
            return False
        database = str(this.config.get("database", ":memory:"))
        return database == ":memory:" or "mode=memory" in database

    def _state(this) -> "_ConnectionState":
        if this._sharedState is not None:
            return this._sharedState
        state = getattr(this._threadState, "state", None)
        if state is None:
            state = this._threadState.state = _ConnectionState()
        return state

    # Kept for code that read the old attributes directly.
    @property
    def _raw(this) -> Any:
        return this._state().raw

    @property
    def _transactionDepth(this) -> int:
        return this._state().depth

    @property
    def _pretending(this) -> bool:
        return this._state().pretending

    # Connecting -----------------------------------------------------------

    def raw(this) -> Any:
        """This thread's DB-API connection, opened on first use."""
        state = this._state()
        if state.raw is None:
            state.raw = this._open()
            with this._lock:
                this._openedConnections.append(state.raw)
        return state.raw

    def readRaw(this) -> Any:
        """The connection selects read from. It is the write connection when no `read` is
        configured, inside a transaction, and (with `sticky`) once this request has written."""
        state = this._state()
        if this.readConfig is None or state.depth > 0 or (this.sticky and this.hasModifiedRecords()):
            return this.raw()
        if state.readRaw is None:
            state.readRaw = this._open(this.readConfig)
            with this._lock:
                this._openedConnections.append(state.readRaw)
        return state.readRaw

    def recordsHaveBeenModified(this, value: bool = True) -> None:
        """Remember that this request wrote, so a sticky connection reads its own writes. It is kept
        in a context variable: every web request runs in a context of its own, so the next request
        starts clean and may read from a replica again."""
        if this.readConfig is None:
            return
        written = _WRITTEN_CONNECTIONS.get()
        if value != (this._writtenKey in written):
            _WRITTEN_CONNECTIONS.set(written | {this._writtenKey} if value else written - {this._writtenKey})

    def hasModifiedRecords(this) -> bool:
        return this._writtenKey in _WRITTEN_CONNECTIONS.get()

    def forgetRecordModificationState(this) -> None:
        """For a long-running worker: call between jobs so the next one may read from a replica again."""
        this.recordsHaveBeenModified(False)

    def _open(this, config: dict[str, Any] | None = None) -> Any:
        config = config if config is not None else this.writeConfig
        if this.driver == "sqlite":
            import sqlite3

            database = str(config.get("database", ":memory:"))
            usesUri = database.startswith("file:")
            if database != ":memory:" and not usesUri:
                Path(database).parent.mkdir(parents=True, exist_ok=True)
            raw = sqlite3.connect(database, check_same_thread=False, isolation_level=None,
                                  timeout=float(config.get("busy_timeout", 5000)) / 1000, uri=usesUri)
            raw.row_factory = sqlite3.Row
            if config.get("foreign_key_constraints", True):
                raw.execute("PRAGMA foreign_keys = ON")
            if config.get("journal_mode"):
                raw.execute(f"PRAGMA journal_mode = {str(config['journal_mode']).upper()}")
            if config.get("synchronous"):
                raw.execute(f"PRAGMA synchronous = {str(config['synchronous']).upper()}")
            return raw
        if this.driver in ("mysql", "mariadb"):
            try:
                import pymysql
                import pymysql.cursors
            except ImportError as missing:
                raise ImportError("MySQL needs the PyMySQL driver. Install it with: pip install venom-orm[mysql] (or pip install venom-framework[mysql] in a Venom app)") from missing
            options = dict(
                host=config.get("host", "127.0.0.1"),
                port=int(config.get("port", 3306)),
                user=config.get("username", "root"),
                password=config.get("password", ""),
                database=config.get("database"),
                charset=config.get("charset", "utf8mb4"),
                cursorclass=pymysql.cursors.DictCursor,
                autocommit=True,
            )
            if config.get("unix_socket"):
                options["unix_socket"] = config["unix_socket"]
            if config.get("options"):
                options.update(config["options"])
            return pymysql.connect(**options)
        if this.driver in SQL_SERVER_DRIVERS:
            try:
                import pymssql
            except ImportError as missing:
                raise ImportError("SQL Server needs the pymssql driver. Install it with: pip install venom-orm[sqlsrv] (or pip install venom-framework[sqlsrv] in a Venom app)") from missing
            options = dict(
                server=config.get("host", "127.0.0.1"),
                port=str(config.get("port", 1433)),
                user=config.get("username", "sa"),
                password=config.get("password", ""),
                database=config.get("database") or "",
                charset=config.get("charset", "UTF-8"),
                as_dict=True,
                autocommit=True,
            )
            if config.get("login_timeout") is not None:
                options["login_timeout"] = int(config["login_timeout"])
            if config.get("timeout") is not None:
                options["timeout"] = int(config["timeout"])
            if config.get("options"):
                options.update(config["options"])
            return pymssql.connect(**options)
        try:
            import psycopg
            from psycopg.rows import dict_row
            from psycopg.types.json import set_json_loads

            from venomorm.casts import JsonText
        except ImportError as missing:
            raise ImportError("PostgreSQL needs the psycopg driver. Install it with: pip install venom-orm[pgsql] (or pip install venom-framework[pgsql] in a Venom app)") from missing
        options = dict(
            host=config.get("host", "127.0.0.1"),
            port=int(config.get("port", 5432)),
            user=config.get("username", "postgres"),
            password=config.get("password", ""),
            dbname=config.get("database"),
            autocommit=True,
            row_factory=dict_row,
        )
        if config.get("sslmode"):
            options["sslmode"] = config["sslmode"]
        if config.get("options"):
            options.update(config["options"])
        raw = psycopg.connect(**options)
        set_json_loads(JsonText.loads, raw)
        if config.get("search_path"):
            raw.execute(f"set search_path to {config['search_path']}")
        return raw

    def disconnect(this) -> None:
        """Close this thread's connection. Call it when a request ends if you want no idle connection kept."""
        state = this._state()
        for opened in (state.raw, state.readRaw):
            if opened is None:
                continue
            with this._lock:
                if opened in this._openedConnections:
                    this._openedConnections.remove(opened)
            _closeQuietly(opened)
        state.raw, state.readRaw, state.depth = None, None, 0

    def disconnectAll(this) -> None:
        """Close the connections of every thread. Idle async connections are let go too; await
        disconnect() to close them properly."""
        if this._async is not None:
            this._async.abandon()
        with this._lock:
            opened, this._openedConnections = this._openedConnections, []
        for raw in opened:
            _closeQuietly(raw)
        if this._sharedState is not None:
            this._sharedState.raw, this._sharedState.readRaw, this._sharedState.depth = None, None, 0
        this._threadState = threading.local()

    def reconnect(this) -> Any:
        this.disconnect()
        return this.raw()

    # Running queries ------------------------------------------------------

    def _run(this, sql: str, bindings: list | tuple, operation, useRead: bool = False) -> Any:
        started = time.perf_counter()
        prepared = this.grammar.prepareBindings(list(bindings))
        statement = this.grammar.placeholders(sql)
        state = this._state()
        if state.pretending:
            this.queryLog.append({"query": sql, "bindings": prepared, "time": 0.0})
            return _PRETEND_RESULTS.get(operation.__name__, None)
        try:
            result = this._execute(statement, prepared, operation, sql, useRead)
        except QueryException as error:
            if state.depth > 0 or not this._causedByLostConnection(error):
                raise
            this.reconnect()
            result = this._execute(statement, prepared, operation, sql, useRead)
        this._logQuery(sql, prepared, started)
        return result

    def _execute(this, statement: str, prepared: list, operation, sql: str, useRead: bool = False) -> Any:
        with this._lock if this._sharedState is not None else _NO_LOCK:
            raw = this.readRaw() if useRead else this.raw()  # a missing driver raises ImportError here, with the install hint, unwrapped
            try:
                cursor = raw.cursor()
                cursor.execute(statement, tuple(prepared))
                return operation(cursor)
            except QueryException:
                raise
            except Exception as error:
                raise QueryException(str(error), sql, prepared) from error

    def _causedByLostConnection(this, error: Exception) -> bool:
        message = str(error).lower()
        return any(fragment in message for fragment in LOST_CONNECTION_MESSAGES)

    def _logQuery(this, sql: str, prepared: list, started: float) -> None:
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        if this.logging:
            this.queryLog.append({"query": sql, "bindings": prepared, "time": elapsed})
        if this.listeners:
            event = QueryExecuted(sql, prepared, elapsed, this)
            for listener in list(this.listeners):
                listener(event)

    def select(this, sql: str, bindings: list | tuple = (), useReadPdo: bool = True) -> list[dict[str, Any]]:
        """Run a select. It reads from the `read` side when one is configured; pass
        useReadPdo=False (or use selectFromWriteConnection) to read from the `write` side."""
        def fetchAll(cursor):
            rows = cursor.fetchall()
            return [dict(row) for row in rows]

        return this._run(sql, bindings, fetchAll, useRead=useReadPdo)

    def selectFromWriteConnection(this, sql: str, bindings: list | tuple = ()) -> list[dict[str, Any]]:
        return this.select(sql, bindings, useReadPdo=False)

    def cursor(this, sql: str, bindings: list | tuple = (), chunkSize: int = 1000, useReadPdo: bool = True) -> Iterator[dict[str, Any]]:
        """Yield the rows of a select one at a time, fetched from the driver in chunks.
        SQLite streams them from disk. PyMySQL and psycopg read the whole result into the
        client first, as PHP's PDO does, so for a very large table use lazyById instead."""
        started = time.perf_counter()
        prepared = this.grammar.prepareBindings(list(bindings))
        statement = this.grammar.placeholders(sql)
        if this._state().pretending:
            this.queryLog.append({"query": sql, "bindings": prepared, "time": 0.0})
            return
        try:
            cursor = (this.readRaw() if useReadPdo else this.raw()).cursor()
            cursor.execute(statement, tuple(prepared))
        except Exception as error:
            raise QueryException(str(error), sql, prepared) from error
        this._logQuery(sql, prepared, started)
        try:
            while True:
                rows = cursor.fetchmany(chunkSize)
                if not rows:
                    return
                for row in rows:
                    yield dict(row)
        finally:
            try:
                cursor.close()
            except Exception:
                pass

    def selectOne(this, sql: str, bindings: list | tuple = (), useReadPdo: bool = True) -> dict[str, Any] | None:
        rows = this.select(sql, bindings, useReadPdo)
        return rows[0] if rows else None

    def scalar(this, sql: str, bindings: list | tuple = (), useReadPdo: bool = True) -> Any:
        row = this.selectOne(sql, bindings, useReadPdo)
        if not row:
            return None
        return next(iter(row.values()))

    def insert(this, sql: str, bindings: list | tuple = ()) -> bool:
        this._run(sql, bindings, lambda cursor: None)
        this.recordsHaveBeenModified()
        return True

    def insertGetId(this, sql: str, bindings: list | tuple = (), sequence: str | None = None) -> Any:
        if this.grammar.supportsReturning:
            identifier = this._run(sql, bindings, lambda cursor: next(iter(cursor.fetchone().values())))
        else:
            identifier = this._run(sql, bindings, lambda cursor: cursor.lastrowid)
        this.recordsHaveBeenModified()
        return identifier

    def update(this, sql: str, bindings: list | tuple = ()) -> int:
        return this._affecting(sql, bindings)

    def delete(this, sql: str, bindings: list | tuple = ()) -> int:
        return this._affecting(sql, bindings)

    def _affecting(this, sql: str, bindings: list | tuple) -> int:
        count = this._run(sql, bindings, lambda cursor: cursor.rowcount)
        if count and count > 0:
            this.recordsHaveBeenModified()
        return count

    def statement(this, sql: str, bindings: list | tuple = ()) -> bool:
        this._run(sql, bindings, lambda cursor: None)
        this.recordsHaveBeenModified()
        return True

    def affectingStatement(this, sql: str, bindings: list | tuple = ()) -> int:
        """Run any statement and answer how many rows it changed, as update() and delete() do."""
        return this._affecting(sql, bindings)

    def unprepared(this, sql: str) -> bool:
        started = time.perf_counter()
        if this._state().pretending:
            this.queryLog.append({"query": sql, "bindings": [], "time": 0.0})
            return True
        with this._lock if this._sharedState is not None else _NO_LOCK:
            try:
                if this.driver == "sqlite":
                    this.raw().executescript(sql)
                elif this.driver in SQL_SERVER_DRIVERS:
                    cursor = this.raw().cursor()
                    cursor.execute(sql)
                    while cursor.nextset():     # a batch may hold several statements; run through them all
                        pass
                else:
                    this.raw().cursor().execute(sql)
            except Exception as error:
                raise QueryException(str(error), sql) from error
        this._logQuery(sql, [], started)
        this.recordsHaveBeenModified()
        return True

    def listen(this, callback: Callable[[QueryExecuted], Any]) -> None:
        """Call `callback(query)` after every query this connection runs."""
        this.listeners.append(callback)

    # Transactions ---------------------------------------------------------

    def beginTransaction(this) -> None:
        state = this._state()
        with this._lock if this._sharedState is not None else _NO_LOCK:
            if state.depth == 0:
                this.raw().cursor().execute(this.grammar.beginStatement)
            else:
                this.raw().cursor().execute(this.grammar.savepointStatement(f"trans{state.depth + 1}"))
            state.depth += 1
            state.afterCommitCallbacks.append([])

    def commit(this) -> None:
        state = this._state()
        with this._lock if this._sharedState is not None else _NO_LOCK:
            if state.depth == 1:
                this.raw().cursor().execute(this.grammar.commitStatement)
            elif state.depth > 1:
                release = this.grammar.releaseSavepointStatement(f"trans{state.depth}")
                if release:
                    this.raw().cursor().execute(release)
            state.depth = max(0, state.depth - 1)
            committed = state.afterCommitCallbacks.pop() if state.afterCommitCallbacks else []
            if state.depth > 0 and state.afterCommitCallbacks:
                state.afterCommitCallbacks[-1].extend(committed)
                committed = []
        for callback in committed:
            callback()

    def rollBack(this) -> None:
        state = this._state()
        with this._lock if this._sharedState is not None else _NO_LOCK:
            if state.depth == 1:
                this.raw().cursor().execute(this.grammar.rollbackStatement)
            elif state.depth > 1:
                this.raw().cursor().execute(this.grammar.rollbackToSavepointStatement(f"trans{state.depth}"))
            state.depth = max(0, state.depth - 1)
            if state.afterCommitCallbacks:
                state.afterCommitCallbacks.pop()

    def transactionLevel(this) -> int:
        return this._state().depth

    def afterCommit(this, callback: Callable[[], Any]) -> Any:
        """Run `callback` once the current transaction commits, or now when there is none.
        A rolled back transaction forgets the callbacks registered inside it. Inside an async
        transaction the callback waits for that one, and may be an `async def`."""
        if this._async is not None and this._async.afterCommit(callback):
            return None
        state = this._state()
        if state.depth == 0 or not state.afterCommitCallbacks:
            return callback()
        state.afterCommitCallbacks[-1].append(callback)
        return None

    def transaction(this, callback: Callable[..., Any] | None = None, attempts: int = 1) -> Any:
        """Either `with connection.transaction():` or `connection.transaction(lambda: ...)`.
        The callback form returns what the callback returns and retries deadlocks `attempts` times."""
        if callback is None:
            return this._transactionContext()
        lastError: Exception | None = None
        for _ in range(max(1, attempts)):
            try:
                with this._transactionContext():
                    return callback(this) if _acceptsArgument(callback) else callback()
            except QueryException as error:
                lastError = error
                if "deadlock" not in str(error).lower():
                    raise
        raise lastError  # type: ignore[misc]

    @contextmanager
    def _transactionContext(this) -> Iterator["Connection"]:
        this.beginTransaction()
        try:
            yield this
        except BaseException:
            this.rollBack()
            raise
        this.commit()

    def pretend(this, callback: Callable[..., Any]) -> list[str]:
        """Run the callback without touching the database; return the SQL it would have sent."""
        state = this._state()
        savedLog, savedLogging = list(this.queryLog), this.logging
        this.queryLog, this.logging, state.pretending = [], True, True
        try:
            callback(this) if _acceptsArgument(callback) else callback()
            return [entry["query"] for entry in this.queryLog]
        finally:
            this.queryLog, this.logging, state.pretending = savedLog, savedLogging, False

    # Async queries --------------------------------------------------------
    # The same statements, sent to an async driver. The bindings, the query log, the listeners
    # and the read/write choice are the sync side's; only executing differs.

    def asyncConnection(this) -> "AsyncConnection":
        """The async side of this connection: its pools and transactions."""
        if this._async is None:
            from venomorm.asynchronous import AsyncConnection

            this._async = AsyncConnection(this)
        return this._async

    async def _selectAsync(this, sql: str, bindings: list | tuple = (), useReadPdo: bool = True) -> list[dict[str, Any]]:
        return (await this.asyncConnection().run(sql, bindings, useRead=useReadPdo)).rows

    async def _selectFromWriteConnectionAsync(this, sql: str, bindings: list | tuple = ()) -> list[dict[str, Any]]:
        return await this._selectAsync(sql, bindings, useReadPdo=False)

    async def _selectOneAsync(this, sql: str, bindings: list | tuple = (), useReadPdo: bool = True) -> dict[str, Any] | None:
        rows = await this._selectAsync(sql, bindings, useReadPdo)
        return rows[0] if rows else None

    async def _scalarAsync(this, sql: str, bindings: list | tuple = (), useReadPdo: bool = True) -> Any:
        row = await this._selectOneAsync(sql, bindings, useReadPdo)
        if not row:
            return None
        return next(iter(row.values()))

    def _cursorAsync(this, sql: str, bindings: list | tuple = (), chunkSize: int = 1000,
                    useReadPdo: bool = True) -> AsyncIterator[dict[str, Any]]:
        """`async for row in connection.cursor(sql)`: rows one at a time, fetched in chunks
        where the driver can (aiosqlite), all at once where it cannot."""
        return this.asyncConnection().stream(sql, bindings, chunkSize, useReadPdo)

    async def _insertAsync(this, sql: str, bindings: list | tuple = ()) -> bool:
        await this.asyncConnection().run(sql, bindings)
        this.recordsHaveBeenModified()
        return True

    async def _insertGetIdAsync(this, sql: str, bindings: list | tuple = (), sequence: str | None = None) -> Any:
        result = await this.asyncConnection().run(sql, bindings)
        if this.grammar.supportsReturning:
            identifier = next(iter(result.rows[0].values())) if result.rows else None
        else:
            identifier = result.lastId
        this.recordsHaveBeenModified()
        return identifier

    async def _updateAsync(this, sql: str, bindings: list | tuple = ()) -> int:
        return await this._affectingAsync(sql, bindings)

    async def _deleteAsync(this, sql: str, bindings: list | tuple = ()) -> int:
        return await this._affectingAsync(sql, bindings)

    async def _affectingAsync(this, sql: str, bindings: list | tuple) -> int:
        count = (await this.asyncConnection().run(sql, bindings)).rowCount
        if count and count > 0:
            this.recordsHaveBeenModified()
        return count

    async def _statementAsync(this, sql: str, bindings: list | tuple = ()) -> bool:
        await this.asyncConnection().run(sql, bindings)
        this.recordsHaveBeenModified()
        return True

    async def _affectingStatementAsync(this, sql: str, bindings: list | tuple = ()) -> int:
        return await this._affectingAsync(sql, bindings)

    async def _unpreparedAsync(this, sql: str) -> bool:
        """unprepared(), awaited: the SQL goes to the driver as it is, several statements where
        the driver runs them (SQLite and PostgreSQL do)."""
        await this.asyncConnection().unprepared(sql)
        this.recordsHaveBeenModified()
        return True

    def _transactionAsync(this, callback: Callable[..., Any] | None = None, attempts: int = 1) -> Any:
        """`async with connection.transaction():` or `await connection.transaction(callback)`.
        One pooled connection is held from begin to commit, and every async query of this task
        (and the tasks it starts) inside the block runs on it. The callback may be sync or async;
        what it returns is returned, and deadlocks are retried `attempts` times."""
        if callback is None:
            from venomorm.asynchronous import TransactionBlock

            return TransactionBlock(this.asyncConnection())
        return this.asyncConnection().transaction(callback, attempts)

    async def _beginTransactionAsync(this) -> None:
        await this.asyncConnection().begin()

    async def _commitAsync(this) -> None:
        await this.asyncConnection().commit()

    async def _rollBackAsync(this) -> None:
        await this.asyncConnection().rollBack()

    def _transactionLevelAsync(this) -> int:
        """How deep the current task is in async transactions on this connection."""
        return this._async.level() if this._async is not None else 0

    async def _disconnectAsync(this) -> None:
        """Close the async connection pools. The next async query opens new ones."""
        if this._async is not None:
            await this._async.disconnect()

    # Query log ------------------------------------------------------------

    def enableQueryLog(this) -> None:
        this.logging = True

    def disableQueryLog(this) -> None:
        this.logging = False

    def getQueryLog(this) -> list[dict[str, Any]]:
        return list(this.queryLog)

    def flushQueryLog(this) -> None:
        this.queryLog.clear()

    # Builders -------------------------------------------------------------

    def table(this, table: str, alias: str | None = None) -> "Builder":
        from venomorm.query.builder import Builder

        return Builder(this).from_(table if alias is None else f"{table} as {alias}")

    def query(this) -> "Builder":
        from venomorm.query.builder import Builder

        return Builder(this)

    def getSchemaBuilder(this):
        from venomorm.schema.builder import SchemaBuilder

        if this.driver in SQL_SERVER_DRIVERS:
            from venomorm.schema.sqlserver import SqlServerSchemaBuilder

            return SqlServerSchemaBuilder(this)
        return SchemaBuilder(this)

    def getDatabaseName(this) -> str:
        return str(this.config.get("database", ""))


class _ConnectionState:
    """What one thread holds for a connection: the driver connection, how deep in
    transactions it is, and the after-commit callbacks of each level."""

    def __init__(this) -> None:
        this.raw: Any = None
        this.readRaw: Any = None            # the `read` side, when one is configured
        this.depth = 0
        this.pretending = False
        this.afterCommitCallbacks: list[list[Callable[[], Any]]] = []


class _NoLock:
    def __enter__(this) -> None:
        return None

    def __exit__(this, *exception: Any) -> None:
        return None


_NO_LOCK = _NoLock()


# The connections with separate read and write hosts that the current request has written to
_WRITTEN_CONNECTIONS: contextvars.ContextVar[frozenset] = contextvars.ContextVar("venomorm_written_connections", default=frozenset())


def _sideConfig(config: dict[str, Any], side: str) -> dict[str, Any]:
    """The settings for the 'read' or the 'write' side: the shared settings, with that side's own
    laid over them. A side may be a list of choices, and a host may be a list of hosts; one is
    picked at random for each new connection, which spreads the load."""
    shared = {key: value for key, value in config.items() if key not in ("read", "write")}
    own = config.get(side) or {}
    if isinstance(own, (list, tuple)):
        own = random.choice(list(own)) if own else {}
    merged = {**shared, **dict(own)}
    if isinstance(merged.get("host"), (list, tuple)):
        merged["host"] = random.choice(list(merged["host"])) if merged["host"] else None
    return merged


def _closeQuietly(raw: Any) -> None:
    try:
        raw.close()
    except Exception:
        pass


@awaitable
class DatabaseManager:
    """Holds every configured connection. `DB` is the shared instance."""

    def __init__(this) -> None:
        this._config: dict[str, Any] = {"default": "sqlite", "connections": {}}
        this._connections: dict[str, Connection] = {}
        this._listeners: list[Callable[[QueryExecuted], Any]] = []

    def configure(this, config: dict[str, Any]) -> "DatabaseManager":
        this.purge()
        this._config = {"default": config.get("default", "sqlite"), "connections": dict(config.get("connections", {}))}
        return this

    def addConnection(this, name: str, config: dict[str, Any], default: bool = False) -> "DatabaseManager":
        this._config["connections"][name] = dict(config)
        if default or len(this._config["connections"]) == 1:
            this._config["default"] = name
        this._connections.pop(name, None)
        return this

    def getDefaultConnection(this) -> str:
        return this._config.get("default", "sqlite")

    def setDefaultConnection(this, name: str) -> None:
        this._config["default"] = name

    def connection(this, name: str | None = None) -> Connection:
        name = name or this.getDefaultConnection()
        if name not in this._connections:
            config = this._config["connections"].get(name)
            if config is None:
                raise ConnectionNotConfigured(name, list(this._config["connections"]))
            connection = Connection(name, config)
            connection.listeners.extend(this._listeners)
            this._connections[name] = connection
        return this._connections[name]

    def purge(this, name: str | None = None) -> None:
        names = [name] if name else list(this._connections)
        for connectionName in names:
            connection = this._connections.pop(connectionName, None)
            if connection is not None:
                connection.disconnectAll()

    def disconnect(this, name: str | None = None) -> None:
        """Close the calling thread's connection, keeping the configuration. The next query reopens it."""
        name = name or this.getDefaultConnection()
        if name in this._connections:
            this._connections[name].disconnect()

    def reconnect(this, name: str | None = None) -> Connection:
        connection = this.connection(name)
        connection.reconnect()
        return connection

    def listen(this, callback: Callable[[QueryExecuted], Any]) -> None:
        """Call `callback(query)` after every query on every connection:
        DB.listen(lambda query: print(query.sql, query.bindings, query.time))"""
        this._listeners.append(callback)
        for connection in this._connections.values():
            connection.listeners.append(callback)

    def afterCommit(this, callback: Callable[[], Any]) -> None:
        this.connection().afterCommit(callback)

    def transactionLevel(this) -> int:
        return this.connection().transactionLevel()

    def cursor(this, sql: str, bindings: list | tuple = ()) -> Iterator[dict[str, Any]]:
        return this.connection().cursor(sql, bindings)

    def getConnections(this) -> dict[str, Connection]:
        return dict(this._connections)

    def getConfig(this) -> dict[str, Any]:
        return {"default": this._config.get("default"), "connections": dict(this._config["connections"])}

    # Everything else forwards to the default connection, like Laravel's DB facade.

    def table(this, table: str, alias: str | None = None) -> "Builder":
        return this.connection().table(table, alias)

    def query(this) -> "Builder":
        return this.connection().query()

    def select(this, sql: str, bindings: list | tuple = ()) -> list[dict[str, Any]]:
        return this.connection().select(sql, bindings)

    def selectOne(this, sql: str, bindings: list | tuple = ()) -> dict[str, Any] | None:
        return this.connection().selectOne(sql, bindings)

    def scalar(this, sql: str, bindings: list | tuple = ()) -> Any:
        return this.connection().scalar(sql, bindings)

    def insert(this, sql: str, bindings: list | tuple = ()) -> bool:
        return this.connection().insert(sql, bindings)

    def update(this, sql: str, bindings: list | tuple = ()) -> int:
        return this.connection().update(sql, bindings)

    def delete(this, sql: str, bindings: list | tuple = ()) -> int:
        return this.connection().delete(sql, bindings)

    def statement(this, sql: str, bindings: list | tuple = ()) -> bool:
        return this.connection().statement(sql, bindings)

    def affectingStatement(this, sql: str, bindings: list | tuple = ()) -> int:
        return this.connection().affectingStatement(sql, bindings)

    def unprepared(this, sql: str) -> bool:
        return this.connection().unprepared(sql)

    def transaction(this, callback: Callable[..., Any] | None = None, attempts: int = 1) -> Any:
        return this.connection().transaction(callback, attempts)

    def pretend(this, callback: Callable[..., Any]) -> list[str]:
        return this.connection().pretend(callback)

    def beginTransaction(this) -> None:
        this.connection().beginTransaction()

    def commit(this) -> None:
        this.connection().commit()

    def rollBack(this) -> None:
        this.connection().rollBack()

    def enableQueryLog(this) -> None:
        this.connection().enableQueryLog()

    def disableQueryLog(this) -> None:
        this.connection().disableQueryLog()

    def getQueryLog(this) -> list[dict[str, Any]]:
        return this.connection().getQueryLog()

    def flushQueryLog(this) -> None:
        this.connection().flushQueryLog()

    def raw(this, expression: str) -> "Expression":
        return Expression(expression)

    # Async, forwarded to the default connection as the sync methods are

    async def _selectAsync(this, sql: str, bindings: list | tuple = ()) -> list[dict[str, Any]]:
        return await this.connection()._selectAsync(sql, bindings)

    async def _selectOneAsync(this, sql: str, bindings: list | tuple = ()) -> dict[str, Any] | None:
        return await this.connection()._selectOneAsync(sql, bindings)

    async def _scalarAsync(this, sql: str, bindings: list | tuple = ()) -> Any:
        return await this.connection()._scalarAsync(sql, bindings)

    def _cursorAsync(this, sql: str, bindings: list | tuple = ()) -> AsyncIterator[dict[str, Any]]:
        return this.connection()._cursorAsync(sql, bindings)

    async def _insertAsync(this, sql: str, bindings: list | tuple = ()) -> bool:
        return await this.connection()._insertAsync(sql, bindings)

    async def _updateAsync(this, sql: str, bindings: list | tuple = ()) -> int:
        return await this.connection()._updateAsync(sql, bindings)

    async def _deleteAsync(this, sql: str, bindings: list | tuple = ()) -> int:
        return await this.connection()._deleteAsync(sql, bindings)

    async def _statementAsync(this, sql: str, bindings: list | tuple = ()) -> bool:
        return await this.connection()._statementAsync(sql, bindings)

    async def _affectingStatementAsync(this, sql: str, bindings: list | tuple = ()) -> int:
        return await this.connection()._affectingStatementAsync(sql, bindings)

    async def _unpreparedAsync(this, sql: str) -> bool:
        return await this.connection()._unpreparedAsync(sql)

    def _transactionAsync(this, callback: Callable[..., Any] | None = None, attempts: int = 1) -> Any:
        return this.connection()._transactionAsync(callback, attempts)

    async def _beginTransactionAsync(this) -> None:
        await this.connection()._beginTransactionAsync()

    async def _commitAsync(this) -> None:
        await this.connection()._commitAsync()

    async def _rollBackAsync(this) -> None:
        await this.connection()._rollBackAsync()

    def _transactionLevelAsync(this) -> int:
        return this.connection()._transactionLevelAsync()

    async def _disconnectAsync(this, name: str | None = None) -> None:
        """Close the async pools of one connection, or of every connection with no name: call it
        when the app shuts down and at the end of an async test."""
        connections = [this._connections[name]] if name and name in this._connections else (
            [] if name else list(this._connections.values()))
        for connection in connections:
            await connection._disconnectAsync()


class Expression:
    """A fragment of SQL that must not be quoted or bound: DB.raw('count(*) as total')."""

    def __init__(this, value: str) -> None:
        this.value = value

    def __str__(this) -> str:
        return this.value


DB = DatabaseManager()


_PRETEND_RESULTS = {"fetchAll": [], "rowCount": 0, "lastId": None}


def _acceptsArgument(callback: Callable[..., Any]) -> bool:
    import inspect

    try:
        parameters = inspect.signature(callback).parameters
    except (TypeError, ValueError):
        return False
    return len([p for p in parameters.values() if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]) >= 1
