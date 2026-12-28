"""Relationships, declared on a model as class attributes, or written as methods as in Laravel:

    class Post(Model):
        def comments(this):
            return this.hasMany(Comment)

or as class attributes:

    class Post(Model):
        author   = BelongsTo('User')
        comments = HasMany('Comment')
        tags     = BelongsToMany('Tag').withTimestamps()

    class User(Model):
        latestPost   = HasOne('Post').latestOfMany()
        postComments = HasManyThrough('Comment', 'Post')
        image        = MorphOne('Image', 'imageable')

    class Comment(Model):
        commentable = MorphTo()

Both kinds behave the same. Reading `post.comments` runs the query once and caches the Collection on the
instance. Calling `post.comments()` returns the relationship itself, for
`post.comments().where(...)` or `post.comments().create(...)`. Related models can
be named by string so files do not need to import each other in a circle.

In async code reading `post.comments` cannot run a query without blocking the event loop, so
it must be loaded first: `await Post.with_('comments').get()`, `await post.load('comments')`,
or asked for directly with `await post.comments().get()`.
"""

from __future__ import annotations

import contextvars
import dis
import functools
import sys
from typing import TYPE_CHECKING, Any, Callable, Generic, Self, TypeVar

from venomorm.casts import now
from venomorm.collection import Collection
from venomorm.support import plural, snake
from venomorm.awaitable import awaitable

if TYPE_CHECKING:
    from venomorm.eloquent import EloquentBuilder
    from venomorm.model import Model

    # For a type checker a relationship is a query for the related model with methods of its own
    # on top, so post.comments().where(...).first() is a Comment or None. When the app runs,
    # Relation.__getattr__ forwards to the query.
    RelatedQuery = EloquentBuilder
else:
    RelatedQuery = Generic

RelatedT = TypeVar("RelatedT", bound="Model")


class RelationDeclaration:
    """The class attribute. Builds a Relation bound to one parent instance on demand."""

    relationClass: type["Relation"]

    def __init__(this, related: Any = None, **options: Any) -> None:
        this.related = related
        this.options = options
        this.name: str | None = None
        this.pivotColumns: list[str] = []
        this.pivotTimestamps = False

    def __set_name__(this, owner: type, name: str) -> None:
        this.name = name

    def __get__(this, instance: "Model | None", owner: type) -> Any:
        if instance is None:
            return this
        if _calledRightAway(sys._getframe(1), this.name):
            # post.comments(): the relationship, as in Laravel, without loading the rows first.
            # It also works when nothing is related yet: user.profile().create({...}).
            instance.unsetRelation(this.name)
            return functools.partial(instance.relation, this.name)
        return instance._relationValue(this.name)

    def __set__(this, instance: "Model", value: Any) -> None:
        instance.setRelation(this.name, value)

    def resolveRelated(this) -> type["Model"]:
        from venomorm.model import Model

        if isinstance(this.related, str):
            return Model._resolveModelName(this.related)
        return this.related

    def bind(this, parent: "Model", parentClass: type["Model"] | None = None) -> "Relation":
        relation = this.relationClass(this, parent, parentClass or type(parent))
        for name, arguments, keywordArguments in this.__dict__.get("_declaredChain", []):
            getattr(relation, name)(*arguments, **keywordArguments)
        return relation

    def __getattr__(this, name: str) -> Any:
        """Any other relation or query method chained on the declaration is remembered and
        applied to every relation it builds: comments = HasMany('Comment').where('approved', True)
        or roles = BelongsToMany('Role').wherePivot('active', True).orderByPivot('created_at')."""
        if name.startswith("_"):
            raise AttributeError(name)

        def remember(*arguments: Any, **keywordArguments: Any) -> "RelationDeclaration":
            this.__dict__.setdefault("_declaredChain", []).append((name, arguments, keywordArguments))
            return this

        return remember

    # Chainable declaration options, as in Laravel

    def withPivot(this, *columns: str) -> "RelationDeclaration":
        this.pivotColumns += list(columns)
        return this

    def withTimestamps(this) -> "RelationDeclaration":
        this.pivotTimestamps = True
        return this

    def withDefault(this, attributes: dict | Callable | bool = True) -> "RelationDeclaration":
        this.options["default"] = attributes
        return this


@functools.lru_cache(maxsize=4096)
def _attributeLoads(code: Any) -> dict[int, tuple[Any, bool]]:
    """For each attribute read in this code: its name, and whether the very next step calls the
    result with no arguments, as in `post.comments()`."""
    found: dict[int, tuple[Any, bool]] = {}
    instructions = list(dis.get_instructions(code))
    for index, instruction in enumerate(instructions[:-1]):
        if instruction.opname in ("LOAD_ATTR", "LOAD_METHOD"):
            following = instructions[index + 1]
            # From Python 3.12 the read says itself whether it is a method call: its lowest bit. Without it,
            # `for tag in post.tags` in a generator ends in the same empty CALL on Python 3.15.
            readsMethod = instruction.opname == "LOAD_METHOD" or sys.version_info < (3, 12) or bool(instruction.arg & 1)
            found[instruction.offset] = (instruction.argval,
                                         readsMethod and following.opname in ("CALL", "PRECALL") and following.arg == 0)
    return found


def _calledRightAway(frame: Any, name: str | None) -> bool:
    """True when the caller reads the relationship only to call it: post.comments(). Any doubt
    means False, and the rows load as they would for post.comments."""
    try:
        entry = _attributeLoads(frame.f_code).get(frame.f_lasti)
    except Exception:  # noqa: BLE001  (an interpreter whose bytecode reads differently)
        return False
    return entry is not None and entry[0] == name and entry[1]


# While a relationship method runs: its name, and whether it runs for eager loading or has()
# (no parent row to constrain by), as Laravel's Relation::noConstraints does.
_currentRelation: contextvars.ContextVar[tuple[str, bool] | None] = contextvars.ContextVar("venomorm_relation", default=None)


def currentRelation() -> tuple[str, bool] | None:
    return _currentRelation.get()


class RelationMethod(RelationDeclaration):
    """A relationship written as a method, as Laravel writes them:

        def comments(this):
            return this.hasMany(Comment)

    `post.comments` reads the related rows (loaded once and remembered), `post.comments()`
    is the relationship, and eager loading, has() and withCount() find it by name."""

    def __init__(this, function: Callable[..., Any], name: str | None = None) -> None:
        super().__init__(None)
        this.function = function
        this.name = name or function.__name__
        this.__doc__ = function.__doc__
        this.__wrapped__ = function

    def bind(this, parent: "Model | None", parentClass: type["Model"] | None = None) -> "Relation":
        owner = parentClass or type(parent)
        target = parent if parent is not None else owner()
        token = _currentRelation.set((this.name, parent is None))
        try:
            relation = this.function(target)
        finally:
            _currentRelation.reset(token)
        if not isinstance(relation, Relation):
            raise TypeError(f"{owner.__name__}.{this.name}() looks like a relationship but returned "
                            f"{type(relation).__name__}. A relationship method returns this.hasMany(...), "
                            "this.belongsTo(...) or another relationship, optionally with where() and the like.")
        return relation

    def resolveRelated(this) -> type["Model"]:
        raise TypeError(f"{this.name} is a relationship method: bind it to a model to see what it relates to.")


_morphMap: dict[str, Any] = {}


