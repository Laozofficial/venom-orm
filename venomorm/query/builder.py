"""The query builder: Laravel's fluent query API over a connection and a grammar.

    DB.table('users').where('votes', '>', 100).orderBy('name').get()
    DB.table('users').whereIn('id', [1, 2, 3]).update({'active': True})
    await DB.table('users').where('votes', '>', 100).get()

The builder only collects parts. The grammar writes the SQL; the connection runs it. Every
method that runs SQL has an async twin named with Async: it builds the same SQL with the same
code and awaits the connection's async side instead.
"""

from __future__ import annotations

import contextlib
import copy
import datetime
import decimal
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable, Iterable, Self

from venomorm.asynchronous import settle
from venomorm.casts import now as currentTime
from venomorm.collection import Collection, _get
from venomorm.exceptions import MultipleRecordsFoundException, QueryException, RecordsNotFoundException
from venomorm.lazy import LazyCollection, adaptCallback
from venomorm.pagination import Cursor, CursorPaginator, LengthAwarePaginator, Paginator
from venomorm.awaitable import awaitable

if TYPE_CHECKING:
    from venomorm.connection import Connection

OPERATORS = {
    "=", "<", ">", "<=", ">=", "<>", "!=", "<=>", "like", "like binary", "not like", "ilike",
    "&", "|", "^", "<<", ">>", "&~", "is", "is not", "rlike", "not rlike", "regexp", "not regexp",
    "~", "~*", "!~", "!~*", "similar to", "not similar to", "not ilike", "~~*", "!~~*",
}


class JoinClause:
    def __init__(this, parentQuery: "Builder", joinType: str, table: Any) -> None:
        this.type = joinType
        this.table = table
        this.wheres: list[dict[str, Any]] = []
        this.bindings: list[Any] = []
        this.grammar = parentQuery.grammar
        this.lateral = False

    def on(this, first: str, operator: str | None = None, second: str | None = None, boolean: str = "and") -> "JoinClause":
        if callable(first):
            nested = JoinClause(this._fakeParent(), this.type, this.table)
            first(nested)
            this.wheres.append({"type": "Nested", "query": nested, "boolean": boolean})
            this.bindings += nested.bindings
            return this
        if second is None:
            first, operator, second = first, "=", operator
        this.wheres.append({"type": "Column", "first": first, "operator": operator, "second": second, "boolean": boolean})
        return this

    def orOn(this, first: str, operator: str | None = None, second: str | None = None) -> "JoinClause":
        return this.on(first, operator, second, "or")

    def where(this, column: str, operator: Any = None, value: Any = None, boolean: str = "and") -> "JoinClause":
        if value is None:
            operator, value = "=", operator
        this.wheres.append({"type": "Basic", "column": column, "operator": operator, "value": value, "boolean": boolean})
        this.bindings.append(value)
        return this

    def orWhere(this, column: str, operator: Any = None, value: Any = None) -> "JoinClause":
        return this.where(column, operator, value, "or")

    def _fakeParent(this):
        class _Parent:
            grammar = this.grammar
        return _Parent()


