"""Microsoft SQL Server: the schema grammar (CREATE and ALTER TABLE) and the schema builder that
reads tables, columns, indexes and foreign keys back from the sys catalog views."""

from __future__ import annotations

from typing import Any

from venomorm.schema.blueprint import Blueprint, ColumnDefinition, ForeignKeyDefinition, IndexDefinition
from venomorm.schema.builder import SchemaBuilder, TableDescription, _integerOrNone, _schemaChanged
from venomorm.schema.grammar import SchemaGrammar


class SqlServerSchemaGrammar(SchemaGrammar):
    modifiers = ("Collate", "Nullable", "Default", "Increment")
    addColumnClause = "add"

    # Wrapping ---------------------------------------------------------------------

    def wrap(this, value: str) -> str:
        if value == "*":
            return value
        return "[" + value.replace("]", "]]") + "]"

    def literal(this, value: Any) -> str:
        if value is None or isinstance(value, (bool, int, float)):
            return super().literal(value)
        return "N" + this.quoteString(str(value))

    # Create and alter -------------------------------------------------------------

    def compileCreate(this, blueprint: Blueprint) -> list[Any]:
        statements = super().compileCreate(blueprint)
        if blueprint.isTemporary:
            # A temporary table is one whose name starts with #
            temporaryName = this.wrap("#" + blueprint.table.lstrip("#"))
            statements[0] = statements[0].replace(f"create temporary table {this.wrapTable(blueprint.table)}",
                                                  f"create table {temporaryName}", 1)
        return statements

    def compileForeignInline(this, foreign: ForeignKeyDefinition) -> str:
        sql = super().compileForeignInline(foreign)
        # SQL Server spells "restrict" as "no action"
        return sql.replace(" on delete restrict", " on delete no action").replace(" on update restrict", " on update no action")

    def compileFullText(this, blueprint: Blueprint, index: IndexDefinition) -> list[str]:
        raise ValueError(
            "A full text index on SQL Server needs a full text catalog and the name of the table's unique key, "
            "so create it with DB.statement('create fulltext index on ...').")

    def compileSpatialIndex(this, blueprint: Blueprint, index: IndexDefinition) -> list[str]:
        return [f"create spatial index {this.wrap(index.indexName)} on {this.wrapTable(blueprint.table)} ({this.columnize(index.columns)})"]

    def compileStartingValue(this, blueprint: Blueprint, column: ColumnDefinition) -> list[str]:
        return [f"dbcc checkident ({this.quoteString(this.wrapTable(blueprint.table))}, reseed, {int(column.startingValueNumber)}) with no_infomsgs"]

    def _dropDefaults(this, table: str, columns: list[str]) -> str:
        """A column's default is a constraint with a name SQL Server made up, and the column cannot be
        dropped or changed while it exists. This finds those constraints and drops them."""
        names = ", ".join(this.quoteString(column) for column in columns)
        return ("declare @sql nvarchar(max) = N''; "
                f"select @sql += N'alter table {this.wrapTable(table).replace(chr(39), chr(39) * 2)} drop constraint ' + quotename(object_name(default_object_id)) + N';' "
                f"from sys.columns where object_id = object_id({this.quoteString(this.wrapTable(table))}) and name in ({names}) and default_object_id <> 0; "
                "exec sp_executesql @sql")

    def compileChangeColumn(this, blueprint: Blueprint, column: ColumnDefinition) -> list[Any]:
        table = this.wrapTable(blueprint.table)
        typeMethod = getattr(this, "type" + column.columnType[:1].upper() + column.columnType[1:])
        nullable = "null" if column.isNullable else "not null"
        statements: list[Any] = [this._dropDefaults(blueprint.table, [column.name]),
                                 f"alter table {table} alter column {this.wrap(column.name)} {typeMethod(column)}{this.modifyCollate(column)} {nullable}"]
        default = this.modifyDefault(column).strip()
        if default:
            statements.append(f"alter table {table} add {default} for {this.wrap(column.name)}")
        return statements

    def compileDropColumn(this, blueprint: Blueprint, columns: list[str]) -> list[Any]:
        return [this._dropDefaults(blueprint.table, list(columns)),
                f"alter table {this.wrapTable(blueprint.table)} drop column {this.columnize(list(columns))}"]

    def compileRenameColumn(this, blueprint: Blueprint, fromName: str, toName: str) -> list[Any]:
        target = this.quoteString(f"{this.wrapTable(blueprint.table)}.{this.wrap(fromName)}")
        return [f"exec sp_rename N{target}, N{this.quoteString(toName)}, N'COLUMN'"]

    def compileDropIndex(this, blueprint: Blueprint, indexName: str) -> list[Any]:
        return [f"drop index {this.wrap(indexName)} on {this.wrapTable(blueprint.table)}"]

    def compileRenameIndex(this, blueprint: Blueprint, fromName: str, toName: str) -> list[Any]:
        target = this.quoteString(f"{this.wrapTable(blueprint.table)}.{this.wrap(fromName)}")
        return [f"exec sp_rename N{target}, N{this.quoteString(toName)}, N'INDEX'"]

    def compileDropPrimary(this, blueprint: Blueprint, indexName: str | None) -> list[Any]:
        table = this.wrapTable(blueprint.table)
        if indexName:
            return [f"alter table {table} drop constraint {this.wrap(indexName)}"]
        # The primary key's name was made up by SQL Server, so look it up
        return ["declare @sql nvarchar(max) = N''; "
                f"select @sql += N'alter table {table.replace(chr(39), chr(39) * 2)} drop constraint ' + quotename(name) + N';' "
                f"from sys.key_constraints where parent_object_id = object_id({this.quoteString(table)}) and type = 'PK'; "
                "exec sp_executesql @sql"]

    def compileRename(this, blueprint: Blueprint, toName: str) -> list[Any]:
        return [f"exec sp_rename N{this.quoteString(this.wrapTable(blueprint.table))}, N{this.quoteString(toName)}"]

    # Columns -----------------------------------------------------------------------------

    def compileColumn(this, column: ColumnDefinition) -> str:
        if column.isGenerated():
            # A computed column has no type of its own: it takes the type of its expression
            stored = column.storedAsExpression is not None
            expression = column.storedAsExpression if stored else column.virtualAsExpression
            return f"{this.wrap(column.name)} as ({expression})" + (" persisted" if stored else "")
        return super().compileColumn(column)

    def modifyIncrement(this, column: ColumnDefinition) -> str:
        return " identity primary key" if column.isAutoIncrement else ""

    def modifyCollate(this, column: ColumnDefinition) -> str:
        return f" collate {column.collationName}" if column.collationName else ""

    def _precision(this, column: ColumnDefinition) -> int:
        return int(column.parameters.get("precision") or 0)

    def typeString(this, column): return f"nvarchar({column.parameters.get('length', 255)})"
    def typeChar(this, column): return f"nchar({column.parameters.get('length', 255)})"
    def typeText(this, column): return "nvarchar(max)"
    def typeMediumText(this, column): return "nvarchar(max)"
    def typeLongText(this, column): return "nvarchar(max)"
    def typeInteger(this, column): return "int"
    def typeMediumInteger(this, column): return "int"
    def typeFloat(this, column): return "real"
    def typeDouble(this, column): return "float"
    def typeBoolean(this, column): return "bit"
    def typeEnum(this, column): return f"nvarchar(255) check ({this.wrap(column.name)} in ({', '.join(this.literal(value) for value in column.parameters['allowed'])}))"
    def typeJson(this, column): return "nvarchar(max)"
    def typeJsonb(this, column): return "nvarchar(max)"
    def typeDateTime(this, column): return f"datetime2({this._precision(column)})"
    def typeDateTimeTz(this, column): return f"datetimeoffset({this._precision(column)})"
    def typeTime(this, column): return f"time({this._precision(column)})"
    def typeTimeTz(this, column): return this.typeTime(column)
    def typeTimestamp(this, column): return f"datetime2({this._precision(column)})"
    def typeTimestampTz(this, column): return f"datetimeoffset({this._precision(column)})"
    def typeYear(this, column): return "int"
    def typeBinary(this, column): return "varbinary(max)"
    def typeUuid(this, column): return "char(36)"
    def typeGeometry(this, column): return "geometry"
    def typeGeography(this, column): return "geography"