@awaitable
class Relation(RelatedQuery[RelatedT]):
    """Base: a query against the related model constrained by one parent.
    HasManyRelation[Comment] in a type hint is a relationship to comments."""

    @staticmethod
    def morphMap(mapping: dict[str, Any] | None = None, merge: bool = True) -> dict[str, Any]:
        """Short names stored in `*_type` columns instead of class names, as in Laravel:
        Relation.morphMap({'post': 'Post', 'video': Video})."""
        if mapping is not None:
            if not merge:
                _morphMap.clear()
            _morphMap.update(mapping)
        return dict(_morphMap)

    @staticmethod
    def getMorphedModel(alias: str) -> type["Model"]:
        """The model class a stored `*_type` value names."""
        from venomorm.model import Model

        target = _morphMap.get(alias, alias)
        return Model._resolveModelName(target) if isinstance(target, str) else target

    def __init__(this, declaration: RelationDeclaration, parent: "Model", parentClass: type["Model"]) -> None:
        this.declaration = declaration
        this.parent = parent
        this.parentClass = parentClass
        this.relatedClass = declaration.resolveRelated()
        this.query: EloquentBuilder = this.relatedClass.query()
        this.addConstraints()

    # Each kind fills these in

    def addConstraints(this) -> None:
        raise NotImplementedError

    def addEagerConstraints(this, models: Collection) -> None:
        raise NotImplementedError

    def match(this, models: Collection, results: Collection, name: str) -> None:
        raise NotImplementedError

    def getResults(this) -> Any:
        raise NotImplementedError

    async def _getResultsAsync(this) -> Any:
        """What reading the relationship gives, awaited: a Collection, a model or None."""
        raise NotImplementedError

    def existenceQuery(this, parentClass: type["Model"]) -> "EloquentBuilder":
        raise NotImplementedError

    def defaultValue(this) -> Any:
        return None

    # Constraints written inside a relationship method, such as
    # `return this.hasMany(Comment).where('approved', True)`, are remembered so eager
    # loads and has()/whereHas()/withCount() apply them too.

    def _remember(this, name: str, arguments: tuple, keywordArguments: dict) -> None:
        this.__dict__.setdefault("_chained", []).append((name, arguments, keywordArguments))

    def applyChainedConstraints(this, query: "EloquentBuilder") -> "EloquentBuilder":
        for name, arguments, keywordArguments in this.__dict__.get("_chained", []):
            getattr(query, name)(*arguments, **keywordArguments)
        return query

    def _resetWheres(this) -> None:
        query = this.query.query
        query.wheres, query.bindings["where"] = [], []
        this.__dict__["_wheresCleared"] = True

    def existenceQueryWithConstraints(this, parentClass: type["Model"]) -> "EloquentBuilder":
        return this.applyChainedConstraints(this.existenceQuery(parentClass))

    def withDefault(this, attributes: dict | Callable | bool = True) -> Self:
        """An empty model instead of None when nothing is related: this.belongsTo(User).withDefault()."""
        this.declaration.options["default"] = attributes
        return this

    # Shared machinery

    def eagerLoad(this, models: Collection, name: str, constraint: Callable | None, nested: dict) -> None:
        this._prepareEagerLoad(models, constraint, nested)
        this._matchEager(models, this.eagerResults(), name)

    async def _eagerLoadAsync(this, models: Collection, name: str, constraint: Callable | None, nested: dict) -> None:
        """eagerLoad(), with the one query awaited: the constraints and the matching are the same code."""
        this._prepareEagerLoad(models, constraint, nested)
        this._matchEager(models, await this._eagerResultsAsync(), name)

    def _prepareEagerLoad(this, models: Collection, constraint: Callable | None, nested: dict) -> None:
        this.addEagerConstraints(models)
        if this.__dict__.get("_wheresCleared"):
            this.applyChainedConstraints(this.query)
        if constraint is not None:
            constraint(this.query)
        if nested:
            this.query.with_(nested)

    def _matchEager(this, models: Collection, results: Collection, name: str) -> None:
        this.match(models, results, name)

    def eagerPartitionColumn(this) -> str | None:
        """The column a limit inside an eager load counts per: each parent gets its own limit."""
        return None

    def eagerResults(this) -> Collection:
        """query.get(), except that limit() and offset() in an eager load constraint apply per
        parent, as Laravel 11 does with a row_number() window: with_({'posts': lambda q: q.latest().limit(3)})
        gives every user their three latest posts, not three posts in all."""
        query = this.query
        base = query.query
        partition = this.eagerPartitionColumn()
        if partition is None or (base.limitValue is None and not base.offsetValue):
            return query.get()
        return _limitedPerParent(query, partition)

    async def _eagerResultsAsync(this) -> Collection:
        query = this.query
        base = query.query
        partition = this.eagerPartitionColumn()
        if partition is None or (base.limitValue is None and not base.offsetValue):
            return await query._getAsync()
        return _withoutRowNumbers(await _limitedPerParentQuery(query, partition)._getAsync())

    def get(this, *columns: Any) -> Collection[RelatedT]:
        return this.query.get(*columns)

    async def _getAsync(this, *columns: Any) -> Collection[RelatedT]:
        """`await post.comments().get()`: the related rows, from a query of its own."""
        return await this.query._getAsync(*columns)

    def getQuery(this) -> "EloquentBuilder":
        return this.query

    def getRelated(this) -> type["Model"]:
        return this.relatedClass

    def __getattr__(this, name: str) -> Any:
        target = getattr(this.query, name)
        if not callable(target):
            return target

        def forward(*arguments: Any, **keywordArguments: Any) -> Any:
            result = target(*arguments, **keywordArguments)
            if result is this.query:
                this._remember(name, arguments, keywordArguments)
                return this
            return result
        return forward

    def __repr__(this) -> str:
        return f"<{type(this).__name__} {this.parentClass.__name__}.{this.declaration.name} -> {this.relatedClass.__name__}>"


def _keysOf(models: Collection, key: str) -> list[Any]:
    seen: list[Any] = []
    for model in models:
        value = model.getAttribute(key)
        if value is not None and value not in seen:
            seen.append(value)
    return seen


