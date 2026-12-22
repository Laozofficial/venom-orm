"""Turns a Blueprint into CREATE TABLE / ALTER TABLE statements for each database.

A compiled statement is usually a SQL string. On SQLite a few changes depend on the table as it
is when the migration runs (a table rebuild, renaming an index), so the grammar returns a deferred
step there instead: an object with statements(connection) and run(connection), which the
SchemaBuilder resolves against the live connection.
"""

from __future__ import annotations

from typing import Any

from venomorm.schema.blueprint import Blueprint, ColumnDefinition, ForeignKeyDefinition, IndexDefinition


class SchemaGrammar:
    quoteCharacter = '"'
    supportsDropColumn = True
    addColumnClause = "add column"      # SQL Server says just "add"
    modifiers = ("VirtualAs", "StoredAs", "Unsigned", "Nullable", "Default", "Increment", "Comment")

    # Wrapping ---------------------------------------------------------------------

    def wrap(this, value: str) -> str:
        if value == "*":
            return value
        quote = this.quoteCharacter
        return quote + value.replace(quote, quote + quote) + quote

    def wrapTable(this, table: str) -> str:
        return this.wrap(table)

    def columnize(this, columns: list[str]) -> str:
        return ", ".join(this.wrap(column) for column in columns)

    def literal(this, value: Any) -> str:
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "1" if value else "0"
        if isinstance(value, (int, float)):
            return str(value)
        return "'" + str(value).replace("'", "''") + "'"

    def quoteString(this, value: str) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    # Create ----------------------------------------------------------------------------

    def compileCreate(this, blueprint: Blueprint) -> list[Any]:
        definitions = [this.compileColumn(column) for column in blueprint.columns]
        definitions.extend(this.inlineKeys(blueprint))
        create = "create temporary table" if blueprint.isTemporary else "create table"
        statements: list[Any] = [f"{create} {this.wrapTable(blueprint.table)} ({', '.join(definitions)})" + this.tableOptions(blueprint)]
        statements.extend(this.compileIndexes(blueprint))
        statements.extend(this.compileComments(blueprint, blueprint.columns, includeTable=True))
        statements.extend(this.compileStartingValues(blueprint))
        return statements

    def tableOptions(this, blueprint: Blueprint) -> str:
        return ""

    def inlineKeys(this, blueprint: Blueprint) -> list[str]:
        """Keys that must live inside CREATE TABLE: primary keys and foreign keys."""
        parts = [f"primary key ({this.columnize(columns)})" for columns in blueprint.primaryKeys()]
        for foreign in blueprint.foreignKeys:
            parts.append(this.compileForeignInline(foreign))
        return parts

    def compileForeignInline(this, foreign: ForeignKeyDefinition) -> str:
        sql = (f"constraint {this.wrap(foreign.name())} foreign key ({this.columnize(foreign.columns)}) "
               f"references {this.wrapTable(foreign.referencedTable or '')} ({this.columnize(foreign.referencedColumns)})")
        if foreign.onDeleteAction:
            sql += f" on delete {foreign.onDeleteAction}"
        if foreign.onUpdateAction:
            sql += f" on update {foreign.onUpdateAction}"
        return sql

    def compileIndexes(this, blueprint: Blueprint) -> list[Any]:
        statements: list[Any] = []
        table = this.wrapTable(blueprint.table)
        for index in blueprint.indexes:
            if index.indexType == "unique":
                statements.append(f"create unique index {this.wrap(index.indexName)} on {table} ({this.columnize(index.columns)})")
            elif index.indexType == "index":
                statements.append(f"create index {this.wrap(index.indexName)} on {table} ({this.columnize(index.columns)})")
            elif index.indexType == "fulltext":
                statements.extend(this.compileFullText(blueprint, index))
            elif index.indexType == "spatialIndex":
                statements.extend(this.compileSpatialIndex(blueprint, index))
        return statements

    def compileFullText(this, blueprint: Blueprint, index: IndexDefinition) -> list[str]:
        return []

    def compileSpatialIndex(this, blueprint: Blueprint, index: IndexDefinition) -> list[str]:
        return []

    def compileComments(this, blueprint: Blueprint, columns: list[ColumnDefinition], includeTable: bool = False) -> list[str]:
        """Comments that are separate statements (PostgreSQL). MySQL writes them inline."""
        return []

    def compileStartingValues(this, blueprint: Blueprint) -> list[str]:
        statements: list[str] = []
        for column in blueprint.columns:
            if column.isAutoIncrement and column.startingValueNumber is not None:
                statements.extend(this.compileStartingValue(blueprint, column))
        return statements

    def compileStartingValue(this, blueprint: Blueprint, column: ColumnDefinition) -> list[str]:
        return []

    # Alter -----------------------------------------------------------------------------

    def compileAlter(this, blueprint: Blueprint) -> list[Any]:
        table = this.wrapTable(blueprint.table)
        statements: list[Any] = []
        for column in blueprint.columns:
            if column.isChange:
                statements.extend(this.compileChangeColumn(blueprint, column))
            else:
                statements.append(f"alter table {table} {this.addColumnClause} {this.compileColumn(column)}")
        for foreign in blueprint.foreignKeys:
            statements.extend(this.compileAddForeign(blueprint, foreign))
        statements.extend(this.compileIndexes(blueprint))
        for columns in blueprint.primaryKeys():
            statements.append(f"alter table {table} add primary key ({this.columnize(columns)})")
        statements.extend(this.compileComments(blueprint, blueprint.columns, includeTable=bool(blueprint.commentText)))
        statements.extend(this.compileStartingValues(blueprint))
        for command in blueprint.commands:
            statements.extend(this.compileCommand(blueprint, command))
        return statements

    def compileCommand(this, blueprint: Blueprint, command: Any) -> list[Any]:
        handler = getattr(this, "compile" + command.name[:1].upper() + command.name[1:])
        return handler(blueprint, **command.parameters)

    def compileChangeColumn(this, blueprint: Blueprint, column: ColumnDefinition) -> list[Any]:
        return [f"alter table {this.wrapTable(blueprint.table)} modify {this.compileColumn(column)}"]

    def compileAddForeign(this, blueprint: Blueprint, foreign: ForeignKeyDefinition) -> list[Any]:
        return [f"alter table {this.wrapTable(blueprint.table)} add {this.compileForeignInline(foreign)}"]

    def compileDropColumn(this, blueprint: Blueprint, columns: list[str]) -> list[Any]:
        return [f"alter table {this.wrapTable(blueprint.table)} drop column {this.wrap(column)}" for column in columns]

    def compileRenameColumn(this, blueprint: Blueprint, fromName: str, toName: str) -> list[Any]:
        return [f"alter table {this.wrapTable(blueprint.table)} rename column {this.wrap(fromName)} to {this.wrap(toName)}"]

    def compileDropIndex(this, blueprint: Blueprint, indexName: str) -> list[Any]:
        return [f"drop index {this.wrap(indexName)}"]

    def compileDropFullText(this, blueprint: Blueprint, indexName: str) -> list[Any]:
        return this.compileDropIndex(blueprint, indexName)

    def compileDropSpatialIndex(this, blueprint: Blueprint, indexName: str) -> list[Any]:
        return this.compileDropIndex(blueprint, indexName)

    def compileRenameIndex(this, blueprint: Blueprint, fromName: str, toName: str) -> list[Any]:
        return [f"alter index {this.wrap(fromName)} rename to {this.wrap(toName)}"]

    def compileDropPrimary(this, blueprint: Blueprint, indexName: str | None) -> list[Any]:
        return [f"alter table {this.wrapTable(blueprint.table)} drop primary key"]

    def compileDropForeign(this, blueprint: Blueprint, indexName: str) -> list[Any]:
        return [f"alter table {this.wrapTable(blueprint.table)} drop constraint {this.wrap(indexName)}"]

    def compileRename(this, blueprint: Blueprint, toName: str) -> list[Any]:
        return [f"alter table {this.wrapTable(blueprint.table)} rename to {this.wrapTable(toName)}"]

    # Drop ------------------------------------------------------------------------------

    def compileDrop(this, table: str) -> str:
        return f"drop table {this.wrapTable(table)}"

    def compileDropIfExists(this, table: str) -> str:
        return f"drop table if exists {this.wrapTable(table)}"

    # Columns -----------------------------------------------------------------------------

    def compileColumn(this, column: ColumnDefinition) -> str:
        typeMethod = getattr(this, "type" + column.columnType[:1].upper() + column.columnType[1:])
        sql = f"{this.wrap(column.name)} {typeMethod(column)}"
        for modifier in this.modifiers:
            sql += getattr(this, "modify" + modifier)(column)
        return sql

    def modifyUnsigned(this, column: ColumnDefinition) -> str:
        return ""

    def modifyNullable(this, column: ColumnDefinition) -> str:
        if column.isGenerated():
            # A generated column takes its nullability from its expression unless told otherwise
            return " not null" if column.nullableWasSet and not column.isNullable else ""
        return " null" if column.isNullable else " not null"

    def modifyDefault(this, column: ColumnDefinition) -> str:
        if column.isGenerated():
            return ""
        if column.useCurrentDefault:
            return " default CURRENT_TIMESTAMP"
        if column.hasDefault():
            return f" default {this.literal(column.defaultValue)}"
        return ""

    def modifyIncrement(this, column: ColumnDefinition) -> str:
        return ""

    def modifyComment(this, column: ColumnDefinition) -> str:
        return ""

    def modifyVirtualAs(this, column: ColumnDefinition) -> str:
        return f" as ({column.virtualAsExpression}) virtual" if column.virtualAsExpression is not None else ""

    def modifyStoredAs(this, column: ColumnDefinition) -> str:
        return f" as ({column.storedAsExpression}) stored" if column.storedAsExpression is not None else ""

    def modifyCollate(this, column: ColumnDefinition) -> str:
        return f" collate {this.wrap(column.collationName)}" if column.collationName else ""

    # Types every grammar shares unless overridden
    def typeString(this, column): return f"varchar({column.parameters.get('length', 255)})"
    def typeChar(this, column): return f"char({column.parameters.get('length', 255)})"
    def typeText(this, column): return "text"
    def typeMediumText(this, column): return "text"
    def typeLongText(this, column): return "text"
    def typeInteger(this, column): return "integer"
    def typeTinyInteger(this, column): return "tinyint"
    def typeSmallInteger(this, column): return "smallint"
    def typeMediumInteger(this, column): return "mediumint"
    def typeBigInteger(this, column): return "bigint"
    def typeFloat(this, column): return "float"
    def typeDouble(this, column): return "double precision"
    def typeDecimal(this, column): return f"decimal({column.parameters.get('total', 8)}, {column.parameters.get('places', 2)})"
    def typeBoolean(this, column): return "boolean"
    def typeEnum(this, column): return f"varchar(255) check ({this.wrap(column.name)} in ({', '.join(this.literal(value) for value in column.parameters['allowed'])}))"
    def typeJson(this, column): return "json"
    def typeJsonb(this, column): return "json"
    def typeDate(this, column): return "date"
    def typeDateTime(this, column): return "datetime"
    def typeDateTimeTz(this, column): return this.typeDateTime(column)
    def typeTime(this, column): return "time"
    def typeTimeTz(this, column): return this.typeTime(column)
    def typeTimestamp(this, column): return "timestamp"
    def typeTimestampTz(this, column): return this.typeTimestamp(column)
    def typeYear(this, column): return "integer"
    def typeBinary(this, column): return "blob"
    def typeUuid(this, column): return "char(36)"
    def typeGeometry(this, column): return "geometry"
    def typeGeography(this, column): return "geography"


