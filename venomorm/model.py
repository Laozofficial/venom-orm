"""The active record.

    class Post(Model, SoftDeletes):
        fillable = ['title', 'body', 'published']
        casts = {'published': 'bool'}

        author   = BelongsTo('User')
        comments = HasMany('Comment')
        published = Scope(lambda query: query.where('published', True))

    Post.published().with_('author').latest().get()
    post = Post.findOrFail(1)
    post.update({'title': 'New'})

    post = await Post.findOrFail(1)      # the same, in async code
    await post.save()

A model is a dict of attributes with behaviour around it. Reading `post.title`
reads the attribute (through its cast and accessor); reading `post.comments`
loads the relationship. Static calls like `Post.where(...)` start a query.
"""

from __future__ import annotations

import ast
import datetime
import contextvars
import inspect
import json
import sys
import textwrap
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Iterable, Iterator, Self, TypeVar, overload

from venomorm import casts
from venomorm.asynchronous import inAsyncCode, settle
from venomorm.casts import _jsonDefault, cachesObject, castFromDatabase, castToDatabase, now, resolveCaster
from venomorm.collection import Collection
from venomorm.connection import DB, Connection
from venomorm.eloquent import EloquentBuilder
from venomorm.exceptions import MassAssignmentException, ModelNotFound
from venomorm.relations import (
    BelongsTo,
    BelongsToMany,
    HasMany,
    HasManyThrough,
    HasOne,
    HasOneThrough,
    MorphedByMany,
    MorphMany,
    MorphOne,
    MorphTo,
    MorphToMany,
    Relation,
    RelationDeclaration,
    RelationMethod,
    currentRelation,
)
from venomorm.support import plural, snake
from venomorm.awaitable import awaitable

if TYPE_CHECKING:
    from venomorm.relations import (
        BelongsToManyRelation,
        BelongsToRelation,
        HasManyRelation,
        HasManyThroughRelation,
        HasOneRelation,
        HasOneThroughRelation,
        MorphManyRelation,
        MorphOneRelation,
        MorphToManyRelation,
        MorphToRelation,
    )

    # Post.where(...) and the other static calls, spelled out for a type checker.
    from venomorm.statics import StaticQueries as MetaBase
else:
    MetaBase = type

RelatedT = TypeVar("RelatedT", bound="Model")

EVENTS = ("retrieved", "creating", "created", "updating", "updated", "saving", "saved", "deleting", "deleted",
          "trashed", "restoring", "restored", "forceDeleting", "forceDeleted", "replicating")

# Events an afterCommit observer waits for: the ones that report a finished write.
AFTER_EVENTS = {"created", "updated", "saved", "deleted", "trashed", "restored", "forceDeleted"}

# Model.withoutEvents() and the *Quietly methods mute events for the current thread or task only.
_eventsMuted: contextvars.ContextVar[bool] = contextvars.ContextVar("venomormEventsMuted", default=False)
_touchesIgnored: contextvars.ContextVar[tuple] = contextvars.ContextVar("venomormTouchesIgnored", default=())


class Scope:
    """A declarative query scope: `published = Scope(lambda query: query.where('published', True))`.
    Extra arguments pass through: `byAuthor = Scope(lambda query, user: query.where('user_id', user.id))`."""

    def __init__(this, callback: Callable[..., Any]) -> None:
        this.callback = callback
        this.name: str | None = None

    def __set_name__(this, owner: type, name: str) -> None:
        this.name = name

    def __get__(this, instance: Any, owner: type) -> Any:
        if instance is None:
            def startScope(*arguments: Any, **keywordArguments: Any) -> EloquentBuilder:
                query = owner.query()
                result = this.callback(query, *arguments, **keywordArguments)
                return result if isinstance(result, EloquentBuilder) else query
            return startScope
        raise AttributeError(f"Scope [{this.name}] is called on the class: {owner.__name__}.{this.name}()")

    def apply(this, query: EloquentBuilder, *arguments: Any, **keywordArguments: Any) -> EloquentBuilder:
        result = this.callback(query, *arguments, **keywordArguments)
        return result if isinstance(result, EloquentBuilder) else query


class Attribute:
    """An accessor and/or mutator: `fullName = Attribute(get=lambda value, attributes: ...)`.
    `get` receives (storedValue, attributesDict); `set` receives the assigned value and returns
    either the stored value or a dict of columns to set."""

    def __init__(this, get: Callable[[Any, dict], Any] | None = None, set: Callable[[Any], Any] | None = None) -> None:
        this.getter = get
        this.setter = set
        this.name: str | None = None

    def __set_name__(this, owner: type, name: str) -> None:
        this.name = name

    def __get__(this, instance: "Model | None", owner: type) -> Any:
        if instance is None:
            return this
        column = snake(this.name)
        stored = instance.attributes.get(column, instance.attributes.get(this.name))
        if this.getter is None:
            return instance._castAttribute(column, stored)
        return this.getter(instance._castAttribute(column, stored), instance.attributes)

    def __set__(this, instance: "Model", value: Any) -> None:
        column = snake(this.name)
        if this.setter is None:
            instance.attributes[column] = instance._castForDatabaseValue(column, value)
            return
        result = this.setter(value)
        if isinstance(result, dict):
            for key, item in result.items():
                instance.attributes[key] = instance._castForDatabaseValue(key, item)
        else:
            instance.attributes[column] = instance._castForDatabaseValue(column, result)


class SoftDeletes:
    """Mix in to soft delete: `class Post(Model, SoftDeletes):`. delete() stamps deleted_at,
    queries hide stamped rows, withTrashed()/onlyTrashed()/restore()/forceDelete() do the rest."""

    DELETED_AT: ClassVar[str] = "deleted_at"


class ModelMeta(MetaBase):
    """Lets `Post.where(...)` start a query and keeps a registry so relationships can name
    models by string."""

    registry: dict[str, type] = {}

    def __new__(metaclass, name, bases, namespace, **keywordArguments):
        cls = super().__new__(metaclass, name, bases, namespace, **keywordArguments)
        if name != "Model":
            ModelMeta.registry[name] = cls
            for attributeName, value in list(namespace.items()):
                if inspect.isfunction(value) and _isRelationshipMethod(value):
                    setattr(cls, attributeName, RelationMethod(value, attributeName))
        cls._relationDeclarations = {
            attributeName: attribute for attributeName, attribute in _allClassAttributes(cls).items()
            if isinstance(attribute, RelationDeclaration)
        }
        cls._scopeDeclarations = {
            attributeName: attribute for attributeName, attribute in _allClassAttributes(cls).items()
            if isinstance(attribute, Scope)
        }
        cls._accessorDeclarations = {
            attributeName: attribute for attributeName, attribute in _allClassAttributes(cls).items()
            if isinstance(attribute, Attribute)
        }
        cls._listeners = {}
        cls._globalScopes = {}
        cls._bootedClass = False
        if name != "Model" and usesUniqueIds(cls):
            # HasUuids / HasUlids come after Model in the bases, so set what they imply here,
            # unless the class says otherwise itself
            if "incrementing" not in namespace:
                cls.incrementing = False
            if "keyType" not in namespace:
                cls.keyType = "string"
        return cls

    def __getattr__(cls, name: str) -> Any:
        if name.startswith("_") or name.startswith("scope"):
            raise AttributeError(name)
        # trashed() is the instance check, so its event registers as softDeleted(), as in Laravel
        event = "trashed" if name == "softDeleted" else name
        if event in EVENTS:
            def register(callback: Callable[[Any], Any]) -> None:
                cls._listeners.setdefault(event, []).append(callback)
            return register
        query = cls.query()
        target = getattr(query, name, None)
        if target is None:
            raise AttributeError(f"type object '{cls.__name__}' has no attribute '{name}'")
        return target


# The Model methods that start a relationship, and the builder methods that end a query
# instead of refining it (a method returning this.hasMany(X).count() is not a relationship).
_RELATIONSHIP_BUILDERS = {
    "hasOne", "hasMany", "belongsTo", "belongsToMany", "hasOneThrough", "hasManyThrough",
    "morphOne", "morphMany", "morphTo", "morphToMany", "morphedByMany",
}
_QUERY_ENDINGS = {
    "get", "first", "firstOrFail", "firstWhere", "find", "findOrFail", "findMany", "count", "exists",
    "doesntExist", "sum", "avg", "average", "min", "max", "pluck", "value", "paginate", "simplePaginate",
    "all", "toArray", "toDict", "toSql", "create", "createMany", "make", "save", "saveMany", "delete",
    "update", "attach", "detach", "sync", "toggle", "chunk", "each", "cursor", "lazy", "getResults",
}


def _isRelationshipMethod(function: Callable[..., Any]) -> bool:
    """True for a method that returns a relationship, as Laravel writes them:
    `def comments(this): return this.hasMany(Comment)`, with optional where() and the like after it."""
    if function.__name__.startswith("_") or function.__name__.startswith("scope"):
        return False
    if not _RELATIONSHIP_BUILDERS & set(function.__code__.co_names):
        return False
    try:
        parameters = list(inspect.signature(function).parameters.values())
    except (TypeError, ValueError):
        return False
    if not parameters or any(parameter.default is inspect.Parameter.empty
                             and parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD)
                             for parameter in parameters[1:]):
        return False
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    except (OSError, TypeError, SyntaxError):
        # No source to read (a model typed into tinker): the builder name is enough
        return True
    definition = next((node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))), None)
    if definition is None or not definition.args.args:
        return False
    receiver = definition.args.args[0].arg
    return any(isinstance(node, ast.Return) and _returnsRelationship(node.value, receiver) for node in ast.walk(definition))


def _returnsRelationship(node: Any, receiver: str) -> bool:
    chained: list[str] = []
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        base = node.func.value
        if isinstance(base, ast.Name) and base.id == receiver and node.func.attr in _RELATIONSHIP_BUILDERS:
            return not _QUERY_ENDINGS & set(chained)
        chained.append(node.func.attr)
        node = base
    return False