@awaitable
class HasOneOrMany(Relation[RelatedT]):
    def foreignKey(this) -> str:
        return this.declaration.options.get("foreignKey") or f"{snake(this.parentClass.__name__)}_id"

    def localKey(this) -> str:
        return this.declaration.options.get("localKey") or this.parentClass.primaryKey

    def addConstraints(this) -> None:
        if this.parent is not None:
            this.query.where(this.relatedClass.qualifyColumn(this.foreignKey()), "=", this.parent.getAttribute(this.localKey()))
            this.query.whereNotNull(this.relatedClass.qualifyColumn(this.foreignKey()))

    def addEagerConstraints(this, models: Collection) -> None:
        this._resetWheres()
        this.query.whereIn(this.relatedClass.qualifyColumn(this.foreignKey()), _keysOf(models, this.localKey()))

    def eagerPartitionColumn(this) -> str | None:
        return this.relatedClass.qualifyColumn(this.foreignKey())

    def existenceQuery(this, parentClass: type["Model"]) -> "EloquentBuilder":
        query = this.relatedClass.query()
        query.whereColumn(this.relatedClass.qualifyColumn(this.foreignKey()), "=", parentClass.qualifyColumn(this.localKey()))
        return query

    def _groupResults(this, results: Collection) -> dict[Any, Collection]:
        grouped: dict[Any, Collection] = {}
        for related in results:
            grouped.setdefault(related.getAttribute(this.foreignKey()), Collection()).append(related)
        return grouped

    # Writing through the relation

    def make(this, attributes: dict | None = None) -> RelatedT:
        instance = this.relatedClass(attributes or {})
        instance.setAttribute(this.foreignKey(), this.parent.getAttribute(this.localKey()))
        return instance

    def create(this, attributes: dict | None = None) -> RelatedT:
        instance = this.make(attributes)
        instance.save()
        return instance

    def createMany(this, records: list[dict]) -> Collection[RelatedT]:
        return Collection([this.create(record) for record in records])

    def save(this, model: "Model") -> "Model":
        model.setAttribute(this.foreignKey(), this.parent.getAttribute(this.localKey()))
        model.save()
        return model

    def saveMany(this, models: list["Model"]) -> Collection:
        return Collection([this.save(model) for model in models])

    def firstOrCreate(this, attributes: dict, values: dict | None = None) -> RelatedT:
        found = this.query.clone().where(attributes).first()
        return found if found is not None else this.create({**attributes, **(values or {})})

    def updateOrCreate(this, attributes: dict, values: dict | None = None) -> RelatedT:
        found = this.query.clone().where(attributes).first()
        if found is None:
            return this.create({**attributes, **(values or {})})
        found.fill(values or {}).save()
        return found

    async def _createAsync(this, attributes: dict | None = None) -> RelatedT:
        instance = this.make(attributes)
        await instance._saveAsync()
        return instance

    async def _createManyAsync(this, records: list[dict]) -> Collection[RelatedT]:
        return Collection([await this._createAsync(record) for record in records])

    async def _saveAsync(this, model: "Model") -> "Model":
        model.setAttribute(this.foreignKey(), this.parent.getAttribute(this.localKey()))
        await model._saveAsync()
        return model

    async def _saveManyAsync(this, models: list["Model"]) -> Collection:
        return Collection([await this._saveAsync(model) for model in models])

    async def _firstOrCreateAsync(this, attributes: dict, values: dict | None = None) -> RelatedT:
        found = await this.query.clone().where(attributes)._firstAsync()
        return found if found is not None else await this._createAsync({**attributes, **(values or {})})

    async def _updateOrCreateAsync(this, attributes: dict, values: dict | None = None) -> RelatedT:
        found = await this.query.clone().where(attributes)._firstAsync()
        if found is None:
            return await this._createAsync({**attributes, **(values or {})})
        await found.fill(values or {})._saveAsync()
        return found


@awaitable
class HasManyRelation(HasOneOrMany[RelatedT]):
    def getResults(this) -> Collection:
        return this.query.get()

    async def _getResultsAsync(this) -> Collection:
        return await this.query._getAsync()

    def match(this, models: Collection, results: Collection, name: str) -> None:
        grouped = this._groupResults(results)
        for model in models:
            model.setRelation(name, grouped.get(model.getAttribute(this.localKey()), Collection()))

    def defaultValue(this) -> Collection:
        return Collection()


@awaitable
class HasOneRelation(HasOneOrMany[RelatedT]):
    """One related row. Declared with latestOfMany()/oldestOfMany()/ofMany() it picks the
    newest, oldest, largest or smallest of many rows, in SQL, for lazy and eager loads alike."""

    def addConstraints(this) -> None:
        super().addConstraints()
        this._constrainOfMany()

    def addEagerConstraints(this, models: Collection) -> None:
        super().addEagerConstraints(models)
        this._constrainOfMany()

    def _constrainOfMany(this) -> None:
        ofMany = this.declaration.options.get("ofMany")
        if ofMany is None:
            return
        column, aggregate = ofMany
        grammar = this.query.query.grammar
        table = this.relatedClass.getTable()
        sql = (f"{grammar.wrap(table + '.' + column)} = (select {aggregate}({grammar.wrap('of_many.' + column)}) "
               f"from {grammar.wrapTable(table)} as {grammar.wrapValue('of_many')} "
               f"where {grammar.wrap('of_many.' + this.foreignKey())} = {grammar.wrap(table + '.' + this.foreignKey())}"
               f"{this._ofManyExtraSql(grammar)}{this._ofManySoftDeleteSql(grammar)})")
        this.query.query.whereRaw(sql, this._ofManyExtraBindings())

    def latestOfMany(this, column: str = "id") -> "HasOneRelation":
        return this.ofMany(column, "max")

    def oldestOfMany(this, column: str = "id") -> "HasOneRelation":
        return this.ofMany(column, "min")

    def ofMany(this, column: str = "id", aggregate: str = "max") -> "HasOneRelation":
        """this.hasOne(Order).ofMany('price', 'max'): one row picked out of many, in SQL."""
        if aggregate.lower() not in ("max", "min"):
            raise ValueError("ofMany() takes the aggregate 'max' or 'min'.")
        this.declaration.options["ofMany"] = (column, aggregate.lower())
        this._constrainOfMany()
        return this

    def _ofManyExtraSql(this, grammar: Any) -> str:
        return ""

    def _ofManySoftDeleteSql(this, grammar: Any) -> str:
        from venomorm.model import SoftDeletes

        if issubclass(this.relatedClass, SoftDeletes):
            return f" and {grammar.wrap('of_many.' + this.relatedClass.DELETED_AT)} is null"
        return ""

    def _ofManyExtraBindings(this) -> list[Any]:
        return []

    def getResults(this) -> Any:
        return this.query.first() or this._default()

    async def _getResultsAsync(this) -> Any:
        return (await this.query._firstAsync()) or this._default()

    def match(this, models: Collection, results: Collection, name: str) -> None:
        grouped = this._groupResults(results)
        for model in models:
            matches = grouped.get(model.getAttribute(this.localKey()))
            model.setRelation(name, matches[0] if matches else this._default())

    def _default(this) -> Any:
        default = this.declaration.options.get("default")
        if not default:
            return None
        instance = this.relatedClass({} if default is True else (default(this.parent) if callable(default) else dict(default)))
        return instance


@awaitable
class BelongsToRelation(Relation[RelatedT]):
    def foreignKey(this) -> str:
        return this.declaration.options.get("foreignKey") or f"{snake(this.declaration.name or this.relatedClass.__name__)}_id"

    def ownerKey(this) -> str:
        return this.declaration.options.get("ownerKey") or this.relatedClass.primaryKey

    def addConstraints(this) -> None:
        if this.parent is not None:
            this.query.where(this.relatedClass.qualifyColumn(this.ownerKey()), "=", this.parent.getAttribute(this.foreignKey()))

    def addEagerConstraints(this, models: Collection) -> None:
        this._resetWheres()
        this.query.whereIn(this.relatedClass.qualifyColumn(this.ownerKey()), _keysOf(models, this.foreignKey()))

    def existenceQuery(this, parentClass: type["Model"]) -> "EloquentBuilder":
        query = this.relatedClass.query()
        query.whereColumn(this.relatedClass.qualifyColumn(this.ownerKey()), "=", parentClass.qualifyColumn(this.foreignKey()))
        return query

    def getResults(this) -> Any:
        if this.parent.getAttribute(this.foreignKey()) is None:
            return this._default()
        return this.query.first() or this._default()

    async def _getResultsAsync(this) -> Any:
        if this.parent.getAttribute(this.foreignKey()) is None:
            return this._default()
        return (await this.query._firstAsync()) or this._default()

    def match(this, models: Collection, results: Collection, name: str) -> None:
        byKey = {related.getAttribute(this.ownerKey()): related for related in results}
        for model in models:
            model.setRelation(name, byKey.get(model.getAttribute(this.foreignKey()), this._default()))

    def _default(this) -> Any:
        default = this.declaration.options.get("default")
        if not default:
            return None
        return this.relatedClass({} if default is True else (default(this.parent) if callable(default) else dict(default)))

    def associate(this, model: "Model | Any") -> "Model":
        key = model.getAttribute(this.ownerKey()) if hasattr(model, "getAttribute") else model
        this.parent.setAttribute(this.foreignKey(), key)
        if hasattr(model, "getAttribute"):
            this.parent.setRelation(this.declaration.name, model)
        return this.parent

    def dissociate(this) -> "Model":
        this.parent.setAttribute(this.foreignKey(), None)
        this.parent.setRelation(this.declaration.name, None)
        return this.parent


