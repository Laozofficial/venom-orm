"""Grammars turn a Builder's parts into SQL for one database.

The base grammar writes standard SQL with `?` placeholders. Each subclass changes
only what its database does differently: identifier quoting, RETURNING, boolean
literals, LIMIT/OFFSET spelling, JSON paths, date parts and full text search.
Nothing outside this module writes SQL text.
"""

from __future__ import annotations

import datetime
import decimal
import json
import re
from typing import TYPE_CHECKING, Any

from venomorm.exceptions import QueryException

if TYPE_CHECKING:
    from venomorm.query.builder import Builder

_INDEXES = re.compile(r"\[(\d+)\]")
_SEGMENT = re.compile(r"^(.*?)((?:\[\d+\])*)$")
_LANGUAGE = re.compile(r"^[A-Za-z_]+$")


class Grammar:
    quoteCharacter = '"'
    supportsReturning = False
    placeholder = "?"
    # What a transaction is called in this database's SQL
    beginStatement = "BEGIN"
    commitStatement = "COMMIT"
    rollbackStatement = "ROLLBACK"
    # (attribute on the Builder, method on the grammar), in the order SQL wants them
    selectComponents = [
        ("aggregate", "compileAggregate"), ("columns", "compileColumns"), ("fromTable", "compileFrom"),
        ("joins", "compileJoins"), ("wheres", "compileWheres"), ("groups", "compileGroups"),
        ("havings", "compileHavings"), ("orders", "compileOrders"), ("limitValue", "compileLimit"),
        ("offsetValue", "compileOffset"), ("lock", "compileLock"),
    ]

    def __init__(this, tablePrefix: str = "") -> None:
        this.tablePrefix = tablePrefix

    def savepointStatement(this, name: str) -> str:
        return f"SAVEPOINT {name}"

    def releaseSavepointStatement(this, name: str) -> str | None:
        return f"RELEASE SAVEPOINT {name}"

    def rollbackToSavepointStatement(this, name: str) -> str:
        return f"ROLLBACK TO SAVEPOINT {name}"

    # Quoting --------------------------------------------------------------

    def wrap(this, value: Any) -> str:
        from venomorm.connection import Expression

        if isinstance(value, Expression):
            return str(value)
        text = str(value)
        lowered = text.lower()
        if " as " in lowered:
            left, _, right = text.partition(" as ") if " as " in text else text.partition(" AS ")
            return f"{this.wrap(left.strip())} as {this.wrapValue(right.strip())}"
        if "->" in text:
            return this.wrapJsonSelector(text)
        if "." in text:
            return ".".join(this.wrapSegment(segment, index == 0) for index, segment in enumerate(text.split(".")))
        return this.wrapValue(text)

    def wrapSegment(this, segment: str, isTable: bool) -> str:
        if isTable:
            return this.wrapTable(segment)
        return this.wrapValue(segment)

    def wrapValue(this, value: str) -> str:
        if value == "*":
            return value
        quote = this.quoteCharacter
        return quote + value.replace(quote, quote + quote) + quote

    def wrapTable(this, table: Any) -> str:
        from venomorm.connection import Expression

        if isinstance(table, Expression):
            return str(table)
        text = str(table)
        if " as " in text.lower():
            name, _, alias = text.partition(" as ") if " as " in text else text.partition(" AS ")
            return f"{this.wrapValue(this.tablePrefix + name.strip())} as {this.wrapValue(this.tablePrefix + alias.strip())}"
        return this.wrapValue(this.tablePrefix + text)

    def columnize(this, columns: list[Any]) -> str:
        return ", ".join(this.wrap(column) for column in columns)

    def parameter(this, value: Any) -> str:
        from venomorm.connection import Expression

        return str(value) if isinstance(value, Expression) else this.placeholder

    def parameterize(this, values: list[Any]) -> str:
        return ", ".join(this.parameter(value) for value in values)

    def placeholders(this, sql: str) -> str:
        """Rewrite `?` for drivers that use another style. The base grammar keeps `?`."""
        return sql

    def quoteString(this, value: str) -> str:
        """A string literal for SQL text. Only for literals the grammar must inline (JSON paths, toRawSql)."""
        return "'" + str(value).replace("'", "''") + "'"

    def prepareBindings(this, bindings: list[Any]) -> list[Any]:
        prepared = []
        for value in bindings:
            if isinstance(value, bool):
                prepared.append(this.booleanBinding(value))
            elif isinstance(value, (datetime.datetime, datetime.date)):
                prepared.append(value.isoformat(sep=" ") if isinstance(value, datetime.datetime) else value.isoformat())
            elif isinstance(value, datetime.time):
                prepared.append(value.isoformat())
            elif isinstance(value, decimal.Decimal):
                prepared.append(str(value))
            elif isinstance(value, (dict, list)):
                prepared.append(json.dumps(value))
            else:
                prepared.append(value)
        return prepared

    def booleanBinding(this, value: bool) -> Any:
        return 1 if value else 0

    # JSON paths -------------------------------------------------------------

    def splitJsonSelector(this, selector: str) -> tuple[str, list[tuple[str, Any]]]:
        """`meta->tags[0]->name` becomes the field `meta` and the tokens key tags, index 0, key name."""
        parts = selector.split("->")
        tokens: list[tuple[str, Any]] = []
        for segment in parts[1:]:
            segment = segment.strip()
            match = _SEGMENT.match(segment)
            name, indexes = (match.group(1), match.group(2)) if match else (segment, "")
            if name:
                tokens.append(("key", name.strip("'\"")))
            for index in _INDEXES.findall(indexes):
                tokens.append(("index", int(index)))
        return parts[0].strip(), tokens

    def jsonPathLiteral(this, tokens: list[tuple[str, Any]]) -> str:
        path = "$"
        for kind, value in tokens:
            if kind == "index":
                path += f"[{value}]"
            else:
                path += '."' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
        return this.quoteString(path)

    def wrapJsonFieldAndPath(this, selector: str) -> tuple[str, str]:
        """The wrapped field and its quoted `$."a"."b"` path, or an empty path for a bare column."""
        field, tokens = this.splitJsonSelector(selector)
        return this.wrap(field), (this.jsonPathLiteral(tokens) if tokens else "")

    def wrapJsonSelector(this, selector: str) -> str:
        field, path = this.wrapJsonFieldAndPath(selector)
        return f"json_extract({field}, {path})" if path else field

    def wrapJsonBooleanSelector(this, selector: str) -> str:
        return this.wrapJsonSelector(selector)

    def jsonBooleanValue(this, value: bool) -> str:
        return "true" if value else "false"

    def jsonFunctionArguments(this, selector: str) -> str:
        field, path = this.wrapJsonFieldAndPath(selector)
        return f"{field}, {path}" if path else field

    # Select ---------------------------------------------------------------

    def compileSelect(this, query: "Builder") -> str:
        if query.unions:
            return this.compileUnions(query)
        originalColumns = query.columns
        if not query.columns:
            query.columns = ["*"]
        pieces = []
        for attribute, method in this.selectComponents:
            value = getattr(query, attribute)
            if value is None or value == [] or value == {} or (value is False and attribute != "lock"):
                continue
            compiled = getattr(this, method)(query, value)
            if compiled:
                pieces.append(compiled)
        query.columns = originalColumns
        return " ".join(pieces)

    def compileUnions(this, query: "Builder") -> str:
        unions = query.unions
        query.unions = []
        sql = this.wrapUnion(this.compileSelect(query))
        query.unions = unions
        for union in unions:
            keyword = " union all " if union["all"] else " union "
            sql += keyword + this.wrapUnion(union["query"].toSql())
        orders = this.compileOrders(query, query.unionOrders) if query.unionOrders else ""
        if orders:
            sql += " " + orders
        if query.unionLimit is not None:
            sql += " " + this.compileLimit(query, query.unionLimit)
        if query.unionOffset is not None:
            sql += " " + this.compileOffset(query, query.unionOffset)
        return sql

    def wrapUnion(this, sql: str) -> str:
        return f"({sql})"

    def compileAggregate(this, query: "Builder", aggregate: dict) -> str:
        column = this.columnize(aggregate["columns"])
        if query.isDistinct and column != "*":
            column = "distinct " + column
        return f"select {aggregate['function']}({column}) as aggregate"

    def compileColumns(this, query: "Builder", columns: list) -> str:
        if query.aggregate:
            return ""
        select = "select distinct " if query.isDistinct else "select "
        return select + this.columnize(columns)

    def compileFrom(this, query: "Builder", table: Any) -> str:
        return "from " + this.wrapTable(table)

    def compileJoins(this, query: "Builder", joins: list) -> str:
        parts = []
        for join in joins:
            table = this.wrapTable(join.table)
            if getattr(join, "lateral", False):
                parts.append(this.compileJoinLateral(join, table))
                continue
            conditions = this.compileWheres(join, join.wheres, prefix="on")
            parts.append(f"{join.type} join {table} {conditions}".strip())
        return " ".join(parts)

    def compileJoinLateral(this, join: Any, table: str) -> str:
        raise QueryException("This database engine does not support lateral joins.")

    def compileWheres(this, query: "Builder", wheres: list, prefix: str = "where") -> str:
        if not wheres:
            return ""
        clauses = []
        for index, where in enumerate(wheres):
            this.checkOperator(where)
            compiled = getattr(this, "where" + where["type"])(query, where)
            boolean = "" if index == 0 else where["boolean"] + " "
            clauses.append(boolean + compiled)
        return f"{prefix} " + " ".join(clauses)

    def whereBasic(this, query, where) -> str:
        return f"{this.wrap(where['column'])} {where['operator']} {this.parameter(where['value'])}"

    def whereColumn(this, query, where) -> str:
        return f"{this.wrap(where['first'])} {where['operator']} {this.wrap(where['second'])}"

    def whereIn(this, query, where) -> str:
        if not where["values"]:
            return "0 = 1"
        return f"{this.wrap(where['column'])} in ({this.parameterize(where['values'])})"

    def whereNotIn(this, query, where) -> str:
        if not where["values"]:
            return "1 = 1"
        return f"{this.wrap(where['column'])} not in ({this.parameterize(where['values'])})"

    def whereInRaw(this, query, where) -> str:
        if not where["values"]:
            return "0 = 1"
        return f"{this.wrap(where['column'])} in ({', '.join(str(int(value)) for value in where['values'])})"

    def whereNotInRaw(this, query, where) -> str:
        if not where["values"]:
            return "1 = 1"
        return f"{this.wrap(where['column'])} not in ({', '.join(str(int(value)) for value in where['values'])})"

    def whereInSub(this, query, where) -> str:
        return f"{this.wrap(where['column'])} in ({where['query'].toSql()})"

    def whereNotInSub(this, query, where) -> str:
        return f"{this.wrap(where['column'])} not in ({where['query'].toSql()})"

    def whereNull(this, query, where) -> str:
        return f"{this.wrap(where['column'])} is null"

    def whereNotNull(this, query, where) -> str:
        return f"{this.wrap(where['column'])} is not null"

    def whereBetween(this, query, where) -> str:
        keyword = "not between" if where["not"] else "between"
        return f"{this.wrap(where['column'])} {keyword} {this.placeholder} and {this.placeholder}"

    def whereBetweenColumns(this, query, where) -> str:
        keyword = "not between" if where["not"] else "between"
        low, high = where["values"]
        return f"{this.wrap(where['column'])} {keyword} {this.wrap(low)} and {this.wrap(high)}"

    def whereValueBetween(this, query, where) -> str:
        keyword = "not between" if where["not"] else "between"
        low, high = where["columns"]
        return f"{this.parameter(where['value'])} {keyword} {this.wrap(low)} and {this.wrap(high)}"

    def whereNested(this, query, where) -> str:
        inner = this.compileWheres(where["query"], where["query"].wheres, prefix="")
        return ("not " if where.get("not") else "") + f"({inner.strip()})"

    def whereExists(this, query, where) -> str:
        return f"exists ({where['query'].toSql()})"

    def whereNotExists(this, query, where) -> str:
        return f"not exists ({where['query'].toSql()})"

    def whereRaw(this, query, where) -> str:
        return where["sql"]

    def whereLike(this, query, where) -> str:
        keyword = "not like" if where.get("not") else "like"
        return f"{this.wrap(where['column'])} {keyword} {this.parameter(where['value'])}"

    def likeBinding(this, value: Any, caseSensitive: bool) -> Any:
        """The bound value of whereLike. SQLite rewrites it into a GLOB pattern for case sensitive matching."""
        return value

    # Dates: the builder stores the date part and the grammar picks the function.

    def whereDate(this, query, where) -> str:
        return f"date({this.wrap(where['column'])}) {where['operator']} {this.parameter(where.get('value'))}"

    def whereTime(this, query, where) -> str:
        return f"time({this.wrap(where['column'])}) {where['operator']} {this.parameter(where.get('value'))}"

    def whereDay(this, query, where) -> str:
        return f"day({this.wrap(where['column'])}) {where['operator']} {this.parameter(where.get('value'))}"

    def whereMonth(this, query, where) -> str:
        return f"month({this.wrap(where['column'])}) {where['operator']} {this.parameter(where.get('value'))}"

    def whereYear(this, query, where) -> str:
        return f"year({this.wrap(where['column'])}) {where['operator']} {this.parameter(where.get('value'))}"

    # JSON

    def whereJsonBoolean(this, query, where) -> str:
        return f"{this.wrapJsonBooleanSelector(where['column'])} {where['operator']} {this.jsonBooleanValue(where['value'])}"

    def whereJsonContains(this, query, where) -> str:
        """SQLite has no json_contains, so each wanted value must appear in json_each of the target."""
        field, path = this.wrapJsonFieldAndPath(where["column"])
        source = f"json_each({field}, {path})" if path else f"json_each({field})"
        wanted = where["value"] if isinstance(where["value"], list) else [where["value"]]
        checks = [f"exists (select 1 from {source} where json_each.value is {this.placeholder})" for _ in wanted]
        clause = " and ".join(checks) if checks else "1 = 1"
        if len(checks) > 1:
            clause = f"({clause})"
        return f"not {clause}" if where.get("not") else clause

    def jsonContainsBindings(this, value: Any) -> list[Any]:
        if isinstance(value, dict):
            raise QueryException("whereJsonContains with an object is not supported on SQLite; pass a value or a list.")
        return list(value) if isinstance(value, list) else [value]

    def whereJsonContainsKey(this, query, where) -> str:
        field, path = this.wrapJsonFieldAndPath(where["column"])
        clause = f"json_type({field}, {path}) is not null"
        return f"not {clause}" if where.get("not") else clause

    def whereJsonLength(this, query, where) -> str:
        return f"json_array_length({this.jsonFunctionArguments(where['column'])}) {where['operator']} {this.parameter(where['value'])}"

    # Full text

    def whereFulltext(this, query, where) -> str:
        """No full text index here: each column is matched with LIKE on the whole search text."""
        checks = [f"{this.wrap(column)} like {this.placeholder}" for column in where["columns"]]
        return "(" + " or ".join(checks) + ")"

    def fullTextBindings(this, value: str, columns: list[str], options: dict) -> list[Any]:
        return [f"%{value}%" for _ in columns]

    # Grouping, having, ordering ----------------------------------------------

    def compileGroups(this, query, groups: list) -> str:
        return "group by " + this.columnize(groups)

    def checkOperator(this, clause: dict) -> None:
        """An operator is written into the SQL as it is, not bound, so it must be one the builder
        knows. where('price', request.input('op'), 5) would otherwise be a way in for SQL."""
        from venomorm.query.builder import OPERATORS

        operator = clause.get("operator")
        if operator is not None and str(operator).lower() not in OPERATORS:
            raise QueryException(f"[{operator}] is not a SQL operator the query builder accepts.")

    def compileHavings(this, query, havings: list) -> str:
        clauses = []
        for index, having in enumerate(havings):
            this.checkOperator(having)
            boolean = "" if index == 0 else having["boolean"] + " "
            clauses.append(boolean + this.compileHaving(having))
        return "having " + " ".join(clauses)

    def compileHaving(this, having: dict) -> str:
        kind = having["type"]
        if kind == "Raw":
            return having["sql"]
        if kind == "Between":
            keyword = "not between" if having.get("not") else "between"
            return f"{this.wrap(having['column'])} {keyword} {this.placeholder} and {this.placeholder}"
        if kind == "Null":
            return f"{this.wrap(having['column'])} is null"
        if kind == "NotNull":
            return f"{this.wrap(having['column'])} is not null"
        return f"{this.wrap(having['column'])} {having['operator']} {this.parameter(having['value'])}"

    def compileOrders(this, query, orders: list) -> str:
        if not orders:
            return ""
        parts = []
        for order in orders:
            if order.get("type") == "Raw":
                parts.append(order["sql"])
            else:
                parts.append(f"{this.wrap(order['column'])} {order['direction']}")
        return "order by " + ", ".join(parts)

    def compileRandom(this, seed: Any = None) -> str:
        return "random()"

    def compileLimit(this, query, limit: int) -> str:
        return f"limit {int(limit)}"

    def compileOffset(this, query, offset: int) -> str:
        return f"offset {int(offset)}"

    def compileLock(this, query, lock: Any) -> str:
        return ""

    def compileExists(this, query: "Builder") -> str:
        return f"select exists({this.compileSelect(query)}) as {this.wrapValue('exists')}"

    def compileExplain(this, sql: str) -> str:
        return "explain " + sql

    def markedForInlining(this, sql: str) -> str:
        """The SQL with every placeholder written as `this.placeholder`, ready for toRawSql."""
        return this.placeholders(sql)

    def existsColumn(this, sql: str) -> str:
        """A selected column that says whether a subquery finds any row (withExists)."""
        return f"exists({sql})"

    # Writes ---------------------------------------------------------------

    def compileInsert(this, query: "Builder", values: list[dict[str, Any]]) -> str:
        table = this.wrapTable(query.fromTable)
        if not values:
            return f"insert into {table} default values"
        columns = this.columnize(list(values[0].keys()))
        rows = ", ".join("(" + this.parameterize(list(row.values())) + ")" for row in values)
        return f"insert into {table} ({columns}) values {rows}"

    def compileInsertGetId(this, query: "Builder", values: dict[str, Any], sequence: str | None) -> str:
        return this.compileInsert(query, [values])

    def compileInsertOrIgnore(this, query: "Builder", values: list[dict[str, Any]]) -> str:
        return this.compileInsert(query, values).replace("insert into", "insert or ignore into", 1)

    def compileInsertUsing(this, query: "Builder", columns: list[str], sql: str) -> str:
        return f"insert into {this.wrapTable(query.fromTable)} ({this.columnize(columns)}) {sql}"

    def compileInsertOrIgnoreUsing(this, query: "Builder", columns: list[str], sql: str) -> str:
        return this.compileInsertUsing(query, columns, sql).replace("insert into", "insert or ignore into", 1)

    def compileUpdateColumns(this, query: "Builder", values: dict[str, Any]) -> tuple[str, list[Any]]:
        """The SET list and its bindings, in the same order. JSON paths on one column share one json_set call."""
        from venomorm.connection import Expression

        assignments: list[Any] = []
        jsonPaths: dict[str, list[tuple[list, Any]]] = {}
        for column, value in values.items():
            if isinstance(column, str) and "->" in column:
                field, tokens = this.splitJsonSelector(column)
                if field not in jsonPaths:
                    jsonPaths[field] = []
                    assignments.append(("json", field))
                jsonPaths[field].append((tokens, value))
            else:
                assignments.append(("plain", column, value))
        pieces: list[str] = []
        bindings: list[Any] = []
        for assignment in assignments:
            if assignment[0] == "plain":
                _, column, value = assignment
                pieces.append(f"{this.wrap(column)} = {this.parameter(value)}")
                if not isinstance(value, Expression):
                    bindings.append(value)
            else:
                field = assignment[1]
                sql, fieldBindings = this.compileJsonUpdateColumn(field, jsonPaths[field])
                pieces.append(f"{this.wrap(field)} = {sql}")
                bindings += fieldBindings
        return ", ".join(pieces), bindings

    def compileJsonUpdateColumn(this, field: str, paths: list[tuple[list, Any]]) -> tuple[str, list[Any]]:
        arguments: list[str] = []
        bindings: list[Any] = []
        for tokens, value in paths:
            sql, valueBindings = this.jsonUpdateValue(value)
            arguments += [this.jsonPathLiteral(tokens), sql]
            bindings += valueBindings
        return f"json_set(ifnull({this.wrap(field)}, json('{{}}')), {', '.join(arguments)})", bindings

    def jsonUpdateValue(this, value: Any) -> tuple[str, list[Any]]:
        from venomorm.connection import Expression

        if isinstance(value, Expression):
            return str(value), []
        if isinstance(value, bool):
            return f"json('{'true' if value else 'false'}')", []
        if isinstance(value, (dict, list)):
            return f"json({this.placeholder})", [json.dumps(value)]
        return this.placeholder, [value]

    def compileUpdate(this, query: "Builder", values: dict[str, Any]) -> str:
        return this.compileUpdateWithBindings(query, values)[0]

    def compileUpdateWithBindings(this, query: "Builder", values: dict[str, Any]) -> tuple[str, list[Any]]:
        """The update statement and every binding it needs: the SET values, then the joins, then the wheres."""
        columns, bindings = this.compileUpdateColumns(query, values)
        table = this.wrapTable(query.fromTable)
        if query.joins:
            sql = this.compileUpdateWithJoins(query, table, columns)
        else:
            sql = f"update {table} set {columns} {this.compileWheres(query, query.wheres)}".strip()
        return sql, bindings + query.bindings["join"] + query.bindings["where"]

    def compileUpdateWithJoins(this, query: "Builder", table: str, columns: str) -> str:
        return f"update {table} set {columns} where {this.rowIdentifier()} in ({this.compileJoinedRowIds(query)})"

    def rowIdentifier(this) -> str:
        return this.wrapValue("rowid")

    def compileJoinedRowIds(this, query: "Builder") -> str:
        """SQLite and PostgreSQL cannot join in UPDATE or DELETE, so they target the joined rows by their row id."""
        alias = _tableAlias(query.fromTable) or str(query.fromTable)
        selected = f"{this.wrapTable(alias)}.{this.rowIdentifier()}"
        joins = this.compileJoins(query, query.joins)
        wheres = this.compileWheres(query, query.wheres)
        return " ".join(part for part in (f"select {selected} from {this.wrapTable(query.fromTable)}", joins, wheres) if part)

    def compileUpdateFrom(this, query: "Builder", values: dict[str, Any]) -> tuple[str, list[Any]]:
        raise QueryException("This database engine does not support the updateFrom method.")

    def compileDelete(this, query: "Builder") -> str:
        table = this.wrapTable(query.fromTable)
        if query.joins:
            return this.compileDeleteWithJoins(query, table)
        wheres = this.compileWheres(query, query.wheres)
        return f"delete from {table} {wheres}".strip()

    def compileDeleteWithJoins(this, query: "Builder", table: str) -> str:
        return f"delete from {table} where {this.rowIdentifier()} in ({this.compileJoinedRowIds(query)})"

    def compileTruncate(this, query: "Builder") -> list[str]:
        return [f"truncate table {this.wrapTable(query.fromTable)}"]

    def compileUpsert(this, query: "Builder", values: list[dict], uniqueBy: list[str], update: list[str]) -> str:
        sql = this.compileInsert(query, values)
        conflict = this.columnize(uniqueBy)
        assignments = ", ".join(f"{this.wrap(column)} = excluded.{this.wrap(column)}" for column in update)
        return f"{sql} on conflict ({conflict}) do update set {assignments}"

    # Raw SQL for debugging ----------------------------------------------------

    def substituteBindingsIntoRawSql(this, sql: str, bindings: list[Any]) -> str:
        """Put each binding where its placeholder is, skipping anything inside quotes, so a `?`
        in a string literal is left alone. Strings are quoted and escaped for this database."""
        sql = this.markedForInlining(sql)
        marker = this.placeholder
        values = [this.escapeLiteral(value) for value in this.prepareBindings(list(bindings))]
        output: list[str] = []
        index = 0
        nextValue = 0
        quote: str | None = None
        while index < len(sql):
            character = sql[index]
            if quote is not None:
                output.append(character)
                if character == "\\" and quote == "'" and this.backslashEscapes() and index + 1 < len(sql):
                    output.append(sql[index + 1])
                    index += 2
                    continue
                if character == quote:
                    if index + 1 < len(sql) and sql[index + 1] == quote:
                        output.append(quote)
                        index += 2
                        continue
                    quote = None
                index += 1
                continue
            if character in ("'", '"', "`"):
                quote = character
                output.append(character)
                index += 1
                continue
            if sql.startswith(marker, index) and nextValue < len(values):
                output.append(values[nextValue])
                nextValue += 1
                index += len(marker)
                continue
            output.append(character)
            index += 1
        return "".join(output)

    def backslashEscapes(this) -> bool:
        return False

    def escapeLiteral(this, value: Any) -> str:
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return repr(value)
        if isinstance(value, (bytes, bytearray, memoryview)):
            return "x'" + bytes(value).hex() + "'"
        return this.quoteString(str(value))