SQLITE_EARLY_COMMANDS = ("renameColumn", "dropIndex", "dropFullText", "dropSpatialIndex")
SQLITE_REBUILD_COMMANDS = ("dropColumn", "dropForeign", "dropPrimary")


class SQLiteSchemaGrammar(SchemaGrammar):
    """SQLite: autoincrement needs `integer primary key autoincrement`, and ALTER TABLE only adds,
    renames and drops plain columns. Everything else rebuilds the table (see sqliterebuild.py)."""

    modifiers = ("VirtualAs", "StoredAs", "Collate", "Nullable", "Default", "Increment")

    def compileColumn(this, column: ColumnDefinition) -> str:
        if column.isAutoIncrement:
            return f"{this.wrap(column.name)} integer primary key autoincrement not null"
        return super().compileColumn(column)

    def needsRebuild(this, blueprint: Blueprint) -> bool:
        """True when ALTER TABLE cannot make the change and the table must be rebuilt."""
        if blueprint.foreignKeys:
            return True
        if blueprint.primaryKeys():
            return True
        for column in blueprint.columns:
            if column.isChange or column.isAutoIncrement or column.storedAsExpression is not None:
                return True
        return any(command.name in ("dropForeign", "dropPrimary") for command in blueprint.commands)

    def compileAlter(this, blueprint: Blueprint) -> list[Any]:
        if not this.needsRebuild(blueprint):
            return super().compileAlter(blueprint)
        from venomorm.schema.sqliterebuild import TableRebuild

        statements: list[Any] = []
        for command in blueprint.commands:
            if command.name in SQLITE_EARLY_COMMANDS:
                statements.extend(this.compileCommand(blueprint, command))
        droppedColumns: list[str] = []
        droppedForeignKeys: list[str] = []
        for command in blueprint.commands:
            if command.name == "dropColumn":
                droppedColumns.extend(command.parameters["columns"])
            elif command.name == "dropForeign":
                droppedForeignKeys.append(command.parameters["indexName"])
        primaryKeys = blueprint.primaryKeys()
        statements.append(TableRebuild(
            this, blueprint.table,
            addedColumns=[column for column in blueprint.columns if not column.isChange],
            changedColumns=[column for column in blueprint.columns if column.isChange],
            droppedColumns=droppedColumns,
            addedForeignKeys=list(blueprint.foreignKeys),
            droppedForeignKeys=droppedForeignKeys,
            dropPrimary=any(command.name == "dropPrimary" for command in blueprint.commands),
            addedPrimary=list(primaryKeys[0]) if primaryKeys else None,
        ))
        statements.extend(this.compileIndexes(blueprint))
        statements.extend(this.compileStartingValues(blueprint))
        for command in blueprint.commands:
            if command.name not in SQLITE_EARLY_COMMANDS and command.name not in SQLITE_REBUILD_COMMANDS:
                statements.extend(this.compileCommand(blueprint, command))
        return statements

    def compileDropColumn(this, blueprint, columns):
        """Plain ALTER TABLE ... DROP COLUMN when it can; a rebuild when the column is indexed or keyed."""
        from venomorm.schema.sqliterebuild import TableRebuild

        return [TableRebuild(this, blueprint.table, droppedColumns=list(columns), onlyWhenNeeded=True)]

    def compileAddForeign(this, blueprint, foreign):
        return []  # added by the table rebuild in compileAlter

    def compileChangeColumn(this, blueprint, column):
        return []  # changed by the table rebuild in compileAlter

    def compileDropPrimary(this, blueprint, indexName):
        return []  # dropped by the table rebuild in compileAlter

    def compileDropForeign(this, blueprint, indexName):
        return []  # dropped by the table rebuild in compileAlter

    def compileDropFullText(this, blueprint, indexName):
        return []  # full text indexes are never created on SQLite

    def compileDropSpatialIndex(this, blueprint, indexName):
        return []  # nor are spatial indexes

    def compileRenameIndex(this, blueprint, fromName, toName):
        from venomorm.schema.sqliterebuild import IndexRename

        return [IndexRename(this, fromName, toName)]

    def compileStartingValue(this, blueprint, column):
        start = column.startingValueNumber - 1
        table = this.quoteString(blueprint.table)
        return [
            f"update sqlite_sequence set seq = {start} where name = {table}",
            f"insert into sqlite_sequence (name, seq) select {table}, {start} "
            f"where not exists (select 1 from sqlite_sequence where name = {table})",
        ]

    def typeString(this, column): return "varchar"
    def typeChar(this, column): return "varchar"
    def typeTinyInteger(this, column): return "integer"
    def typeSmallInteger(this, column): return "integer"
    def typeMediumInteger(this, column): return "integer"
    def typeBigInteger(this, column): return "integer"
    def typeDecimal(this, column): return "numeric"
    def typeBoolean(this, column): return "tinyint(1)"
    def typeJson(this, column): return "text"
    def typeJsonb(this, column): return "text"
    def typeTimestamp(this, column): return "datetime"
    def typeUuid(this, column): return "varchar"
    def typeGeometry(this, column): return "text"
    def typeGeography(this, column): return "text"
    def typeEnum(this, column): return f"varchar check ({this.wrap(column.name)} in ({', '.join(this.literal(value) for value in column.parameters['allowed'])}))"