@awaitable
class Builder:
    def __init__(this, connection: "Connection") -> None:
        this.connection = connection
        this.grammar = connection.grammar
        this.bindings: dict[str, list[Any]] = {
            "select": [], "from": [], "join": [], "where": [], "groupBy": [], "having": [], "order": [], "union": [],
        }
        this.aggregate: dict | None = None
        this.columns: list[Any] = []
        this.isDistinct: bool = False
        this.fromTable: Any = None
        this.joins: list[JoinClause] = []
        this.wheres: list[dict[str, Any]] = []
        this.groups: list[Any] = []
        this.havings: list[dict[str, Any]] = []
        this.orders: list[dict[str, Any]] = []
        this.limitValue: int | None = None
        this.offsetValue: int | None = None
        this.unions: list[dict[str, Any]] = []
        this.unionLimit: int | None = None
        this.unionOffset: int | None = None
        this.unionOrders: list[dict[str, Any]] = []
        this.lock: Any = None
        this.useWriteConnection = False
        this.rowProcessor: Callable[[list[dict]], Any] | None = None
        # the async twin of rowProcessor: a model query hydrates and eager loads with awaits
        this.asyncRowProcessor: Callable[[list[dict]], Awaitable[Any]] | None = None
        this.beforeQueryCallbacks: list[Callable[["Builder"], Any]] = []

    # Before-query callbacks --------------------------------------------------

    def beforeQuery(this, callback: Callable[["Builder"], Any]) -> Self:
        """Run `callback(query)` just before the query is compiled or run, once. Global scopes use this
        so they apply to every terminal method, including the ones forwarded from a model query."""
        this.beforeQueryCallbacks.append(callback)
        return this

    def applyBeforeQueryCallbacks(this) -> None:
        # the list is emptied first, so a callback that compiles the query cannot run itself again
        callbacks, this.beforeQueryCallbacks = this.beforeQueryCallbacks, []
        for callback in callbacks:
            callback(this)

    # Select --------------------------------------------------------------

    def select(this, *columns: Any) -> Self:
        this.columns = []
        this.bindings["select"] = []
        this._addColumns(columns, keepTableColumns=False)
        if not this.columns:
            this.columns = ["*"]
        return this

    def addSelect(this, *columns: Any) -> Self:
        if not this.columns or this.columns == ["*"]:
            this.columns = []
        this._addColumns(columns, keepTableColumns=True)
        return this

    def _addColumns(this, columns: Iterable[Any], keepTableColumns: bool) -> None:
        """Plain names are added as they are; a dict maps an alias to a subquery or a column.
        addSelect() of a subquery onto an empty select keeps the table's columns, as in Laravel."""
        for column in _flatten(columns):
            if isinstance(column, dict):
                for alias, value in column.items():
                    if _isQueryable(value) or callable(value):
                        if keepTableColumns and not this.columns and isinstance(this.fromTable, str):
                            this.columns.append(f"{_aliasOf(this.fromTable) if ' as ' in this.fromTable.lower() else this.fromTable}.*")
                        this.selectSub(value, alias)
                    else:
                        this.columns.append(f"{value} as {alias}")
            else:
                this.columns.append(column)

    def selectSub(this, query: Any, alias: str) -> Self:
        """Select a subquery's single value under an alias: selectSub(DB.table('posts').selectRaw('count(*)'), 'posts')."""
        from venomorm.connection import Expression

        sql, bindings = this._createSub(query)
        this.columns.append(Expression(f"({sql}) as {this.grammar.wrapValue(alias)}"))
        this.bindings["select"] += bindings
        return this

    def selectRaw(this, expression: str, bindings: Iterable[Any] = ()) -> Self:
        from venomorm.connection import Expression

        this.addSelect(Expression(expression))
        this.bindings["select"] += list(bindings)
        return this

    def distinct(this, value: bool = True) -> Self:
        this.isDistinct = value
        return this

    def from_(this, table: Any, alias: str | None = None) -> Self:
        """Laravel's from(); `from` is a Python keyword. A subquery needs an alias, as fromSub."""
        if _isQueryable(table) or (callable(table) and alias is not None):
            return this.fromSub(table, alias or "sub")
        this.fromTable = table if alias is None else f"{table} as {alias}"
        return this

    def table(this, table: Any) -> Self:
        return this.from_(table)

    def fromSub(this, query: Any, alias: str) -> Self:
        """Select from a subquery: fromSub(DB.table('orders').selectRaw('user_id, sum(total) as spent').groupBy('user_id'), 'totals')."""
        from venomorm.connection import Expression

        sql, bindings = this._createSub(query)
        this.fromTable = Expression(f"({sql}) as {this.grammar.wrapTable(alias)}")
        this.bindings["from"] = list(bindings)
        return this

    def fromRaw(this, expression: str, bindings: Iterable[Any] = ()) -> Self:
        from venomorm.connection import Expression

        this.fromTable = Expression(expression)
        this.bindings["from"] = list(bindings)
        return this

    def _createSub(this, query: Any) -> tuple[str, list[Any]]:
        """SQL and bindings of a subquery given as a builder, a callback that fills one, or raw SQL."""
        if _isQueryable(query):
            return query.toSql(), list(query.getBindings())
        if callable(query):
            subquery = this.forSubQuery()
            query(subquery)
            return subquery.toSql(), list(subquery.getBindings())
        return str(query), []

    def forSubQuery(this) -> Self:
        return this.newQuery()

    # Joins ---------------------------------------------------------------

    def join(this, table: Any, first: Any, operator: str | None = None, second: str | None = None,
             joinType: str = "inner") -> Self:
        clause = JoinClause(this, joinType, table)
        if callable(first):
            first(clause)
        else:
            clause.on(first, operator, second)
        this.joins.append(clause)
        this.bindings["join"] += clause.bindings
        return this

    def leftJoin(this, table: Any, first: Any, operator: str | None = None, second: str | None = None) -> Self:
        return this.join(table, first, operator, second, "left")

    def rightJoin(this, table: Any, first: Any, operator: str | None = None, second: str | None = None) -> Self:
        return this.join(table, first, operator, second, "right")

    def crossJoin(this, table: str) -> Self:
        this.joins.append(JoinClause(this, "cross", table))
        return this

    def joinSub(this, query: Any, alias: str, first: Any, operator: str | None = None, second: str | None = None,
                joinType: str = "inner") -> Self:
        """Join a subquery under an alias, with the same on() conditions as join()."""
        from venomorm.connection import Expression

        sql, bindings = this._createSub(query)
        this.bindings["join"] += bindings
        return this.join(Expression(f"({sql}) as {this.grammar.wrapTable(alias)}"), first, operator, second, joinType)

    def leftJoinSub(this, query: Any, alias: str, first: Any, operator: str | None = None, second: str | None = None) -> Self:
        return this.joinSub(query, alias, first, operator, second, "left")

    def rightJoinSub(this, query: Any, alias: str, first: Any, operator: str | None = None, second: str | None = None) -> Self:
        return this.joinSub(query, alias, first, operator, second, "right")

    def joinLateral(this, query: Any, alias: str, joinType: str = "inner") -> Self:
        """A subquery that can read the outer row (MySQL 8.0.14+ and PostgreSQL; not SQLite)."""
        from venomorm.connection import Expression

        sql, bindings = this._createSub(query)
        clause = JoinClause(this, joinType, Expression(f"({sql}) as {this.grammar.wrapTable(alias)}"))
        clause.lateral = True
        this.joins.append(clause)
        this.bindings["join"] += bindings
        return this

    def leftJoinLateral(this, query: Any, alias: str) -> Self:
        return this.joinLateral(query, alias, "left")

    # Wheres --------------------------------------------------------------

    def where(this, column: Any, operator: Any = None, value: Any = None, boolean: str = "and") -> Self:
        if isinstance(column, dict):
            for key, item in column.items():
                this.where(key, "=", item, boolean)
            return this
        if isinstance(column, (list, tuple)) and column and isinstance(column[0], (list, tuple)):
            for condition in column:
                this.where(*condition, boolean=boolean)
            return this
        if callable(column):
            return this.whereNested(column, boolean)
        if value is None and operator is not None and not _isOperator(operator):
            operator, value = "=", operator
        if value is None and operator is None:
            return this.whereNull(column, boolean)
        if value is None and operator in ("=", "is"):
            return this.whereNull(column, boolean)
        if value is None and operator in ("!=", "<>", "is not"):
            return this.whereNotNull(column, boolean)
        if _isQueryable(value) or callable(value):
            sql, bindings = this._createSub(value)
            this.wheres.append({"type": "Raw", "sql": f"{this.grammar.wrap(column)} {operator} ({sql})", "boolean": boolean})
            this.bindings["where"] += bindings
            return this
        if isinstance(column, str) and "->" in column and isinstance(value, bool):
            # JSON booleans compare as JSON literals, as Laravel does, so nothing is bound
            this.wheres.append({"type": "JsonBoolean", "column": column, "operator": str(operator), "value": value, "boolean": boolean})
            return this
        this.wheres.append({"type": "Basic", "column": column, "operator": str(operator), "value": value, "boolean": boolean})
        this._addBinding(value)
        return this

    def orWhere(this, column: Any, operator: Any = None, value: Any = None) -> Self:
        return this.where(column, operator, value, "or")

    def whereNot(this, column: Any, operator: Any = None, value: Any = None, boolean: str = "and") -> Self:
        """`not (...)` around a callback's conditions, or around one where()."""
        nested = this.forNestedWhere()
        if callable(column) and not _isQueryable(column):
            column(nested)
        else:
            nested.where(column, operator, value)
        return this.addNestedWhereQuery(nested, boolean, negate=True)

    def orWhereNot(this, column: Any, operator: Any = None, value: Any = None) -> Self:
        return this.whereNot(column, operator, value, "or")

    def whereColumn(this, first: Any, operator: str | None = None, second: str | None = None, boolean: str = "and") -> Self:
        """Compare two columns. A list of [first, operator, second] lists adds each, grouped."""
        if isinstance(first, (list, tuple)):
            def addEach(nested: "Builder") -> None:
                for condition in first:
                    nested.whereColumn(*condition)
            return this.whereNested(addEach, boolean)
        if second is None:
            operator, second = "=", operator
        this.wheres.append({"type": "Column", "first": first, "operator": operator, "second": second, "boolean": boolean})
        return this

    def orWhereColumn(this, first: Any, operator: str | None = None, second: str | None = None) -> Self:
        return this.whereColumn(first, operator, second, "or")

    def whereIn(this, column: str, values: Any, boolean: str = "and", negate: bool = False) -> Self:
        whereType = "NotIn" if negate else "In"
        if _isQueryable(values):
            this.wheres.append({"type": whereType + "Sub", "column": column, "query": values, "boolean": boolean})
            this.bindings["where"] += values.getBindings()
            return this
        if callable(values):
            subquery = this.newQuery()
            values(subquery)
            return this.whereIn(column, subquery, boolean, negate)
        values = list(values)
        this.wheres.append({"type": whereType, "column": column, "values": values, "boolean": boolean})
        this.bindings["where"] += _withoutExpressions(values)
        return this

    def orWhereIn(this, column: str, values: Any) -> Self:
        return this.whereIn(column, values, "or")

    def whereNotIn(this, column: str, values: Any, boolean: str = "and") -> Self:
        return this.whereIn(column, values, boolean, negate=True)

    def orWhereNotIn(this, column: str, values: Any) -> Self:
        return this.whereIn(column, values, "or", negate=True)

    def whereIntegerInRaw(this, column: str, values: Iterable[Any], boolean: str = "and", negate: bool = False) -> Self:
        """Integers written into the SQL instead of bound, for very long id lists. Each value goes through int()."""
        integers = [int(value) for value in values]
        this.wheres.append({"type": "NotInRaw" if negate else "InRaw", "column": column, "values": integers, "boolean": boolean})
        return this

    def orWhereIntegerInRaw(this, column: str, values: Iterable[Any]) -> Self:
        return this.whereIntegerInRaw(column, values, "or")

    def whereIntegerNotInRaw(this, column: str, values: Iterable[Any], boolean: str = "and") -> Self:
        return this.whereIntegerInRaw(column, values, boolean, negate=True)

    def orWhereIntegerNotInRaw(this, column: str, values: Iterable[Any]) -> Self:
        return this.whereIntegerInRaw(column, values, "or", negate=True)

    def whereNull(this, column: str | list, boolean: str = "and", negate: bool = False) -> Self:
        for name in ([column] if isinstance(column, str) else column):
            this.wheres.append({"type": "NotNull" if negate else "Null", "column": name, "boolean": boolean})
        return this

    def orWhereNull(this, column: str) -> Self:
        return this.whereNull(column, "or")

    def whereNotNull(this, column: str | list, boolean: str = "and") -> Self:
        return this.whereNull(column, boolean, negate=True)

    def orWhereNotNull(this, column: str) -> Self:
        return this.whereNull(column, "or", negate=True)

    def whereBetween(this, column: str, values: Iterable[Any], boolean: str = "and", negate: bool = False) -> Self:
        low, high = list(values)[:2]
        this.wheres.append({"type": "Between", "column": column, "not": negate, "boolean": boolean})
        this.bindings["where"] += [low, high]
        return this

    def orWhereBetween(this, column: str, values: Iterable[Any]) -> Self:
        return this.whereBetween(column, values, "or")

    def whereNotBetween(this, column: str, values: Iterable[Any], boolean: str = "and") -> Self:
        return this.whereBetween(column, values, boolean, negate=True)

    def orWhereNotBetween(this, column: str, values: Iterable[Any]) -> Self:
        return this.whereBetween(column, values, "or", negate=True)

    def whereBetweenColumns(this, column: str, columns: Iterable[str], boolean: str = "and", negate: bool = False) -> Self:
        """`column between first and second` where both bounds are columns of the row."""
        low, high = list(columns)[:2]
        this.wheres.append({"type": "BetweenColumns", "column": column, "values": [low, high], "not": negate, "boolean": boolean})
        return this

    def orWhereBetweenColumns(this, column: str, columns: Iterable[str]) -> Self:
        return this.whereBetweenColumns(column, columns, "or")

    def whereNotBetweenColumns(this, column: str, columns: Iterable[str], boolean: str = "and") -> Self:
        return this.whereBetweenColumns(column, columns, boolean, negate=True)

    def orWhereNotBetweenColumns(this, column: str, columns: Iterable[str]) -> Self:
        return this.whereBetweenColumns(column, columns, "or", negate=True)

    def whereValueBetween(this, value: Any, columns: Iterable[str], boolean: str = "and", negate: bool = False) -> Self:
        """`? between first and second`: a given value inside a range stored on the row."""
        low, high = list(columns)[:2]
        this.wheres.append({"type": "ValueBetween", "value": value, "columns": [low, high], "not": negate, "boolean": boolean})
        this._addBinding(value)
        return this

    def orWhereValueBetween(this, value: Any, columns: Iterable[str]) -> Self:
        return this.whereValueBetween(value, columns, "or")

    def whereValueNotBetween(this, value: Any, columns: Iterable[str], boolean: str = "and") -> Self:
        return this.whereValueBetween(value, columns, boolean, negate=True)

    def orWhereValueNotBetween(this, value: Any, columns: Iterable[str]) -> Self:
        return this.whereValueBetween(value, columns, "or", negate=True)

    # Dates

    def _addDateBasedWhere(this, whereType: str, column: str, operator: Any, value: Any, boolean: str) -> Self:
        from venomorm.connection import Expression

        if value is None and not _isOperator(operator):
            operator, value = "=", operator
        if not isinstance(value, Expression):
            value = _datePart(whereType, value)
        this.wheres.append({"type": whereType, "column": column, "operator": operator, "value": value, "boolean": boolean})
        this._addBinding(value)
        return this

    def whereDate(this, column: str, operator: Any, value: Any = None, boolean: str = "and") -> Self:
        return this._addDateBasedWhere("Date", column, operator, value, boolean)

    def orWhereDate(this, column: str, operator: Any, value: Any = None) -> Self:
        return this.whereDate(column, operator, value, "or")

    def whereTime(this, column: str, operator: Any, value: Any = None, boolean: str = "and") -> Self:
        return this._addDateBasedWhere("Time", column, operator, value, boolean)

    def orWhereTime(this, column: str, operator: Any, value: Any = None) -> Self:
        return this.whereTime(column, operator, value, "or")

    def whereDay(this, column: str, operator: Any, value: Any = None, boolean: str = "and") -> Self:
        return this._addDateBasedWhere("Day", column, operator, value, boolean)

    def orWhereDay(this, column: str, operator: Any, value: Any = None) -> Self:
        return this.whereDay(column, operator, value, "or")

    def whereMonth(this, column: str, operator: Any, value: Any = None, boolean: str = "and") -> Self:
        return this._addDateBasedWhere("Month", column, operator, value, boolean)

    def orWhereMonth(this, column: str, operator: Any, value: Any = None) -> Self:
        return this.whereMonth(column, operator, value, "or")

    def whereYear(this, column: str, operator: Any, value: Any = None, boolean: str = "and") -> Self:
        return this._addDateBasedWhere("Year", column, operator, value, boolean)

    def orWhereYear(this, column: str, operator: Any, value: Any = None) -> Self:
        return this.whereYear(column, operator, value, "or")

    def _wherePastOrFuture(this, columns: str | list[str], operator: str, boolean: str) -> Self:
        """Compared with the ORM clock (venomorm.casts.now), so frozen test time applies."""
        moment = currentTime()
        for column in _wrapList(columns):
            this.where(column, operator, moment, boolean)
        return this

    def _whereTodayBeforeOrAfter(this, columns: str | list[str], operator: str, boolean: str) -> Self:
        today = currentTime().date().isoformat()
        for column in _wrapList(columns):
            this._addDateBasedWhere("Date", column, operator, today, boolean)
        return this

    def wherePast(this, columns: str | list[str]) -> Self:
        return this._wherePastOrFuture(columns, "<", "and")

    def orWherePast(this, columns: str | list[str]) -> Self:
        return this._wherePastOrFuture(columns, "<", "or")

    def whereNowOrPast(this, columns: str | list[str]) -> Self:
        return this._wherePastOrFuture(columns, "<=", "and")

    def orWhereNowOrPast(this, columns: str | list[str]) -> Self:
        return this._wherePastOrFuture(columns, "<=", "or")

    def whereFuture(this, columns: str | list[str]) -> Self:
        return this._wherePastOrFuture(columns, ">", "and")

    def orWhereFuture(this, columns: str | list[str]) -> Self:
        return this._wherePastOrFuture(columns, ">", "or")

    def whereNowOrFuture(this, columns: str | list[str]) -> Self:
        return this._wherePastOrFuture(columns, ">=", "and")

    def orWhereNowOrFuture(this, columns: str | list[str]) -> Self:
        return this._wherePastOrFuture(columns, ">=", "or")

    def whereToday(this, columns: str | list[str], boolean: str = "and") -> Self:
        return this._whereTodayBeforeOrAfter(columns, "=", boolean)

    def orWhereToday(this, columns: str | list[str]) -> Self:
        return this._whereTodayBeforeOrAfter(columns, "=", "or")

    def whereBeforeToday(this, columns: str | list[str]) -> Self:
        return this._whereTodayBeforeOrAfter(columns, "<", "and")

    def orWhereBeforeToday(this, columns: str | list[str]) -> Self:
        return this._whereTodayBeforeOrAfter(columns, "<", "or")

    def whereAfterToday(this, columns: str | list[str]) -> Self:
        return this._whereTodayBeforeOrAfter(columns, ">", "and")

    def orWhereAfterToday(this, columns: str | list[str]) -> Self:
        return this._whereTodayBeforeOrAfter(columns, ">", "or")

    def whereTodayOrBefore(this, columns: str | list[str]) -> Self:
        return this._whereTodayBeforeOrAfter(columns, "<=", "and")

    def orWhereTodayOrBefore(this, columns: str | list[str]) -> Self:
        return this._whereTodayBeforeOrAfter(columns, "<=", "or")

    def whereTodayOrAfter(this, columns: str | list[str]) -> Self:
        return this._whereTodayBeforeOrAfter(columns, ">=", "and")

    def orWhereTodayOrAfter(this, columns: str | list[str]) -> Self:
        return this._whereTodayBeforeOrAfter(columns, ">=", "or")

    # Pattern and text search

    def whereLike(this, column: str, value: str, caseSensitive: bool = False, boolean: str = "and", negate: bool = False) -> Self:
        """LIKE that means the same everywhere: case insensitive by default (ILIKE on PostgreSQL),
        case sensitive on request (LIKE BINARY on MySQL, GLOB on SQLite)."""
        bound = this.grammar.likeBinding(value, caseSensitive)
        this.wheres.append({"type": "Like", "column": column, "value": bound, "caseSensitive": caseSensitive,
                            "not": negate, "boolean": boolean})
        this._addBinding(bound)
        return this

    def orWhereLike(this, column: str, value: str, caseSensitive: bool = False) -> Self:
        return this.whereLike(column, value, caseSensitive, "or")

    def whereNotLike(this, column: str, value: str, caseSensitive: bool = False, boolean: str = "and") -> Self:
        return this.whereLike(column, value, caseSensitive, boolean, negate=True)

    def orWhereNotLike(this, column: str, value: str, caseSensitive: bool = False) -> Self:
        return this.whereLike(column, value, caseSensitive, "or", negate=True)

    def whereFullText(this, columns: str | list[str], value: str, options: dict | None = None, boolean: str = "and") -> Self:
        """Full text search. MySQL: MATCH ... AGAINST, options {'mode': 'boolean'} or {'expanded': True}.
        PostgreSQL: to_tsvector @@ plainto_tsquery, options {'language': 'english', 'mode': 'phrase' | 'websearch'}.
        SQLite has no full text index here, so it falls back to `column like '%value%'` on any of the columns."""
        columns = _wrapList(columns)
        options = dict(options or {})
        this.wheres.append({"type": "Fulltext", "columns": columns, "value": value, "options": options, "boolean": boolean})
        this.bindings["where"] += this.grammar.fullTextBindings(value, columns, options)
        return this

    def orWhereFullText(this, columns: str | list[str], value: str, options: dict | None = None) -> Self:
        return this.whereFullText(columns, value, options, "or")

    # Several columns, one condition

    def _whereColumnsGroup(this, columns: list[str], operator: Any, value: Any, joiner: str, boolean: str, negate: bool) -> Self:
        if value is None and not _isOperator(operator):
            operator, value = "=", operator
        nested = this.forNestedWhere()
        for column in columns:
            nested.where(column, operator, value, joiner)
        return this.addNestedWhereQuery(nested, boolean, negate=negate)

    def whereAny(this, columns: list[str], operator: Any = None, value: Any = None, boolean: str = "and") -> Self:
        """True when any of the columns matches: `(a like ? or b like ?)`."""
        return this._whereColumnsGroup(list(columns), operator, value, "or", boolean, False)

    def orWhereAny(this, columns: list[str], operator: Any = None, value: Any = None) -> Self:
        return this.whereAny(columns, operator, value, "or")

    def whereAll(this, columns: list[str], operator: Any = None, value: Any = None, boolean: str = "and") -> Self:
        return this._whereColumnsGroup(list(columns), operator, value, "and", boolean, False)

    def orWhereAll(this, columns: list[str], operator: Any = None, value: Any = None) -> Self:
        return this.whereAll(columns, operator, value, "or")

    def whereNone(this, columns: list[str], operator: Any = None, value: Any = None, boolean: str = "and") -> Self:
        """True when none of the columns matches: `not (a = ? or b = ?)`."""
        return this._whereColumnsGroup(list(columns), operator, value, "or", boolean, True)

    def orWhereNone(this, columns: list[str], operator: Any = None, value: Any = None) -> Self:
        return this.whereNone(columns, operator, value, "or")

    # JSON

    def whereJsonContains(this, column: str, value: Any, boolean: str = "and", negate: bool = False) -> Self:
        """The JSON at `column` (a path such as 'options->languages' is fine) contains the value, or every value of a list."""
        this.wheres.append({"type": "JsonContains", "column": column, "value": value, "not": negate, "boolean": boolean})
        this.bindings["where"] += this.grammar.jsonContainsBindings(value)
        return this

    def orWhereJsonContains(this, column: str, value: Any) -> Self:
        return this.whereJsonContains(column, value, "or")

    def whereJsonDoesntContain(this, column: str, value: Any, boolean: str = "and") -> Self:
        return this.whereJsonContains(column, value, boolean, negate=True)

    def orWhereJsonDoesntContain(this, column: str, value: Any) -> Self:
        return this.whereJsonContains(column, value, "or", negate=True)

    def whereJsonContainsKey(this, column: str, boolean: str = "and", negate: bool = False) -> Self:
        """The path exists: whereJsonContainsKey('options->languages') or 'options->languages[1]'."""
        this.wheres.append({"type": "JsonContainsKey", "column": column, "not": negate, "boolean": boolean})
        return this

    def orWhereJsonContainsKey(this, column: str) -> Self:
        return this.whereJsonContainsKey(column, "or")

    def whereJsonDoesntContainKey(this, column: str, boolean: str = "and") -> Self:
        return this.whereJsonContainsKey(column, boolean, negate=True)

    def orWhereJsonDoesntContainKey(this, column: str) -> Self:
        return this.whereJsonContainsKey(column, "or", negate=True)

    def whereJsonLength(this, column: str, operator: Any, value: Any = None, boolean: str = "and") -> Self:
        if value is None:
            operator, value = "=", operator
        this.wheres.append({"type": "JsonLength", "column": column, "operator": operator, "value": value, "boolean": boolean})
        this._addBinding(value)
        return this

    def orWhereJsonLength(this, column: str, operator: Any, value: Any = None) -> Self:
        return this.whereJsonLength(column, operator, value, "or")

    # Raw, nested, exists

    def whereRaw(this, sql: str, bindings: Iterable[Any] = (), boolean: str = "and") -> Self:
        this.wheres.append({"type": "Raw", "sql": sql, "boolean": boolean})
        this.bindings["where"] += list(bindings)
        return this

    def orWhereRaw(this, sql: str, bindings: Iterable[Any] = ()) -> Self:
        return this.whereRaw(sql, bindings, "or")

    def whereNested(this, callback: Callable[["Builder"], Any], boolean: str = "and") -> Self:
        nested = this.forNestedWhere()
        callback(nested)
        return this.addNestedWhereQuery(nested, boolean)

    def forNestedWhere(this) -> "Builder":
        nested = this.newQuery()
        nested.fromTable = this.fromTable
        return nested

    def addNestedWhereQuery(this, nested: "Builder", boolean: str = "and", negate: bool = False) -> Self:
        if nested.wheres:
            this.wheres.append({"type": "Nested", "query": nested, "boolean": boolean, "not": negate})
            this.bindings["where"] += nested.bindings["where"]
        return this

    def whereExists(this, callback: Callable[["Builder"], Any] | "Builder", boolean: str = "and", negate: bool = False) -> Self:
        subquery = callback if _isQueryable(callback) else this.newQuery()
        if not _isQueryable(callback):
            callback(subquery)
        this.wheres.append({"type": "NotExists" if negate else "Exists", "query": subquery, "boolean": boolean})
        this.bindings["where"] += subquery.getBindings()
        return this

    def orWhereExists(this, callback: Any) -> Self:
        return this.whereExists(callback, "or")

    def whereNotExists(this, callback: Any, boolean: str = "and") -> Self:
        return this.whereExists(callback, boolean, negate=True)

    def orWhereNotExists(this, callback: Any) -> Self:
        return this.whereExists(callback, "or", negate=True)

    def when(this, condition: Any, callback: Callable[["Builder", Any], Any], default: Callable | None = None) -> Self:
        if condition:
            callback(this, condition)
        elif default is not None:
            default(this, condition)
        return this

    def unless(this, condition: Any, callback: Callable[["Builder", Any], Any], default: Callable | None = None) -> Self:
        return this.when(not condition, callback, default)

    def tap(this, callback: Callable[["Builder"], Any]) -> Self:
        callback(this)
        return this

    # Ordering, grouping, limits -------------------------------------------

    def groupBy(this, *columns: Any) -> Self:
        this.groups += list(_flatten(columns))
        return this

    def groupByRaw(this, sql: str, bindings: Iterable[Any] = ()) -> Self:
        from venomorm.connection import Expression

        this.groups.append(Expression(sql))
        this.bindings["groupBy"] += list(bindings)
        return this

    def having(this, column: str, operator: Any = None, value: Any = None, boolean: str = "and") -> Self:
        if value is None:
            operator, value = "=", operator
        this.havings.append({"type": "Basic", "column": column, "operator": operator, "value": value, "boolean": boolean})
        this._addHavingBinding(value)
        return this

    def orHaving(this, column: str, operator: Any = None, value: Any = None) -> Self:
        return this.having(column, operator, value, "or")

    def havingRaw(this, sql: str, bindings: Iterable[Any] = (), boolean: str = "and") -> Self:
        this.havings.append({"type": "Raw", "sql": sql, "boolean": boolean})
        this.bindings["having"] += list(bindings)
        return this

    def orHavingRaw(this, sql: str, bindings: Iterable[Any] = ()) -> Self:
        return this.havingRaw(sql, bindings, "or")

    def havingBetween(this, column: str, values: Iterable[Any], boolean: str = "and", negate: bool = False) -> Self:
        low, high = list(values)[:2]
        this.havings.append({"type": "Between", "column": column, "not": negate, "boolean": boolean})
        this.bindings["having"] += [low, high]
        return this

    def orHavingBetween(this, column: str, values: Iterable[Any]) -> Self:
        return this.havingBetween(column, values, "or")

    def havingNotBetween(this, column: str, values: Iterable[Any], boolean: str = "and") -> Self:
        return this.havingBetween(column, values, boolean, negate=True)

    def havingNull(this, columns: str | list[str], boolean: str = "and", negate: bool = False) -> Self:
        for column in _wrapList(columns):
            this.havings.append({"type": "NotNull" if negate else "Null", "column": column, "boolean": boolean})
        return this

    def orHavingNull(this, column: str) -> Self:
        return this.havingNull(column, "or")

    def havingNotNull(this, columns: str | list[str], boolean: str = "and") -> Self:
        return this.havingNull(columns, boolean, negate=True)

    def orHavingNotNull(this, column: str) -> Self:
        return this.havingNull(column, "or", negate=True)

    def orderBy(this, column: Any, direction: str = "asc") -> Self:
        from venomorm.connection import Expression

        direction = direction.lower()
        if direction not in ("asc", "desc"):
            raise QueryException(f'Order direction must be "asc" or "desc", not "{direction}".')
        if _isQueryable(column) or (callable(column) and not isinstance(column, str)):
            sql, bindings = this._createSub(column)
            column = Expression(f"({sql})")
            this.bindings["order"] += bindings
        target = this.unionOrders if this.unions else this.orders
        target.append({"column": column, "direction": direction})
        return this

    def orderByDesc(this, column: Any) -> Self:
        return this.orderBy(column, "desc")

    def orderByRaw(this, sql: str, bindings: Iterable[Any] = ()) -> Self:
        target = this.unionOrders if this.unions else this.orders
        target.append({"type": "Raw", "sql": sql})
        this.bindings["order"] += list(bindings)
        return this

    def latest(this, column: str = "created_at") -> Self:
        return this.orderBy(column or "created_at", "desc")

    def oldest(this, column: str = "created_at") -> Self:
        return this.orderBy(column or "created_at", "asc")

    def inRandomOrder(this, seed: Any = None) -> Self:
        """A seed repeats the same order on MySQL (RAND(seed)); SQLite and PostgreSQL ignore it."""
        return this.orderByRaw(this.grammar.compileRandom(seed))

    def reorder(this, column: Any = None, direction: str = "asc") -> Self:
        this.orders = []
        this.unionOrders = []
        this.bindings["order"] = []
        return this.orderBy(column, direction) if column is not None else this

    def limit(this, value: int) -> Self:
        if this.unions:
            this.unionLimit = max(0, int(value))
        else:
            this.limitValue = max(0, int(value))
        return this

    def take(this, value: int) -> Self:
        return this.limit(value)

    def offset(this, value: int) -> Self:
        if this.unions:
            this.unionOffset = max(0, int(value))
        else:
            this.offsetValue = max(0, int(value))
        return this

    def skip(this, value: int) -> Self:
        return this.offset(value)

    def forPage(this, page: int, perPage: int = 15) -> Self:
        return this.offset((page - 1) * perPage).limit(perPage)

    def forPageAfterId(this, perPage: int = 15, lastId: Any = 0, column: str = "id") -> Self:
        """The next `perPage` rows after an id, ordered by that id: keyset paging."""
        this.orders = this._withoutOrdersFor(column)
        if lastId is not None:
            this.where(column, ">", lastId)
        return this.orderBy(column, "asc").limit(perPage)

    def forPageBeforeId(this, perPage: int = 15, lastId: Any = 0, column: str = "id") -> Self:
        this.orders = this._withoutOrdersFor(column)
        if lastId is not None:
            this.where(column, "<", lastId)
        return this.orderBy(column, "desc").limit(perPage)

    def _withoutOrdersFor(this, column: str) -> list[dict[str, Any]]:
        return [order for order in this.orders if order.get("column") != column]

    def useWritePdo(this) -> Self:
        """Read from the `write` side of a connection that has separate read and write hosts,
        for a query that must see the newest data."""
        this.useWriteConnection = True
        return this

    def _readsFromReadSide(this) -> bool:
        """A locking query must run where the writes happen."""
        return not this.useWriteConnection and this.lock is None

    def lockForUpdate(this) -> Self:
        this.lock = True
        return this

    def sharedLock(this) -> Self:
        this.lock = False
        return this

    def lockWith(this, value: Any = True) -> Self:
        """Laravel's lock(): True for update, False shared, or a raw clause such as 'for update skip locked'.
        Named lockWith because `lock` is the attribute holding the current lock."""
        this.lock = value
        return this

    # Unions --------------------------------------------------------------

    def union(this, query: "Builder", all: bool = False) -> Self:
        this.unions.append({"query": query, "all": all})
        this.bindings["union"] += query.getBindings()
        return this

    def unionAll(this, query: "Builder") -> Self:
        return this.union(query, all=True)

    # SQL -----------------------------------------------------------------

    def toSql(this) -> str:
        this.applyBeforeQueryCallbacks()
        return this.grammar.compileSelect(this)

    def toRawSql(this) -> str:
        """The SQL with every binding inlined and quoted for this database, for logs and debugging.
        Run the real query with its bindings; this string is for reading."""
        sql = this.toSql()
        return this.grammar.substituteBindingsIntoRawSql(sql, this.getBindings())

    def getBindings(this) -> list[Any]:
        this.applyBeforeQueryCallbacks()
        ordered = []
        for key in ("select", "from", "join", "where", "groupBy", "having", "order", "union"):
            ordered += this.bindings[key]
        return ordered

    def getRawBindings(this) -> dict[str, list[Any]]:
        return {key: list(values) for key, values in this.bindings.items()}

    def dump(this) -> Self:
        print(this.toSql(), this.getBindings())
        return this

    def dumpRawSql(this) -> Self:
        print(this.toRawSql())
        return this

    def explain(this) -> Collection:
        """The database's plan for this query, one dict per row (EXPLAIN QUERY PLAN on SQLite)."""
        sql = this.toSql()
        return Collection(this.connection.select(this.grammar.compileExplain(sql), this.getBindings(), this._readsFromReadSide()))

    # Reading -------------------------------------------------------------

    def get(this, *columns: Any) -> Collection:
        if columns:
            this.select(*columns)
        rows = this.connection.select(this.toSql(), this.getBindings(), this._readsFromReadSide())
        return this._process(rows)

    def _process(this, rows: list[dict[str, Any]]) -> Collection:
        if this.rowProcessor is not None:
            return this.rowProcessor(rows)
        return Collection(rows)

    def first(this, *columns: Any) -> Any:
        results = this.take(1).get(*columns)
        return results[0] if results else None

    def firstOrFail(this, *columns: Any) -> Any:
        result = this.first(*columns)
        if result is None:
            raise QueryException("No record found for the query.", this.toSql(), this.getBindings())
        return result

    def sole(this, *columns: Any) -> Any:
        """The one matching record. Raises RecordsNotFoundException for none and
        MultipleRecordsFoundException for more than one, so a broken assumption fails loudly."""
        return _soleResult(this.take(2).get(*columns))

    def find(this, id: Any, *columns: Any) -> Any:
        return this.where("id", "=", id).first(*columns)

    def value(this, column: str) -> Any:
        selected, key = _selectableColumn(column)
        row = this.first(selected)
        if row is None:
            return None
        return _readKey(row, key, column)

    def soleValue(this, column: str) -> Any:
        selected, key = _selectableColumn(column)
        return _readKey(this.sole(selected), key, column)

    def pluck(this, column: str, key: str | None = None) -> Collection:
        query, columnName, keyName = this._pluckQuery(column, key)
        rows = this.connection.select(query.toSql(), query.getBindings(), this._readsFromReadSide())
        return _pluckedCollection(rows, columnName, keyName)

    def _pluckQuery(this, column: str, key: str | None) -> tuple["Builder", str, str | None]:
        selectedColumn, columnName = _selectableColumn(column)
        selected = [selectedColumn]
        keyName = None
        if key:
            selectedKey, keyName = _selectableColumn(key)
            selected.append(selectedKey)
        return this.newQuery()._copyFor(this).select(*selected), columnName, keyName

    def implode(this, column: str, glue: str = "") -> str:
        return glue.join(str(value) for value in this.pluck(column))

    def exists(this) -> bool:
        this.applyBeforeQueryCallbacks()
        row = this.connection.selectOne(this.grammar.compileExists(this), this.getBindings(), this._readsFromReadSide())
        return _existsResult(row)

    def doesntExist(this) -> bool:
        return not this.exists()

    def count(this, column: str = "*") -> int:
        return int(this._aggregate("count", [column]) or 0)

    def sum(this, column: str) -> Any:
        return this._aggregate("sum", [column]) or 0

    def avg(this, column: str) -> Any:
        return this._aggregate("avg", [column])

    def average(this, column: str) -> Any:
        return this.avg(column)

    def max(this, column: str) -> Any:
        return this._aggregate("max", [column])

    def min(this, column: str) -> Any:
        return this._aggregate("min", [column])

    def _aggregate(this, function: str, columns: list[str]) -> Any:
        clone = this._aggregateQuery(function, columns)
        row = clone.connection.selectOne(clone.toSql(), clone.getBindings(), this._readsFromReadSide())
        return None if not row else row.get("aggregate")

    def _aggregateQuery(this, function: str, columns: list[str]) -> "Builder":
        this.applyBeforeQueryCallbacks()
        clone = this.cloneWithout(["columns", "orders", "limitValue", "offsetValue"])
        clone.bindings["select"] = []
        clone.bindings["order"] = []
        clone.aggregate = {"function": function, "columns": columns}
        return clone

    # Chunking and streaming ---------------------------------------------------

    def chunk(this, size: int, callback: Callable[..., Any]) -> bool:
        """callback(results, page) per page of `size`; return False to stop. The callback may take only results."""
        this.applyBeforeQueryCallbacks()
        invoke = adaptCallback(callback, 2)
        page = 1
        while True:
            results = this.clone().forPage(page, size).get()
            if not results:
                break
            if invoke(results, page) is False:
                return False
            if len(results) < size:
                break
            page += 1
        return True

    def each(this, callback: Callable[..., Any], size: int = 1000) -> bool:
        invoke = adaptCallback(callback, 2)

        def onChunk(results: Collection, page: int):
            for index, item in enumerate(results):
                if invoke(item, (page - 1) * size + index) is False:
                    return False
        return this.chunk(size, onChunk)

    def chunkById(this, count: int, callback: Callable[..., Any], column: str = "id", alias: str | None = None) -> bool:
        """Chunk by `column > last id` instead of an offset, so rows updated inside the callback
        never shift a page. Each chunk is one query (and, for models, one eager load)."""
        return this.orderedChunkById(count, callback, column, alias)

    def chunkByIdDesc(this, count: int, callback: Callable[..., Any], column: str = "id", alias: str | None = None) -> bool:
        return this.orderedChunkById(count, callback, column, alias, descending=True)

    def orderedChunkById(this, count: int, callback: Callable[..., Any], column: str = "id", alias: str | None = None,
                         descending: bool = False) -> bool:
        this.applyBeforeQueryCallbacks()
        alias = alias or _aliasOf(column)
        invoke = adaptCallback(callback, 2)
        lastId = None
        page = 1
        while True:
            clone = this.clone()
            if descending:
                clone.forPageBeforeId(count, lastId, column)
            else:
                clone.forPageAfterId(count, lastId, column)
            results = clone.get()
            countResults = len(results)
            if countResults == 0:
                break
            if invoke(results, page) is False:
                return False
            lastId = _readKey(results[-1], alias)
            if lastId is None:
                raise QueryException(f"The chunkById operation was aborted because the [{alias}] column is not present in the query result.")
            page += 1
            if countResults != count:
                break
        return True

    def eachById(this, callback: Callable[..., Any], count: int = 1000, column: str = "id", alias: str | None = None) -> bool:
        invoke = adaptCallback(callback, 2)

        def onChunk(results: Collection, page: int):
            for index, item in enumerate(results):
                if invoke(item, (page - 1) * count + index) is False:
                    return False
        return this.chunkById(count, onChunk, column, alias)

    def lazy(this, chunkSize: int = 1000) -> LazyCollection:
        """A LazyCollection that reads `chunkSize` rows per query by offset. Needs an orderBy."""
        if chunkSize < 1:
            raise ValueError("The chunk size should be at least 1")
        this.applyBeforeQueryCallbacks()
        this._enforceOrderBy()
        query = this.clone()

        def rows():
            page = 1
            while True:
                results = query.clone().forPage(page, chunkSize).get()
                yield from results
                if len(results) < chunkSize:
                    return
                page += 1
        return LazyCollection(rows)

    def lazyById(this, chunkSize: int = 1000, column: str = "id", alias: str | None = None) -> LazyCollection:
        """A LazyCollection that pages by id, safe for updating the rows while walking them."""
        return this._orderedLazyById(chunkSize, column, alias, False)

    def lazyByIdDesc(this, chunkSize: int = 1000, column: str = "id", alias: str | None = None) -> LazyCollection:
        return this._orderedLazyById(chunkSize, column, alias, True)

    def _orderedLazyById(this, chunkSize: int, column: str, alias: str | None, descending: bool) -> LazyCollection:
        if chunkSize < 1:
            raise ValueError("The chunk size should be at least 1")
        this.applyBeforeQueryCallbacks()
        alias = alias or _aliasOf(column)
        query = this.clone()

        def rows():
            lastId = None
            while True:
                clone = query.clone()
                if descending:
                    clone.forPageBeforeId(chunkSize, lastId, column)
                else:
                    clone.forPageAfterId(chunkSize, lastId, column)
                results = clone.get()
                yield from results
                if len(results) < chunkSize:
                    return
                lastId = _readKey(results[-1], alias)
                if lastId is None:
                    raise QueryException(f"The lazyById operation was aborted because the [{alias}] column is not present in the query result.")
        return LazyCollection(rows)

    def cursor(this) -> LazyCollection:
        """One query, rows read from the driver one at a time (see Connection.cursor). With a row
        processor (model queries) each row is hydrated on its own, so nothing is eager loaded."""
        sql = this.toSql()
        bindings = this.getBindings()
        connection = this.connection
        processor = this.rowProcessor
        readSide = this._readsFromReadSide()

        def rows():
            for row in connection.cursor(sql, bindings, useReadPdo=readSide):
                yield processor([row])[0] if processor is not None else row
        return LazyCollection(rows)

    def _enforceOrderBy(this) -> None:
        if not this.orders and not this.unionOrders:
            raise QueryException("You must specify an orderBy clause when using this method.")

    # Pagination -----------------------------------------------------------------

    def paginate(this, perPage: int = 15, columns: Iterable[str] = ("*",), pageName: str = "page", page: int | None = None) -> LengthAwarePaginator:
        this.applyBeforeQueryCallbacks()
        page = max(1, int(page or LengthAwarePaginator.resolveCurrentPage(pageName)))
        total = this._countForPagination().count()
        items = this.forPage(page, perPage).get(*this._paginationColumns(columns)) if total else Collection([])
        return LengthAwarePaginator(items, total, perPage, page, pageName)

    def simplePaginate(this, perPage: int = 15, columns: Iterable[str] = ("*",), pageName: str = "page", page: int | None = None) -> Paginator:
        this.applyBeforeQueryCallbacks()
        page = max(1, int(page or Paginator.resolveCurrentPage(pageName)))
        items = this.forPage(page, perPage + 1).get(*this._paginationColumns(columns))
        return Paginator(items, perPage, page, pageName)

    def cursorPaginate(this, perPage: int = 15, columns: Iterable[str] = ("*",), cursorName: str = "cursor",
                       cursor: Cursor | str | None = None) -> CursorPaginator:
        """Keyset pagination over the query's orderBy columns (one or several, any direction).
        The cursor comes from the argument, or from the request through the page resolver."""
        this.applyBeforeQueryCallbacks()
        if not isinstance(cursor, Cursor):
            cursor = Cursor.fromEncoded(cursor) if isinstance(cursor, str) else CursorPaginator.resolveCurrentCursor(cursorName)
        query = this.clone()
        orders = query._ensureOrderForCursorPagination(cursor is not None and cursor.pointsToPreviousItems())
        if cursor is not None:
            query._addCursorConditions(query, None, None, 0, cursor, orders)
        query.limit(perPage + 1)
        items = query.get(*query._paginationColumns(columns))
        return CursorPaginator(items, perPage, cursor, cursorName, [order["column"] for order in orders],
                               Paginator.resolveCurrentPath())

    def _ensureOrderForCursorPagination(this, shouldReverse: bool) -> list[dict[str, Any]]:
        this._enforceOrderBy()
        if shouldReverse:
            def reverse(order: dict) -> dict:
                if "direction" not in order:
                    return order
                return {**order, "direction": "desc" if order["direction"] == "asc" else "asc"}
            this.orders = [reverse(order) for order in this.orders]
            this.unionOrders = [reverse(order) for order in this.unionOrders]
        orders = this.unionOrders or this.orders
        usable = [order for order in orders if "direction" in order and isinstance(order.get("column"), str)]
        if not usable:
            raise QueryException("Cursor pagination needs at least one orderBy on a named column.")
        return usable

    def _addCursorConditions(this, builder: "Builder", previousColumn: str | None, originalColumn: Any,
                             index: int, cursor: Cursor, orders: list[dict[str, Any]]) -> None:
        """(a > ?) or (a = ? and (b > ? or (b = ? and ...))): the rows after the cursor in the full order."""
        if previousColumn is not None:
            if originalColumn is None:
                originalColumn = this._originalColumnForCursor(previousColumn)
            builder.where(originalColumn, "=", cursor.parameter(previousColumn))

        def addNext(secondBuilder: "Builder") -> None:
            column = orders[index]["column"]
            direction = orders[index]["direction"]
            original = this._originalColumnForCursor(column)
            secondBuilder.where(original, ">" if direction == "asc" else "<", cursor.parameter(column))
            if index < len(orders) - 1:
                secondBuilder.orWhere(lambda thirdBuilder: this._addCursorConditions(
                    thirdBuilder, column, original, index + 1, cursor, orders))
        builder.where(addNext)

    def _originalColumnForCursor(this, parameter: str) -> Any:
        """An ordered alias (`total` from `sum(x) as total`) is filtered by the expression behind it."""
        from venomorm.connection import Expression

        for column in this.columns:
            text = str(column)
            lowered = text.lower()
            if " as " not in lowered:
                continue
            original = text[:lowered.rindex(" as ")].strip()
            alias = text[lowered.rindex(" as ") + 4:].strip().strip('"`')
            if alias == parameter or alias == parameter.rsplit(".", 1)[-1]:
                return Expression(original) if "(" in original or isinstance(column, Expression) else original
        return parameter

    def _countForPagination(this) -> "Builder":
        return this.cloneWithout(["columns", "orders", "limitValue", "offsetValue"])

    def _paginationColumns(this, columns: Iterable[str]) -> tuple:
        """As in Laravel, paginate()'s columns apply only when the query selects nothing yet,
        so a select() or withCount() before it is kept."""
        columns = tuple(columns)
        return () if this.columns or columns == ("*",) else columns

    # Writing -------------------------------------------------------------

    def insert(this, values: dict | list[dict]) -> bool:
        compiled = this._insertStatement(values)
        if compiled is None:
            return True
        return this.connection.insert(*compiled)

    def _insertStatement(this, values: dict | list[dict]) -> tuple[str, list[Any]] | None:
        rows = [values] if isinstance(values, dict) else list(values)
        if not rows:
            return None
        columns = list(rows[0].keys())
        rows = [{column: row.get(column) for column in columns} for row in rows]
        bindings = _withoutExpressions(value for row in rows for value in row.values())
        return this.grammar.compileInsert(this, rows), bindings

    def insertOrIgnore(this, values: dict | list[dict]) -> bool:
        compiled = this._insertOrIgnoreStatement(values)
        if compiled is None:
            return True
        return this.connection.insert(*compiled)

    def _insertOrIgnoreStatement(this, values: dict | list[dict]) -> tuple[str, list[Any]] | None:
        rows = [values] if isinstance(values, dict) else list(values)
        if not rows:
            return None
        bindings = [value for row in rows for value in row.values()]
        return this.grammar.compileInsertOrIgnore(this, rows), bindings

    def insertGetId(this, values: dict, sequence: str | None = None) -> Any:
        sql = this.grammar.compileInsertGetId(this, values, sequence)
        return this.connection.insertGetId(sql, _withoutExpressions(values.values()), sequence)

    def insertUsing(this, columns: list[str], query: Any) -> int:
        """INSERT INTO table (columns) SELECT ...: copy rows without bringing them into Python."""
        this.applyBeforeQueryCallbacks()
        sql, bindings = this._createSub(query)
        return this.connection.update(this.grammar.compileInsertUsing(this, list(columns), sql), bindings)

    def insertOrIgnoreUsing(this, columns: list[str], query: Any) -> int:
        this.applyBeforeQueryCallbacks()
        sql, bindings = this._createSub(query)
        return this.connection.update(this.grammar.compileInsertOrIgnoreUsing(this, list(columns), sql), bindings)

    def upsert(this, values: dict | list[dict], uniqueBy: str | list[str], update: list[str] | None = None) -> int:
        compiled = this._upsertStatement(values, uniqueBy, update)
        if compiled is None:
            return 0
        return this.connection.update(*compiled)

    def _upsertStatement(this, values: dict | list[dict], uniqueBy: str | list[str],
                         update: list[str] | None) -> tuple[str, list[Any]] | None:
        rows = [values] if isinstance(values, dict) else list(values)
        if not rows:
            return None
        uniqueBy = [uniqueBy] if isinstance(uniqueBy, str) else list(uniqueBy)
        update = update or [column for column in rows[0] if column not in uniqueBy]
        bindings = [value for row in rows for value in row.values()]
        return this.grammar.compileUpsert(this, rows, uniqueBy, update), bindings

    def update(this, values: dict[str, Any]) -> int:
        """`meta->settings->theme` keys update inside a JSON column; joins are honoured on every driver."""
        this.applyBeforeQueryCallbacks()
        sql, bindings = this.grammar.compileUpdateWithBindings(this, values)
        return this.connection.update(sql, bindings)

    def updateFrom(this, values: dict[str, Any]) -> int:
        """PostgreSQL's UPDATE ... FROM, with the joins as the FROM list. Other databases raise; use update() with joins."""
        this.applyBeforeQueryCallbacks()
        sql, bindings = this.grammar.compileUpdateFrom(this, values)
        return this.connection.update(sql, bindings)

    def updateOrInsert(this, attributes: dict[str, Any], values: dict[str, Any] | None = None) -> bool:
        values = values or {}
        if not this.clone().where(attributes).exists():
            return this.insert({**attributes, **values})
        if values:
            this.where(attributes).update(values)
        return True

    def increment(this, column: str, amount: int | float = 1, extra: dict | None = None) -> int:
        return this.incrementEach({column: amount}, extra)

    def decrement(this, column: str, amount: int | float = 1, extra: dict | None = None) -> int:
        return this.decrementEach({column: amount}, extra)

    def incrementEach(this, columns: dict[str, int | float], extra: dict | None = None) -> int:
        """Add to several columns in one UPDATE: incrementEach({'votes': 5, 'balance': 100}, {'touched': True})."""
        return this.update({**this._stepColumns(columns, "+"), **(extra or {})})

    def decrementEach(this, columns: dict[str, int | float], extra: dict | None = None) -> int:
        return this.update({**this._stepColumns(columns, "-"), **(extra or {})})

    def _stepColumns(this, columns: dict[str, Any], sign: str) -> dict[str, Any]:
        from venomorm.connection import Expression

        stepped = {}
        for column, amount in columns.items():
            if isinstance(amount, bool) or not isinstance(amount, (int, float, decimal.Decimal)):
                raise QueryException(f"Non-numeric value passed as increment amount for column: '{column}'.")
            stepped[column] = Expression(f"{this.grammar.wrap(column)} {sign} {amount}")
        return stepped

    def delete(this, id: Any = None) -> int:
        return this.connection.delete(*this._deleteStatement(id))

    def _deleteStatement(this, id: Any = None) -> tuple[str, list[Any]]:
        if id is not None:
            this.where("id", "=", id)
        this.applyBeforeQueryCallbacks()
        return this.grammar.compileDelete(this), this.bindings["join"] + this.bindings["where"]

    def truncate(this) -> None:
        for statement in this.grammar.compileTruncate(this):
            bindings = [str(this.fromTable)] if "sqlite_sequence" in statement else []
            this.connection.statement(statement, bindings)

    # Async ---------------------------------------------------------------------
    # The same queries, awaited. Each builds its SQL with the code its sync twin uses and sends
    # it to connection.*Async; only the execution differs.

    async def _explainAsync(this) -> Collection:
        sql = this.toSql()
        return Collection(await this.connection._selectAsync(this.grammar.compileExplain(sql), this.getBindings(),
                                                            this._readsFromReadSide()))

    async def _getAsync(this, *columns: Any) -> Collection:
        if columns:
            this.select(*columns)
        rows = await this.connection._selectAsync(this.toSql(), this.getBindings(), this._readsFromReadSide())
        return await this._processAsync(rows)

    async def _processAsync(this, rows: list[dict[str, Any]]) -> Any:
        if this.asyncRowProcessor is not None:
            return await this.asyncRowProcessor(rows)
        return this._process(rows)

    async def _firstAsync(this, *columns: Any) -> Any:
        results = await this.take(1)._getAsync(*columns)
        return results[0] if results else None

    async def _firstOrFailAsync(this, *columns: Any) -> Any:
        result = await this._firstAsync(*columns)
        if result is None:
            raise QueryException("No record found for the query.", this.toSql(), this.getBindings())
        return result

    async def _soleAsync(this, *columns: Any) -> Any:
        return _soleResult(await this.take(2)._getAsync(*columns))

    async def _findAsync(this, id: Any, *columns: Any) -> Any:
        return await this.where("id", "=", id)._firstAsync(*columns)

    async def _valueAsync(this, column: str) -> Any:
        selected, key = _selectableColumn(column)
        row = await this._firstAsync(selected)
        if row is None:
            return None
        return _readKey(row, key, column)

    async def _soleValueAsync(this, column: str) -> Any:
        selected, key = _selectableColumn(column)
        return _readKey(await this._soleAsync(selected), key, column)

    async def _pluckAsync(this, column: str, key: str | None = None) -> Collection:
        query, columnName, keyName = this._pluckQuery(column, key)
        rows = await this.connection._selectAsync(query.toSql(), query.getBindings(), this._readsFromReadSide())
        return _pluckedCollection(rows, columnName, keyName)

    async def _implodeAsync(this, column: str, glue: str = "") -> str:
        return glue.join(str(value) for value in await this._pluckAsync(column))

    async def _existsAsync(this) -> bool:
        this.applyBeforeQueryCallbacks()
        row = await this.connection._selectOneAsync(this.grammar.compileExists(this), this.getBindings(),
                                                   this._readsFromReadSide())
        return _existsResult(row)

    async def _doesntExistAsync(this) -> bool:
        return not await this._existsAsync()

    async def _countAsync(this, column: str = "*") -> int:
        return int(await this._aggregateAsync("count", [column]) or 0)

    async def _sumAsync(this, column: str) -> Any:
        return await this._aggregateAsync("sum", [column]) or 0

    async def _avgAsync(this, column: str) -> Any:
        return await this._aggregateAsync("avg", [column])

    async def _averageAsync(this, column: str) -> Any:
        return await this._avgAsync(column)

    async def _maxAsync(this, column: str) -> Any:
        return await this._aggregateAsync("max", [column])

    async def _minAsync(this, column: str) -> Any:
        return await this._aggregateAsync("min", [column])

    async def _aggregateAsync(this, function: str, columns: list[str]) -> Any:
        clone = this._aggregateQuery(function, columns)
        row = await clone.connection._selectOneAsync(clone.toSql(), clone.getBindings(), this._readsFromReadSide())
        return None if not row else row.get("aggregate")

    async def _chunkAsync(this, size: int, callback: Callable[..., Any]) -> bool:
        """callback(results, page) per page of `size`, awaited when it is async; return False to stop."""
        this.applyBeforeQueryCallbacks()
        invoke = adaptCallback(callback, 2)
        page = 1
        while True:
            results = await this.clone().forPage(page, size)._getAsync()
            if not results:
                break
            if await settle(invoke(results, page)) is False:
                return False
            if len(results) < size:
                break
            page += 1
        return True

    async def _eachAsync(this, callback: Callable[..., Any], size: int = 1000) -> bool:
        invoke = adaptCallback(callback, 2)

        async def onChunk(results: Collection, page: int) -> Any:
            for index, item in enumerate(results):
                if await settle(invoke(item, (page - 1) * size + index)) is False:
                    return False
            return None
        return await this._chunkAsync(size, onChunk)

    async def _chunkByIdAsync(this, count: int, callback: Callable[..., Any], column: str = "id",
                             alias: str | None = None) -> bool:
        """chunkById, awaited: pages by `column > last id`, so rows updated meanwhile never shift a page."""
        return await this._orderedChunkByIdAsync(count, callback, column, alias)

    async def _chunkByIdDescAsync(this, count: int, callback: Callable[..., Any], column: str = "id",
                                 alias: str | None = None) -> bool:
        """chunkByIdDesc, awaited: the highest ids first, paged by `column < last id`."""
        return await this._orderedChunkByIdAsync(count, callback, column, alias, descending=True)

    async def _orderedChunkByIdAsync(this, count: int, callback: Callable[..., Any], column: str = "id",
                                    alias: str | None = None, descending: bool = False) -> bool:
        this.applyBeforeQueryCallbacks()
        invoke = adaptCallback(callback, 2)
        page = 1
        async for results in this._pagesById(count, column, alias, descending, "chunkById"):
            if await settle(invoke(results, page)) is False:
                return False
            page += 1
        return True

    async def _eachByIdAsync(this, callback: Callable[..., Any], count: int = 1000, column: str = "id",
                            alias: str | None = None) -> bool:
        invoke = adaptCallback(callback, 2)

        async def onChunk(results: Collection, page: int) -> Any:
            for index, item in enumerate(results):
                if await settle(invoke(item, (page - 1) * count + index)) is False:
                    return False
            return None
        return await this._chunkByIdAsync(count, onChunk, column, alias)

    async def _pagesById(this, count: int, column: str, alias: str | None, descending: bool,
                         operation: str) -> AsyncIterator[Collection]:
        alias = alias or _aliasOf(column)
        lastId = None
        while True:
            clone = this.clone()
            if descending:
                clone.forPageBeforeId(count, lastId, column)
            else:
                clone.forPageAfterId(count, lastId, column)
            results = await clone._getAsync()
            if len(results) == 0:
                return
            yield results
            # chunkById reads the last key before it looks at the page size, lazyById after: as the sync twins do
            if operation == "lazyById" and len(results) < count:
                return
            lastId = _readKey(results[-1], alias)
            if lastId is None:
                raise QueryException(f"The {operation} operation was aborted because the [{alias}] column is not present in the query result.")
            if len(results) != count:
                return

    def _lazyAsync(this, chunkSize: int = 1000) -> AsyncIterator[Any]:
        """`async for row in query.lazy()`: `chunkSize` rows per query by offset. Needs an orderBy."""
        if chunkSize < 1:
            raise ValueError("The chunk size should be at least 1")
        this.applyBeforeQueryCallbacks()
        this._enforceOrderBy()
        query = this.clone()

        async def rows() -> AsyncIterator[Any]:
            page = 1
            while True:
                results = await query.clone().forPage(page, chunkSize)._getAsync()
                for row in results:
                    yield row
                if len(results) < chunkSize:
                    return
                page += 1
        return rows()

    def _lazyByIdAsync(this, chunkSize: int = 1000, column: str = "id", alias: str | None = None) -> AsyncIterator[Any]:
        """`async for row in query.lazyById()`: pages by id, safe for updating the rows while walking them."""
        return this._walkByIdAsync(chunkSize, column, alias, False)

    def _lazyByIdDescAsync(this, chunkSize: int = 1000, column: str = "id", alias: str | None = None) -> AsyncIterator[Any]:
        return this._walkByIdAsync(chunkSize, column, alias, True)

    def _walkByIdAsync(this, chunkSize: int, column: str, alias: str | None, descending: bool) -> AsyncIterator[Any]:
        if chunkSize < 1:
            raise ValueError("The chunk size should be at least 1")
        this.applyBeforeQueryCallbacks()
        query = this.clone()

        async def rows() -> AsyncIterator[Any]:
            async for results in query._pagesById(chunkSize, column, alias, descending, "lazyById"):
                for row in results:
                    yield row
        return rows()

    def _cursorAsync(this) -> AsyncIterator[Any]:
        """`async for row in query.cursor()`: one query, rows read one at a time. With a row
        processor (model queries) each row is hydrated on its own, so nothing is eager loaded."""
        sql = this.toSql()
        bindings = this.getBindings()
        connection = this.connection
        processor = this.asyncRowProcessor
        readSide = this._readsFromReadSide()
        plainProcessor = this.rowProcessor

        async def rows() -> AsyncIterator[Any]:
            # aclosing: when the caller stops early, the connection goes back to the pool at once
            async with contextlib.aclosing(connection._cursorAsync(sql, bindings, useReadPdo=readSide)) as found:
                async for row in found:
                    if processor is not None:
                        yield (await processor([row]))[0]
                    elif plainProcessor is not None:
                        yield plainProcessor([row])[0]
                    else:
                        yield row
        return rows()

    async def _paginateAsync(this, perPage: int = 15, columns: Iterable[str] = ("*",), pageName: str = "page",
                            page: int | None = None) -> LengthAwarePaginator:
        this.applyBeforeQueryCallbacks()
        page = max(1, int(page or LengthAwarePaginator.resolveCurrentPage(pageName)))
        total = await this._countForPagination()._countAsync()
        items = await this.forPage(page, perPage)._getAsync(*this._paginationColumns(columns)) if total else Collection([])
        return LengthAwarePaginator(items, total, perPage, page, pageName)

    async def _simplePaginateAsync(this, perPage: int = 15, columns: Iterable[str] = ("*",), pageName: str = "page",
                                  page: int | None = None) -> Paginator:
        this.applyBeforeQueryCallbacks()
        page = max(1, int(page or Paginator.resolveCurrentPage(pageName)))
        items = await this.forPage(page, perPage + 1)._getAsync(*this._paginationColumns(columns))
        return Paginator(items, perPage, page, pageName)

    async def _cursorPaginateAsync(this, perPage: int = 15, columns: Iterable[str] = ("*",), cursorName: str = "cursor",
                                  cursor: Cursor | str | None = None) -> CursorPaginator:
        this.applyBeforeQueryCallbacks()
        if not isinstance(cursor, Cursor):
            cursor = Cursor.fromEncoded(cursor) if isinstance(cursor, str) else CursorPaginator.resolveCurrentCursor(cursorName)
        query = this.clone()
        orders = query._ensureOrderForCursorPagination(cursor is not None and cursor.pointsToPreviousItems())
        if cursor is not None:
            query._addCursorConditions(query, None, None, 0, cursor, orders)
        query.limit(perPage + 1)
        items = await query._getAsync(*query._paginationColumns(columns))
        return CursorPaginator(items, perPage, cursor, cursorName, [order["column"] for order in orders],
                               Paginator.resolveCurrentPath())

    async def _insertAsync(this, values: dict | list[dict]) -> bool:
        compiled = this._insertStatement(values)
        if compiled is None:
            return True
        return await this.connection._insertAsync(*compiled)

    async def _insertOrIgnoreAsync(this, values: dict | list[dict]) -> bool:
        compiled = this._insertOrIgnoreStatement(values)
        if compiled is None:
            return True
        return await this.connection._insertAsync(*compiled)

    async def _insertGetIdAsync(this, values: dict, sequence: str | None = None) -> Any:
        sql = this.grammar.compileInsertGetId(this, values, sequence)
        return await this.connection._insertGetIdAsync(sql, _withoutExpressions(values.values()), sequence)

    async def _insertUsingAsync(this, columns: list[str], query: Any) -> int:
        this.applyBeforeQueryCallbacks()
        sql, bindings = this._createSub(query)
        return await this.connection._updateAsync(this.grammar.compileInsertUsing(this, list(columns), sql), bindings)

    async def _insertOrIgnoreUsingAsync(this, columns: list[str], query: Any) -> int:
        this.applyBeforeQueryCallbacks()
        sql, bindings = this._createSub(query)
        return await this.connection._updateAsync(this.grammar.compileInsertOrIgnoreUsing(this, list(columns), sql), bindings)

    async def _upsertAsync(this, values: dict | list[dict], uniqueBy: str | list[str], update: list[str] | None = None) -> int:
        compiled = this._upsertStatement(values, uniqueBy, update)
        if compiled is None:
            return 0
        return await this.connection._updateAsync(*compiled)

    async def _updateAsync(this, values: dict[str, Any]) -> int:
        this.applyBeforeQueryCallbacks()
        sql, bindings = this.grammar.compileUpdateWithBindings(this, values)
        return await this.connection._updateAsync(sql, bindings)

    async def _updateFromAsync(this, values: dict[str, Any]) -> int:
        """updateFrom(), awaited: PostgreSQL's UPDATE ... FROM. Other databases raise."""
        this.applyBeforeQueryCallbacks()
        sql, bindings = this.grammar.compileUpdateFrom(this, values)
        return await this.connection._updateAsync(sql, bindings)

    async def _updateOrInsertAsync(this, attributes: dict[str, Any], values: dict[str, Any] | None = None) -> bool:
        values = values or {}
        if not await this.clone().where(attributes)._existsAsync():
            return await this._insertAsync({**attributes, **values})
        if values:
            await this.where(attributes)._updateAsync(values)
        return True

    async def _incrementAsync(this, column: str, amount: int | float = 1, extra: dict | None = None) -> int:
        return await this._incrementEachAsync({column: amount}, extra)

    async def _decrementAsync(this, column: str, amount: int | float = 1, extra: dict | None = None) -> int:
        return await this._decrementEachAsync({column: amount}, extra)

    async def _incrementEachAsync(this, columns: dict[str, int | float], extra: dict | None = None) -> int:
        return await this._updateAsync({**this._stepColumns(columns, "+"), **(extra or {})})

    async def _decrementEachAsync(this, columns: dict[str, int | float], extra: dict | None = None) -> int:
        return await this._updateAsync({**this._stepColumns(columns, "-"), **(extra or {})})

    async def _deleteAsync(this, id: Any = None) -> int:
        return await this.connection._deleteAsync(*this._deleteStatement(id))

    async def _truncateAsync(this) -> None:
        for statement in this.grammar.compileTruncate(this):
            bindings = [str(this.fromTable)] if "sqlite_sequence" in statement else []
            await this.connection._statementAsync(statement, bindings)

    # Copies --------------------------------------------------------------

    def newQuery(this) -> "Builder":
        return Builder(this.connection)

    def clone(this) -> Self:
        duplicate = copy.copy(this)
        duplicate.bindings = {key: list(values) for key, values in this.bindings.items()}
        duplicate.columns = list(this.columns)
        duplicate.joins = list(this.joins)
        duplicate.wheres = list(this.wheres)
        duplicate.groups = list(this.groups)
        duplicate.havings = list(this.havings)
        duplicate.orders = list(this.orders)
        duplicate.unions = list(this.unions)
        duplicate.unionOrders = list(this.unionOrders)
        duplicate.beforeQueryCallbacks = list(this.beforeQueryCallbacks)
        return duplicate

    def cloneWithout(this, properties: Iterable[str]) -> "Builder":
        duplicate = this.clone()
        for name in properties:
            setattr(duplicate, name, [] if isinstance(getattr(duplicate, name), list) else None)
            if name == "columns":
                # values bound inside selected subqueries (withCount) leave with the columns
                duplicate.bindings["select"] = []
        return duplicate

    def _copyFor(this, other: "Builder") -> Self:
        copyOf = other.clone()
        copyOf.columns = []
        return copyOf

    def _addBinding(this, value: Any) -> None:
        from venomorm.connection import Expression

        if not isinstance(value, Expression):
            this.bindings["where"].append(value)

    def _addHavingBinding(this, value: Any) -> None:
        from venomorm.connection import Expression

        if not isinstance(value, Expression):
            this.bindings["having"].append(value)

    def __repr__(this) -> str:
        return f"<Builder {this.toSql()} {this.getBindings()}>"