class Pivot:
    """The row from the pivot table, reachable as `tag.pivot`."""

    def __init__(this, attributes: dict[str, Any]) -> None:
        this.attributes = attributes

    def __getattr__(this, name: str) -> Any:
        try:
            return this.attributes[name]
        except KeyError as missing:
            raise AttributeError(name) from missing

    def toDict(this) -> dict[str, Any]:
        return dict(this.attributes)

    def __repr__(this) -> str:
        return f"Pivot({this.attributes!r})"


@awaitable
class BelongsToManyRelation(Relation[RelatedT]):
    def table(this) -> str:
        if this.declaration.options.get("table"):
            return this.declaration.options["table"]
        names = sorted([snake(this.parentClass.__name__), snake(this.relatedClass.__name__)])
        return "_".join(names)

    def foreignPivotKey(this) -> str:
        return this.declaration.options.get("foreignPivotKey") or f"{snake(this.parentClass.__name__)}_id"

    def relatedPivotKey(this) -> str:
        return this.declaration.options.get("relatedPivotKey") or f"{snake(this.relatedClass.__name__)}_id"

    def parentKey(this) -> str:
        return this.declaration.options.get("parentKey") or this.parentClass.primaryKey

    def relatedKey(this) -> str:
        return this.declaration.options.get("relatedKey") or this.relatedClass.primaryKey

    def pivotColumns(this) -> list[str]:
        columns = [this.foreignPivotKey(), this.relatedPivotKey()] + list(this.declaration.pivotColumns)
        if this.declaration.pivotTimestamps:
            columns += ["created_at", "updated_at"]
        return list(dict.fromkeys(columns))

    def withPivot(this, *columns: str) -> "BelongsToManyRelation":
        """this.belongsToMany(Role).withPivot('expires_at'): read these pivot columns too."""
        this.declaration.pivotColumns += list(columns)
        this._selectWithPivot()
        return this

    def withTimestamps(this) -> "BelongsToManyRelation":
        this.declaration.pivotTimestamps = True
        this._selectWithPivot()
        return this

    def wherePivot(this, column: str, operator: Any = None, value: Any = None, boolean: str = "and") -> "BelongsToManyRelation":
        """this.belongsToMany(Role).wherePivot('active', True): a condition on the pivot table."""
        arguments = (f"{this.table()}.{column}", operator) if value is None else (f"{this.table()}.{column}", operator, value)
        method = "orWhere" if boolean == "or" else "where"
        getattr(this.query, method)(*arguments)
        this._remember(method, arguments, {})
        return this

    def orWherePivot(this, column: str, operator: Any = None, value: Any = None) -> "BelongsToManyRelation":
        return this.wherePivot(column, operator, value, "or")

    def _pivotCondition(this, method: str, column: str, *arguments: Any) -> "BelongsToManyRelation":
        qualified = (f"{this.table()}.{column}",) + arguments
        getattr(this.query, method)(*qualified)
        this._remember(method, qualified, {})
        return this

    def wherePivotIn(this, column: str, values: Any) -> "BelongsToManyRelation":
        return this._pivotCondition("whereIn", column, list(values))

    def orWherePivotIn(this, column: str, values: Any) -> "BelongsToManyRelation":
        return this._pivotCondition("orWhereIn", column, list(values))

    def wherePivotNotIn(this, column: str, values: Any) -> "BelongsToManyRelation":
        return this._pivotCondition("whereNotIn", column, list(values))

    def orWherePivotNotIn(this, column: str, values: Any) -> "BelongsToManyRelation":
        return this._pivotCondition("orWhereNotIn", column, list(values))

    def wherePivotNull(this, column: str) -> "BelongsToManyRelation":
        return this._pivotCondition("whereNull", column)

    def orWherePivotNull(this, column: str) -> "BelongsToManyRelation":
        return this._pivotCondition("orWhereNull", column)

    def wherePivotNotNull(this, column: str) -> "BelongsToManyRelation":
        return this._pivotCondition("whereNotNull", column)

    def orWherePivotNotNull(this, column: str) -> "BelongsToManyRelation":
        return this._pivotCondition("orWhereNotNull", column)

    def wherePivotBetween(this, column: str, values: Any) -> "BelongsToManyRelation":
        return this._pivotCondition("whereBetween", column, list(values))

    def orWherePivotBetween(this, column: str, values: Any) -> "BelongsToManyRelation":
        return this._pivotCondition("orWhereBetween", column, list(values))

    def wherePivotNotBetween(this, column: str, values: Any) -> "BelongsToManyRelation":
        return this._pivotCondition("whereNotBetween", column, list(values))

    def orWherePivotNotBetween(this, column: str, values: Any) -> "BelongsToManyRelation":
        return this._pivotCondition("orWhereNotBetween", column, list(values))

    def orderByPivot(this, column: str, direction: str = "asc") -> "BelongsToManyRelation":
        return this._pivotCondition("orderBy", column, direction)

    def withPivotValue(this, column: Any, value: Any = None) -> "BelongsToManyRelation":
        """Filter by a pivot value and write it on every attach: this.belongsToMany(Role).withPivotValue('approved', 1)."""
        values = column if isinstance(column, dict) else {column: value}
        for key, item in values.items():
            this.wherePivot(key, "=", item)
        this.declaration.options.setdefault("pivotValues", {}).update(values)
        return this

    def using(this, pivotClass: type) -> "BelongsToManyRelation":
        """Hydrate pivot rows as your own class: a Pivot subclass, or a Model subclass so its
        casts, accessors and methods work. Writes through attach() fire its events."""
        this.declaration.options["using"] = pivotClass
        return this

    def as_(this, accessor: str) -> "BelongsToManyRelation":
        """Read the pivot as podcast.subscription instead of podcast.pivot ('as' is a Python keyword)."""
        this.declaration.options["accessor"] = accessor
        return this

    def getPivotAccessor(this) -> str:
        return this.declaration.options.get("accessor", "pivot")

    def getPivotClass(this) -> type:
        return this.declaration.options.get("using", Pivot)

    def syncWithPivotValues(this, ids: Any, values: dict, detaching: bool = True) -> dict[str, list]:
        """sync() with the same pivot values for every id."""
        return this.sync({key: dict(values) for key in this._idsFrom(ids)}, detaching)

    async def _syncWithPivotValuesAsync(this, ids: Any, values: dict, detaching: bool = True) -> dict[str, list]:
        return await this._syncAsync({key: dict(values) for key in this._idsFrom(ids)}, detaching)

    def _selectWithPivot(this) -> None:
        relatedTable = this.relatedClass.getTable()
        pivotTable = this.table()
        this.query.query.columns = [f"{relatedTable}.*"] + [f"{pivotTable}.{column} as pivot_{column}" for column in this.pivotColumns()]

    def addConstraints(this) -> None:
        this.query.join(this.table(), this.relatedClass.qualifyColumn(this.relatedKey()), "=", f"{this.table()}.{this.relatedPivotKey()}")
        this._selectWithPivot()
        if this.parent is not None:
            this.query.where(f"{this.table()}.{this.foreignPivotKey()}", "=", this.parent.getAttribute(this.parentKey()))

    def addEagerConstraints(this, models: Collection) -> None:
        this._resetWheres()
        this.query.whereIn(f"{this.table()}.{this.foreignPivotKey()}", _keysOf(models, this.parentKey()))

    def existenceQuery(this, parentClass: type["Model"]) -> "EloquentBuilder":
        query = this.relatedClass.query()
        query.join(this.table(), this.relatedClass.qualifyColumn(this.relatedKey()), "=", f"{this.table()}.{this.relatedPivotKey()}")
        query.whereColumn(f"{this.table()}.{this.foreignPivotKey()}", "=", parentClass.qualifyColumn(this.parentKey()))
        return query

    def _hydratePivot(this, results: Collection) -> Collection:
        accessor = this.getPivotAccessor()
        for related in results:
            pivotAttributes = {}
            for key in list(related.attributes.keys()):
                if key.startswith("pivot_"):
                    pivotAttributes[key[6:]] = related.attributes.pop(key)
                    related.original.pop(key, None)
            pivot = this._newPivot(pivotAttributes)
            object.__setattr__(related, accessor, pivot)
            if accessor != "pivot":
                object.__setattr__(related, "pivot", pivot)
        return results

    def _newPivot(this, attributes: dict[str, Any], exists: bool = True) -> Any:
        from venomorm.model import Model

        pivotClass = this.getPivotClass()
        if isinstance(pivotClass, type) and issubclass(pivotClass, Model):
            pivot = pivotClass._fromRow(attributes) if exists else pivotClass().forceFill(attributes)
            object.__setattr__(pivot, "_pivotTable", this.table())
            return pivot
        return pivotClass(attributes)

    def get(this, *columns: Any) -> Collection[RelatedT]:
        return this._hydratePivot(this.query.get(*columns))

    async def _getAsync(this, *columns: Any) -> Collection[RelatedT]:
        return this._hydratePivot(await this.query._getAsync(*columns))

    def getResults(this) -> Collection:
        return this.get()

    async def _getResultsAsync(this) -> Collection:
        return await this._getAsync()

    def _matchEager(this, models: Collection, results: Collection, name: str) -> None:
        this.match(models, this._hydratePivot(results), name)

    def eagerPartitionColumn(this) -> str | None:
        return f"{this.table()}.{this.foreignPivotKey()}"

    def match(this, models: Collection, results: Collection, name: str) -> None:
        grouped: dict[Any, Collection] = {}
        for related in results:
            grouped.setdefault(related.pivot.attributes.get(this.foreignPivotKey()), Collection()).append(related)
        for model in models:
            model.setRelation(name, grouped.get(model.getAttribute(this.parentKey()), Collection()))

    def defaultValue(this) -> Collection:
        return Collection()

    # Pivot writes

    def _pivotQuery(this):
        return this.relatedClass.getConnection().table(this.table()).where(this.foreignPivotKey(), this.parent.getAttribute(this.parentKey()))

    def _idsFrom(this, ids: Any) -> dict[Any, dict]:
        if hasattr(ids, "getKey"):
            return {ids.getKey(): {}}
        if isinstance(ids, dict):
            return {key: dict(value) for key, value in ids.items()}
        result: dict[Any, dict] = {}
        for item in (ids if isinstance(ids, (list, tuple, set, Collection)) else [ids]):
            result[item.getKey() if hasattr(item, "getKey") else item] = {}
        return result

    def attach(this, ids: Any, attributes: dict | None = None) -> None:
        rows = this._attachRows(ids, attributes)
        if not rows:
            return
        if this._usesPivotModel():
            # A pivot model: let its creating/created events and casts run for each row
            for row in rows:
                pivot = this._newPivot(row, exists=False)
                if pivot._fireEvent("saving") is False or pivot._fireEvent("creating") is False:
                    continue
                this.relatedClass.getConnection().table(this.table()).insert(this.getPivotClass()._castForDatabase(dict(pivot.attributes)))
                pivot._fireEvent("created")
                pivot._fireEvent("saved")
            return
        this.relatedClass.getConnection().table(this.table()).insert(rows)

    def _attachRows(this, ids: Any, attributes: dict | None) -> list[dict[str, Any]]:
        rows = []
        stamp = now().strftime("%Y-%m-%d %H:%M:%S")
        for relatedId, extra in this._idsFrom(ids).items():
            row = {**this._morphPivotAttributes(), this.foreignPivotKey(): this.parent.getAttribute(this.parentKey()),
                   this.relatedPivotKey(): relatedId, **this.declaration.options.get("pivotValues", {}),
                   **(attributes or {}), **extra}
            if this.declaration.pivotTimestamps:
                row.setdefault("created_at", stamp)
                row.setdefault("updated_at", stamp)
            rows.append(row)
        return rows

    def _usesPivotModel(this) -> bool:
        from venomorm.model import Model

        pivotClass = this.getPivotClass()
        return isinstance(pivotClass, type) and issubclass(pivotClass, Model)

    async def _attachAsync(this, ids: Any, attributes: dict | None = None) -> None:
        rows = this._attachRows(ids, attributes)
        if not rows:
            return
        if this._usesPivotModel():
            for row in rows:
                pivot = this._newPivot(row, exists=False)
                if await pivot._fireEventAsync("saving") is False or await pivot._fireEventAsync("creating") is False:
                    continue
                await this.relatedClass.getConnection().table(this.table())._insertAsync(
                    this.getPivotClass()._castForDatabase(dict(pivot.attributes)))
                await pivot._fireEventAsync("created")
                await pivot._fireEventAsync("saved")
            return
        await this.relatedClass.getConnection().table(this.table())._insertAsync(rows)

    async def _detachAsync(this, ids: Any = None) -> int:
        query = this._pivotQuery()
        if ids is not None:
            query.whereIn(this.relatedPivotKey(), list(this._idsFrom(ids).keys()))
        return await query._deleteAsync()

    async def _syncAsync(this, ids: Any, detaching: bool = True) -> dict[str, list]:
        wanted = this._idsFrom(ids)
        current = set(await this._pivotQuery()._pluckAsync(this.relatedPivotKey()))
        changes: dict[str, list] = {"attached": [], "detached": [], "updated": []}
        toDetach = [relatedId for relatedId in current if relatedId not in wanted]
        if detaching and toDetach:
            await this._detachAsync(toDetach)
            changes["detached"] = toDetach
        for relatedId, extra in wanted.items():
            if relatedId not in current:
                await this._attachAsync({relatedId: extra})
                changes["attached"].append(relatedId)
            elif extra:
                await this._pivotQuery().where(this.relatedPivotKey(), relatedId)._updateAsync(extra)
                changes["updated"].append(relatedId)
        return changes

    async def _syncWithoutDetachingAsync(this, ids: Any) -> dict[str, list]:
        return await this._syncAsync(ids, detaching=False)

    async def _toggleAsync(this, ids: Any) -> dict[str, list]:
        wanted = this._idsFrom(ids)
        current = set(await this._pivotQuery()._pluckAsync(this.relatedPivotKey()))
        changes: dict[str, list] = {"attached": [], "detached": []}
        for relatedId, extra in wanted.items():
            if relatedId in current:
                await this._detachAsync(relatedId)
                changes["detached"].append(relatedId)
            else:
                await this._attachAsync({relatedId: extra})
                changes["attached"].append(relatedId)
        return changes

    async def _updateExistingPivotAsync(this, relatedId: Any, attributes: dict) -> int:
        return await this._pivotQuery().where(this.relatedPivotKey(), relatedId)._updateAsync(attributes)

    async def _createAsync(this, attributes: dict | None = None, pivot: dict | None = None) -> RelatedT:
        instance = await this.relatedClass._createAsync(attributes or {})
        await this._attachAsync(instance.getKey(), pivot)
        return instance

    async def _saveAsync(this, model: "Model", pivot: dict | None = None) -> "Model":
        await model._saveAsync()
        await this._attachAsync(model.getKey(), pivot)
        return model

    def _morphPivotAttributes(this) -> dict[str, Any]:
        return {}

    def detach(this, ids: Any = None) -> int:
        query = this._pivotQuery()
        if ids is not None:
            query.whereIn(this.relatedPivotKey(), list(this._idsFrom(ids).keys()))
        return query.delete()

    def sync(this, ids: Any, detaching: bool = True) -> dict[str, list]:
        wanted = this._idsFrom(ids)
        current = set(this._pivotQuery().pluck(this.relatedPivotKey()))
        changes: dict[str, list] = {"attached": [], "detached": [], "updated": []}
        toDetach = [relatedId for relatedId in current if relatedId not in wanted]
        if detaching and toDetach:
            this.detach(toDetach)
            changes["detached"] = toDetach
        for relatedId, extra in wanted.items():
            if relatedId not in current:
                this.attach({relatedId: extra})
                changes["attached"].append(relatedId)
            elif extra:
                this._pivotQuery().where(this.relatedPivotKey(), relatedId).update(extra)
                changes["updated"].append(relatedId)
        return changes

    def syncWithoutDetaching(this, ids: Any) -> dict[str, list]:
        return this.sync(ids, detaching=False)

    def toggle(this, ids: Any) -> dict[str, list]:
        wanted = this._idsFrom(ids)
        current = set(this._pivotQuery().pluck(this.relatedPivotKey()))
        changes: dict[str, list] = {"attached": [], "detached": []}
        for relatedId, extra in wanted.items():
            if relatedId in current:
                this.detach(relatedId)
                changes["detached"].append(relatedId)
            else:
                this.attach({relatedId: extra})
                changes["attached"].append(relatedId)
        return changes

    def updateExistingPivot(this, relatedId: Any, attributes: dict) -> int:
        return this._pivotQuery().where(this.relatedPivotKey(), relatedId).update(attributes)

    def create(this, attributes: dict | None = None, pivot: dict | None = None) -> RelatedT:
        instance = this.relatedClass.create(attributes or {})
        this.attach(instance.getKey(), pivot)
        return instance

    def save(this, model: "Model", pivot: dict | None = None) -> "Model":
        model.save()
        this.attach(model.getKey(), pivot)
        return model