class SQLiteGrammar(Grammar):
    def wrapUnion(this, sql: str) -> str:
        """SQLite takes no parentheses around the queries of a union."""
        return f"select * from ({sql})"

    def compileTruncate(this, query: "Builder") -> list[str]:
        table = this.wrapTable(query.fromTable)
        return [f"delete from sqlite_sequence where name = {this.placeholder}", f"delete from {table}"]

    def compileExplain(this, sql: str) -> str:
        return "explain query plan " + sql

    def _strftime(this, format: str, where: dict) -> str:
        return f"strftime('{format}', {this.wrap(where['column'])}) {where['operator']} cast({this.parameter(where.get('value'))} as text)"

    def whereDate(this, query, where) -> str:
        return this._strftime("%Y-%m-%d", where)

    def whereTime(this, query, where) -> str:
        return this._strftime("%H:%M:%S", where)

    def whereDay(this, query, where) -> str:
        return this._strftime("%d", where)

    def whereMonth(this, query, where) -> str:
        return this._strftime("%m", where)

    def whereYear(this, query, where) -> str:
        return this._strftime("%Y", where)

    def whereLike(this, query, where) -> str:
        """SQLite's LIKE ignores ASCII case, so a case sensitive match uses GLOB with a converted pattern."""
        if not where.get("caseSensitive"):
            return super().whereLike(query, where)
        keyword = "not glob" if where.get("not") else "glob"
        return f"{this.wrap(where['column'])} {keyword} {this.parameter(where['value'])}"

    def likeBinding(this, value: Any, caseSensitive: bool) -> Any:
        if not caseSensitive or not isinstance(value, str):
            return value
        converted = {"*": "[*]", "?": "[?]", "[": "[[]", "%": "*", "_": "?"}
        return "".join(converted.get(character, character) for character in value)


