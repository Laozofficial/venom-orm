"""`table.string('key').primary()` makes the column the table's primary key, on every database."""

import pytest

from tests.conftest import DRIVER
from venomorm import DB
from venomorm.schema import Blueprint, Schema
from venomorm.schema.grammar import MySQLSchemaGrammar, PostgresSchemaGrammar, SQLiteSchemaGrammar
from venomorm.schema.sqlserver import SqlServerSchemaGrammar

onlySqlite = pytest.mark.skipif(DRIVER != "sqlite", reason="how SQLite rebuilds a table")
GRAMMARS = [SQLiteSchemaGrammar, MySQLSchemaGrammar, PostgresSchemaGrammar, SqlServerSchemaGrammar]


def primaryColumns(table):
    return [index["columns"] for index in Schema.getIndexes(table) if index["primary"]]


def compiled(grammar, build):
    blueprint = Blueprint("settings", creating=True)
    build(blueprint)
    return grammar().compileCreate(blueprint)[0]


def test_a_text_key_refuses_a_second_row_with_the_same_value():
    with Schema.create("settings") as table:
        table.string("key").primary()
        table.string("value")
    DB.table("settings").insert({"key": "theme", "value": "dark"})
    with pytest.raises(Exception):
        DB.table("settings").insert({"key": "theme", "value": "light"})
    assert DB.table("settings").count() == 1
    assert primaryColumns("settings") == [["key"]] and Schema.hasIndex("settings", ["key"], "primary")


def test_a_uuid_key():
    with Schema.create("settings") as table:
        table.uuid("id").primary()
        table.string("value")
    assert primaryColumns("settings") == [["id"]]


def test_a_whole_number_key_that_does_not_count_up():
    with Schema.create("settings") as table:
        table.unsignedBigInteger("user_id").primary()
        table.string("value")
    DB.table("settings").insert({"user_id": 7, "value": "dark"})
    with pytest.raises(Exception):
        DB.table("settings").insert({"user_id": 7, "value": "light"})


def test_a_key_column_added_to_an_existing_table():
    with Schema.create("settings") as table:
        table.string("value")
    with Schema.table("settings") as table:
        table.string("key").primary()
    assert primaryColumns("settings") == [["key"]]


def test_an_existing_column_becomes_the_key_and_keeps_its_rows():
    with Schema.create("settings") as table:
        table.string("key")
        table.string("value")
    DB.table("settings").insert({"key": "theme", "value": "dark"})
    with Schema.table("settings") as table:
        table.string("key").primary().change()
    assert primaryColumns("settings") == [["key"]]
    assert DB.table("settings").value("value") == "dark"


def test_an_existing_table_gets_its_key_from_the_table_method():
    """The migration the changelog gives for tables made before the fix."""
    with Schema.create("settings") as table:
        table.string("key")
        table.string("value")
    DB.table("settings").insert({"key": "theme", "value": "dark"})
    with Schema.table("settings") as table:
        table.primary("key")
    assert primaryColumns("settings") == [["key"]] and DB.table("settings").count() == 1


@onlySqlite
@pytest.mark.parametrize("onTheTable", [False, True])
def test_changing_a_column_that_is_already_the_key_keeps_one_key(onTheTable):
    if onTheTable:
        with Schema.create("settings") as table:
            table.string("key").primary()
    else:
        DB.statement('create table "settings" ("key" varchar primary key not null)')
    with Schema.table("settings") as table:
        table.string("key", 100).primary().change()
    assert primaryColumns("settings") == [["key"]]


@pytest.mark.parametrize("grammar", GRAMMARS)
def test_there_is_never_a_second_key(grammar):
    def counted(build):
        return compiled(grammar, build).count("primary key")

    assert counted(lambda table: (table.id(), table.string("name"))) == 1
    assert counted(lambda table: (table.id(), table.string("code").primary())) == 1
    assert counted(lambda table: (table.string("key").primary(), table.primary("key"))) == 1
    assert counted(lambda table: table.bigInteger("id").primary().autoIncrement()) == 1
    assert counted(lambda table: table.string("key")) == 0


@pytest.mark.parametrize("grammar", GRAMMARS)
def test_two_key_columns_make_one_key_together(grammar):
    wrap = grammar().wrap
    sql = compiled(grammar, lambda table: (table.string("role").primary(), table.string("user").primary()))
    assert f"primary key ({wrap('role')}, {wrap('user')})" in sql
    explicit = compiled(grammar, lambda table: (table.string("role").primary(), table.string("user"),
                                                table.primary(["user", "role"])))
    assert explicit.count("primary key") == 1 and f"primary key ({wrap('user')}, {wrap('role')})" in explicit