# Has-one-through and has-many-through ----------------------------------------


@awaitable
class HasManyThroughRelation(Relation[RelatedT]):
    """Rows of a distant model reached through an intermediate one: a Country has many Posts
    through its Users. Keys, all optional:

        firstKey        the parent's key on the through table     (users.country_id)
        secondKey       the through model's key on the related one (posts.user_id)
        localKey        the parent's own key                        (countries.id)
        secondLocalKey  the through model's own key                 (users.id)
    """

    THROUGH_KEY = "through_key"

    def throughClass(this) -> type["Model"]:
        from venomorm.model import Model

        through = this.declaration.options["through"]
        return Model._resolveModelName(through) if isinstance(through, str) else through

    def firstKey(this) -> str:
        return this.declaration.options.get("firstKey") or f"{snake(this.parentClass.__name__)}_id"

    def secondKey(this) -> str:
        return this.declaration.options.get("secondKey") or f"{snake(this.throughClass().__name__)}_id"

    def localKey(this) -> str:
        return this.declaration.options.get("localKey") or this.parentClass.primaryKey

    def secondLocalKey(this) -> str:
        return this.declaration.options.get("secondLocalKey") or this.throughClass().primaryKey

    def _qualifiedFirstKey(this) -> str:
        return this.throughClass().qualifyColumn(this.firstKey())

    def _joinThrough(this, query: "EloquentBuilder") -> None:
        through = this.throughClass()
        query.join(through.getTable(), through.qualifyColumn(this.secondLocalKey()), "=",
                   this.relatedClass.qualifyColumn(this.secondKey()))
        from venomorm.model import SoftDeletes

        if issubclass(through, SoftDeletes):
            query.whereNull(through.qualifyColumn(through.DELETED_AT))

    def addConstraints(this) -> None:
        this._joinThrough(this.query)
        this.query.query.columns = [f"{this.relatedClass.getTable()}.*", f"{this._qualifiedFirstKey()} as {this.THROUGH_KEY}"]
        if this.parent is not None:
            this.query.where(this._qualifiedFirstKey(), "=", this.parent.getAttribute(this.localKey()))

    def addEagerConstraints(this, models: Collection) -> None:
        this.query.whereIn(this._qualifiedFirstKey(), _keysOf(models, this.localKey()))

    def existenceQuery(this, parentClass: type["Model"]) -> "EloquentBuilder":
        query = this.relatedClass.query()
        this._joinThrough(query)
        query.whereColumn(this._qualifiedFirstKey(), "=", parentClass.qualifyColumn(this.localKey()))
        return query

    def eagerPartitionColumn(this) -> str | None:
        return this._qualifiedFirstKey()

    def _takeThroughKey(this, results: Collection) -> dict[int, Any]:
        """Removes the helper column from each model, returning it by model identity."""
        keys: dict[int, Any] = {}
        for related in results:
            keys[id(related)] = related.attributes.pop(this.THROUGH_KEY, None)
            related.original.pop(this.THROUGH_KEY, None)
        return keys

    def get(this, *columns: Any) -> Collection[RelatedT]:
        results = this.query.get(*columns)
        this._takeThroughKey(results)
        return results

    async def _getAsync(this, *columns: Any) -> Collection[RelatedT]:
        results = await this.query._getAsync(*columns)
        this._takeThroughKey(results)
        return results

    def first(this, *columns: Any) -> RelatedT | None:
        found = this.query.first(*columns)
        if found is not None:
            this._takeThroughKey(Collection([found]))
        return found

    async def _firstAsync(this, *columns: Any) -> RelatedT | None:
        found = await this.query._firstAsync(*columns)
        if found is not None:
            this._takeThroughKey(Collection([found]))
        return found

    def getResults(this) -> Collection:
        return this.get()

    async def _getResultsAsync(this) -> Any:
        return await this._getAsync()

    def _matchEager(this, models: Collection, results: Collection, name: str) -> None:
        keys = this._takeThroughKey(results)
        grouped: dict[Any, Collection] = {}
        for related in results:
            grouped.setdefault(keys[id(related)], Collection()).append(related)
        this.matchGrouped(models, grouped, name)

    def matchGrouped(this, models: Collection, grouped: dict[Any, Collection], name: str) -> None:
        for model in models:
            model.setRelation(name, grouped.get(model.getAttribute(this.localKey()), Collection()))

    def defaultValue(this) -> Collection:
        return Collection()


