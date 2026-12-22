"""SQLite table rebuilds: how change(), dropForeign(), dropPrimary(), a new primary key and a new
foreign key work on SQLite, whose ALTER TABLE only adds, renames and drops plain columns.

This follows Laravel 11 and the procedure in the SQLite documentation: create the new table, copy
the rows, drop the old table, rename the new one into place, then recreate its indexes and
triggers. The new table is written from the old CREATE TABLE text, segment by segment, so every
column keeps its exact definition (collation, checks, generated expressions) unless the migration
changes it. Foreign keys are off during the rebuild so dropping the old table never cascades.
"""

from __future__ import annotations

import re
from typing import Any

TABLE_CONSTRAINT_WORDS = ("constraint", "primary", "foreign", "unique", "check")


class ForeignKeysMustBeOff(RuntimeError):
    """A rebuild inside a transaction would run another table's ON DELETE action. The Migrator
    catches it and runs the migration again with foreign keys paused."""


def readRows(connection: Any, sql: str, bindings: list | tuple = ()) -> list[dict[str, Any]]:
    """Read the schema even under pretend(): a rebuild must know the table to say what it would do."""
    state = connection._state()
    wasPretending, wasLogging = state.pretending, connection.logging
    state.pretending, connection.logging = False, False
    try:
        return connection.select(sql, bindings)
    finally:
        state.pretending, connection.logging = wasPretending, wasLogging


# Reading CREATE TABLE ---------------------------------------------------------------------------

def splitTopLevel(text: str, separator: str = ",") -> list[str]:
    """Split on a separator that is outside parentheses and quotes."""
    parts: list[str] = []
    depth = 0
    quote: str | None = None
    current: list[str] = []
    index = 0
    while index < len(text):
        character = text[index]
        if quote:
            current.append(character)
            closing = "]" if quote == "[" else quote
            if character == closing:
                if closing != "]" and index + 1 < len(text) and text[index + 1] == closing:
                    current.append(text[index + 1])
                    index += 1
                else:
                    quote = None
        elif character in ("'", '"', "`", "["):
            quote = character
            current.append(character)
        elif character == "(":
            depth += 1
            current.append(character)
        elif character == ")":
            depth -= 1
            current.append(character)
        elif character == separator and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(character)
        index += 1
    if "".join(current).strip():
        parts.append("".join(current).strip())
    return parts


def matchingParenthesis(text: str, opening: int) -> int:
    depth = 0
    quote: str | None = None
    for index in range(opening, len(text)):
        character = text[index]
        if quote:
            if character == ("]" if quote == "[" else quote):
                quote = None
        elif character in ("'", '"', "`", "["):
            quote = character
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return index
    raise ValueError("Unbalanced parentheses in CREATE TABLE.")


def parseCreateTable(sql: str) -> tuple[list[str], str]:
    """The column and constraint segments of a CREATE TABLE, and what follows its parentheses
    (WITHOUT ROWID, STRICT)."""
    opening = sql.index("(")
    closing = matchingParenthesis(sql, opening)
    return splitTopLevel(sql[opening + 1:closing]), sql[closing + 1:].strip()


def readIdentifier(text: str) -> tuple[str, str]:
    """The first identifier of `text`, unquoted, and the rest of the text."""
    text = text.lstrip()
    if not text:
        return "", ""
    first = text[0]
    if first in ('"', "`", "["):
        closing = "]" if first == "[" else first
        index = 1
        name: list[str] = []
        while index < len(text):
            if text[index] == closing:
                if closing != "]" and index + 1 < len(text) and text[index + 1] == closing:
                    name.append(closing)
                    index += 2
                    continue
                return "".join(name), text[index + 1:]
            name.append(text[index])
            index += 1
        return "".join(name), ""
    match = re.match(r"[^\s(]+", text)
    return match.group(0), text[match.end():]


def segmentColumnName(segment: str) -> str | None:
    """The column a segment defines, or None for a table constraint."""
    stripped = segment.lstrip()
    if stripped[:1] not in ('"', "`", "["):
        word = re.match(r"[A-Za-z_]+", stripped)
        if word and word.group(0).lower() in TABLE_CONSTRAINT_WORDS:
            return None
    return readIdentifier(stripped)[0]