def _given(**options: Any) -> dict[str, Any]:
    return {key: value for key, value in options.items() if value is not None}


def _allClassAttributes(cls: type) -> dict[str, Any]:
    collected: dict[str, Any] = {}
    for base in reversed(cls.__mro__):
        collected.update(vars(base))
    return collected


@awaitable
class Model(metaclass=ModelMeta):
    # Configuration a subclass may override, named as Laravel names them
    table: ClassVar[str | None] = None
    connection: ClassVar[str | None] = None
    primaryKey: ClassVar[str] = "id"
    keyType: ClassVar[str] = "int"
    incrementing: ClassVar[bool] = True
    timestamps: ClassVar[bool] = True
    CREATED_AT: ClassVar[str | None] = "created_at"
    UPDATED_AT: ClassVar[str | None] = "updated_at"
    DELETED_AT: ClassVar[str] = "deleted_at"
    dateFormat: ClassVar[str] = "%Y-%m-%d %H:%M:%S"
    fillable: ClassVar[list[str]] = []
    guarded: ClassVar[list[str]] = ["*"]
    hidden: ClassVar[list[str]] = []
    visible: ClassVar[list[str]] = []
    appends: ClassVar[list[str]] = []
    casts: ClassVar[dict[str, str]] = {}
    attributesDefault: ClassVar[dict[str, Any]] = {}
    alwaysLoad: ClassVar[list[str]] = []
    globalScopes: ClassVar[list[Any]] = []
    touches: ClassVar[list[str]] = []
    perPage: ClassVar[int] = 15
    _unguarded: ClassVar[bool] = False
    _preventsDiscarding: ClassVar[bool] = False
    _preventsLazyLoading: ClassVar[bool] = False
    _preventsAccessingMissing: ClassVar[bool] = False
    _lazyLoadingViolationHandler: ClassVar[Callable[[Any, str], Any] | None] = None
    _missingAttributeViolationHandler: ClassVar[Callable[[Any, str], Any] | None] = None

    _relationDeclarations: ClassVar[dict[str, RelationDeclaration]]
    _scopeDeclarations: ClassVar[dict[str, Scope]]
    _accessorDeclarations: ClassVar[dict[str, Attribute]]
    _listeners: ClassVar[dict[str, list[Callable]]]

    def __init__(this, attributes: dict[str, Any] | None = None) -> None:
        type(this)._bootIfNotBooted()
        object.__setattr__(this, "attributes", dict(this.attributesDefault))
        object.__setattr__(this, "original", {})
        object.__setattr__(this, "relations", {})
        object.__setattr__(this, "exists", False)
        object.__setattr__(this, "wasRecentlyCreated", False)
        object.__setattr__(this, "pivot", None)
        if attributes:
            this.fill(attributes)

    # Class-level helpers ---------------------------------------------------

    @classmethod
    def getTable(cls) -> str:
        return cls.table or plural(snake(cls.__name__))

    @classmethod
    def getKeyName(cls) -> str:
        return cls.primaryKey

    @classmethod
    def getQualifiedKeyName(cls) -> str:
        return cls.qualifyColumn(cls.primaryKey)

    @classmethod
    def qualifyColumn(cls, column: str) -> str:
        return column if "." in column else f"{cls.getTable()}.{column}"

    @classmethod
    def getMorphClass(cls) -> str:
        """The value stored in a `*_type` column for this model: its alias in
        Relation.morphMap() when it has one, otherwise the class name."""
        for alias, target in Relation.morphMap().items():
            if target is cls or target == cls.__name__:
                return alias
        return cls.__name__

    @classmethod
    def getConnection(cls) -> Connection:
        return DB.connection(cls.connection)

    @classmethod
    def getConnectionName(cls) -> str | None:
        return cls.connection

    @classmethod
    def usesSoftDeletes(cls) -> bool:
        return SoftDeletes in cls.__mro__

    @classmethod
    def getQualifiedDeletedAtColumn(cls) -> str:
        return cls.qualifyColumn(cls.DELETED_AT)

    # Booting and global scopes -----------------------------------------------

    @classmethod
    def _bootIfNotBooted(cls) -> None:
        """Run booting(), each mixin's boot method and booted() once per class, before its first
        query or instance, as Laravel boots a model. Global scopes named in `globalScopes` are
        added here."""
        if cls.__dict__.get("_bootedClass", False):
            return
        cls._bootedClass = True
        _callClassHook(cls, "booting")
        for scope in cls.globalScopes:
            cls.addGlobalScope(scope)
        cls._bootTraits()
        _callClassHook(cls, "booted")

    @classmethod
    def _bootTraits(cls) -> None:
        """Laravel's bootTraits: a mixin named Sluggable may define bootSluggable(cls), and it
        runs once for every model that mixes it in, before booted()."""
        for base in cls.__mro__:
            if base is object or isinstance(base, ModelMeta):
                continue
            _callClassHook(cls, "boot" + base.__name__)

    @classmethod
    def booting(cls) -> None:
        """Override to run code before the model boots."""

    @classmethod
    def booted(cls) -> None:
        """Override to register global scopes and event callbacks once:
            @classmethod
            def booted(cls):
                cls.addGlobalScope(AncientScope())
                cls.creating(lambda user: ...)"""

    @classmethod
    def addGlobalScope(cls, scope: Any, implementation: Callable | None = None) -> Any:
        """Apply a constraint to every query of this model:
            Post.addGlobalScope(PublishedScope())          a GlobalScope with apply(builder, model)
            Post.addGlobalScope(PublishedScope)            the class, instantiated for you
            Post.addGlobalScope('published', lambda builder: builder.where('published', True))
        Remove it from one query with withoutGlobalScope(PublishedScope) or ('published')."""
        if "_globalScopes" not in cls.__dict__:
            cls._globalScopes = {}
        if isinstance(scope, str):
            if implementation is None:
                raise ValueError("addGlobalScope(name, callback) needs the callback.")
            cls._globalScopes[scope] = implementation
            return implementation
        if isinstance(scope, type):
            scope = scope()
        if callable(scope) and not hasattr(scope, "apply"):
            cls._globalScopes[f"closure:{id(scope)}"] = scope
            return scope
        cls._globalScopes[type(scope).__name__] = scope
        return scope

    @classmethod
    def getGlobalScopes(cls) -> dict[str, Any]:
        cls._bootIfNotBooted()
        return dict(cls.__dict__.get("_globalScopes", {}))

    @classmethod
    def hasGlobalScope(cls, scope: Any) -> bool:
        return scopeKey(scope) in cls.getGlobalScopes()

    @classmethod
    def getGlobalScope(cls, scope: Any) -> Any:
        return cls.getGlobalScopes().get(scopeKey(scope))

    @classmethod
    def query(cls) -> EloquentBuilder[Self]:
        cls._bootIfNotBooted()
        builder = EloquentBuilder(cls.getConnection().table(cls.getTable()), cls)
        if cls.alwaysLoad:
            builder.with_(*cls.alwaysLoad)
        return builder

    @classmethod
    def newQuery(cls) -> EloquentBuilder[Self]:
        return cls.query()

    @classmethod
    def on(cls, connectionName: str) -> EloquentBuilder[Self]:
        builder = EloquentBuilder(DB.connection(connectionName).table(cls.getTable()), cls)
        return builder

    @classmethod
    def onWriteConnection(cls) -> EloquentBuilder[Self]:
        """A query that reads from the `write` side, for when the newest data matters."""
        return cls.query().useWritePdo()

    @classmethod
    def all(cls, *columns: Any) -> Collection[Self]:
        return cls.query().get(*columns)

    @classmethod
    def create(cls, attributes: dict[str, Any] | None = None) -> Self:
        return cls.query().create(attributes)

    @classmethod
    def make(cls, attributes: dict[str, Any] | None = None) -> Self:
        return cls(attributes or {})

    @overload
    @classmethod
    def find(cls, key: list[Any] | tuple[Any, ...] | set[Any], *columns: Any) -> Collection[Self]: ...
    @overload
    @classmethod
    def find(cls, key: Any, *columns: Any) -> Self | None: ...
    @classmethod
    def find(cls, key: Any, *columns: Any) -> Any:
        return cls.query().find(key, *columns)

    @overload
    @classmethod
    def findOrFail(cls, key: list[Any] | tuple[Any, ...] | set[Any], *columns: Any) -> Collection[Self]: ...
    @overload
    @classmethod
    def findOrFail(cls, key: Any, *columns: Any) -> Self: ...
    @classmethod
    def findOrFail(cls, key: Any, *columns: Any) -> Any:
        return cls.query().findOrFail(key, *columns)

    @classmethod
    async def _allAsync(cls, *columns: Any) -> Collection[Self]:
        return await cls.query()._getAsync(*columns)

    @classmethod
    async def _createAsync(cls, attributes: dict[str, Any] | None = None) -> Self:
        return await cls.query()._createAsync(attributes)

    @overload
    @classmethod
    async def _findAsync(cls, key: list[Any] | tuple[Any, ...] | set[Any], *columns: Any) -> Collection[Self]: ...
    @overload
    @classmethod
    async def _findAsync(cls, key: Any, *columns: Any) -> Self | None: ...
    @classmethod
    async def _findAsync(cls, key: Any, *columns: Any) -> Any:
        return await cls.query()._findAsync(key, *columns)

    @overload
    @classmethod
    async def _findOrFailAsync(cls, key: list[Any] | tuple[Any, ...] | set[Any], *columns: Any) -> Collection[Self]: ...
    @overload
    @classmethod
    async def _findOrFailAsync(cls, key: Any, *columns: Any) -> Self: ...
    @classmethod
    async def _findOrFailAsync(cls, key: Any, *columns: Any) -> Any:
        return await cls.query()._findOrFailAsync(key, *columns)

    @classmethod
    async def _destroyAsync(cls, ids: Any) -> int:
        count = 0
        for model in await cls.query().whereIn(cls.getQualifiedKeyName(), cls._keysToDestroy(ids))._getAsync():
            if await model._deleteAsync():
                count += 1
        return count

    @staticmethod
    def _keysToDestroy(ids: Any) -> list[Any]:
        return list(ids) if isinstance(ids, (list, tuple, set, Collection)) else [ids]

    @classmethod
    def destroy(cls, ids: Any) -> int:
        keys = list(ids) if isinstance(ids, (list, tuple, set, Collection)) else [ids]
        count = 0
        for model in cls.query().whereIn(cls.getQualifiedKeyName(), keys).get():
            if model.delete():
                count += 1
        return count

    @classmethod
    def observe(cls, observer: Any) -> None:
        """Register an observer object whose methods are named after events: created(model), deleting(model)..."""
        instance = observer() if isinstance(observer, type) else observer
        waitsForCommit = bool(getattr(instance, "afterCommit", False))
        for event in EVENTS:
            handler = getattr(instance, event, None)
            if not callable(handler):
                continue
            if waitsForCommit and event in AFTER_EVENTS:
                # Laravel's ShouldHandleEventsAfterCommit: run once the surrounding transaction commits
                handler = _afterCommitHandler(handler)
            cls._listeners.setdefault(event, []).append(handler)

    @classmethod
    def _resolveModelName(cls, name: str) -> type["Model"]:
        shortName = name.rsplit(".", 1)[-1]
        if shortName in ModelMeta.registry:
            return ModelMeta.registry[shortName]
        if "." in name:
            import importlib

            modulePath, className = name.rsplit(".", 1)
            module = importlib.import_module(modulePath)
            return getattr(module, className)
        raise LookupError(
            f"No model named [{name}] has been defined yet. Define `class {name}(Model)` or import the module "
            f"that defines it before this relationship is used.")

    @classmethod
    def _findScope(cls, name: str) -> Callable | None:
        declared = cls._scopeDeclarations.get(name)
        if declared is not None:
            return declared.apply
        methodName = "scope" + name[:1].upper() + name[1:]
        method = None
        for base in cls.__mro__:
            if methodName in vars(base):
                method = vars(base)[methodName]
                break
        if method is None:
            return None
        if isinstance(method, (classmethod, staticmethod)):
            method = method.__func__
        return lambda query, *arguments, **keywordArguments: method(cls, query, *arguments, **keywordArguments)

    @classmethod
    def _relationFor(cls, name: str) -> Relation | None:
        declaration = cls._relationDeclarations.get(name)
        if declaration is None:
            return None
        return declaration.bind(None, cls)

    @classmethod
    def _fromRow(cls, row: dict[str, Any]) -> Self:
        model = cls._newFromRow(row)
        model._fireEvent("retrieved")
        return model

    @classmethod
    def _newFromRow(cls, row: dict[str, Any]) -> Self:
        """A model for a row read from the database, before its retrieved event."""
        model = cls()
        object.__setattr__(model, "attributes", dict(row))
        object.__setattr__(model, "original", dict(row))
        object.__setattr__(model, "exists", True)
        return model

    @classmethod
    def _castForDatabase(cls, values: dict[str, Any]) -> dict[str, Any]:
        prepared = {}
        for key, value in values.items():
            castType = cls.getCasts().get(key)
            stored = castToDatabase(value, castType, None, key) if castType else _plainForDatabase(value, cls.dateFormat)
            if isinstance(stored, dict) and resolveCaster(castType) is not None:
                prepared.update(stored)   # a value object cast spanning several columns
            else:
                prepared[key] = stored
        return prepared

    # Attribute access ------------------------------------------------------

    def __getattr__(this, name: str) -> Any:
        if name.startswith("_") or name in ("attributes", "original", "relations", "exists", "wasRecentlyCreated", "pivot"):
            raise AttributeError(name)
        attributes = object.__getattribute__(this, "attributes")
        if name in attributes:
            return this._castAttribute(name, attributes[name])
        relations = object.__getattribute__(this, "relations")
        if name in relations:
            return relations[name]
        if resolveCaster(this._instanceCasts().get(name)) is not None:
            # A value object cast may be built from other columns: address from line_one and line_two
            return this._castAttribute(name, attributes.get(name))
        if name in type(this).columnTypes():
            # A column of the table that this instance has not loaded or set yet
            return this._missingAttribute(name)
        raise AttributeError(f"{type(this).__name__} has no attribute or relationship named \"{name}\".")

    def __setattr__(this, name: str, value: Any) -> None:
        if name in ("attributes", "original", "relations", "exists", "wasRecentlyCreated", "pivot") or name.startswith("_"):
            object.__setattr__(this, name, value)
            return
        classAttribute = getattr(type(this), name, None)
        if isinstance(classAttribute, (Attribute, RelationDeclaration)) or hasattr(classAttribute, "__set__"):
            object.__setattr__(this, name, value)
            return
        this.setAttribute(name, value)

    def __getitem__(this, key: str) -> Any:
        return this.getAttribute(key)

    def __setitem__(this, key: str, value: Any) -> None:
        this.setAttribute(key, value)

    def __contains__(this, key: str) -> bool:
        return key in this.attributes

    def __call__(this) -> Any:
        """`post.author()` after `post.author` loaded it: the relationship the value came from.
        The cached value is forgotten so the next `post.author` reads fresh data."""
        via = this.__dict__.get("_loadedVia")
        if via is None:
            raise TypeError(f"{type(this).__name__} instances are not callable. Did you mean to read an attribute?")
        relation, parent, name = via
        parent.unsetRelation(name)
        return relation

    def getAttribute(this, key: str, default: Any = None) -> Any:
        accessor = type(this)._accessorDeclarations.get(key)
        if accessor is not None:
            return accessor.__get__(this, type(this))
        if key in this.attributes:
            return this._castAttribute(key, this.attributes[key])
        if key in type(this)._relationDeclarations:
            return this._relationValue(key)
        if key in this.relations:
            return this.relations[key]
        if resolveCaster(this._instanceCasts().get(key)) is not None:
            return this._castAttribute(key, this.attributes.get(key))
        if key in type(this).columnTypes():
            return this._missingAttribute(key, default)
        return default

    def _missingAttribute(this, key: str, default: Any = None) -> Any:
        """A column this row was not loaded with: None, or an error in strict mode."""
        if Model._preventsAccessingMissing and object.__getattribute__(this, "exists") and not this.__dict__.get("wasRecentlyCreated", False):
            if Model._missingAttributeViolationHandler is not None:
                return Model._missingAttributeViolationHandler(this, key)
            from venomorm.exceptions import MissingAttributeException

            raise MissingAttributeException(type(this).__name__, key)
        return default

    def getRawAttribute(this, key: str, default: Any = None) -> Any:
        return this.attributes.get(key, default)

    def setAttribute(this, key: str, value: Any) -> Self:
        accessor = type(this)._accessorDeclarations.get(key)
        if accessor is not None:
            accessor.__set__(this, value)
            return this
        castType = this._instanceCasts().get(key)
        if castType is not None and resolveCaster(castType) is not None:
            this._castObjects().pop(key, None)
            this._storeCastResult(key, castToDatabase(value, castType, this, key), castType)
            if cachesObject(castType, value):
                this._castObjects()[key] = value
            return this
        this.attributes[key] = this._castForDatabaseValue(key, value)
        return this

    def setRawAttributes(this, attributes: dict[str, Any], sync: bool = False) -> Self:
        object.__setattr__(this, "attributes", dict(attributes))
        object.__setattr__(this, "_castObjectCache", {})
        if sync:
            this.syncOriginal()
        return this

    def getAttributes(this) -> dict[str, Any]:
        this._mergeCachedCasts()
        return {key: this._castAttribute(key, value) for key, value in this.attributes.items()}

    def getOriginal(this, key: str | None = None, default: Any = None) -> Any:
        if key is None:
            return dict(this.original)
        return this.original.get(key, default)

    def _instanceCasts(this) -> dict[str, Any]:
        extra = this.__dict__.get("_extraCasts")
        if not extra:
            return type(this).getCasts()
        return {**type(this).getCasts(), **extra}

    def mergeCasts(this, casts: dict[str, Any]) -> Self:
        """Casts for this instance only, on top of the model's: what withCasts() uses."""
        object.__setattr__(this, "_extraCasts", {**this.__dict__.get("_extraCasts", {}), **casts})
        return this

    def hasCast(this, key: str, types: Any = None) -> bool:
        castType = this._instanceCasts().get(key)
        if castType is None:
            return False
        if types is None:
            return True
        wanted = [types] if isinstance(types, str) else list(types)
        return isinstance(castType, str) and castType.partition(":")[0] in wanted

    def _castObjects(this) -> dict[str, Any]:
        cache = this.__dict__.get("_castObjectCache")
        if cache is None:
            cache = {}
            object.__setattr__(this, "_castObjectCache", cache)
        return cache

    def _mergeCachedCasts(this) -> None:
        """Write value objects and collections changed in place back into the attributes, so
        user.options['theme'] = 'dark' is saved, as Laravel's class cast cache does."""
        cache = this.__dict__.get("_castObjectCache")
        if not cache:
            return
        casts = this._instanceCasts()
        for key, value in list(cache.items()):
            this._storeCastResult(key, castToDatabase(value, casts.get(key), this, key), casts.get(key))

    def _storeCastResult(this, key: str, stored: Any, castType: Any) -> None:
        if isinstance(stored, dict) and resolveCaster(castType) is not None:
            this.attributes.update(stored)
        else:
            this.attributes[key] = stored

    def _castAttribute(this, key: str, value: Any) -> Any:
        castType = this._instanceCasts().get(key)
        if castType is not None and resolveCaster(castType) is not None:
            cache = this._castObjects()
            if key in cache:
                return cache[key]
            result = castFromDatabase(value, castType, this, key)
            if cachesObject(castType, result):
                cache[key] = result
            return result
        if castType:
            if value is not None and isinstance(castType, str) and castType.partition(":")[0].lower() in _DATE_CASTS:
                return this._castDate(key, value, castType)
            return castFromDatabase(value, castType)
        # SQLite hands timestamps back as text, MySQL and PostgreSQL as datetimes: both go through the cast
        if key in (this.CREATED_AT, this.UPDATED_AT, this.DELETED_AT) and isinstance(value, (str, datetime.datetime)):
            return this._castDate(key, value, "datetime")
        return value

    def _castDate(this, key: str, value: Any, castType: str) -> Any:
        """A date cast, read once per stored value. Dates cannot change in place, so a template that
        prints user.created_at twenty times parses it once. A new stored value is parsed afresh."""
        cache = this.__dict__.get("_dateCache")
        if cache is None:
            cache = {}
            object.__setattr__(this, "_dateCache", cache)
        remembered = cache.get(key)
        dateClass = casts._dateFactory
        if remembered is not None and remembered[0] is value and remembered[2] is dateClass and remembered[3] == castType:
            return remembered[1]
        result = castFromDatabase(value, castType)
        cache[key] = (value, result, dateClass, castType)
        return result

    def _castForDatabaseValue(this, key: str, value: Any) -> Any:
        castType = this._instanceCasts().get(key)
        if castType:
            return castToDatabase(value, castType, this, key)
        return _plainForDatabase(value, this.dateFormat)

    # Mass assignment -------------------------------------------------------

    def fill(this, attributes: dict[str, Any]) -> Self:
        if type(this).usesTableColumns():
            # No fillable or guarded on the model: its table's columns decide, and anything else
            # (_token, _method, a typo) is left out, as Laravel leaves out keys not in $fillable.
            for key, value in attributes.items():
                if this.isFillable(key):
                    this.setAttribute(key, value)
            return this
        # As in Laravel: a key that is not fillable is left out. Only a model with nothing
        # fillable at all says so, or every model after preventSilentlyDiscardingAttributes().
        totallyGuarded = this.isTotallyGuarded()
        for key, value in attributes.items():
            if this.isFillable(key):
                this.setAttribute(key, value)
            elif totallyGuarded or Model._preventsDiscarding:
                raise MassAssignmentException(type(this).__name__, key)
        return this

    @staticmethod
    def unguard(state: bool = True) -> None:
        """Model.unguard(): every key can be mass assigned, as Laravel's Model::unguard()."""
        Model._unguarded = state

    @staticmethod
    def reguard() -> None:
        Model._unguarded = False

    @staticmethod
    def isUnguarded() -> bool:
        return Model._unguarded

    @staticmethod
    def unguarded(callback: Callable[[], Any]) -> Any:
        """Model.unguarded(lambda: User.create({...})): mass assignment is open while it runs."""
        previous = Model._unguarded
        Model._unguarded = True
        try:
            return callback()
        finally:
            Model._unguarded = previous

    @staticmethod
    def preventSilentlyDiscardingAttributes(value: bool = True) -> None:
        """Raise MassAssignmentException for a key fill() would otherwise leave out."""
        Model._preventsDiscarding = value

    @staticmethod
    def preventLazyLoading(value: bool = True) -> None:
        """Raise LazyLoadingViolationException when a relation of a model that came back with
        others is loaded lazily: the N+1 query that with_() would have avoided. A model fetched
        on its own may still load lazily, as in Laravel. Turn it on outside production:
            Model.preventLazyLoading(not isProduction)"""
        Model._preventsLazyLoading = value

    @staticmethod
    def preventAccessingMissingAttributes(value: bool = True) -> None:
        """Raise MissingAttributeException when reading a column a saved row was not selected
        with, instead of quietly returning None."""
        Model._preventsAccessingMissing = value

    @staticmethod
    def shouldBeStrict(value: bool = True) -> None:
        """All three protections at once: lazy loading, discarded attributes, missing attributes."""
        Model.preventLazyLoading(value)
        Model.preventSilentlyDiscardingAttributes(value)
        Model.preventAccessingMissingAttributes(value)

    @staticmethod
    def preventsLazyLoading() -> bool:
        return Model._preventsLazyLoading

    @staticmethod
    def preventsSilentlyDiscardingAttributes() -> bool:
        return Model._preventsDiscarding

    @staticmethod
    def preventsAccessingMissingAttributes() -> bool:
        return Model._preventsAccessingMissing

    @staticmethod
    def handleLazyLoadingViolationUsing(callback: Callable[[Any, str], Any] | None) -> None:
        """Report instead of raising: callback(model, relationName). Its return value is used as the
        relation's value when it is not None; otherwise the relation is loaded as usual."""
        Model._lazyLoadingViolationHandler = callback

    @staticmethod
    def handleMissingAttributeViolationUsing(callback: Callable[[Any, str], Any] | None) -> None:
        """callback(model, key) runs instead of raising; what it returns is the attribute's value."""
        Model._missingAttributeViolationHandler = callback

    def forceFill(this, attributes: dict[str, Any]) -> Self:
        for key, value in attributes.items():
            this.setAttribute(key, value)
        return this

    def isFillable(this, key: str) -> bool:
        if Model._unguarded:
            return True
        if type(this).usesTableColumns():
            return key in type(this).columns() and key not in type(this).protectedColumns()
        if key in this.fillable:
            return True
        if this.guarded == ["*"] and not this.fillable:
            return False
        if this.fillable:
            return False
        return key not in this.guarded

    def isTotallyGuarded(this) -> bool:
        return not Model._unguarded and not this.fillable and this.guarded == ["*"] and not type(this).usesTableColumns()

    # Columns from the migration ---------------------------------------------

    @classmethod
    def columnTypes(cls) -> dict[str, str]:
        """The table's columns and their types, read from the database the migrations built.
        Read once and remembered until a migration changes a table."""
        try:
            connection = cls.getConnection()
        except Exception:  # noqa: BLE001  (no database configured: no columns)
            return {}
        key = (id(connection), cls.getTable())
        if key not in _columnCache:
            try:
                types = connection.getSchemaBuilder().getColumnTypes(cls.getTable())
            except Exception:  # noqa: BLE001  (the table does not exist yet)
                return {}
            if not types:
                return {}
            _columnCache[key] = types
        return _columnCache[key]

    @classmethod
    def columns(cls) -> list[str]:
        """The table's column names: Post.columns() is ['id', 'title', 'body', ...]."""
        return list(cls.columnTypes())

    @classmethod
    def declaresMassAssignment(cls) -> bool:
        """True when the model, or a parent of it, sets fillable or guarded itself."""
        # Asked on every attribute read, so the answer is kept for as long as the class's own
        # fillable and guarded are the same objects.
        own = vars(cls)
        signature = (own.get("fillable", _UNSET), own.get("guarded", _UNSET))
        remembered = _declaresCache.get(cls)
        if remembered is not None and remembered[0][0] is signature[0] and remembered[0][1] is signature[1]:
            return remembered[1]
        declares = any("fillable" in vars(klass) or "guarded" in vars(klass)
                       for klass in cls.__mro__ if klass is not Model and issubclass(klass, Model))
        _declaresCache[cls] = (signature, declares)
        return declares

    @classmethod
    def usesTableColumns(cls) -> bool:
        """With no fillable or guarded on the model, mass assignment follows the table's columns."""
        return not cls.declaresMassAssignment() and bool(cls.columns())

    @classmethod
    def protectedColumns(cls) -> set[str]:
        """Never mass assigned from the table: the primary key and the timestamps the model keeps."""
        return {column for column in (cls.primaryKey, cls.CREATED_AT, cls.UPDATED_AT, cls.DELETED_AT) if column}

    @classmethod
    def getCasts(cls) -> dict[str, str]:
        """The casts written on the model. A model that takes its columns from its table (no fillable
        or guarded) also gets casts read from the column types: a boolean column reads as True or
        False, a date column as a date, a datetime column as a datetime. Casts written here win."""
        if cls.declaresMassAssignment():
            return cls.casts
        types = cls.columnTypes()
        if not types:
            return cls.casts
        key = (cls, id(types))
        if key not in _castCache:
            inferred = {column: cast for column, columnType in types.items()
                        if (cast := _castForColumnType(columnType))}
            _castCache[key] = {**inferred, **cls.casts}
        return _castCache[key]

    # Dirty tracking ----------------------------------------------------------

    def getDirty(this) -> dict[str, Any]:
        this._mergeCachedCasts()
        return {key: value for key, value in this.attributes.items() if key not in this.original or this.original[key] != value}

    def isDirty(this, *keys: str) -> bool:
        dirty = this.getDirty()
        if not keys:
            return bool(dirty)
        return any(key in dirty for key in keys)

    def isClean(this, *keys: str) -> bool:
        return not this.isDirty(*keys)

    def wasChanged(this, *keys: str) -> bool:
        changed = this.__dict__.get("_changes", {})
        return bool(changed) if not keys else any(key in changed for key in keys)

    def getChanges(this) -> dict[str, Any]:
        return dict(this.__dict__.get("_changes", {}))

    def syncOriginal(this) -> Self:
        this._mergeCachedCasts()
        object.__setattr__(this, "original", dict(this.attributes))
        return this

    # Keys ------------------------------------------------------------------

    def getKey(this) -> Any:
        return this.attributes.get(this.primaryKey)

    def getRouteKey(this) -> Any:
        return this.getAttribute(this.getRouteKeyName())

    @classmethod
    def getRouteKeyName(cls) -> str:
        return cls.primaryKey

    @classmethod
    def resolveRouteBinding(cls, value: Any, field: str | None = None) -> Self | None:
        query = cls._routeBindingQuery(value, field)
        return query.first() if query is not None else None

    @classmethod
    async def _resolveRouteBindingAsync(cls, value: Any, field: str | None = None) -> Self | None:
        query = cls._routeBindingQuery(value, field)
        return await query._firstAsync() if query is not None else None

    @classmethod
    def _routeBindingQuery(cls, value: Any, field: str | None) -> EloquentBuilder[Self] | None:
        column = field or cls.getRouteKeyName()
        if usesUniqueIds(cls) and column in cls().uniqueIds() and not cls().isValidUniqueId(value):
            return None   # a malformed uuid or ulid is a 404, never a database error
        return cls.query().where(cls.qualifyColumn(column), "=", value)

    # Persistence -----------------------------------------------------------

    def save(this) -> bool:
        if this._fireEvent("saving") is False:
            return False
        if this.exists:
            saved = this._performUpdate()
        else:
            saved = this._performInsert()
        if saved:
            this._fireEvent("saved")
            if type(this).touches and not Model.isIgnoringTouch(type(this)):
                this.touchOwners()
            this.syncOriginal()
        return saved

    def saveQuietly(this) -> bool:
        return Model.withoutEvents(this.save)

    def updateQuietly(this, attributes: dict[str, Any] | None = None) -> bool:
        return Model.withoutEvents(lambda: this.update(attributes))

    def deleteQuietly(this) -> bool | None:
        return Model.withoutEvents(this.delete)

    def forceDeleteQuietly(this) -> bool | None:
        return Model.withoutEvents(this.forceDelete)

    def restoreQuietly(this) -> bool:
        return Model.withoutEvents(this.restore)

    def touchQuietly(this, attribute: str | None = None) -> bool:
        return Model.withoutEvents(lambda: this.touch(attribute))

    def incrementQuietly(this, column: str, amount: int | float = 1, extra: dict | None = None) -> int:
        return Model.withoutEvents(lambda: this.increment(column, amount, extra))

    def decrementQuietly(this, column: str, amount: int | float = 1, extra: dict | None = None) -> int:
        return Model.withoutEvents(lambda: this.decrement(column, amount, extra))

    @staticmethod
    def withoutEvents(callback: Callable[[], Any]) -> Any:
        """Run callback with every model event muted (listeners, observers and on* hooks),
        for this thread or task only: Model.withoutEvents(lambda: User.factory().count(50).create())"""
        token = _eventsMuted.set(True)
        try:
            return callback()
        finally:
            _eventsMuted.reset(token)

    # Touching owners ---------------------------------------------------------

    def touchOwners(this) -> None:
        """Update the timestamps of the relations named in `touches`, as Laravel's $touches."""
        for name in type(this).touches:
            if name not in type(this)._relationDeclarations:
                continue
            related = this.getAttribute(name)
            if related is None:
                continue
            owners = related if isinstance(related, Collection) else [related]
            for owner in owners:
                if isinstance(owner, Model) and not Model.isIgnoringTouch(type(owner)):
                    owner.touch()
                    owner.touchOwners()

    @staticmethod
    def withoutTouching(callback: Callable[[], Any]) -> Any:
        """Saves inside callback do not touch any owner's timestamps."""
        return Model.withoutTouchingOn([Model], callback)

    @staticmethod
    def withoutTouchingOn(models: list[type], callback: Callable[[], Any]) -> Any:
        token = _touchesIgnored.set(_touchesIgnored.get() + tuple(models))
        try:
            return callback()
        finally:
            _touchesIgnored.reset(token)

    @staticmethod
    def isIgnoringTouch(modelClass: type | None = None) -> bool:
        ignored = _touchesIgnored.get()
        if not ignored:
            return False
        return any(modelClass is None or issubclass(modelClass, candidate) for candidate in ignored)

    def _performInsert(this) -> bool:
        if usesUniqueIds(type(this)):
            this.setUniqueIds()
        if this._fireEvent("creating") is False:
            return False
        query, values, getsId = this._insertInstruction()
        if getsId:
            this.attributes[this.primaryKey] = query.insertGetId(values, this.primaryKey)
        else:
            query.insert(values)
        this._markInserted()
        this._fireEvent("created")
        return True

    def _insertInstruction(this) -> tuple[Any, dict[str, Any], bool]:
        """Timestamps stamped, then the query, the values and whether the database makes the key."""
        if this.timestamps:
            stamp = now().strftime(this.dateFormat)
            if this.CREATED_AT and this.CREATED_AT not in this.attributes:
                this.attributes[this.CREATED_AT] = stamp
            if this.UPDATED_AT and this.UPDATED_AT not in this.attributes:
                this.attributes[this.UPDATED_AT] = stamp
        query = this._newQueryWithoutScopes().query
        if this.incrementing and this.attributes.get(this.primaryKey) is None:
            return query, {key: value for key, value in this.attributes.items() if key != this.primaryKey}, True
        return query, dict(this.attributes), False

    def _markInserted(this) -> None:
        object.__setattr__(this, "exists", True)
        object.__setattr__(this, "wasRecentlyCreated", True)
        object.__setattr__(this, "_changes", dict(this.attributes))

    def _performUpdate(this) -> bool:
        dirty = this.getDirty()
        if not dirty:
            return True
        if this._fireEvent("updating") is False:
            return False
        dirty = this._stampForUpdate(dirty)
        this._newQueryWithoutScopes().query.where(this.primaryKey, "=", this._originalKey()).update(dirty)
        object.__setattr__(this, "_changes", dirty)
        this._fireEvent("updated")
        return True

    def _stampForUpdate(this, dirty: dict[str, Any]) -> dict[str, Any]:
        if this.timestamps and this.UPDATED_AT and this.UPDATED_AT not in dirty:
            this.attributes[this.UPDATED_AT] = now().strftime(this.dateFormat)
            return this.getDirty()
        return dirty

    def _originalKey(this) -> Any:
        return this.original.get(this.primaryKey, this.getKey())

    def _newQueryWithoutScopes(this) -> EloquentBuilder:
        return EloquentBuilder(type(this).getConnection().table(type(this).getTable()), type(this)).withoutGlobalScopes()

    def newQueryWithoutScopes(this) -> EloquentBuilder:
        return this._newQueryWithoutScopes()

    def update(this, attributes: dict[str, Any] | None = None) -> bool:
        if not this.exists:
            return False
        this.fill(attributes or {})
        return this.save()

    def increment(this, column: str, amount: int | float = 1, extra: dict | None = None) -> int:
        affected = this._newQueryWithoutScopes().query.where(this.primaryKey, "=", this.getKey()).increment(column, amount, extra)
        this._applyIncrement(column, amount, extra)
        return affected

    def _applyIncrement(this, column: str, amount: int | float, extra: dict | None) -> None:
        this.attributes[column] = (this.attributes.get(column) or 0) + amount
        for key, value in (extra or {}).items():
            this.attributes[key] = value
        this.syncOriginal()

    def decrement(this, column: str, amount: int | float = 1, extra: dict | None = None) -> int:
        return this.increment(column, -amount, extra)

    def touch(this, attribute: str | None = None) -> bool:
        """Set updated_at (or the given timestamp column) to now and save."""
        if not this._stampTouch(attribute):
            return False
        return this.save()

    def _stampTouch(this, attribute: str | None) -> bool:
        if attribute is not None:
            this.attributes[attribute] = now().strftime(this.dateFormat)
            return True
        if not this.timestamps or not this.UPDATED_AT:
            return False
        this.attributes[this.UPDATED_AT] = now().strftime(this.dateFormat)
        return True

    def delete(this) -> bool | None:
        if not this.exists:
            return None
        if this._fireEvent("deleting") is False:
            return False
        if this.usesSoftDeletes():
            this._stampSoftDelete()
            this._newQueryWithoutScopes().query.where(this.primaryKey, "=", this.getKey()).update(this.getDirty())
            this.syncOriginal()
        else:
            this._newQueryWithoutScopes().query.where(this.primaryKey, "=", this.getKey()).delete()
            object.__setattr__(this, "exists", False)
        if type(this).touches and not Model.isIgnoringTouch(type(this)):
            this.touchOwners()
        if this.usesSoftDeletes():
            this._fireEvent("trashed")
        this._fireEvent("deleted")
        return True

    def _stampSoftDelete(this) -> None:
        this.attributes[this.DELETED_AT] = now().strftime(this.dateFormat)
        if this.timestamps and this.UPDATED_AT:
            this.attributes[this.UPDATED_AT] = this.attributes[this.DELETED_AT]

    def forceDelete(this) -> bool | None:
        if not this.exists:
            return None
        this._fireEvent("forceDeleting")
        this._newQueryWithoutScopes().query.where(this.primaryKey, "=", this.getKey()).delete()
        object.__setattr__(this, "exists", False)
        this._fireEvent("forceDeleted")
        return True

    def restore(this) -> bool:
        if not this.usesSoftDeletes():
            return False
        if this._fireEvent("restoring") is False:
            return False
        this.attributes[this.DELETED_AT] = None
        saved = this.save()
        this._fireEvent("restored")
        return saved

    def trashed(this) -> bool:
        return this.usesSoftDeletes() and this.attributes.get(this.DELETED_AT) is not None

    def fresh(this, *relations: str) -> Self | None:
        if not this.exists:
            return None
        return this._freshQuery(relations).first()

    def _freshQuery(this, relations: tuple) -> EloquentBuilder:
        query = this._newQueryWithoutScopes().where(this.primaryKey, "=", this.getKey())
        if relations:
            query.with_(*relations)
        return query

    def refresh(this) -> Self:
        return this._refreshFrom(this.fresh())

    def _refreshFrom(this, fresh: "Model | None") -> Self:
        if fresh is not None:
            object.__setattr__(this, "attributes", dict(fresh.attributes))
            object.__setattr__(this, "relations", {})
            object.__setattr__(this, "_castObjectCache", {})
            this.syncOriginal()
        return this

    def replicate(this, exclude: Iterable[str] = ()) -> Self:
        """An unsaved copy without the key and timestamps. Fires `replicating` on the copy."""
        skipped = set(exclude) | {this.primaryKey, this.CREATED_AT, this.UPDATED_AT, this.DELETED_AT}
        if usesUniqueIds(type(this)):
            skipped |= set(this.uniqueIds())
        copy = type(this)()
        copy.forceFill({key: value for key, value in this.attributes.items() if key not in skipped})
        object.__setattr__(copy, "relations", dict(this.relations))
        copy._fireEvent("replicating")
        return copy

    def replicateQuietly(this, exclude: Iterable[str] = ()) -> Self:
        return Model.withoutEvents(lambda: this.replicate(exclude))

    def is_(this, other: Any) -> bool:
        """Laravel's is(); `is` is a Python keyword."""
        return other is not None and type(other) is type(this) and other.getKey() == this.getKey()

    def isNot(this, other: Any) -> bool:
        return not this.is_(other)

    # Persistence, async ----------------------------------------------------------
    # The same steps as save(), delete() and the rest: mass assignment, casts, timestamps, soft
    # deletes and events are shared. Each query is awaited, and so is every listener, observer or
    # on* hook written as `async def`.

    async def _saveAsync(this) -> bool:
        this.__dict__["_loadedAsync"] = True
        if await this._fireEventAsync("saving") is False:
            return False
        if this.exists:
            saved = await this._performUpdateAsync()
        else:
            saved = await this._performInsertAsync()
        if saved:
            await this._fireEventAsync("saved")
            if type(this).touches and not Model.isIgnoringTouch(type(this)):
                await this._touchOwnersAsync()
            this.syncOriginal()
        return saved

    async def _saveQuietlyAsync(this) -> bool:
        return await Model._withoutEventsAsync(this._saveAsync)

    async def _updateQuietlyAsync(this, attributes: dict[str, Any] | None = None) -> bool:
        return await Model._withoutEventsAsync(lambda: this._updateAsync(attributes))

    async def _deleteQuietlyAsync(this) -> bool | None:
        return await Model._withoutEventsAsync(this._deleteAsync)

    async def _forceDeleteQuietlyAsync(this) -> bool | None:
        return await Model._withoutEventsAsync(this._forceDeleteAsync)

    async def _restoreQuietlyAsync(this) -> bool:
        return await Model._withoutEventsAsync(this._restoreAsync)

    async def _touchQuietlyAsync(this, attribute: str | None = None) -> bool:
        return await Model._withoutEventsAsync(lambda: this._touchAsync(attribute))

    async def _incrementQuietlyAsync(this, column: str, amount: int | float = 1, extra: dict | None = None) -> int:
        return await Model._withoutEventsAsync(lambda: this._incrementAsync(column, amount, extra))

    async def _decrementQuietlyAsync(this, column: str, amount: int | float = 1, extra: dict | None = None) -> int:
        return await Model._withoutEventsAsync(lambda: this._decrementAsync(column, amount, extra))

    @staticmethod
    async def _withoutEventsAsync(callback: Callable[[], Any]) -> Any:
        """Model.withoutEvents() for async code: the callback (sync or async) runs, and is awaited,
        with every model event muted for this task."""
        token = _eventsMuted.set(True)
        try:
            return await settle(callback())
        finally:
            _eventsMuted.reset(token)

    @staticmethod
    async def _withoutTouchingAsync(callback: Callable[[], Any]) -> Any:
        """Model.withoutTouching() for async code: saves inside the callback, awaited, touch no owner."""
        return await Model._withoutTouchingOnAsync([Model], callback)

    @staticmethod
    async def _withoutTouchingOnAsync(models: list[type], callback: Callable[[], Any]) -> Any:
        token = _touchesIgnored.set(_touchesIgnored.get() + tuple(models))
        try:
            return await settle(callback())
        finally:
            _touchesIgnored.reset(token)

    async def _performInsertAsync(this) -> bool:
        if usesUniqueIds(type(this)):
            this.setUniqueIds()
        if await this._fireEventAsync("creating") is False:
            return False
        query, values, getsId = this._insertInstruction()
        if getsId:
            this.attributes[this.primaryKey] = await query._insertGetIdAsync(values, this.primaryKey)
        else:
            await query._insertAsync(values)
        this._markInserted()
        await this._fireEventAsync("created")
        return True

    async def _performUpdateAsync(this) -> bool:
        dirty = this.getDirty()
        if not dirty:
            return True
        if await this._fireEventAsync("updating") is False:
            return False
        dirty = this._stampForUpdate(dirty)
        await this._newQueryWithoutScopes().query.where(this.primaryKey, "=", this._originalKey())._updateAsync(dirty)
        object.__setattr__(this, "_changes", dirty)
        await this._fireEventAsync("updated")
        return True

    async def _updateAsync(this, attributes: dict[str, Any] | None = None) -> bool:
        if not this.exists:
            return False
        this.fill(attributes or {})
        return await this._saveAsync()

    async def _incrementAsync(this, column: str, amount: int | float = 1, extra: dict | None = None) -> int:
        affected = await this._newQueryWithoutScopes().query.where(this.primaryKey, "=", this.getKey()) \
            ._incrementAsync(column, amount, extra)
        this._applyIncrement(column, amount, extra)
        return affected

    async def _decrementAsync(this, column: str, amount: int | float = 1, extra: dict | None = None) -> int:
        return await this._incrementAsync(column, -amount, extra)

    async def _touchAsync(this, attribute: str | None = None) -> bool:
        if not this._stampTouch(attribute):
            return False
        return await this._saveAsync()

    async def _touchOwnersAsync(this) -> None:
        """touchOwners(), loading each owner with an awaited query when it is not loaded yet."""
        for name in type(this).touches:
            if name not in type(this)._relationDeclarations:
                continue
            if not this.relationLoaded(name):
                await this._loadAsync(name)
            related = this.relations.get(name)
            if related is None:
                continue
            owners = related if isinstance(related, Collection) else [related]
            for owner in owners:
                if isinstance(owner, Model) and not Model.isIgnoringTouch(type(owner)):
                    await owner._touchAsync()
                    await owner._touchOwnersAsync()

    async def _deleteAsync(this) -> bool | None:
        if not this.exists:
            return None
        if await this._fireEventAsync("deleting") is False:
            return False
        if this.usesSoftDeletes():
            this._stampSoftDelete()
            await this._newQueryWithoutScopes().query.where(this.primaryKey, "=", this.getKey())._updateAsync(this.getDirty())
            this.syncOriginal()
        else:
            await this._newQueryWithoutScopes().query.where(this.primaryKey, "=", this.getKey())._deleteAsync()
            object.__setattr__(this, "exists", False)
        if type(this).touches and not Model.isIgnoringTouch(type(this)):
            await this._touchOwnersAsync()
        if this.usesSoftDeletes():
            await this._fireEventAsync("trashed")
        await this._fireEventAsync("deleted")
        return True

    async def _forceDeleteAsync(this) -> bool | None:
        if not this.exists:
            return None
        await this._fireEventAsync("forceDeleting")
        await this._newQueryWithoutScopes().query.where(this.primaryKey, "=", this.getKey())._deleteAsync()
        object.__setattr__(this, "exists", False)
        await this._fireEventAsync("forceDeleted")
        return True

    async def _restoreAsync(this) -> bool:
        if not this.usesSoftDeletes():
            return False
        if await this._fireEventAsync("restoring") is False:
            return False
        this.attributes[this.DELETED_AT] = None
        saved = await this._saveAsync()
        await this._fireEventAsync("restored")
        return saved

    async def _freshAsync(this, *relations: str) -> Self | None:
        if not this.exists:
            return None
        return await this._freshQuery(relations)._firstAsync()

    async def _refreshAsync(this) -> Self:
        this.__dict__["_loadedAsync"] = True
        return this._refreshFrom(await this._freshAsync())

    # Relationships as methods, named and ordered as Laravel's ----------------------

    @overload
    def hasOne(this, related: type[RelatedT], foreignKey: str | None = None,
               localKey: str | None = None) -> HasOneRelation[RelatedT]: ...
    @overload
    def hasOne(this, related: str, foreignKey: str | None = None,
               localKey: str | None = None) -> HasOneRelation[Any]: ...
    def hasOne(this, related: Any, foreignKey: str | None = None, localKey: str | None = None) -> Any:
        """def profile(this): return this.hasOne(Profile)"""
        return this._relationship(HasOne(related, **_given(foreignKey=foreignKey, localKey=localKey)))

    @overload
    def hasMany(this, related: type[RelatedT], foreignKey: str | None = None,
                localKey: str | None = None) -> HasManyRelation[RelatedT]: ...
    @overload
    def hasMany(this, related: str, foreignKey: str | None = None,
                localKey: str | None = None) -> HasManyRelation[Any]: ...
    def hasMany(this, related: Any, foreignKey: str | None = None, localKey: str | None = None) -> Any:
        """def comments(this): return this.hasMany(Comment)"""
        return this._relationship(HasMany(related, **_given(foreignKey=foreignKey, localKey=localKey)))

    @overload
    def belongsTo(this, related: type[RelatedT], foreignKey: str | None = None, ownerKey: str | None = None,
                  relation: str | None = None) -> BelongsToRelation[RelatedT]: ...
    @overload
    def belongsTo(this, related: str, foreignKey: str | None = None, ownerKey: str | None = None,
                  relation: str | None = None) -> BelongsToRelation[Any]: ...
    def belongsTo(this, related: Any, foreignKey: str | None = None, ownerKey: str | None = None,
                  relation: str | None = None) -> Any:
        """def author(this): return this.belongsTo(User, 'user_id'). Without a foreign key it is the
        method's name plus _id, as in Laravel: def user(this) uses user_id."""
        return this._relationship(BelongsTo(related, **_given(foreignKey=foreignKey, ownerKey=ownerKey)), relation)

    @overload
    def belongsToMany(this, related: type[RelatedT], table: str | None = None, foreignPivotKey: str | None = None,
                      relatedPivotKey: str | None = None, parentKey: str | None = None, relatedKey: str | None = None,
                      relation: str | None = None) -> BelongsToManyRelation[RelatedT]: ...
    @overload
    def belongsToMany(this, related: str, table: str | None = None, foreignPivotKey: str | None = None,
                      relatedPivotKey: str | None = None, parentKey: str | None = None, relatedKey: str | None = None,
                      relation: str | None = None) -> BelongsToManyRelation[Any]: ...
    def belongsToMany(this, related: Any, table: str | None = None, foreignPivotKey: str | None = None,
                      relatedPivotKey: str | None = None, parentKey: str | None = None, relatedKey: str | None = None,
                      relation: str | None = None) -> Any:
        """def roles(this): return this.belongsToMany(Role).withPivot('expires_at').withTimestamps()"""
        options = _given(table=table, foreignPivotKey=foreignPivotKey, relatedPivotKey=relatedPivotKey,
                         parentKey=parentKey, relatedKey=relatedKey)
        return this._relationship(BelongsToMany(related, **options), relation)

    @overload
    def hasManyThrough(this, related: type[RelatedT], through: Any, firstKey: str | None = None,
                       secondKey: str | None = None, localKey: str | None = None,
                       secondLocalKey: str | None = None) -> HasManyThroughRelation[RelatedT]: ...
    @overload
    def hasManyThrough(this, related: str, through: Any, firstKey: str | None = None, secondKey: str | None = None,
                       localKey: str | None = None,
                       secondLocalKey: str | None = None) -> HasManyThroughRelation[Any]: ...
    def hasManyThrough(this, related: Any, through: Any, firstKey: str | None = None, secondKey: str | None = None,
                       localKey: str | None = None, secondLocalKey: str | None = None) -> Any:
        """def deployments(this): return this.hasManyThrough(Deployment, Environment)"""
        options = _given(firstKey=firstKey, secondKey=secondKey, localKey=localKey, secondLocalKey=secondLocalKey)
        return this._relationship(HasManyThrough(related, through, **options))

    @overload
    def hasOneThrough(this, related: type[RelatedT], through: Any, firstKey: str | None = None,
                      secondKey: str | None = None, localKey: str | None = None,
                      secondLocalKey: str | None = None) -> HasOneThroughRelation[RelatedT]: ...
    @overload
    def hasOneThrough(this, related: str, through: Any, firstKey: str | None = None, secondKey: str | None = None,
                      localKey: str | None = None,
                      secondLocalKey: str | None = None) -> HasOneThroughRelation[Any]: ...
    def hasOneThrough(this, related: Any, through: Any, firstKey: str | None = None, secondKey: str | None = None,
                      localKey: str | None = None, secondLocalKey: str | None = None) -> Any:
        options = _given(firstKey=firstKey, secondKey=secondKey, localKey=localKey, secondLocalKey=secondLocalKey)
        return this._relationship(HasOneThrough(related, through, **options))

    @overload
    def morphOne(this, related: type[RelatedT], name: str, type: str | None = None, id: str | None = None,
                 localKey: str | None = None) -> MorphOneRelation[RelatedT]: ...
    @overload
    def morphOne(this, related: str, name: str, type: str | None = None, id: str | None = None,
                 localKey: str | None = None) -> MorphOneRelation[Any]: ...
    def morphOne(this, related: Any, name: str, type: str | None = None, id: str | None = None,
                 localKey: str | None = None) -> Any:
        """def image(this): return this.morphOne(Image, 'imageable')"""
        return this._relationship(MorphOne(related, name, **_given(type=type, id=id, localKey=localKey)))

    @overload
    def morphMany(this, related: type[RelatedT], name: str, type: str | None = None, id: str | None = None,
                  localKey: str | None = None) -> MorphManyRelation[RelatedT]: ...
    @overload
    def morphMany(this, related: str, name: str, type: str | None = None, id: str | None = None,
                  localKey: str | None = None) -> MorphManyRelation[Any]: ...
    def morphMany(this, related: Any, name: str, type: str | None = None, id: str | None = None,
                  localKey: str | None = None) -> Any:
        """def comments(this): return this.morphMany(Comment, 'commentable')"""
        return this._relationship(MorphMany(related, name, **_given(type=type, id=id, localKey=localKey)))

    def morphTo(this, name: str | None = None, type: str | None = None, id: str | None = None,
                ownerKey: str | None = None) -> MorphToRelation[Any]:
        """def commentable(this): return this.morphTo(). The columns are the method's name plus
        _type and _id, as in Laravel."""
        return this._relationship(MorphTo(name, **_given(type=type, id=id, ownerKey=ownerKey)))

    @overload
    def morphToMany(this, related: type[RelatedT], name: str, table: str | None = None,
                    foreignPivotKey: str | None = None, relatedPivotKey: str | None = None,
                    parentKey: str | None = None, relatedKey: str | None = None, relation: str | None = None,
                    inverse: bool = False) -> MorphToManyRelation[RelatedT]: ...
    @overload
    def morphToMany(this, related: str, name: str, table: str | None = None, foreignPivotKey: str | None = None,
                    relatedPivotKey: str | None = None, parentKey: str | None = None, relatedKey: str | None = None,
                    relation: str | None = None, inverse: bool = False) -> MorphToManyRelation[Any]: ...
    def morphToMany(this, related: Any, name: str, table: str | None = None, foreignPivotKey: str | None = None,
                    relatedPivotKey: str | None = None, parentKey: str | None = None, relatedKey: str | None = None,
                    relation: str | None = None, inverse: bool = False) -> Any:
        """def tags(this): return this.morphToMany(Tag, 'taggable')"""
        options = _given(table=table, foreignPivotKey=foreignPivotKey, relatedPivotKey=relatedPivotKey,
                         parentKey=parentKey, relatedKey=relatedKey)
        if inverse:
            return this._relationship(MorphedByMany(related, name, **options), relation)
        return this._relationship(MorphToMany(related, name, **options), relation)

    @overload
    def morphedByMany(this, related: type[RelatedT], name: str, table: str | None = None,
                      foreignPivotKey: str | None = None, relatedPivotKey: str | None = None,
                      parentKey: str | None = None, relatedKey: str | None = None,
                      relation: str | None = None) -> MorphToManyRelation[RelatedT]: ...
    @overload
    def morphedByMany(this, related: str, name: str, table: str | None = None, foreignPivotKey: str | None = None,
                      relatedPivotKey: str | None = None, parentKey: str | None = None, relatedKey: str | None = None,
                      relation: str | None = None) -> MorphToManyRelation[Any]: ...
    def morphedByMany(this, related: Any, name: str, table: str | None = None, foreignPivotKey: str | None = None,
                      relatedPivotKey: str | None = None, parentKey: str | None = None, relatedKey: str | None = None,
                      relation: str | None = None) -> Any:
        """def posts(this): return this.morphedByMany(Post, 'taggable'), on the Tag."""
        options = _given(table=table, foreignPivotKey=foreignPivotKey, relatedPivotKey=relatedPivotKey,
                         parentKey=parentKey, relatedKey=relatedKey)
        return this._relationship(MorphedByMany(related, name, **options), relation)

    def _relationship(this, declaration: RelationDeclaration, name: str | None = None) -> Relation:
        """Bind a declaration made inside a relationship method. Its name is the method's name, as
        Laravel guesses it; for eager loading and has() it is bound without a parent row."""
        running = currentRelation()
        if running is not None:
            declaration.name = name or running[0]
            parent = None if running[1] else this
        else:
            # Called from an ordinary method: name it after that method, bound to this row
            declaration.name = name or sys._getframe(2).f_code.co_name
            parent = this
        return declaration.bind(parent, type(this))

    # Relationships -----------------------------------------------------------

    def _relationValue(this, name: str) -> Any:
        if name in this.relations:
            return this.relations[name]
        if this.__dict__.get("_loadedAsync") and inAsyncCode():
            # loading it would block the event loop on a query: say how to load it instead
            from venomorm.exceptions import LazyLoadingInAsyncCode

            raise LazyLoadingInAsyncCode(type(this).__name__, name)
        if this.__dict__.get("_preventsLazyLoading") and Model._preventsLazyLoading:
            if Model._lazyLoadingViolationHandler is None:
                from venomorm.exceptions import LazyLoadingViolationException

                raise LazyLoadingViolationException(type(this).__name__, name)
            handled = Model._lazyLoadingViolationHandler(this, name)
            if handled is not None:
                return handled
        relation = type(this)._relationDeclarations[name].bind(this)
        value = relation.getResults()
        this.setRelation(name, value)
        return this.relations[name]

    def relation(this, name: str) -> Relation:
        """The relationship object itself: post.relation('comments').create({...})."""
        declaration = type(this)._relationDeclarations.get(name)
        if declaration is None:
            from venomorm.exceptions import RelationNotFound

            raise RelationNotFound(type(this).__name__, name)
        return declaration.bind(this)

    def setRelation(this, name: str, value: Any) -> Self:
        declaration = type(this)._relationDeclarations.get(name)
        if declaration is not None and isinstance(value, Model):
            value.__dict__["_loadedVia"] = (declaration.bind(this), this, name)
        elif declaration is not None and isinstance(value, Collection):
            value = RelatedCollection(value, declaration.bind(this), this, name)
        this.relations[name] = value
        return this

    def unsetRelation(this, name: str) -> Self:
        this.relations.pop(name, None)
        return this

    def relationLoaded(this, name: str) -> bool:
        return name in this.relations

    def getRelations(this) -> dict[str, Any]:
        return dict(this.relations)

    def load(this, *relations: Any) -> Self:
        builder = type(this).query().with_(*relations)
        builder.eagerLoadRelations(Collection([this]))
        return this

    def loadMissing(this, *relations: str) -> Self:
        missing = [name for name in relations if not this.relationLoaded(name.split(".")[0])]
        return this.load(*missing) if missing else this

    async def _loadAsync(this, *relations: Any) -> Self:
        """load(), awaited: `await post.load('comments', 'author.team')`. What async code
        does before reading a relationship it did not eager load."""
        this.__dict__["_loadedAsync"] = True
        builder = type(this).query().with_(*relations)
        await builder._eagerLoadRelationsAsync(Collection([this]))
        return this

    async def _loadMissingAsync(this, *relations: str) -> Self:
        missing = [name for name in relations if not this.relationLoaded(name.split(".")[0])]
        return await this._loadAsync(*missing) if missing else this

    async def _loadCountAsync(this, *relations: Any) -> Self:
        for relation in relations:
            await Collection([this])._loadAggregateAsync(relation, "*", "count")
        return this

    async def _loadAggregateAsync(this, relations: Any, column: str, function: str) -> Self:
        """loadAggregate(), awaited: `await post.loadSum('comments', 'votes')`."""
        await Collection([this])._loadAggregateAsync(relations, column, function)
        return this

    async def _loadSumAsync(this, relations: Any, column: str) -> Self:
        return await this._loadAggregateAsync(relations, column, "sum")

    async def _loadAvgAsync(this, relations: Any, column: str) -> Self:
        return await this._loadAggregateAsync(relations, column, "avg")

    async def _loadMinAsync(this, relations: Any, column: str) -> Self:
        return await this._loadAggregateAsync(relations, column, "min")

    async def _loadMaxAsync(this, relations: Any, column: str) -> Self:
        return await this._loadAggregateAsync(relations, column, "max")

    async def _loadExistsAsync(this, *relations: Any) -> Self:
        for relation in relations:
            await this._loadAggregateAsync(relation, "*", "exists")
        return this

    def loadAggregate(this, relations: Any, column: str, function: str) -> Self:
        """Fill in an aggregate of a relation on a model already in hand: post.loadSum('comments', 'votes')."""
        Collection([this]).loadAggregate(relations, column, function)
        return this

    def loadCount(this, *relations: Any) -> Self:
        for relation in relations:
            this.loadAggregate(relation, "*", "count")
        return this

    def loadSum(this, relations: Any, column: str) -> Self:
        return this.loadAggregate(relations, column, "sum")

    def loadAvg(this, relations: Any, column: str) -> Self:
        return this.loadAggregate(relations, column, "avg")

    def loadMin(this, relations: Any, column: str) -> Self:
        return this.loadAggregate(relations, column, "min")

    def loadMax(this, relations: Any, column: str) -> Self:
        return this.loadAggregate(relations, column, "max")

    def loadExists(this, *relations: Any) -> Self:
        for relation in relations:
            this.loadAggregate(relation, "*", "exists")
        return this

    # Serialisation -----------------------------------------------------------

    def toDict(this) -> dict[str, Any]:
        data: dict[str, Any] = {}
        for key, value in this.attributes.items():
            if this.visible and key not in this.visible:
                continue
            if key in this.hidden:
                continue
            data[key] = _serialisable(this._castAttribute(key, value))
        for key in this.getAppends():
            data[key] = _serialisable(this.getAttribute(key))
        for name, value in this.relations.items():
            if name in this.hidden:
                continue
            if value is None:
                data[name] = None
            elif isinstance(value, Collection):
                data[name] = value.toDict()
            elif hasattr(value, "toDict"):
                data[name] = value.toDict()
            else:
                data[name] = value
        if this.pivot is not None:
            data["pivot"] = this.pivot.toDict()
        return data

    def toArray(this) -> dict[str, Any]:
        return this.toDict()

    def toJson(this, **options: Any) -> str:
        return json.dumps(this.toDict(), default=_jsonDefault, **options)

    def only(this, *keys: str) -> dict[str, Any]:
        return {key: this.getAttribute(key) for key in keys}

    def append(this, *attributes: Any) -> Self:
        """Add accessors to this model's serialised output: user.append('initials').toDict()."""
        names = [name for group in attributes for name in ([group] if isinstance(group, str) else group)]
        current = list(this.__dict__.get("_appends", type(this).appends))
        object.__setattr__(this, "_appends", current + [name for name in names if name not in current])
        return this

    def setAppends(this, attributes: list[str]) -> Self:
        object.__setattr__(this, "_appends", list(attributes))
        return this

    def getAppends(this) -> list[str]:
        return list(this.__dict__.get("_appends", type(this).appends))

    def makeHidden(this, *keys: str) -> Self:
        object.__setattr__(this, "hidden", list(this.hidden) + list(keys))
        return this

    def makeVisible(this, *keys: str) -> Self:
        object.__setattr__(this, "hidden", [key for key in this.hidden if key not in keys])
        return this

    def __eq__(this, other: Any) -> bool:
        return isinstance(other, Model) and this.is_(other) and (this.getKey() is not None or this.attributes == other.attributes)

    def __hash__(this) -> int:
        return hash((type(this).__name__, this.getKey()))

    def __repr__(this) -> str:
        return f"{type(this).__name__}({this.toDict()!r})"

    def __getstate__(this) -> dict[str, Any]:
        """What a pickled model keeps, in a queued job for one: its attributes and its loaded
        relationships, without the relationship object a value came through, which holds the
        database connection."""
        state = dict(this.__dict__)
        state.pop("_loadedVia", None)
        return state

    # Events --------------------------------------------------------------------

    def _fireEvent(this, event: str) -> Any:
        if _eventsMuted.get():
            return True
        for handler in this._eventHandlers(event):
            if handler() is False:
                return False
        return True

    async def _fireEventAsync(this, event: str) -> Any:
        """_fireEvent() for the async methods: the same listeners, observers and on* hooks in the
        same order, and the ones written as `async def` are awaited. False from any one stops it."""
        if _eventsMuted.get():
            return True
        for handler in this._eventHandlers(event):
            if await settle(handler()) is False:
                return False
        return True

    def _eventHandlers(this, event: str) -> Iterator[Callable[[], Any]]:
        """Every handler of an event, each ready to call with no arguments: the listeners and
        observers first, then the model's own on* hook."""
        for listener in type(this)._listeners.get(event, []):
            yield lambda listener=listener: listener(this)
        # The hook is looked for on the classes first. Asking the instance for a name it does not
        # have would go through the attribute and column lookup, once for every row read.
        hookName = "on" + event[:1].upper() + event[1:]
        hook = None
        if any(hookName in vars(klass) for klass in type(this).__mro__):
            hook = getattr(this, hookName, None)
        if callable(hook):
            yield hook