class MySQLGrammar(Grammar):
    quoteCharacter = "`"
    placeholder = "%s"

    def placeholders(this, sql: str) -> str:
        return sql.replace("?", "%s")

    def quoteString(this, value: str) -> str:
        return "'" + str(value).replace("\\", "\\\\").replace("'", "''") + "'"

    def backslashEscapes(this) -> bool:
        return True

    def wrapJsonSelector(this, selector: str) -> str:
        field, path = this.wrapJsonFieldAndPath(selector)
        return f"json_unquote(json_extract({field}, {path}))" if path else field

    def wrapJsonBooleanSelector(this, selector: str) -> str:
        field, path = this.wrapJsonFieldAndPath(selector)
        return f"json_extract({field}, {path})" if path else field

    def whereJsonContains(this, query, where) -> str:
        field, path = this.wrapJsonFieldAndPath(where["column"])
        arguments = f"{field}, {this.placeholder}" + (f", {path}" if path else "")
        clause = f"json_contains({arguments})"
        return f"not {clause}" if where.get("not") else clause

    def jsonContainsBindings(this, value: Any) -> list[Any]:
        return [json.dumps(value)]

    def whereJsonContainsKey(this, query, where) -> str:
        field, path = this.wrapJsonFieldAndPath(where["column"])
        clause = f"ifnull(json_contains_path({field}, 'one', {path}), 0)"
        return f"not {clause}" if where.get("not") else clause

    def whereJsonLength(this, query, where) -> str:
        return f"json_length({this.jsonFunctionArguments(where['column'])}) {where['operator']} {this.parameter(where['value'])}"

    def whereLike(this, query, where) -> str:
        keyword = "not like" if where.get("not") else "like"
        if where.get("caseSensitive"):
            keyword += " binary"
        return f"{this.wrap(where['column'])} {keyword} {this.parameter(where['value'])}"

    def whereFulltext(this, query, where) -> str:
        options = where.get("options") or {}
        mode = " in boolean mode" if options.get("mode") == "boolean" else " in natural language mode"
        expanded = " with query expansion" if options.get("expanded") and options.get("mode") != "boolean" else ""
        return f"match ({this.columnize(where['columns'])}) against ({this.placeholder}{mode}{expanded})"

    def fullTextBindings(this, value: str, columns: list[str], options: dict) -> list[Any]:
        return [value]

    def compileRandom(this, seed: Any = None) -> str:
        return f"rand({int(seed)})" if seed is not None and seed != "" else "rand()"

    def compileJoinLateral(this, join: Any, table: str) -> str:
        return f"{join.type} join lateral {table} on true"

    def compileInsertOrIgnore(this, query: "Builder", values: list[dict[str, Any]]) -> str:
        return this.compileInsert(query, values).replace("insert into", "insert ignore into", 1)

    def compileInsertOrIgnoreUsing(this, query: "Builder", columns: list[str], sql: str) -> str:
        return this.compileInsertUsing(query, columns, sql).replace("insert into", "insert ignore into", 1)

    def compileJsonUpdateColumn(this, field: str, paths: list[tuple[list, Any]]) -> tuple[str, list[Any]]:
        arguments: list[str] = []
        bindings: list[Any] = []
        for tokens, value in paths:
            sql, valueBindings = this.jsonUpdateValue(value)
            arguments += [this.jsonPathLiteral(tokens), sql]
            bindings += valueBindings
        return f"json_set(ifnull({this.wrap(field)}, json_object()), {', '.join(arguments)})", bindings

    def jsonUpdateValue(this, value: Any) -> tuple[str, list[Any]]:
        from venomorm.connection import Expression

        if isinstance(value, Expression):
            return str(value), []
        if isinstance(value, bool):
            return ("true" if value else "false"), []
        if isinstance(value, (dict, list)):
            return f"cast({this.placeholder} as json)", [json.dumps(value)]
        return this.placeholder, [value]

    def compileUpdateWithJoins(this, query: "Builder", table: str, columns: str) -> str:
        joins = this.compileJoins(query, query.joins)
        wheres = this.compileWheres(query, query.wheres)
        return f"update {table} {joins} set {columns} {wheres}".strip()

    def compileDeleteWithJoins(this, query: "Builder", table: str) -> str:
        alias = _tableAlias(query.fromTable)
        target = this.wrapTable(alias) if alias else table
        joins = this.compileJoins(query, query.joins)
        wheres = this.compileWheres(query, query.wheres)
        return f"delete {target} from {table} {joins} {wheres}".strip()

    def compileUpsert(this, query: "Builder", values: list[dict], uniqueBy: list[str], update: list[str]) -> str:
        sql = this.compileInsert(query, values)
        assignments = ", ".join(f"{this.wrap(column)} = values({this.wrap(column)})" for column in update)
        return f"{sql} on duplicate key update {assignments}"

    def compileLock(this, query, lock: Any) -> str:
        if lock is True:
            return "for update"
        if lock is False:
            return "lock in share mode"
        return str(lock)