def constraintKind(segment: str) -> str:
    lowered = re.sub(r"^\s*constraint\s+(\"[^\"]*\"|`[^`]*`|\[[^\]]*\]|\S+)\s+", "", segment, flags=re.IGNORECASE).lower()
    for kind in ("primary", "foreign", "unique", "check"):
        if lowered.startswith(kind):
            return kind
    return "other"


def constraintName(segment: str) -> str | None:
    match = re.match(r"\s*constraint\s+", segment, flags=re.IGNORECASE)
    if not match:
        return None
    return readIdentifier(segment[match.end():])[0]


def constraintColumns(segment: str) -> list[str]:
    """The column list of a primary key, unique or foreign key constraint."""
    opening = segment.find("(")
    if opening < 0:
        return []
    closing = matchingParenthesis(segment, opening)
    return [readIdentifier(part)[0] for part in splitTopLevel(segment[opening + 1:closing])]


def mentionsColumn(segment: str, column: str) -> bool:
    return re.search(r"(?<![A-Za-z0-9_])[\"`\[]?" + re.escape(column) + r"[\"`\]]?(?![A-Za-z0-9_])", segment) is not None


def stripInlinePrimaryKey(segment: str) -> str:
    return re.sub(r"\s+primary\s+key(\s+(asc|desc))?(\s+autoincrement)?", "", segment, flags=re.IGNORECASE)


# The deferred steps ----------------------------------------------------------------------------

class DeferredStatements:
    """A compiled step whose SQL depends on the live table. The SchemaBuilder calls run()."""

    def statements(this, connection: Any) -> list[str]:
        raise NotImplementedError

    def run(this, connection: Any) -> None:
        for sql in this.statements(connection):
            connection.statement(sql)