@awaitable
class HasOneThroughRelation(HasManyThroughRelation[RelatedT]):
    """One distant row: a Mechanic has one car Owner through the Car."""

    def getResults(this) -> Any:
        return this.first()

    async def _getResultsAsync(this) -> Any:
        return await this._firstAsync()

    def matchGrouped(this, models: Collection, grouped: dict[Any, Collection], name: str) -> None:
        for model in models:
            matches = grouped.get(model.getAttribute(this.localKey()))
            model.setRelation(name, matches[0] if matches else None)

    def defaultValue(this) -> Any:
        return None


# Polymorphic one-to-one and one-to-many --------------------------------------


@awaitable
class MorphOneOrMany(HasOneOrMany[RelatedT]):
    """The parent side of a polymorphic relation: rows whose `{name}_id` and `{name}_type`
    point at this model. Options: type, id (column names), localKey."""

    def morphName(this) -> str:
        return this.declaration.options["morphName"]

    def foreignKey(this) -> str:
        return this.declaration.options.get("id") or f"{this.morphName()}_id"

    def morphType(this) -> str:
        return this.declaration.options.get("type") or f"{this.morphName()}_type"

    def morphClass(this) -> str:
        return this.parentClass.getMorphClass()

    def _constrainType(this, query: "EloquentBuilder") -> None:
        query.where(this.relatedClass.qualifyColumn(this.morphType()), "=", this.morphClass())

    def addConstraints(this) -> None:
        super().addConstraints()
        this._constrainType(this.query)

    def addEagerConstraints(this, models: Collection) -> None:
        super().addEagerConstraints(models)
        this._constrainType(this.query)

    def existenceQuery(this, parentClass: type["Model"]) -> "EloquentBuilder":
        query = super().existenceQuery(parentClass)
        this._constrainType(query)
        return query

    def _ofManyExtraSql(this, grammar: Any) -> str:
        return f" and {grammar.wrap('of_many.' + this.morphType())} = ?"

    def _ofManyExtraBindings(this) -> list[Any]:
        return [this.morphClass()]

    def make(this, attributes: dict | None = None) -> RelatedT:
        instance = super().make(attributes)
        instance.setAttribute(this.morphType(), this.morphClass())
        return instance

    def save(this, model: "Model") -> "Model":
        model.setAttribute(this.morphType(), this.morphClass())
        return super().save(model)

    async def _saveAsync(this, model: "Model") -> "Model":
        model.setAttribute(this.morphType(), this.morphClass())
        return await super()._saveAsync(model)