class PostgresGrammar(Grammar):
    supportsReturning = True
    placeholder = "%s"

    def placeholders(this, sql: str) -> str:
        return sql.replace("?", "%s")

    def booleanBinding(this, value: bool) -> Any:
        return value

    def escapeLiteral(this, value: Any) -> str:
        if isinstance(value, (bytes, bytearray, memoryview)):
            return "'\\x" + bytes(value).hex() + "'::bytea"
        return super().escapeLiteral(value)

    # JSON: `->` keeps JSON, `->>` gives text, and integer segments index arrays.

    def _jsonPathAttributes(this, tokens: list[tuple[str, Any]]) -> list[str]:
        return [str(value) if kind == "index" else this.quoteString(value) for kind, value in tokens]

    def wrapJsonSelector(this, selector: str) -> str:
        field, tokens = this.splitJsonSelector(selector)
        wrappedField = this.wrap(field)
        if not tokens:
            return wrappedField
        attributes = this._jsonPathAttributes(tokens)
        last = attributes.pop()
        if attributes:
            return f"{wrappedField}->{'->'.join(attributes)}->>{last}"
        return f"{wrappedField}->>{last}"

    def wrapJsonArrow(this, selector: str) -> str:
        """The selector with `->` all the way, so the result stays JSON."""
        field, tokens = this.splitJsonSelector(selector)
        wrappedField = this.wrap(field)
        if not tokens:
            return wrappedField
        return wrappedField + "".join("->" + attribute for attribute in this._jsonPathAttributes(tokens))

    def wrapJsonBooleanSelector(this, selector: str) -> str:
        return f"({this.wrapJsonArrow(selector)})::jsonb"

    def jsonBooleanValue(this, value: bool) -> str:
        return f"'{'true' if value else 'false'}'::jsonb"

    def whereJsonContains(this, query, where) -> str:
        clause = f"({this.wrapJsonArrow(where['column'])})::jsonb @> {this.placeholder}::jsonb"
        return f"not {clause}" if where.get("not") else clause

    def jsonContainsBindings(this, value: Any) -> list[Any]:
        return [json.dumps(value)]

    def whereJsonContainsKey(this, query, where) -> str:
        """jsonb_exists is the function behind the `?` operator, which the placeholder rewrite would break."""
        field, tokens = this.splitJsonSelector(where["column"])
        if not tokens:
            raise QueryException("whereJsonContainsKey needs a path, such as 'options->language'.")
        parent = this.wrap(field) + "".join("->" + attribute for attribute in this._jsonPathAttributes(tokens[:-1]))
        kind, last = tokens[-1]
        if kind == "index":
            clause = (f"case when jsonb_typeof(({parent})::jsonb) = 'array' "
                      f"then jsonb_array_length(({parent})::jsonb) > {int(last)} else false end")
        else:
            clause = f"coalesce(jsonb_exists(({parent})::jsonb, {this.quoteString(last)}), false)"
        return f"not {clause}" if where.get("not") else clause

    def whereJsonLength(this, query, where) -> str:
        return f"jsonb_array_length(({this.wrapJsonArrow(where['column'])})::jsonb) {where['operator']} {this.parameter(where['value'])}"

    def compileJsonUpdateColumn(this, field: str, paths: list[tuple[list, Any]]) -> tuple[str, list[Any]]:
        from venomorm.connection import Expression

        sql = f"coalesce({this.wrap(field)}::jsonb, '{{}}'::jsonb)"
        bindings: list[Any] = []
        for tokens, value in paths:
            path = "{" + ",".join(str(item) if kind == "index" else '"' + str(item).replace('"', '\\"') + '"' for kind, item in tokens) + "}"
            if isinstance(value, Expression):
                newValue = str(value)
            else:
                newValue = f"{this.placeholder}::jsonb"
                bindings.append(json.dumps(value))
            sql = f"jsonb_set({sql}, {this.quoteString(path)}, {newValue})"
        return sql, bindings

    # Dates

    def _dateColumn(this, where: dict) -> str:
        wrapped = this.wrap(where["column"])
        return f"({wrapped})" if "->" in str(where["column"]) else wrapped

    def whereDate(this, query, where) -> str:
        return f"{this._dateColumn(where)}::date {where['operator']} {this.parameter(where.get('value'))}"

    def whereTime(this, query, where) -> str:
        return f"{this._dateColumn(where)}::time {where['operator']} {this.parameter(where.get('value'))}"

    def _extract(this, part: str, where: dict) -> str:
        return f"extract({part} from {this.wrap(where['column'])}) {where['operator']} {this.parameter(where.get('value'))}"

    def whereDay(this, query, where) -> str:
        return this._extract("day", where)

    def whereMonth(this, query, where) -> str:
        return this._extract("month", where)

    def whereYear(this, query, where) -> str:
        return this._extract("year", where)

    def whereLike(this, query, where) -> str:
        keyword = "like" if where.get("caseSensitive") else "ilike"
        if where.get("not"):
            keyword = "not " + keyword
        return f"{this.wrap(where['column'])}::text {keyword} {this.parameter(where['value'])}"

    def whereFulltext(this, query, where) -> str:
        options = where.get("options") or {}
        language = str(options.get("language", "english"))
        if not _LANGUAGE.match(language):
            raise QueryException(f"Invalid full text search language [{language}].")
        mode = {"phrase": "phraseto_tsquery", "websearch": "websearch_to_tsquery"}.get(options.get("mode"), "plainto_tsquery")
        vectors = " || ".join(f"to_tsvector('{language}', {this.wrap(column)})" for column in where["columns"])
        return f"({vectors}) @@ {mode}('{language}', {this.placeholder})"

    def fullTextBindings(this, value: str, columns: list[str], options: dict) -> list[Any]:
        return [value]

    def compileJoinLateral(this, join: Any, table: str) -> str:
        return f"{join.type} join lateral {table} on true"

    def rowIdentifier(this) -> str:
        return this.wrapValue("ctid")

    def compileUpdateFrom(this, query: "Builder", values: dict[str, Any]) -> tuple[str, list[Any]]:
        """PostgreSQL's UPDATE ... FROM: the joined tables go in FROM and their ON conditions join the WHERE."""
        columns, bindings = this.compileUpdateColumns(query, values)
        table = this.wrapTable(query.fromTable)
        froms = ", ".join(this.wrapTable(join.table) for join in query.joins)
        conditions = []
        for join in query.joins:
            compiled = this.compileWheres(join, join.wheres, prefix="").strip()
            if compiled:
                conditions.append(compiled if len(join.wheres) == 1 else f"({compiled})")
        baseWheres = this.compileWheres(query, query.wheres, prefix="").strip()
        if baseWheres:
            conditions.append(baseWheres if len(query.wheres) == 1 or not conditions else f"({baseWheres})")
        sql = f"update {table} set {columns}"
        if froms:
            sql += f" from {froms}"
        if conditions:
            sql += " where " + " and ".join(conditions)
        return sql, bindings + query.bindings["join"] + query.bindings["where"]

    def compileInsertGetId(this, query: "Builder", values: dict[str, Any], sequence: str | None) -> str:
        return f"{this.compileInsert(query, [values])} returning {this.wrap(sequence or 'id')}"

    def compileInsertOrIgnore(this, query: "Builder", values: list[dict[str, Any]]) -> str:
        return f"{this.compileInsert(query, values)} on conflict do nothing"

    def compileInsertOrIgnoreUsing(this, query: "Builder", columns: list[str], sql: str) -> str:
        return f"{this.compileInsertUsing(query, columns, sql)} on conflict do nothing"

    def compileTruncate(this, query: "Builder") -> list[str]:
        return [f"truncate {this.wrapTable(query.fromTable)} restart identity cascade"]

    def compileLock(this, query, lock: Any) -> str:
        if lock is True:
            return "for update"
        if lock is False:
            return "for share"
        return str(lock)

    def whereBasic(this, query, where) -> str:
        operator = where["operator"]
        if operator.lower() == "like" and where.get("caseInsensitive"):
            operator = "ilike"
        return f"{this.wrap(where['column'])} {operator} {this.parameter(where['value'])}"


def _tableAlias(table: Any) -> str | None:
    """The name a table goes by in the query: its alias when it has one."""
    text = str(table)
    lowered = text.lower()
    if " as " in lowered:
        return text[lowered.index(" as ") + 4:].strip()
    return None