RelatedModel = TypeVar("RelatedModel", bound="Model")


class RelatedCollection(Collection[RelatedModel]):
    """What a to-many relationship reads as: a Collection that remembers the relationship it came
    from, so `post.comments()` works. RelatedCollection[Comment] in a type hint."""

    def __init__(this, items: Iterable[Any], relation: Relation, parent: "Model", name: str) -> None:
        super().__init__(items)
        this.relation = relation
        this.parent = parent
        this.name = name

    def __call__(this) -> Relation[RelatedModel]:
        this.parent.unsetRelation(this.name)
        return this.relation

    def __reduce__(this) -> tuple:
        # Pickles as a plain Collection: the relationship holds the database connection.
        return (Collection, (list(this),))


_RelatedCollection = RelatedCollection  # the name earlier releases used


def _plainForDatabase(value: Any, dateFormat: str) -> Any:
    if isinstance(value, datetime.datetime):
        return value.strftime(dateFormat)
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, (dict, list)):
        return json.dumps(value, default=str)
    if isinstance(value, Model):
        return value.getKey()
    return value


def _serialisable(value: Any) -> Any:
    if isinstance(value, datetime.datetime):
        return value.strftime("%Y-%m-%dT%H:%M:%S")
    if isinstance(value, datetime.date):
        return value.isoformat()
    return value