class MorphManyRelation(MorphOneOrMany[RelatedT], HasManyRelation[RelatedT]):
    pass


class MorphOneRelation(MorphOneOrMany[RelatedT], HasOneRelation[RelatedT]):
    pass


@awaitable
class MorphToRelation(Relation[RelatedT]):
    """The child side of a polymorphic relation: the model named by `{name}_type` with the
    key in `{name}_id`. Options: type, id (column names), ownerKey."""

    def __init__(this, declaration: RelationDeclaration, parent: "Model", parentClass: type["Model"]) -> None:
        this.declaration = declaration
        this.parent = parent
        this.parentClass = parentClass
        this.relatedClass = None
        this.query = None
        if parent is not None and parent.getAttribute(this.morphType()):
            this.relatedClass = Relation.getMorphedModel(parent.getAttribute(this.morphType()))
            this.query = this.relatedClass.query()
            this.query.where(this.relatedClass.qualifyColumn(this.ownerKey(this.relatedClass)), "=",
                             parent.getAttribute(this.foreignKey()))

    def morphName(this) -> str:
        return this.declaration.options.get("morphName") or this.declaration.name

    def foreignKey(this) -> str:
        return this.declaration.options.get("id") or f"{this.morphName()}_id"

    def morphType(this) -> str:
        return this.declaration.options.get("type") or f"{this.morphName()}_type"

    def ownerKey(this, relatedClass: type["Model"]) -> str:
        return this.declaration.options.get("ownerKey") or relatedClass.primaryKey

    def getResults(this) -> Any:
        if this.query is None or this.parent.getAttribute(this.foreignKey()) is None:
            return None
        return this.query.first()

    async def _getResultsAsync(this) -> Any:
        if this.query is None or this.parent.getAttribute(this.foreignKey()) is None:
            return None
        return await this.query._firstAsync()

    def eagerLoad(this, models: Collection, name: str, constraint: Callable | None, nested: dict) -> None:
        found: dict[tuple[str, Any], "Model"] = {}
        for typeValue, relatedClass, query in this._queriesByType(models, constraint, nested):
            for related in query.get():
                found[(typeValue, related.getAttribute(this.ownerKey(relatedClass)))] = related
        this._matchFound(models, found, name)

    async def _eagerLoadAsync(this, models: Collection, name: str, constraint: Callable | None, nested: dict) -> None:
        found: dict[tuple[str, Any], "Model"] = {}
        for typeValue, relatedClass, query in this._queriesByType(models, constraint, nested):
            for related in await query._getAsync():
                found[(typeValue, related.getAttribute(this.ownerKey(relatedClass)))] = related
        this._matchFound(models, found, name)

    def _queriesByType(this, models: Collection, constraint: Callable | None, nested: dict) -> list[tuple[str, Any, Any]]:
        """One query per type the models point at, for the keys of that type."""
        keysByType: dict[str, list[Any]] = {}
        for model in models:
            typeValue, key = model.getAttribute(this.morphType()), model.getAttribute(this.foreignKey())
            if typeValue and key is not None and key not in keysByType.setdefault(typeValue, []):
                keysByType[typeValue].append(key)
        queries = []
        for typeValue, keys in keysByType.items():
            relatedClass = Relation.getMorphedModel(typeValue)
            query = relatedClass.query().whereIn(relatedClass.qualifyColumn(this.ownerKey(relatedClass)), keys)
            if constraint is not None:
                constraint(query)
            if nested:
                query.with_(nested)
            queries.append((typeValue, relatedClass, query))
        return queries

    def _matchFound(this, models: Collection, found: dict[tuple[str, Any], "Model"], name: str) -> None:
        for model in models:
            model.setRelation(name, found.get((model.getAttribute(this.morphType()), model.getAttribute(this.foreignKey()))))

    def existenceQuery(this, parentClass: type["Model"]) -> "EloquentBuilder":
        raise NotImplementedError(
            f"{parentClass.__name__}.{this.declaration.name} is a MorphTo: its rows can point at any model, so "
            f"has()/whereHas()/withCount() cannot build one query for it. Filter on the "
            f"{this.morphType()} and {this.foreignKey()} columns instead.")

    def associate(this, model: "Model") -> "Model":
        this.parent.setAttribute(this.foreignKey(), model.getAttribute(this.ownerKey(type(model))))
        this.parent.setAttribute(this.morphType(), type(model).getMorphClass())
        this.parent.setRelation(this.declaration.name, model)
        return this.parent

    def dissociate(this) -> "Model":
        this.parent.setAttribute(this.foreignKey(), None)
        this.parent.setAttribute(this.morphType(), None)
        this.parent.setRelation(this.declaration.name, None)
        return this.parent

    def __getattr__(this, name: str) -> Any:
        if this.query is None:
            raise AttributeError(f"{this.parentClass.__name__}.{this.declaration.name} points at nothing yet, so it has no {name}()")
        return super().__getattr__(name)

    def __repr__(this) -> str:
        return f"<MorphToRelation {this.parentClass.__name__}.{this.declaration.name}>"