def _soleResult(results: Any) -> Any:
    if len(results) == 0:
        raise RecordsNotFoundException()
    if len(results) > 1:
        raise MultipleRecordsFoundException(len(results))
    return results[0]


def _pluckedCollection(rows: list[dict[str, Any]], columnName: str, keyName: str | None) -> Collection:
    if keyName is None:
        return Collection([row[columnName] for row in rows])
    return Collection({row[keyName]: row[columnName] for row in rows})


def _existsResult(row: dict[str, Any] | None) -> bool:
    if not row:
        return False
    return bool(next(iter(row.values())))


def _withoutExpressions(values: Iterable[Any]) -> list[Any]:
    """Raw expressions are already inside the SQL text, so they are not bindings."""
    from venomorm.connection import Expression

    return [value for value in values if not isinstance(value, Expression)]


def _isOperator(value: Any) -> bool:
    return isinstance(value, str) and value.lower() in OPERATORS


def _isQueryable(value: Any) -> bool:
    """A query builder, or anything that compiles like one (a model query)."""
    if isinstance(value, Builder):
        return True
    return not isinstance(value, (str, type)) and hasattr(value, "toSql") and hasattr(value, "getBindings")


def _flatten(items: Iterable[Any]) -> Iterable[Any]:
    for item in items:
        if isinstance(item, (list, tuple)):
            yield from _flatten(item)
        else:
            yield item