_SIZED_TEXT_TYPES = ("nvarchar", "nchar", "varchar", "char", "varbinary", "binary")
_FRACTION_TYPES = ("datetime2", "datetimeoffset", "time")


class SqlServerSchemaBuilder(SchemaBuilder):
    """Reads the schema from sys.tables, sys.columns and friends, in the current user's default schema."""

    def _objectName(this, table: str) -> str:
        return this.grammar.wrapTable(table)

    def dropAllTables(this) -> None:
        tables = this.getTableListing()
        if not tables:
            return
        # Foreign keys go first, so the tables can be dropped in any order
        this.connection.statement(
            "declare @sql nvarchar(max) = N''; "
            "select @sql += N'alter table ' + quotename(object_schema_name(parent_object_id)) + N'.' + "
            "quotename(object_name(parent_object_id)) + N' drop constraint ' + quotename(name) + N';' "
            "from sys.foreign_keys where schema_name(schema_id) = schema_name(); exec sp_executesql @sql")
        for table in tables:
            this.connection.statement(this.grammar.compileDrop(table))
        _schemaChanged()

    def dropAllViews(this) -> None:
        views = [view["name"] for view in this.getViews()]
        for view in views:
            this.connection.statement(f"drop view if exists {this.grammar.wrapTable(view)}")
        if views:
            _schemaChanged()

    def getTableListing(this) -> list[str]:
        rows = this.connection.select(
            "select t.name as name from sys.tables t where schema_name(t.schema_id) = schema_name() order by t.name")
        return [row["name"] for row in rows]

    def getTables(this) -> list[TableDescription]:
        rows = this.connection.select(
            "select t.name as name, schema_name(t.schema_id) as [schema], "
            "(select sum(u.total_pages) * 8192 from sys.partitions p join sys.allocation_units u "
            "on u.container_id = p.partition_id where p.object_id = t.object_id) as size "
            "from sys.tables t where schema_name(t.schema_id) = schema_name() order by t.name")
        return [TableDescription(row["name"], schema=row.get("schema"), size=_integerOrNone(row.get("size")),
                                 comment=None, collation=None, engine=None) for row in rows]

    def getViews(this) -> list[dict[str, Any]]:
        rows = this.connection.select(
            "select v.name as name, schema_name(v.schema_id) as [schema], m.definition as definition "
            "from sys.views v join sys.sql_modules m on m.object_id = v.object_id "
            "where schema_name(v.schema_id) = schema_name() order by v.name")
        return [{"name": row["name"], "schema": row.get("schema"), "definition": row.get("definition")} for row in rows]

    def getIndexes(this, table: str) -> list[dict[str, Any]]:
        rows = this.connection.select(
            "select i.name as name, string_agg(c.name, ',') within group (order by ic.key_ordinal) as columns, "
            "i.type_desc as type, i.is_unique as is_unique, i.is_primary_key as is_primary "
            "from sys.indexes i "
            "join sys.index_columns ic on ic.object_id = i.object_id and ic.index_id = i.index_id "
            "join sys.columns c on c.object_id = ic.object_id and c.column_id = ic.column_id "
            "where i.object_id = object_id(?) and i.name is not null and ic.is_included_column = 0 "
            "group by i.name, i.type_desc, i.is_unique, i.is_primary_key order by i.name", [this._objectName(table)])
        indexes = [{"name": row["name"], "columns": [column for column in str(row["columns"] or "").split(",") if column],
                    "type": str(row["type"]).lower(), "unique": bool(row["is_unique"]), "primary": bool(row["is_primary"])}
                   for row in rows]
        return sorted(indexes, key=lambda index: (not index["primary"], index["name"]))

    def getForeignKeys(this, table: str) -> list[dict[str, Any]]:
        rows = this.connection.select(
            "select fk.name as name, "
            "string_agg(pc.name, ',') within group (order by fkc.constraint_column_id) as columns, "
            "schema_name(rt.schema_id) as foreign_schema, rt.name as foreign_table, "
            "string_agg(rc.name, ',') within group (order by fkc.constraint_column_id) as foreign_columns, "
            "fk.update_referential_action_desc as on_update, fk.delete_referential_action_desc as on_delete "
            "from sys.foreign_keys fk "
            "join sys.foreign_key_columns fkc on fkc.constraint_object_id = fk.object_id "
            "join sys.tables rt on rt.object_id = fk.referenced_object_id "
            "join sys.columns pc on pc.object_id = fkc.parent_object_id and pc.column_id = fkc.parent_column_id "
            "join sys.columns rc on rc.object_id = fkc.referenced_object_id and rc.column_id = fkc.referenced_column_id "
            "where fk.parent_object_id = object_id(?) "
            "group by fk.name, rt.schema_id, rt.name, fk.update_referential_action_desc, fk.delete_referential_action_desc "
            "order by fk.name", [this._objectName(table)])
        return [{"name": row["name"], "columns": str(row["columns"] or "").split(","),
                 "foreign_schema": row["foreign_schema"], "foreign_table": row["foreign_table"],
                 "foreign_columns": str(row["foreign_columns"] or "").split(","),
                 "on_update": str(row["on_update"]).lower().replace("_", " "),
                 "on_delete": str(row["on_delete"]).lower().replace("_", " ")} for row in rows]

    def getColumns(this, table: str) -> list[dict[str, Any]]:
        rows = this.connection.select(
            "select c.name as name, t.name as type_name, c.max_length as max_length, c.precision as number_precision, "
            "c.scale as scale, c.is_nullable as nullable, object_definition(c.default_object_id) as default_value, "
            "c.is_identity as auto_increment, c.collation_name as collation, cc.definition as expression, "
            "cc.is_persisted as persisted "
            "from sys.columns c join sys.types t on t.user_type_id = c.user_type_id "
            "left join sys.computed_columns cc on cc.object_id = c.object_id and cc.column_id = c.column_id "
            "where c.object_id = object_id(?) order by c.column_id", [this._objectName(table)])
        columns = []
        for row in rows:
            generation = None
            if row.get("expression") is not None:
                generation = {"type": "stored" if row.get("persisted") else "virtual", "expression": row["expression"]}
            columns.append({"name": row["name"], "type": _fullType(row), "type_name": str(row["type_name"]).lower(),
                            "nullable": bool(row["nullable"]), "default": row.get("default_value"),
                            "auto_increment": bool(row["auto_increment"]), "comment": None,
                            "collation": row.get("collation"), "generation": generation})
        return columns

    def getColumnTypes(this, table: str) -> dict[str, str]:
        return {column["name"]: column["type"] for column in this.getColumns(table)}

    def getColumnListing(this, table: str) -> list[str]:
        rows = this.connection.select(
            "select name from sys.columns where object_id = object_id(?) order by column_id", [this._objectName(table)])
        return [row["name"] for row in rows]

    def disableForeignKeyConstraints(this) -> None:
        this.connection.unprepared("exec sp_msforeachtable 'alter table ? nocheck constraint all'")

    def enableForeignKeyConstraints(this) -> None:
        this.connection.unprepared("exec sp_msforeachtable 'alter table ? with check check constraint all'")


def _fullType(row: dict[str, Any]) -> str:
    """The type as it would be written in CREATE TABLE: nvarchar(255), decimal(8, 2), datetime2(0)."""
    name = str(row["type_name"]).lower()
    if name in _SIZED_TEXT_TYPES:
        length = int(row["max_length"])
        if length == -1:
            return f"{name}(max)"
        return f"{name}({length // 2 if name.startswith('n') else length})"
    if name in ("decimal", "numeric"):
        return f"{name}({row['number_precision']}, {row['scale']})"
    if name in _FRACTION_TYPES:
        return f"{name}({row['scale']})"
    return name