# Polymorphic many-to-many ----------------------------------------------------


class MorphToManyRelation(BelongsToManyRelation[RelatedT]):
    """Many-to-many through one pivot table shared by several parent models: posts and videos
    both have tags through `taggables (tag_id, taggable_id, taggable_type)`. MorphedByMany is the
    inverse, declared on the Tag."""

    def morphName(this) -> str:
        return this.declaration.options["morphName"]

    def inverse(this) -> bool:
        return bool(this.declaration.options.get("inverse"))

    def table(this) -> str:
        return this.declaration.options.get("table") or plural(this.morphName())

    def morphType(this) -> str:
        return f"{this.morphName()}_type"

    def morphClass(this) -> str:
        return (this.relatedClass if this.inverse() else this.parentClass).getMorphClass()

    def foreignPivotKey(this) -> str:
        if this.declaration.options.get("foreignPivotKey"):
            return this.declaration.options["foreignPivotKey"]
        return f"{snake(this.parentClass.__name__)}_id" if this.inverse() else f"{this.morphName()}_id"

    def relatedPivotKey(this) -> str:
        if this.declaration.options.get("relatedPivotKey"):
            return this.declaration.options["relatedPivotKey"]
        return f"{this.morphName()}_id" if this.inverse() else f"{snake(this.relatedClass.__name__)}_id"

    def addConstraints(this) -> None:
        super().addConstraints()
        this.query.where(f"{this.table()}.{this.morphType()}", "=", this.morphClass())

    def addEagerConstraints(this, models: Collection) -> None:
        super().addEagerConstraints(models)
        this.query.where(f"{this.table()}.{this.morphType()}", "=", this.morphClass())

    def existenceQuery(this, parentClass: type["Model"]) -> "EloquentBuilder":
        query = super().existenceQuery(parentClass)
        query.where(f"{this.table()}.{this.morphType()}", "=", this.morphClass())
        return query

    def _pivotQuery(this):
        return super()._pivotQuery().where(this.morphType(), this.morphClass())

    def _morphPivotAttributes(this) -> dict[str, Any]:
        return {this.morphType(): this.morphClass()}


# Declarations ----------------------------------------------------------------


class _OfMany:
    """latestOfMany() and friends, for the one-of-many declarations."""

    def latestOfMany(this, column: str = "id") -> "RelationDeclaration":
        return this.ofMany(column, "max")

    def oldestOfMany(this, column: str = "id") -> "RelationDeclaration":
        return this.ofMany(column, "min")

    def ofMany(this, column: str = "id", aggregate: str = "max") -> "RelationDeclaration":
        if aggregate.lower() not in ("max", "min"):
            raise ValueError("ofMany() takes the aggregate 'max' or 'min'.")
        this.options["ofMany"] = (column, aggregate.lower())
        return this


class HasOne(_OfMany, RelationDeclaration):
    relationClass = HasOneRelation


class HasMany(RelationDeclaration):
    relationClass = HasManyRelation


class BelongsTo(RelationDeclaration):
    relationClass = BelongsToRelation


class BelongsToMany(RelationDeclaration):
    relationClass = BelongsToManyRelation


class HasManyThrough(RelationDeclaration):
    """HasManyThrough('Post', 'User'): the related model, then the one in between."""

    relationClass = HasManyThroughRelation

    def __init__(this, related: Any, through: Any, **options: Any) -> None:
        super().__init__(related, through=through, **options)


class HasOneThrough(HasManyThrough):
    relationClass = HasOneThroughRelation


class MorphOne(_OfMany, RelationDeclaration):
    """MorphOne('Image', 'imageable'): the related model and the morph name of its columns."""

    relationClass = MorphOneRelation

    def __init__(this, related: Any, name: str, **options: Any) -> None:
        super().__init__(related, morphName=name, **options)


class MorphMany(RelationDeclaration):
    """MorphMany('Comment', 'commentable')."""

    relationClass = MorphManyRelation

    def __init__(this, related: Any, name: str, **options: Any) -> None:
        super().__init__(related, morphName=name, **options)


class MorphTo(RelationDeclaration):
    """MorphTo(): the morph name is the attribute's own name unless `name=` says otherwise."""

    relationClass = MorphToRelation

    def __init__(this, name: str | None = None, **options: Any) -> None:
        super().__init__(None, morphName=name, **options)


class MorphToMany(RelationDeclaration):
    """MorphToMany('Tag', 'taggable'), on each model that can be tagged."""

    relationClass = MorphToManyRelation

    def __init__(this, related: Any, name: str, **options: Any) -> None:
        super().__init__(related, morphName=name, **options)


class MorphedByMany(MorphToMany):
    """MorphedByMany('Post', 'taggable'), on the Tag: the inverse of MorphToMany."""

    def __init__(this, related: Any, name: str, **options: Any) -> None:
        super().__init__(related, name, inverse=True, **options)


def _limitedPerParent(query: "EloquentBuilder", partition: str) -> Collection:
    """Run an eager query whose limit/offset count per parent: number the rows of each parent
    with row_number() over (partition by ...) and keep the wanted slice."""
    return _withoutRowNumbers(_limitedPerParentQuery(query, partition).get())


def _limitedPerParentQuery(query: "EloquentBuilder", partition: str) -> Any:
    """The row_number() query behind _limitedPerParent, ready to run sync or async."""
    from venomorm.connection import Expression

    query._applyGlobalScopes()
    inner = query.query.clone()
    limit, offset = inner.limitValue, inner.offsetValue or 0
    inner.limitValue, inner.offsetValue = None, None
    grammar = inner.grammar
    orderSql = grammar.compileOrders(inner, inner.orders) if inner.orders else ""
    inner.orders, inner.bindings["order"] = [], []
    if not inner.columns:
        inner.columns = [f"{query.modelClass.getTable()}.*"]
    inner.columns = list(inner.columns) + [
        Expression(f"row_number() over (partition by {grammar.wrap(partition)} {orderSql}) as {grammar.wrapValue('venomorm_row')}")]
    outer = inner.newQuery()
    outer.fromTable = Expression(f"({inner.toSql()}) as {grammar.wrapValue('venomorm_table')}")
    outer.bindings["from"] = inner.getBindings()
    upper = f" and {grammar.wrap('venomorm_row')} <= ?" if limit is not None else ""
    outer.whereRaw(f"{grammar.wrap('venomorm_row')} > ?{upper}", [offset] + ([offset + limit] if limit is not None else []))
    outer.orderBy("venomorm_row")
    outer.rowProcessor = query.hydrate
    outer.asyncRowProcessor = query._hydrateAsync
    return outer


def _withoutRowNumbers(results: Collection) -> Collection:
    for model in results:
        model.attributes.pop("venomorm_row", None)
        model.original.pop("venomorm_row", None)
    return results
