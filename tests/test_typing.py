"""Types a checker infers from a model query: Post.where(...).first() is a Post or None, get() a
Collection[Post], paginate() a paginator of posts. The checks run through mypy, and are skipped
when it is not installed. The stub that spells out the static calls is compared with the builders
it stands for, with no type checker needed."""

import ast
import importlib.util
import inspect
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import venomorm
from venomorm import Builder, EloquentBuilder, Model

PACKAGE = Path(venomorm.__file__).parent

SAMPLE = '''
from typing import Any, reveal_type

from venomorm import Model, SoftDeletes
from venomorm.relations import BelongsToManyRelation, HasManyRelation, HasOneRelation


class Tag(Model):
    pass


class Post(Model, SoftDeletes):
    pass


class User(Model):
    def posts(this) -> HasManyRelation[Post]:
        return this.hasMany(Post)

    def tags(this) -> BelongsToManyRelation[Tag]:
        return this.belongsToMany(Tag)

    def profile(this) -> HasOneRelation[Any]:
        return this.hasOne("Profile")


reveal_type(User.where("active", True).orderBy("name").first())  # User | None
reveal_type(User.where("active", True).get())  # Collection[User]
reveal_type(User.find(1))  # User | None
reveal_type(User.find([1, 2]))  # Collection[User]
reveal_type(User.findOrFail(1))  # User
reveal_type(User.all())  # Collection[User]
reveal_type(User.paginate(15))  # LengthAwarePaginator[User]
reveal_type(User.query().latest().simplePaginate())  # Paginator[User]
reveal_type(User.orderBy("id").cursorPaginate(10))  # CursorPaginator[User]
reveal_type(User.with_("posts").whereNull("banned_at").firstOrFail())  # User
reveal_type(User.create({"name": "Ada"}))  # User
reveal_type(User.firstOrCreate({"name": "Ada"}))  # User
reveal_type(User.where("active", True).count())  # int
reveal_type(User.latest().limit(3).get().first())  # User | None
reveal_type(User.latest().get()[0])  # User
reveal_type(User.paginate().getCollection())  # Collection[User]
reveal_type(Post.withTrashed().where("user_id", 1).sole())  # Post
reveal_type(User().fresh())  # User | None
reveal_type(User().fill({}).refresh())  # User
for row in User.oldest().get():
    reveal_type(row)  # User
for row in User.paginate():
    reveal_type(row)  # User
User.created(lambda created: reveal_type(created))  # User

user = User.findOrFail(1)
reveal_type(user.posts().where("published", True).latest().first())  # Post | None
reveal_type(user.posts().get())  # Collection[Post]
reveal_type(user.posts().create({"title": "First"}))  # Post
reveal_type(user.tags().orderBy("name").paginate())  # LengthAwarePaginator[Tag]
reveal_type(user.hasMany(Post))  # HasManyRelation[Post]
reveal_type(user.belongsTo("Team"))  # BelongsToRelation[Any]

# What a checker cannot follow: dynamic wheres and scopes are looked up by name when the app runs.
reveal_type(User.whereName("Ada"))  # Any
reveal_type(User.where("active", True).whereName("Ada"))  # Any
'''


def test_chains_keep_the_model_type(tmp_path):
    if importlib.util.find_spec("mypy") is None:
        pytest.skip("mypy is not installed")
    (tmp_path / "sample.py").write_text(SAMPLE, encoding="utf-8")
    environment = dict(os.environ)
    if "site-packages" not in PACKAGE.parts:
        # a checkout: tell mypy where the package is. An installed package is found by itself.
        environment["MYPYPATH"] = str(PACKAGE.parent)
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "--no-incremental", "--no-error-summary", "sample.py"],
        cwd=tmp_path, env=environment, capture_output=True, text=True)
    output = result.stdout + result.stderr
    problems = [line for line in output.splitlines() if line.startswith("sample.py") and ": error:" in line]
    assert problems == [], output
    revealed = {int(line): withoutModules(found)
                for line, found in re.findall(r'^sample\.py:(\d+): note: Revealed type is "(.*)"$', output, re.M)}
    expected = {number: line.split("# ", 1)[1] for number, line in enumerate(SAMPLE.splitlines(), start=1)
                if "reveal_type(" in line}
    assert revealed == expected, output


def withoutModules(typeName: str) -> str:
    """'venomorm.collection.Collection[sample.User]' reads as 'Collection[User]'."""
    return re.sub(r"\b(?:\w+\.)+", "", typeName)


# The stub for static calls ---------------------------------------------------------------------------

# Builder methods that are plumbing, not a way to start a query from a model.
NOT_STATIC = {
    "beforeQuery", "applyBeforeQueryCallbacks", "getQuery", "getModel", "hydrate", "eagerLoadRelations",
    "newModelInstance", "removedScopes", "forNestedWhere", "clone", "cloneWithout", "mergeBindings", "addBinding",
    "getRawBindings", "orderedChunkById", "orderedChunkByIdAsync", "mergeWheres", "setBindings", "getGrammar", "getConnection", "useWritePdo",
    "forSubQuery", "addNestedWhereQuery",
}
EVENTS = {"retrieved", "creating", "created", "updating", "updated", "saving", "saved", "deleting", "deleted",
          "softDeleted", "restoring", "restored", "forceDeleting", "forceDeleted", "replicating"}


def staticCalls() -> dict[str, ast.FunctionDef]:
    tree = ast.parse((PACKAGE / "statics.pyi").read_text(encoding="utf-8"))
    declared = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "StaticQueries")
    return {node.name: node for node in declared.body if isinstance(node, ast.FunctionDef)}


def builderMethod(name: str):
    return inspect.getattr_static(EloquentBuilder, name, None) or inspect.getattr_static(Builder, name, None)


def test_every_static_call_matches_its_builder_method():
    for name, declared in staticCalls().items():
        if name in EVENTS:
            continue
        method = builderMethod(name)
        assert method is not None, f"{name} is in statics.pyi but no builder has it"
        real = list(inspect.signature(method).parameters.values())[1:]
        written = declared.args
        positional = written.args[1:]
        defaults = [None] * (len(positional) - len(written.defaults)) + list(written.defaults)
        described = [(argument.arg, None if default is None else ast.literal_eval(default))
                     for argument, default in zip(positional, defaults)]
        if written.vararg is not None:
            described.append(("*" + written.vararg.arg, None))
        expected = [("*" + parameter.name if parameter.kind is parameter.VAR_POSITIONAL else parameter.name,
                     None if parameter.default is parameter.empty else parameter.default) for parameter in real]
        withDefault = [parameter.name for parameter in real if parameter.default is not parameter.empty]
        assert described == expected, f"{name} in statics.pyi does not match the builder"
        assert [argument.arg for argument, default in zip(positional, defaults) if default is not None] == withDefault, name


def test_every_builder_method_can_start_a_query_for_a_type_checker():
    onModel = {name for base in Model.__mro__ for name in vars(base)}
    public = {name for builder in (Builder, EloquentBuilder) for name, value in vars(builder).items()
              if inspect.isfunction(value) and not name.startswith("_")}
    assert public - onModel - NOT_STATIC - set(staticCalls()) == set()