def _wrapList(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _aliasOf(column: str) -> str:
    lowered = column.lower()
    if " as " in lowered:
        return column[lowered.index(" as ") + 4:].strip()
    return column.split(".")[-1]


def _selectableColumn(column: str) -> tuple[str, str]:
    """What to select for pluck() and value(), and the key the row comes back under.
    A JSON path gets itself as alias, so `meta->name` reads back as row['meta->name']."""
    if isinstance(column, str) and "->" in column and " as " not in column.lower():
        return f"{column} as {column}", column
    return column, _aliasOf(str(column))


def _readKey(row: Any, key: str, fallback: str | None = None) -> Any:
    """A value from a dict row or a model, by key."""
    if isinstance(row, dict):
        if key in row:
            return row[key]
        return row.get(fallback) if fallback is not None else None
    value = _get(row, key)
    if value is None and fallback is not None:
        value = _get(row, fallback)
    return value


def _datePart(whereType: str, value: Any) -> Any:
    """The value a date-part where compares with, in the shape each database returns:
    dates as YYYY-MM-DD, times as HH:MM:SS, days and months zero padded as Laravel pads them."""
    if whereType == "Date":
        if isinstance(value, (datetime.datetime, datetime.date)):
            return value.isoformat()[:10]
        return value
    if whereType == "Time":
        if isinstance(value, (datetime.datetime, datetime.time)):
            return value.strftime("%H:%M:%S")
        return value
    if whereType in ("Day", "Month"):
        if isinstance(value, (datetime.datetime, datetime.date)):
            value = value.day if whereType == "Day" else value.month
        try:
            return f"{int(value):02d}"
        except (TypeError, ValueError):
            return value
    if whereType == "Year":
        if isinstance(value, (datetime.datetime, datetime.date)):
            return str(value.year)
        return value
    return value