# Make a model with no results raise the right thing when iterated by mistake
ModelNotFound.__module__ = "venomorm"


_columnCache: dict[tuple[int, str], dict[str, str]] = {}
_castCache: dict[tuple[type, int], dict[str, str]] = {}
_declaresCache: dict[type, tuple[tuple[Any, Any], bool]] = {}
_UNSET = object()
_DATE_CASTS = ("datetime", "immutable_datetime", "date", "immutable_date", "timestamp")


def flushColumnCache() -> None:
    """Forget the columns read so far; the schema builder calls this after every change."""
    _columnCache.clear()
    _castCache.clear()
    _declaresCache.clear()


def _castForColumnType(columnType: str) -> str | None:
    if columnType in ("boolean", "bool", "tinyint(1)"):
        return "boolean"
    if columnType in ("json", "jsonb"):
        return "array"
    if columnType == "date":
        return "date"
    if columnType.startswith(("datetime", "timestamp")):
        return "datetime"
    return None


def scopeKey(scope: Any) -> str:
    """The name a global scope is stored under: its class name, or the name it was given."""
    if isinstance(scope, str):
        return scope
    if scope is SoftDeletes:
        return "softDeletes"
    if isinstance(scope, type):
        return scope.__name__
    if callable(scope) and not hasattr(scope, "apply"):
        return f"closure:{id(scope)}"
    return type(scope).__name__


def _callClassHook(cls: type, name: str) -> None:
    """booting / booted may be written with or without @classmethod."""
    hook = inspect.getattr_static(cls, name, None)
    if isinstance(hook, (classmethod, staticmethod)):
        getattr(cls, name)()
    elif inspect.isfunction(hook):
        hook(cls)


def _afterCommitHandler(handler: Callable[[Any], Any]) -> Callable[[Any], Any]:
    def waitForCommit(model: Any) -> Any:
        # what a handler run right away returns comes back, so an async save can await it
        return type(model).getConnection().afterCommit(lambda: handler(model))

    return waitForCommit


def usesUniqueIds(cls: type) -> bool:
    """True for a model using HasUuids, HasVersion4Uuids or HasUlids. Read from the class
    dictionaries, because an unknown class attribute on a model starts a query."""
    return any(base.__dict__.get("usesUniqueIds", False) for base in cls.__mro__)