SPATIAL_SUBTYPES = ("point", "linestring", "polygon", "geometrycollection", "multipoint", "multilinestring", "multipolygon")


class MySQLSchemaGrammar(SchemaGrammar):
    quoteCharacter = "`"
    modifiers = ("Unsigned", "Charset", "Collate", "VirtualAs", "StoredAs", "Nullable", "Invisible", "Default",
                 "OnUpdate", "Increment", "Comment", "After", "First")

    def __init__(this, isMaria: bool = False) -> None:
        this.isMaria = isMaria

    def modifyAfter(this, column):
        return f" after {this.wrap(column.afterColumn)}" if column.afterColumn else ""

    def modifyFirst(this, column):
        return " first" if column.isFirst else ""

    def modifyCharset(this, column):
        return f" character set {column.charsetName}" if column.charsetName else ""

    def modifyCollate(this, column):
        return f" collate {this.quoteString(column.collationName)}" if column.collationName else ""

    def modifyInvisible(this, column):
        return " invisible" if column.isInvisible else ""

    def tableOptions(this, blueprint: Blueprint) -> str:
        options = ""
        if blueprint.engineName:
            options += f" engine = {blueprint.engineName}"
        if blueprint.charsetName:
            options += f" default character set {blueprint.charsetName}"
        if blueprint.collationName:
            options += f" collate '{blueprint.collationName}'"
        if blueprint.commentText:
            options += f" comment = {this.literal(blueprint.commentText)}"
        return options

    def compileIndexes(this, blueprint: Blueprint) -> list[Any]:
        statements: list[Any] = []
        table = this.wrapTable(blueprint.table)
        for index in blueprint.indexes:
            if index.indexType == "unique":
                statements.append(f"alter table {table} add unique {this.wrap(index.indexName)} ({this.columnize(index.columns)})")
            elif index.indexType == "index":
                statements.append(f"alter table {table} add index {this.wrap(index.indexName)} ({this.columnize(index.columns)})")
            elif index.indexType == "fulltext":
                statements.extend(this.compileFullText(blueprint, index))
            elif index.indexType == "spatialIndex":
                statements.extend(this.compileSpatialIndex(blueprint, index))
        return statements

    def compileFullText(this, blueprint, index):
        return [f"alter table {this.wrapTable(blueprint.table)} add fulltext {this.wrap(index.indexName)} ({this.columnize(index.columns)})"]

    def compileSpatialIndex(this, blueprint, index):
        return [f"alter table {this.wrapTable(blueprint.table)} add spatial index {this.wrap(index.indexName)} ({this.columnize(index.columns)})"]

    def compileDropIndex(this, blueprint, indexName):
        return [f"alter table {this.wrapTable(blueprint.table)} drop index {this.wrap(indexName)}"]

    def compileRenameIndex(this, blueprint, fromName, toName):
        return [f"alter table {this.wrapTable(blueprint.table)} rename index {this.wrap(fromName)} to {this.wrap(toName)}"]

    def compileDropForeign(this, blueprint, indexName):
        return [f"alter table {this.wrapTable(blueprint.table)} drop foreign key {this.wrap(indexName)}"]

    def compileDropIfExists(this, table: str) -> str:
        return f"drop table if exists {this.wrapTable(table)}"

    def compileStartingValue(this, blueprint, column):
        return [f"alter table {this.wrapTable(blueprint.table)} auto_increment = {column.startingValueNumber}"]

    def modifyUnsigned(this, column):
        return " unsigned" if column.isUnsigned else ""

    def modifyIncrement(this, column):
        return " auto_increment primary key" if column.isAutoIncrement else ""

    def modifyOnUpdate(this, column):
        return " on update CURRENT_TIMESTAMP" if column.useCurrentOnUpdateFlag else ""

    def modifyComment(this, column):
        return f" comment {this.literal(column.commentText)}" if column.commentText else ""

    def typeMediumText(this, column): return "mediumtext"
    def typeLongText(this, column): return "longtext"
    def typeInteger(this, column): return "int"
    def typeDouble(this, column): return "double"
    def typeBoolean(this, column): return "tinyint(1)"
    def typeEnum(this, column): return f"enum({', '.join(this.literal(value) for value in column.parameters['allowed'])})"
    def typeDateTime(this, column):
        precision = column.parameters.get("precision", 0)
        return f"datetime({precision})" if precision else "datetime"
    def typeTimestamp(this, column):
        precision = column.parameters.get("precision", 0)
        return f"timestamp({precision})" if precision else "timestamp"
    def typeTimeTz(this, column):
        precision = column.parameters.get("precision", 0)
        return f"time({precision})" if precision else "time"
    def typeYear(this, column): return "year"
    def typeUuid(this, column): return "char(36)"

    def typeGeometry(this, column):
        """MySQL has one spatial family: the subtype names the type, and the srid is a column attribute."""
        subtype = str(column.parameters.get("subtype") or "").lower()
        sql = subtype if subtype in SPATIAL_SUBTYPES else "geometry"
        srid = column.parameters.get("srid")
        if srid:
            sql += f" ref_system_id={srid}" if this.isMaria else f" srid {srid}"
        return sql

    def typeGeography(this, column):
        return this.typeGeometry(column)