class TableRebuild(DeferredStatements):
    def __init__(this, grammar: Any, table: str, addedColumns: list | None = None, changedColumns: list | None = None,
                 droppedColumns: list[str] | None = None, addedForeignKeys: list | None = None,
                 droppedForeignKeys: list[str] | None = None, dropPrimary: bool = False,
                 addedPrimary: list[str] | None = None, onlyWhenNeeded: bool = False) -> None:
        this.grammar = grammar
        this.table = table
        this.addedColumns = list(addedColumns or [])
        this.changedColumns = list(changedColumns or [])
        this.droppedColumns = list(droppedColumns or [])
        this.addedForeignKeys = list(addedForeignKeys or [])
        this.droppedForeignKeys = list(droppedForeignKeys or [])
        this.dropPrimary = dropPrimary
        this.addedPrimary = addedPrimary
        this.onlyWhenNeeded = onlyWhenNeeded

    def __repr__(this) -> str:
        return f"TableRebuild({this.table})"

    # What the table looks like now ------------------------------------------------------------

    def createSql(this, connection: Any) -> str:
        rows = readRows(connection, "select sql from sqlite_master where type = 'table' and name = ?", [this.table])
        if not rows or not rows[0]["sql"]:
            raise ValueError(f"Table [{this.table}] does not exist, so it cannot be changed.")
        return rows[0]["sql"]

    def constrainedColumns(this, connection: Any) -> set[str]:
        """Columns that a plain DROP COLUMN cannot remove: indexed, keyed or referenced."""
        wrapped = this.grammar.wrap(this.table)
        constrained: set[str] = set()
        for row in readRows(connection, f"pragma table_info({wrapped})"):
            if row["pk"]:
                constrained.add(row["name"])
        for row in readRows(connection, f"pragma foreign_key_list({wrapped})"):
            constrained.add(row["from"])
        for index in readRows(connection, f"pragma index_list({wrapped})"):
            for column in readRows(connection, f"pragma index_info({this.grammar.wrap(index['name'])})"):
                if column["name"]:
                    constrained.add(column["name"])
        segments, _ = parseCreateTable(this.createSql(connection))
        for segment in segments:
            if segmentColumnName(segment) is None:
                constrained.update(column for column in this.droppedColumns if mentionsColumn(segment, column))
        return constrained

    # The statements ----------------------------------------------------------------------------

    def statements(this, connection: Any) -> list[str]:
        if this.onlyWhenNeeded and not (set(this.droppedColumns) & this.constrainedColumns(connection)):
            table = this.grammar.wrapTable(this.table)
            return [f"alter table {table} drop column {this.grammar.wrap(column)}" for column in this.droppedColumns]
        grammar = this.grammar
        segments, suffix = parseCreateTable(this.createSql(connection))
        wrapped = grammar.wrap(this.table)
        oldColumns = readRows(connection, f"pragma table_xinfo({wrapped})")
        oldGenerated = {row["name"] for row in oldColumns if row.get("hidden") in (2, 3)}
        dropped = set(this.droppedColumns)
        changed = {column.name: column for column in this.changedColumns}
        droppedForeignKeys = set(this.droppedForeignKeys)
        columnSegments: list[str] = []
        constraintSegments: list[str] = []
        newColumnNames: list[str] = []
        newGenerated: set[str] = set()
        keptPrimary: list[str] = []
        modified = bool(this.addedColumns or this.addedForeignKeys or this.addedPrimary)

        for segment in segments:
            name = segmentColumnName(segment)
            if name is not None:
                if name in dropped:
                    modified = True
                    continue
                if name in changed:
                    column = changed.pop(name)
                    hadPrimary = re.search(r"\bprimary\s+key\b", segment, flags=re.IGNORECASE) is not None
                    segment = grammar.compileColumn(column)
                    if column.isGenerated():
                        newGenerated.add(name)
                    if hadPrimary and not column.isAutoIncrement and not this.dropPrimary:
                        keptPrimary.append(name)
                    modified = True
                elif name in oldGenerated:
                    newGenerated.add(name)
                if this.dropPrimary and re.search(r"\bprimary\s+key\b", segment, flags=re.IGNORECASE):
                    segment = stripInlinePrimaryKey(segment)
                    modified = True
                columnSegments.append(segment)
                newColumnNames.append(name)
                continue
            kind = constraintKind(segment)
            columns = constraintColumns(segment) if kind in ("primary", "unique", "foreign") else []
            if dropped and (set(columns) & dropped or (kind == "check" and any(mentionsColumn(segment, column) for column in dropped))):
                modified = True
                continue
            if kind == "primary" and (this.dropPrimary or columns == this.addedPrimary):
                modified = True
                continue
            if kind == "foreign" and droppedForeignKeys:
                name = constraintName(segment) or f"{this.table}_{'_'.join(columns)}_foreign"
                if name in droppedForeignKeys:
                    modified = True
                    continue
            constraintSegments.append(segment)

        if changed:
            raise ValueError(f"Table [{this.table}] has no column named [{next(iter(changed))}] to change.")
        if not modified:
            return []

        for column in this.addedColumns:
            columnSegments.append(grammar.compileColumn(column))
            newColumnNames.append(column.name)
            if column.isGenerated():
                newGenerated.add(column.name)
        if keptPrimary and keptPrimary != this.addedPrimary:
            constraintSegments.insert(0, f"primary key ({grammar.columnize(keptPrimary)})")
        if this.addedPrimary:
            constraintSegments.insert(0, f"primary key ({grammar.columnize(this.addedPrimary)})")
        for foreign in this.addedForeignKeys:
            constraintSegments.append(grammar.compileForeignInline(foreign))

        temporary = f"__temp__{this.table}"
        copied = [row["name"] for row in oldColumns
                  if row["name"] in newColumnNames and row["name"] not in newGenerated and row["name"] not in oldGenerated]
        statements = [
            f"drop table if exists {grammar.wrapTable(temporary)}",
            f"create table {grammar.wrapTable(temporary)} ({', '.join(columnSegments + constraintSegments)})"
            + (f" {suffix}" if suffix else ""),
        ]
        if copied:
            columnList = grammar.columnize(copied)
            statements.append(f"insert into {grammar.wrapTable(temporary)} ({columnList}) select {columnList} from {grammar.wrapTable(this.table)}")
        legacyAlterTable = int(readRows(connection, "pragma legacy_alter_table")[0].get("legacy_alter_table", 0) or 0)
        statements.append(f"drop table {grammar.wrapTable(this.table)}")
        # Views that read the table would fail the rename's schema check while it is missing
        statements.append("pragma legacy_alter_table = on")
        statements.append(f"alter table {grammar.wrapTable(temporary)} rename to {grammar.wrapTable(this.table)}")
        statements.append(f"pragma legacy_alter_table = {'on' if legacyAlterTable else 'off'}")
        statements.extend(this.indexesToRecreate(connection, dropped))
        statements.extend(row["sql"] for row in readRows(
            connection, "select sql from sqlite_master where type = 'trigger' and tbl_name = ? and sql is not null", [this.table]))
        return statements

    def indexesToRecreate(this, connection: Any, dropped: set[str]) -> list[str]:
        recreated = []
        for row in readRows(connection, "select name, sql from sqlite_master where type = 'index' and tbl_name = ? and sql is not null", [this.table]):
            columns = [column["name"] for column in readRows(connection, f"pragma index_info({this.grammar.wrap(row['name'])})")]
            if dropped & {column for column in columns if column}:
                continue
            recreated.append(row["sql"])
        return recreated

    # Running it safely -------------------------------------------------------------------------

    def run(this, connection: Any) -> None:
        statements = this.statements(connection)
        if not statements:
            return
        if connection._state().pretending or not any(sql.startswith("create table") for sql in statements):
            for sql in statements:
                connection.statement(sql)
            return
        foreignKeysWereOn = bool(connection.scalar("pragma foreign_keys"))
        switchedOff = False
        if foreignKeysWereOn:
            connection.statement("pragma foreign_keys = off")
            # The pragma does nothing inside a transaction, so read it back
            switchedOff = not bool(connection.scalar("pragma foreign_keys"))
            if not switchedOff:
                this.refuseCascadingChildren(connection)
                connection.statement("pragma defer_foreign_keys = on")

        def rebuild() -> None:
            for sql in statements:
                connection.statement(sql)
            if switchedOff:
                problems = connection.select("pragma foreign_key_check")
                if problems:
                    raise ValueError(
                        f"Rebuilding [{this.table}] would break {len(problems)} foreign key(s), "
                        f"first in [{problems[0].get('table')}]. Nothing was changed.")

        try:
            if connection.transactionLevel() == 0:
                connection.transaction(rebuild)
            else:
                rebuild()
        finally:
            if switchedOff:
                connection.statement("pragma foreign_keys = on")

    def refuseCascadingChildren(this, connection: Any) -> None:
        """Inside a transaction foreign keys cannot be switched off, and dropping the old table would
        run the ON DELETE actions of the tables that point at it. Refuse instead of losing rows."""
        for row in readRows(connection, "select name from sqlite_master where type = 'table' and name not like 'sqlite_%'"):
            for foreign in readRows(connection, f"pragma foreign_key_list({this.grammar.wrap(row['name'])})"):
                action = str(foreign.get("on_delete") or "NO ACTION").upper()
                if str(foreign["table"]).lower() == this.table.lower() and action != "NO ACTION":
                    raise ForeignKeysMustBeOff(
                        f"SQLite rebuilds [{this.table}] to make this change, and [{row['name']}] has ON DELETE "
                        f"{action} pointing at it. Inside a transaction foreign keys cannot be switched off, so "
                        f"the rebuild would run that action. Make the change outside a transaction (set "
                        f"withinTransaction = False on the migration, or wrap it in Schema.withoutForeignKeyConstraints "
                        f"outside any transaction).")


class IndexRename(DeferredStatements):
    """SQLite cannot rename an index: drop it and create it again under the new name."""

    def __init__(this, grammar: Any, fromName: str, toName: str) -> None:
        this.grammar = grammar
        this.fromName = fromName
        this.toName = toName

    def statements(this, connection: Any) -> list[str]:
        rows = readRows(connection, "select sql from sqlite_master where type = 'index' and name = ?", [this.fromName])
        if not rows or not rows[0]["sql"]:
            raise ValueError(f"There is no index named [{this.fromName}] to rename.")
        pattern = re.compile(r"^(\s*create\s+(?:unique\s+)?index\s+(?:if\s+not\s+exists\s+)?)(\"[^\"]*\"|`[^`]*`|\[[^\]]*\]|\S+)",
                             flags=re.IGNORECASE)
        renamed = pattern.sub(lambda match: match.group(1) + this.grammar.wrap(this.toName), rows[0]["sql"], count=1)
        return [f"drop index {this.grammar.wrap(this.fromName)}", renamed]
