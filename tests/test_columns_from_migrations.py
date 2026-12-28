"""What a model reads from its table: its columns and the casts for them. What it does not: which ones may be filled."""

import datetime

import pytest

from venomorm import Model, Schema
from venomorm.exceptions import MassAssignmentException


def createArticles():
    with Schema.create("articles") as table:
        table.id()
        table.string("title")
        table.text("body").nullable()
        table.boolean("published").default(False)
        table.date("published_on").nullable()
        table.timestamps()


class Article(Model):
    guarded = ["id"]


def test_columns_are_read_from_the_table():
    createArticles()
    assert Article.columns() == ["id", "title", "body", "published", "published_on", "created_at", "updated_at"]


def test_a_model_that_declares_nothing_takes_no_mass_assignment():
    createArticles()

    class Undeclared(Model):
        table = "articles"

    with pytest.raises(MassAssignmentException, match="fillable"):
        Undeclared.create({"title": "Hello"})
    article = Undeclared()
    article.title = "Set by hand"
    article.save()
    with pytest.raises(MassAssignmentException):
        article.update({"title": "Changed"})
    assert Undeclared.first().title == "Set by hand"


def test_guarded_leaves_out_what_it_lists_and_what_is_no_column():
    createArticles()
    article = Article.create({"title": "Hello", "id": 99, "_token": "x", "not_a_column": 1})
    assert article.id != 99
    assert "not_a_column" not in article.attributes and "_token" not in article.attributes


def test_casts_do_not_depend_on_fillable():
    createArticles()

    class Listed(Model):
        table = "articles"
        fillable = ["title", "published", "published_on"]

    Listed.create({"title": "x", "published": 1, "published_on": "2026-12-09"})
    assert Listed.first().toDict()["published"] is True
    assert Listed.first().published_on == datetime.date(2026, 12, 9)


def test_casts_come_from_the_column_types():
    createArticles()
    Article.create({"title": "Typed", "published": True, "published_on": "2026-12-09"})
    article = Article.where("title", "Typed").first()
    assert article.published is True
    assert isinstance(article.published_on, datetime.date)


def test_a_cast_on_the_model_wins():
    createArticles()

    class StringlyArticle(Model):
        table = "articles"
        guarded = []
        casts = {"published": "string"}

    StringlyArticle.create({"title": "x", "published": True})
    assert StringlyArticle.first().published in ("1", "True", "true")


def test_a_model_with_fillable_keeps_its_own_rules():
    createArticles()

    class Strict(Model):
        table = "articles"
        fillable = ["title"]

    strict = Strict.create({"title": "Only", "body": "dropped"})
    assert strict.body is None


def test_a_table_that_does_not_exist_yet_keeps_the_guard():
    class Missing(Model):
        table = "missing"

    assert Missing.columns() == []
    with pytest.raises(MassAssignmentException):
        Missing({"anything": 1})


def test_a_migration_change_is_seen_at_once():
    createArticles()
    assert "summary" not in Article.columns()
    with Schema.table("articles") as table:
        table.string("summary").nullable()
    assert "summary" in Article.columns()
    assert Article.create({"title": "t", "summary": "s"}).summary == "s"