POSTGRES_FOREIGN_ACTIONS = {"a": "no action", "r": "restrict", "c": "cascade", "n": "set null", "d": "set default"}


class PostgresSchemaGrammar(SchemaGrammar):
    modifiers = ("Collate", "VirtualAs", "StoredAs", "Nullable", "Default", "Increment")

    def compileColumn(this, column: ColumnDefinition) -> str:
        if column.isAutoIncrement:
            serial = "bigserial" if column.columnType == "bigInteger" else "serial"
            return f"{this.wrap(column.name)} {serial} primary key not null"
        return super().compileColumn(column)

    def modifyVirtualAs(this, column):
        if column.virtualAsExpression is not None:
            raise ValueError(
                f"PostgreSQL has no virtual generated columns, so [{column.name}] cannot use virtualAs(). "
                "Use storedAs() instead.")
        return ""

    def modifyStoredAs(this, column):
        return f" generated always as ({column.storedAsExpression}) stored" if column.storedAsExpression is not None else ""

    def compileChangeColumn(this, blueprint, column):
        table = this.wrapTable(blueprint.table)
        name = this.wrap(column.name)
        typeMethod = getattr(this, "type" + column.columnType[:1].upper() + column.columnType[1:])
        statements = [f"alter table {table} alter column {name} type {typeMethod(column)}"]
        statements.append(f"alter table {table} alter column {name} {'drop' if column.isNullable else 'set'} not null")
        if column.hasDefault():
            statements.append(f"alter table {table} alter column {name} set default {this.literal(column.defaultValue)}")
        return statements

    def compileComments(this, blueprint, columns, includeTable=False):
        statements = []
        table = this.wrapTable(blueprint.table)
        if includeTable and blueprint.commentText:
            statements.append(f"comment on table {table} is {this.quoteString(blueprint.commentText)}")
        for column in columns:
            if column.commentText:
                statements.append(f"comment on column {table}.{this.wrap(column.name)} is {this.quoteString(column.commentText)}")
        return statements

    def compileFullText(this, blueprint, index):
        language = this.quoteString(index.language or "english")
        vectors = " || ".join(f"to_tsvector({language}, {this.wrap(column)})" for column in index.columns)
        return [f"create index {this.wrap(index.indexName)} on {this.wrapTable(blueprint.table)} using gin (({vectors}))"]

    def compileSpatialIndex(this, blueprint, index):
        return [f"create index {this.wrap(index.indexName)} on {this.wrapTable(blueprint.table)} using gist ({this.columnize(index.columns)})"]

    def compileStartingValue(this, blueprint, column):
        sequence = f"pg_get_serial_sequence({this.quoteString(this.wrapTable(blueprint.table))}, {this.quoteString(column.name)})"
        return [f"select setval({sequence}, {column.startingValueNumber}, false)"]

    def compileDropPrimary(this, blueprint, indexName):
        return [f"alter table {this.wrapTable(blueprint.table)} drop constraint {this.wrap(indexName or blueprint.table + '_pkey')}"]

    def literal(this, value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        return super().literal(value)

    def typeDouble(this, column): return "double precision"
    def typeFloat(this, column): return "real"
    def typeTinyInteger(this, column): return "smallint"
    def typeMediumInteger(this, column): return "integer"
    def typeJsonb(this, column): return "jsonb"
    def typeDateTime(this, column): return "timestamp(0) without time zone"
    def typeTimestamp(this, column): return "timestamp(0) without time zone"
    def typeDateTimeTz(this, column): return f"timestamp({column.parameters.get('precision', 0)}) with time zone"
    def typeTimestampTz(this, column): return f"timestamp({column.parameters.get('precision', 0)}) with time zone"
    def typeTimeTz(this, column): return f"time({column.parameters.get('precision', 0)}) with time zone"
    def typeBinary(this, column): return "bytea"
    def typeUuid(this, column): return "uuid"
    def typeYear(this, column): return "integer"

    def typeGeometry(this, column):
        return this.spatialType("geometry", column)

    def typeGeography(this, column):
        return this.spatialType("geography", column)

    def spatialType(this, family: str, column) -> str:
        """PostGIS: geometry(point,4326). Without a subtype the column takes any shape."""
        subtype = column.parameters.get("subtype")
        if not subtype:
            return family
        srid = column.parameters.get("srid")
        return f"{family}({str(subtype).lower()}{',' + str(srid) if srid else ''})"


def grammarFor(driver: str) -> SchemaGrammar:
    if driver == "sqlite":
        return SQLiteSchemaGrammar()
    if driver in ("mysql", "mariadb"):
        return MySQLSchemaGrammar(isMaria=driver == "mariadb")
    if driver in ("pgsql", "postgres", "postgresql"):
        return PostgresSchemaGrammar()
    if driver in ("sqlsrv", "sqlserver", "mssql"):
        from venomorm.schema.sqlserver import SqlServerSchemaGrammar

        return SqlServerSchemaGrammar()
    raise ValueError(f"No schema grammar for the [{driver}] driver.")
