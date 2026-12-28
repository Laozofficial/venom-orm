"""The model query builder: the query builder plus hydration, scopes, eager loading.

    Post.where('published', True).with_('author').latest().paginate(15)
    await Post.where('published', True).with_('author').latest().paginate(15)

Every method the plain query builder has is available here. Reading methods
return Model instances instead of dict rows. Anything not defined on this
class is forwarded to the underlying query builder, and the chain continues.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Generic, Iterable, Self, TypeVar, overload

from venomorm.asynchronous import settle
from venomorm.collection import Collection
from venomorm.exceptions import ModelNotFound, RelationNotFound
from venomorm.pagination import CursorPaginator, LengthAwarePaginator, Paginator
from venomorm.query.builder import Builder
from venomorm.support import snake
from venomorm.awaitable import awaitable

if TYPE_CHECKING:
    from venomorm.model import Model

    # For a type checker a model query has every query builder method, each returning the model
    # query, so a chain keeps its model. When the app runs, __getattr__ does the forwarding.
    QueryMethods = Builder
else:
    QueryMethods = object

ModelT = TypeVar("ModelT", bound="Model")

PASS_THROUGH = {
    "toSql", "toRawSql", "getBindings", "dump", "exists", "doesntExist", "count", "sum", "avg", "average", "max", "min",
    "insert", "insertGetId", "insertOrIgnore", "upsert", "increment", "decrement", "truncate", "value", "pluck",
}


@awaitable
class EloquentBuilder(Generic[ModelT], QueryMethods):
    """EloquentBuilder[Post] is a query for posts, for type hints: its first() is a Post or None,
    its get() a Collection[Post]."""

    def __init__(this, query: Builder, modelClass: type[ModelT]) -> None:
        this.query = query
        this.modelClass = modelClass
        this.eagerLoad: dict[str, Callable | None] = {}
        this._removedScopes: set[str] = set()
        this._existsAliases: set[str] = set()
        this._queryCasts: dict[str, Any] = {}
        this.query.rowProcessor = this.hydrate
        this.query.asyncRowProcessor = this._hydrateAsync
        if hasattr(this.query, "beforeQuery"):
            # Global scopes apply when the SQL is compiled, so every forwarded method sees them
            this.query.beforeQuery(this._applyScopesTo)

    def _awaitLabel(this) -> str:
        """A forgotten await names the model, `User.first()`, as the code wrote it."""
        return this.modelClass.__name__

    # Forwarding ------------------------------------------------------------

    def __getattr__(this, name: str) -> Any:
        scopeMethod = this.modelClass._findScope(name)
        if scopeMethod is not None:
            def applyScope(*arguments: Any, **keywordArguments: Any) -> Any:
                result = scopeMethod(this, *arguments, **keywordArguments)
                return result if isinstance(result, EloquentBuilder) else this
            return applyScope
        target = getattr(this.query, name, None)
        if target is None:
            raise AttributeError(f"{this.modelClass.__name__} query has no method or scope named \"{name}\".")
        if not callable(target):
            return target
        if name in PASS_THROUGH:
            return target

        def forward(*arguments: Any, **keywordArguments: Any) -> Any:
            result = target(*arguments, **keywordArguments)
            return this if result is this.query else result
        return forward

    def getQuery(this) -> Builder:
        return this.query

    def getModel(this) -> type[ModelT]:
        return this.modelClass

    def newModelInstance(this, attributes: dict | None = None) -> ModelT:
        return this.modelClass(attributes or {})

    # Hydration -------------------------------------------------------------

    def hydrate(this, rows: list[dict[str, Any]]) -> Collection[ModelT]:
        models = this._hydrateRows(rows, this.modelClass._fromRow)
        if models and this.eagerLoad:
            this.eagerLoadRelations(models)
        return models

    async def _hydrateAsync(this, rows: list[dict[str, Any]]) -> Collection[ModelT]:
        """hydrate() for an async query: the same models, then the retrieved event and the eager
        loads awaited. The models remember they came from async code, so reading a relationship
        that is not loaded raises instead of blocking the event loop."""
        models = this._hydrateRows(rows, this.modelClass._newFromRow)
        for model in models:
            model.__dict__["_loadedAsync"] = True
            await model._fireEventAsync("retrieved")
        if models and this.eagerLoad:
            await this._eagerLoadRelationsAsync(models)
        return models

    def _hydrateRows(this, rows: list[dict[str, Any]], build: Callable[[dict[str, Any]], Any]) -> Collection[ModelT]:
        if this._existsAliases:
            # SQLite and MySQL answer exists() with 1 or 0; withExists promises a bool.
            rows = [{key: (bool(value) if key in this._existsAliases and value is not None else value)
                     for key, value in row.items()} for row in rows]
        models = Collection([build(row) for row in rows])
        if this._queryCasts:
            for model in models:
                model.mergeCasts(this._queryCasts)
        if len(models) > 1:
            from venomorm.model import Model

            if Model._preventsLazyLoading:
                for model in models:
                    model.__dict__["_preventsLazyLoading"] = True
        return models

    def eagerLoadRelations(this, models: Collection) -> Collection:
        for name, constraint, nested in this._topLevelEagerLoads():
            this._relationNamed(name).eagerLoad(models, name, constraint, nested)
        return models

    async def _eagerLoadRelationsAsync(this, models: Collection) -> Collection:
        for name, constraint, nested in this._topLevelEagerLoads():
            await this._relationNamed(name)._eagerLoadAsync(models, name, constraint, nested)
        return models

    def _topLevelEagerLoads(this) -> list[tuple[str, Callable | None, dict]]:
        """Each relation to load on these models, with its constraint and what to load below it."""
        loads = []
        for name, constraint in this.eagerLoad.items():
            if "." in name:
                continue
            nested = {key.split(".", 1)[1]: value for key, value in this.eagerLoad.items() if key.startswith(name + ".")}
            loads.append((name, constraint, nested))
        return loads

    def _relationNamed(this, name: str) -> Any:
        relation = this.modelClass._relationFor(name)
        if relation is None:
            raise RelationNotFound(this.modelClass.__name__, name)
        return relation

    def _eagerLoadRelation(this, models: Collection, name: str, constraint: Callable | None, nested: dict) -> None:
        this._relationNamed(name).eagerLoad(models, name, constraint, nested)

    # Eager loading ---------------------------------------------------------

    def with_(this, *relations: Any) -> Self:
        for relation in relations:
            if isinstance(relation, dict):
                for name, constraint in relation.items():
                    this._addEager(name, constraint)
            elif isinstance(relation, (list, tuple)):
                this.with_(*relation)
            else:
                this._addEager(str(relation), None)
        return this

    def load(this, *relations: Any) -> Self:
        return this.with_(*relations)

    def without(this, *relations: str) -> Self:
        for name in relations:
            this.eagerLoad.pop(name, None)
        return this

    def _addEager(this, name: str, constraint: Callable | None) -> None:
        parts = name.split(".")
        for depth in range(1, len(parts) + 1):
            prefix = ".".join(parts[:depth])
            this.eagerLoad.setdefault(prefix, None)
        this.eagerLoad[name] = constraint

    def withAggregate(this, relations: Any, column: str, function: str) -> Self:
        """Add a subquery column per relation: withAggregate('orders', 'price', 'sum') selects
        orders_sum_price. withCount, withSum, withAvg, withMin, withMax and withExists use it.
        `relations` is a name, 'name as alias', a list of those, or {name: constraint}."""
        from venomorm.connection import Expression

        if not this.query.columns:
            this.query.columns = [this.modelClass.getTable() + ".*"]
        for name, alias, constraint in _relationItems(relations, column, function):
            relationObject = this.modelClass._relationFor(name)
            if relationObject is None:
                raise RelationNotFound(this.modelClass.__name__, name)
            related = relationObject.existenceQueryWithConstraints(this.modelClass)
            related._applyGlobalScopes()
            subquery = related.query
            if function == "exists":
                subquery.columns = [Expression("1")]
            elif function == "count":
                subquery.columns = [Expression("count(*)" if column == "*" else f"count({subquery.grammar.wrap(column)})")]
            else:
                subquery.columns = [Expression(f"{function}({subquery.grammar.wrap(_qualified(column, related))})")]
            if constraint is not None:
                constraint(subquery)
            # An orderBy in the relationship means nothing to an aggregate, and PostgreSQL refuses it.
            subquery.orders, subquery.bindings["order"] = [], []
            sql = this.query.grammar.existsColumn(subquery.toSql()) if function == "exists" else f"({subquery.toSql()})"
            this.query.columns.append(Expression(f"{sql} as {this.query.grammar.wrapValue(alias)}"))
            this.query.bindings["select"] += subquery.getBindings()
            if function == "exists":
                this._existsAliases.add(alias)
        return this

    def withCasts(this, casts: dict[str, Any]) -> Self:
        """Casts for the columns of this query only, such as a selected subquery:
        User.select('users.*').addSelect({'last_posted_at': ...}).withCasts({'last_posted_at': 'datetime'})"""
        this._queryCasts.update(casts)
        return this

    def withCount(this, *relations: Any) -> Self:
        for relation in relations:
            this.withAggregate(relation, "*", "count")
        return this

    def withSum(this, relations: Any, column: str) -> Self:
        return this.withAggregate(relations, column, "sum")

    def withAvg(this, relations: Any, column: str) -> Self:
        return this.withAggregate(relations, column, "avg")

    def withMin(this, relations: Any, column: str) -> Self:
        return this.withAggregate(relations, column, "min")

    def withMax(this, relations: Any, column: str) -> Self:
        return this.withAggregate(relations, column, "max")

    def withExists(this, *relations: Any) -> Self:
        for relation in relations:
            this.withAggregate(relation, "*", "exists")
        return this

    # Relationship existence ------------------------------------------------

    def has(this, relation: str, operator: str = ">=", count: int = 1, boolean: str = "and",
            callback: Callable | None = None) -> Self:
        if "." in relation:
            # has('posts.comments'): posts that themselves have comments, the count applying to the last step
            first, rest = relation.split(".", 1)
            if operator == "<" and count == 1:
                return this.has(first, "<", 1, boolean, lambda query: query.has(rest, ">=", 1, "and", callback))
            return this.has(first, ">=", 1, boolean, lambda query: query.has(rest, operator, count, "and", callback))
        relationObject = this.modelClass._relationFor(relation)
        if relationObject is None:
            raise RelationNotFound(this.modelClass.__name__, relation)
        subquery = relationObject.existenceQueryWithConstraints(this.modelClass)
        if callback is not None:
            callback(subquery)
        subquery._applyGlobalScopes()
        subquery.query.orders, subquery.query.bindings["order"] = [], []
        if operator == ">=" and count == 1:
            this.query.whereExists(subquery.query, boolean)
        elif operator == "<" and count == 1:
            this.query.whereNotExists(subquery.query, boolean)
        else:
            from venomorm.connection import Expression

            counting = subquery.query
            counting.columns = [Expression("count(*)")]
            this.query.whereRaw(f"({counting.toSql()}) {operator} ?", counting.getBindings() + [count], boolean)
        return this

    def orHas(this, relation: str, operator: str = ">=", count: int = 1) -> Self:
        return this.has(relation, operator, count, "or")

    def doesntHave(this, relation: str, boolean: str = "and", callback: Callable | None = None) -> Self:
        return this.has(relation, "<", 1, boolean, callback)

    def whereHas(this, relation: str, callback: Callable | None = None, operator: str = ">=", count: int = 1) -> Self:
        return this.has(relation, operator, count, "and", callback)

    def orWhereHas(this, relation: str, callback: Callable | None = None, operator: str = ">=", count: int = 1) -> Self:
        return this.has(relation, operator, count, "or", callback)

    def whereDoesntHave(this, relation: str, callback: Callable | None = None) -> Self:
        return this.doesntHave(relation, "and", callback)

    def orDoesntHave(this, relation: str) -> Self:
        return this.doesntHave(relation, "or")

    def orWhereDoesntHave(this, relation: str, callback: Callable | None = None) -> Self:
        return this.doesntHave(relation, "or", callback)

    def whereRelation(this, relation: str, column: Any, operator: Any = None, value: Any = None) -> Self:
        return this.whereHas(relation, lambda query: query.where(column, operator, value))

    def orWhereRelation(this, relation: str, column: Any, operator: Any = None, value: Any = None) -> Self:
        return this.orWhereHas(relation, lambda query: query.where(column, operator, value))

    def whereDoesntHaveRelation(this, relation: str, column: Any, operator: Any = None, value: Any = None) -> Self:
        return this.whereDoesntHave(relation, lambda query: query.where(column, operator, value))

    def withWhereHas(this, relation: str, callback: Callable | None = None, operator: str = ">=", count: int = 1) -> Self:
        """Filter by a relation and eager load it with the same constraint, in one call."""
        this.whereHas(relation, callback, operator, count)
        return this.with_({relation: callback} if callback is not None else relation)

    def whereBelongsTo(this, related: Any, relationName: str | None = None, boolean: str = "and") -> Self:
        """Post.whereBelongsTo(user): where user_id = user.id, the columns read from the BelongsTo
        relation. A collection of models gives a whereIn. Name the relation when there are several."""
        from venomorm.relations import BelongsToRelation

        models = list(related) if isinstance(related, (list, tuple, Collection)) else [related]
        if not models:
            raise ValueError("whereBelongsTo() needs at least one model.")
        relatedClass = type(models[0])
        relationObject = None
        if relationName is not None:
            relationObject = this.modelClass._relationFor(relationName)
        else:
            for name in this.modelClass._relationDeclarations:
                candidate = this.modelClass._relationFor(name)
                if isinstance(candidate, BelongsToRelation) and candidate.relatedClass is relatedClass:
                    relationObject = candidate
                    break
        if not isinstance(relationObject, BelongsToRelation):
            raise RelationNotFound(this.modelClass.__name__, relationName or relatedClass.__name__)
        column = this.modelClass.qualifyColumn(relationObject.foreignKey())
        keys = [model.getAttribute(relationObject.ownerKey()) for model in models]
        if len(keys) == 1:
            this.query.where(column, "=", keys[0], boolean)
        else:
            this.query.whereIn(column, keys, boolean)
        return this

    def orWhereBelongsTo(this, related: Any, relationName: str | None = None) -> Self:
        return this.whereBelongsTo(related, relationName, "or")

    def whereAttachedTo(this, related: Any, relationName: str | None = None) -> Self:
        """Rows linked through a many-to-many to these models: Post.whereAttachedTo(tag)."""
        models = list(related) if isinstance(related, (list, tuple, Collection)) else [related]
        relatedClass = type(models[0])
        name = relationName
        if name is None:
            for candidate in this.modelClass._relationDeclarations:
                relationObject = this.modelClass._relationFor(candidate)
                if getattr(relationObject, "relatedClass", None) is relatedClass:
                    name = candidate
                    break
        if name is None:
            raise RelationNotFound(this.modelClass.__name__, relatedClass.__name__)
        keys = [model.getKey() for model in models]
        return this.whereHas(name, lambda query: query.whereIn(relatedClass.qualifyColumn(relatedClass.primaryKey), keys))

    # Polymorphic existence -------------------------------------------------

    def whereHasMorph(this, relation: str, types: Any, callback: Callable | None = None, operator: str = ">=",
                      count: int = 1, boolean: str = "and") -> Self:
        """Comment.whereHasMorph('commentable', [Post, Video], lambda query, type: query.where(...)).
        types='*' means every type found in the table."""
        from venomorm.relations import MorphToRelation, Relation

        relationObject = this.modelClass._relationFor(relation)
        if not isinstance(relationObject, MorphToRelation):
            raise RelationNotFound(this.modelClass.__name__, relation)
        typeColumn = this.modelClass.qualifyColumn(relationObject.morphType())
        keyColumn = this.modelClass.qualifyColumn(relationObject.foreignKey())
        if types == "*" or types == ["*"]:
            types = [value for value in this.modelClass.query().withoutGlobalScope("softDeletes").distinct()
                     .whereNotNull(relationObject.morphType()).pluck(relationObject.morphType())]
        elif not isinstance(types, (list, tuple)):
            types = [types]
        classes = [Relation.getMorphedModel(item) if isinstance(item, str) else item for item in types]

        def group(query: Any) -> None:
            for relatedClass in classes:
                subquery = relatedClass.query()
                subquery.whereColumn(relatedClass.qualifyColumn(relationObject.ownerKey(relatedClass)), "=", keyColumn)
                if callback is not None:
                    _callWithType(callback, subquery, relatedClass)
                subquery._applyGlobalScopes()
                subquery.query.orders, subquery.query.bindings["order"] = [], []

                def branch(inner: Any, subquery: Any = subquery, relatedClass: Any = relatedClass) -> None:
                    inner.where(typeColumn, "=", relatedClass.getMorphClass())
                    if operator == ">=" and count == 1:
                        inner.whereExists(subquery.query)
                    elif operator == "<" and count == 1:
                        inner.whereNotExists(subquery.query)
                    else:
                        from venomorm.connection import Expression

                        counting = subquery.query
                        counting.columns = [Expression("count(*)")]
                        inner.whereRaw(f"({counting.toSql()}) {operator} ?", counting.getBindings() + [count])

                query.orWhere(branch)

        if not classes:
            # No type can match, as Laravel answers an empty type list
            this.query.whereRaw("1 = 0" if operator != "<" else "1 = 1", [], boolean)
            return this
        if operator == "<" and count == 1:
            # Doesn't have: no listed type matches, which also keeps rows of other types
            def notGroup(query: Any) -> None:
                for relatedClass in classes:
                    subquery = relatedClass.query()
                    subquery.whereColumn(relatedClass.qualifyColumn(relationObject.ownerKey(relatedClass)), "=", keyColumn)
                    if callback is not None:
                        _callWithType(callback, subquery, relatedClass)
                    subquery._applyGlobalScopes()

                    def branch(inner: Any, subquery: Any = subquery, relatedClass: Any = relatedClass) -> None:
                        inner.where(typeColumn, "=", relatedClass.getMorphClass()).whereExists(subquery.query)

                    query.orWhere(branch)

            sql, bindings = _negatedGroup(this.query, notGroup)
            this.query.whereRaw(sql, bindings, boolean)
            return this
        this.query.whereNested(group, boolean)
        return this

    def orWhereHasMorph(this, relation: str, types: Any, callback: Callable | None = None, operator: str = ">=", count: int = 1) -> Self:
        return this.whereHasMorph(relation, types, callback, operator, count, "or")

    def whereDoesntHaveMorph(this, relation: str, types: Any, callback: Callable | None = None) -> Self:
        return this.whereHasMorph(relation, types, callback, "<", 1)

    def orWhereDoesntHaveMorph(this, relation: str, types: Any, callback: Callable | None = None) -> Self:
        return this.whereHasMorph(relation, types, callback, "<", 1, "or")

    def hasMorph(this, relation: str, types: Any, operator: str = ">=", count: int = 1) -> Self:
        return this.whereHasMorph(relation, types, None, operator, count)

    def doesntHaveMorph(this, relation: str, types: Any) -> Self:
        return this.whereDoesntHaveMorph(relation, types)

    def whereMorphRelation(this, relation: str, types: Any, column: Any, operator: Any = None, value: Any = None) -> Self:
        return this.whereHasMorph(relation, types, lambda query, type=None: query.where(column, operator, value))

    def orWhereMorphRelation(this, relation: str, types: Any, column: Any, operator: Any = None, value: Any = None) -> Self:
        return this.orWhereHasMorph(relation, types, lambda query, type=None: query.where(column, operator, value))

    def whereMorphedTo(this, relation: str, model: Any, boolean: str = "and") -> Self:
        """Comment.whereMorphedTo('commentable', post): matches type and key; a class matches the type only."""
        from venomorm.relations import MorphToRelation

        relationObject = this.modelClass._relationFor(relation)
        if not isinstance(relationObject, MorphToRelation):
            raise RelationNotFound(this.modelClass.__name__, relation)
        typeColumn = this.modelClass.qualifyColumn(relationObject.morphType())
        keyColumn = this.modelClass.qualifyColumn(relationObject.foreignKey())
        if model is None:
            this.query.whereNull(typeColumn, boolean)
            return this
        if isinstance(model, type):
            this.query.where(typeColumn, "=", model.getMorphClass(), boolean)
            return this

        def group(query: Any) -> None:
            query.where(typeColumn, "=", type(model).getMorphClass())
            query.where(keyColumn, "=", model.getAttribute(relationObject.ownerKey(type(model))))

        this.query.whereNested(group, boolean)
        return this

    def orWhereMorphedTo(this, relation: str, model: Any) -> Self:
        return this.whereMorphedTo(relation, model, "or")

    def whereNotMorphedTo(this, relation: str, model: Any, boolean: str = "and") -> Self:
        from venomorm.relations import MorphToRelation

        relationObject = this.modelClass._relationFor(relation)
        if not isinstance(relationObject, MorphToRelation):
            raise RelationNotFound(this.modelClass.__name__, relation)
        typeColumn = this.modelClass.qualifyColumn(relationObject.morphType())
        keyColumn = this.modelClass.qualifyColumn(relationObject.foreignKey())
        if isinstance(model, type):
            this.query.where(typeColumn, "!=", model.getMorphClass(), boolean)
            return this
        grammar = this.query.grammar
        this.query.whereRaw(f"not ({grammar.wrap(typeColumn)} = ? and {grammar.wrap(keyColumn)} = ?)",
                            [type(model).getMorphClass(), model.getAttribute(relationObject.ownerKey(type(model)))], boolean)
        return this

    def orWhereNotMorphedTo(this, relation: str, model: Any) -> Self:
        return this.whereNotMorphedTo(relation, model, "or")

    # Global scopes ---------------------------------------------------------

    def withoutGlobalScope(this, scope: Any) -> Self:
        """Leave one global scope out of this query: a name, a scope class or an instance."""
        from venomorm.model import scopeKey

        this._removedScopes.add(scopeKey(scope))
        return this

    def withoutGlobalScopes(this, scopes: Iterable[Any] | None = None) -> Self:
        """Leave out the given global scopes, or all of them (soft deletes included) with no argument."""
        if scopes is None:
            this._removedScopes.add("softDeletes")
            this._removedScopes.update(this.modelClass.getGlobalScopes().keys())
            return this
        for scope in scopes:
            this.withoutGlobalScope(scope)
        return this

    def withoutGlobalScopesExcept(this, scopes: Iterable[Any]) -> Self:
        from venomorm.model import scopeKey

        kept = {scopeKey(scope) for scope in scopes}
        everything = set(this.modelClass.getGlobalScopes().keys()) | {"softDeletes"}
        this._removedScopes.update(everything - kept)
        return this

    def removedScopes(this) -> list[str]:
        return sorted(this._removedScopes)

    def withTrashed(this, withTrashed: bool = True) -> Self:
        return this.withoutGlobalScope("softDeletes") if withTrashed else this.withoutTrashed()

    def onlyTrashed(this) -> Self:
        this.withoutGlobalScope("softDeletes")
        return this.whereNotNull(this.modelClass.getQualifiedDeletedAtColumn())

    def withoutTrashed(this) -> Self:
        this._removedScopes.discard("softDeletes")
        return this

    def _applyGlobalScopes(this) -> None:
        this._applyScopesTo(this.query)

    def _applyScopesTo(this, query: Builder) -> None:
        """Soft deletes and every registered global scope, once per query object."""
        if query.__dict__.get("_globalScopesApplied"):
            return
        query.__dict__["_globalScopesApplied"] = True
        if this.modelClass.usesSoftDeletes() and "softDeletes" not in this._removedScopes:
            column = this.modelClass.getQualifiedDeletedAtColumn()
            if not any(where.get("column") == column and where["type"] == "Null" for where in query.wheres):
                query.whereNull(column)
        scopes = {name: scope for name, scope in this.modelClass.getGlobalScopes().items() if name not in this._removedScopes}
        if not scopes:
            return
        builder = this if query is this.query else this._wrapping(query)
        for scope in scopes.values():
            # Each scope's wheres are grouped, so an orWhere inside one cannot leak out of it
            before = len(query.wheres)
            if hasattr(scope, "apply"):
                scope.apply(builder, this.modelClass)
            else:
                scope(builder)
            added = query.wheres[before:]
            if len(added) > 1 and any(where.get("boolean") == "or" for where in added):
                _groupWheres(query, before)

    def _wrapping(this, query: Builder) -> Self:
        """An EloquentBuilder over another query (a clone), without taking over its rowProcessor."""
        wrapper = object.__new__(EloquentBuilder)
        wrapper.query = query
        wrapper.modelClass = this.modelClass
        wrapper.eagerLoad = {}
        wrapper._removedScopes = set(this._removedScopes)
        wrapper._existsAliases = set()
        wrapper._queryCasts = {}
        return wrapper

    # Reading ---------------------------------------------------------------

    def get(this, *columns: Any) -> Collection[ModelT]:
        this._applyGlobalScopes()
        return this.query.get(*columns)

    def all(this, *columns: Any) -> Collection[ModelT]:
        return this.get(*columns)

    def first(this, *columns: Any) -> ModelT | None:
        this._applyGlobalScopes()
        return this.query.first(*columns)

    def firstOrFail(this, *columns: Any) -> ModelT:
        model = this.first(*columns)
        if model is None:
            raise ModelNotFound(this.modelClass.__name__)
        return model

    if TYPE_CHECKING:
        # Forwarded to the query builder, which hands back models here.
        def sole(this, *columns: Any) -> ModelT: ...

    def firstOr(this, callback: Callable[[], Any] | Any, *columns: Any) -> Any:
        model = this.first(*columns)
        if model is not None:
            return model
        return callback() if callable(callback) else callback

    @overload
    def find(this, key: list[Any] | tuple[Any, ...] | set[Any], *columns: Any) -> Collection[ModelT]: ...
    @overload
    def find(this, key: Any, *columns: Any) -> ModelT | None: ...
    def find(this, key: Any, *columns: Any) -> Any:
        keyName = this.modelClass.getQualifiedKeyName()
        if isinstance(key, (list, tuple, set, Collection)):
            return this.whereIn(keyName, list(key)).get(*columns)
        return this.where(keyName, "=", key).first(*columns)

    def findMany(this, keys: Iterable[Any], *columns: Any) -> Collection[ModelT]:
        return this.whereIn(this.modelClass.getQualifiedKeyName(), list(keys)).get(*columns)

    @overload
    def findOrFail(this, key: list[Any] | tuple[Any, ...] | set[Any], *columns: Any) -> Collection[ModelT]: ...
    @overload
    def findOrFail(this, key: Any, *columns: Any) -> ModelT: ...
    def findOrFail(this, key: Any, *columns: Any) -> Any:
        return this._foundOrFail(key, this.find(key, *columns))

    def _foundOrFail(this, key: Any, result: Any) -> Any:
        if isinstance(key, (list, tuple, set)):
            if len(result) != len(set(key)):
                missing = [value for value in key if value not in {model.getKey() for model in result}]
                raise ModelNotFound(this.modelClass.__name__, missing)
            return result
        if result is None:
            raise ModelNotFound(this.modelClass.__name__, [key])
        return result

    def findOr(this, key: Any, callback: Callable[[], Any] | Any) -> Any:
        model = this.find(key)
        if model is not None:
            return model
        return callback() if callable(callback) else callback

    def firstWhere(this, column: Any, operator: Any = None, value: Any = None) -> ModelT | None:
        return this.where(column, operator, value).first()

    def pluck(this, column: str, key: str | None = None) -> Collection:
        this._applyGlobalScopes()
        return this._castPlucked(this.query.pluck(column, key), column)

    def _castPlucked(this, plucked: Collection, column: str) -> Collection:
        """Plucked values read as the model's attribute would: a cast date is a date, a cast bool a bool."""
        name = column.rpartition(".")[2] if isinstance(column, str) else ""
        model = this.modelClass()
        accessor = type(model)._accessorDeclarations.get(name)
        dates = (model.CREATED_AT, model.UPDATED_AT, model.DELETED_AT)
        if not name or (accessor is None and name not in type(model).getCasts() and name not in dates):
            return plucked

        def read(value: Any) -> Any:
            row = type(model)()
            row.attributes[name] = value
            return row.getAttribute(name)

        return plucked.map(read)

    def value(this, column: str) -> Any:
        this._applyGlobalScopes()
        return this.query.value(column)

    def count(this, column: str = "*") -> int:
        this._applyGlobalScopes()
        return this.query.count(column)

    def exists(this) -> bool:
        this._applyGlobalScopes()
        return this.query.exists()

    def doesntExist(this) -> bool:
        return not this.exists()

    def sum(this, column: str) -> Any:
        this._applyGlobalScopes()
        return this.query.sum(column)

    def avg(this, column: str) -> Any:
        this._applyGlobalScopes()
        return this.query.avg(column)

    def max(this, column: str) -> Any:
        this._applyGlobalScopes()
        return this.query.max(column)

    def min(this, column: str) -> Any:
        this._applyGlobalScopes()
        return this.query.min(column)

    def paginate(this, perPage: int | None = None, columns: Iterable[str] = ("*",), pageName: str = "page", page: int | None = None) -> LengthAwarePaginator[ModelT]:
        this._applyGlobalScopes()
        return this.query.paginate(perPage or this.modelClass.perPage, columns, pageName, page)

    def simplePaginate(this, perPage: int | None = None, columns: Iterable[str] = ("*",), pageName: str = "page", page: int | None = None) -> Paginator[ModelT]:
        this._applyGlobalScopes()
        return this.query.simplePaginate(perPage or this.modelClass.perPage, columns, pageName, page)

    def cursorPaginate(this, perPage: int | None = None, columns: Iterable[str] = ("*",), cursorName: str = "cursor",
                       cursor: Any = None) -> CursorPaginator[ModelT]:
        """Keyset pagination. With no orderBy, models are ordered by their primary key, as in Laravel."""
        this._orderByKeyUnlessOrdered()
        return this.query.cursorPaginate(perPage or this.modelClass.perPage, columns, cursorName, cursor)

    def _orderByKeyUnlessOrdered(this) -> None:
        this._applyGlobalScopes()
        if not this.query.orders:
            this.query.orderBy(this.modelClass.qualifyColumn(this.modelClass.primaryKey))

    def chunk(this, size: int, callback: Callable) -> bool:
        this._applyGlobalScopes()
        return this.query.chunk(size, callback)

    def each(this, callback: Callable, size: int = 1000) -> bool:
        this._applyGlobalScopes()
        return this.query.each(callback, size)

    def cursor(this) -> Any:
        """Models one at a time, as the driver hands rows over: a LazyCollection. Relationships
        are not eager loaded here, as in Laravel; use lazy() or lazyById() for that."""
        this._applyGlobalScopes()
        return this.query.cursor()

    def lazy(this, chunkSize: int = 1000) -> Any:
        """A LazyCollection that reads chunkSize rows at a time. With no orderBy, models are
        ordered by their primary key, as in Laravel."""
        this._orderByKeyUnlessOrdered()
        return this.query.lazy(chunkSize)

    def _keyColumn(this, column: str | None, alias: str | None) -> tuple[str, str | None]:
        """chunkById and friends page by the model's own primary key unless told otherwise."""
        if column is not None:
            return column, alias
        return this.modelClass.qualifyColumn(this.modelClass.primaryKey), alias or this.modelClass.primaryKey

    def chunkById(this, count: int, callback: Callable, column: str | None = None, alias: str | None = None) -> bool:
        this._applyGlobalScopes()
        return this.query.chunkById(count, callback, *this._keyColumn(column, alias))

    def chunkByIdDesc(this, count: int, callback: Callable, column: str | None = None, alias: str | None = None) -> bool:
        this._applyGlobalScopes()
        return this.query.chunkByIdDesc(count, callback, *this._keyColumn(column, alias))

    def eachById(this, callback: Callable, count: int = 1000, column: str | None = None, alias: str | None = None) -> bool:
        this._applyGlobalScopes()
        return this.query.eachById(callback, count, *this._keyColumn(column, alias))

    def lazyById(this, chunkSize: int = 1000, column: str | None = None, alias: str | None = None) -> Any:
        this._applyGlobalScopes()
        return this.query.lazyById(chunkSize, *this._keyColumn(column, alias))

    def lazyByIdDesc(this, chunkSize: int = 1000, column: str | None = None, alias: str | None = None) -> Any:
        this._applyGlobalScopes()
        return this.query.lazyByIdDesc(chunkSize, *this._keyColumn(column, alias))

    # Writing ---------------------------------------------------------------

    def create(this, attributes: dict[str, Any] | None = None) -> ModelT:
        model = this.newModelInstance(attributes)
        model.save()
        return model

    def forceCreate(this, attributes: dict[str, Any]) -> ModelT:
        model = this.newModelInstance()
        model.forceFill(attributes)
        model.save()
        return model

    def make(this, attributes: dict[str, Any] | None = None) -> ModelT:
        return this.newModelInstance(attributes)

    def firstOrNew(this, attributes: dict[str, Any], values: dict[str, Any] | None = None) -> ModelT:
        model = this.where(attributes).first()
        if model is not None:
            return model
        return this.newModelInstance({**attributes, **(values or {})})

    def firstOrCreate(this, attributes: dict[str, Any], values: dict[str, Any] | None = None) -> ModelT:
        model = this.where(attributes).first()
        if model is not None:
            return model
        return this.create({**attributes, **(values or {})})

    def updateOrCreate(this, attributes: dict[str, Any], values: dict[str, Any] | None = None) -> ModelT:
        model = this.firstOrNew(attributes)
        model.fill(values or {})
        model.save()
        return model

    def update(this, values: dict[str, Any]) -> int:
        return this.query.update(this._valuesForUpdate(values))

    def _valuesForUpdate(this, values: dict[str, Any]) -> dict[str, Any]:
        this._applyGlobalScopes()
        if this.modelClass.timestamps and this.modelClass.UPDATED_AT and this.modelClass.UPDATED_AT not in values:
            from venomorm.casts import now

            values = {**values, this.modelClass.UPDATED_AT: now().strftime("%Y-%m-%d %H:%M:%S")}
        return this.modelClass._castForDatabase(values)

    def delete(this) -> int:
        this._applyGlobalScopes()
        if this.modelClass.usesSoftDeletes():
            return this.query.update(this._softDeleteValues())
        return this.query.delete()

    def _softDeleteValues(this) -> dict[str, Any]:
        from venomorm.casts import now

        return {this.modelClass.DELETED_AT: now().strftime("%Y-%m-%d %H:%M:%S")}

    def forceDelete(this) -> int:
        return this.query.delete()

    def restore(this) -> int:
        this.withTrashed()
        return this.query.update({this.modelClass.DELETED_AT: None})

    # Async -----------------------------------------------------------------
    # The same reads and writes, awaited. Scopes, soft deletes, hydration, casts and eager loading
    # are the sync code above; the query builder's *Async methods run the SQL.

    async def _getAsync(this, *columns: Any) -> Collection[ModelT]:
        this._applyGlobalScopes()
        return await this.query._getAsync(*columns)

    async def _allAsync(this, *columns: Any) -> Collection[ModelT]:
        return await this._getAsync(*columns)

    async def _firstAsync(this, *columns: Any) -> ModelT | None:
        this._applyGlobalScopes()
        return await this.query._firstAsync(*columns)

    async def _firstOrFailAsync(this, *columns: Any) -> ModelT:
        model = await this._firstAsync(*columns)
        if model is None:
            raise ModelNotFound(this.modelClass.__name__)
        return model

    if TYPE_CHECKING:
        async def _soleAsync(this, *columns: Any) -> ModelT: ...

    async def _firstOrAsync(this, callback: Callable[[], Any] | Any, *columns: Any) -> Any:
        model = await this._firstAsync(*columns)
        if model is not None:
            return model
        return await settle(callback()) if callable(callback) else callback

    @overload
    async def _findAsync(this, key: list[Any] | tuple[Any, ...] | set[Any], *columns: Any) -> Collection[ModelT]: ...
    @overload
    async def _findAsync(this, key: Any, *columns: Any) -> ModelT | None: ...
    async def _findAsync(this, key: Any, *columns: Any) -> Any:
        keyName = this.modelClass.getQualifiedKeyName()
        if isinstance(key, (list, tuple, set, Collection)):
            return await this.whereIn(keyName, list(key))._getAsync(*columns)
        return await this.where(keyName, "=", key)._firstAsync(*columns)

    async def _findManyAsync(this, keys: Iterable[Any], *columns: Any) -> Collection[ModelT]:
        return await this.whereIn(this.modelClass.getQualifiedKeyName(), list(keys))._getAsync(*columns)

    @overload
    async def _findOrFailAsync(this, key: list[Any] | tuple[Any, ...] | set[Any], *columns: Any) -> Collection[ModelT]: ...
    @overload
    async def _findOrFailAsync(this, key: Any, *columns: Any) -> ModelT: ...
    async def _findOrFailAsync(this, key: Any, *columns: Any) -> Any:
        return this._foundOrFail(key, await this._findAsync(key, *columns))

    async def _findOrAsync(this, key: Any, callback: Callable[[], Any] | Any) -> Any:
        model = await this._findAsync(key)
        if model is not None:
            return model
        return await settle(callback()) if callable(callback) else callback

    async def _firstWhereAsync(this, column: Any, operator: Any = None, value: Any = None) -> ModelT | None:
        return await this.where(column, operator, value)._firstAsync()

    async def _pluckAsync(this, column: str, key: str | None = None) -> Collection:
        this._applyGlobalScopes()
        return this._castPlucked(await this.query._pluckAsync(column, key), column)

    async def _valueAsync(this, column: str) -> Any:
        this._applyGlobalScopes()
        return await this.query._valueAsync(column)

    async def _countAsync(this, column: str = "*") -> int:
        this._applyGlobalScopes()
        return await this.query._countAsync(column)

    async def _existsAsync(this) -> bool:
        this._applyGlobalScopes()
        return await this.query._existsAsync()

    async def _doesntExistAsync(this) -> bool:
        return not await this._existsAsync()

    async def _sumAsync(this, column: str) -> Any:
        this._applyGlobalScopes()
        return await this.query._sumAsync(column)

    async def _avgAsync(this, column: str) -> Any:
        this._applyGlobalScopes()
        return await this.query._avgAsync(column)

    async def _maxAsync(this, column: str) -> Any:
        this._applyGlobalScopes()
        return await this.query._maxAsync(column)

    async def _minAsync(this, column: str) -> Any:
        this._applyGlobalScopes()
        return await this.query._minAsync(column)

    async def _paginateAsync(this, perPage: int | None = None, columns: Iterable[str] = ("*",), pageName: str = "page",
                            page: int | None = None) -> LengthAwarePaginator[ModelT]:
        this._applyGlobalScopes()
        return await this.query._paginateAsync(perPage or this.modelClass.perPage, columns, pageName, page)

    async def _simplePaginateAsync(this, perPage: int | None = None, columns: Iterable[str] = ("*",), pageName: str = "page",
                                  page: int | None = None) -> Paginator[ModelT]:
        this._applyGlobalScopes()
        return await this.query._simplePaginateAsync(perPage or this.modelClass.perPage, columns, pageName, page)

    async def _cursorPaginateAsync(this, perPage: int | None = None, columns: Iterable[str] = ("*",),
                                  cursorName: str = "cursor", cursor: Any = None) -> CursorPaginator[ModelT]:
        this._orderByKeyUnlessOrdered()
        return await this.query._cursorPaginateAsync(perPage or this.modelClass.perPage, columns, cursorName, cursor)

    async def _chunkAsync(this, size: int, callback: Callable) -> bool:
        this._applyGlobalScopes()
        return await this.query._chunkAsync(size, callback)

    async def _eachAsync(this, callback: Callable, size: int = 1000) -> bool:
        this._applyGlobalScopes()
        return await this.query._eachAsync(callback, size)

    async def _chunkByIdAsync(this, count: int, callback: Callable, column: str | None = None, alias: str | None = None) -> bool:
        this._applyGlobalScopes()
        return await this.query._chunkByIdAsync(count, callback, *this._keyColumn(column, alias))

    async def _chunkByIdDescAsync(this, count: int, callback: Callable, column: str | None = None,
                                 alias: str | None = None) -> bool:
        this._applyGlobalScopes()
        return await this.query._chunkByIdDescAsync(count, callback, *this._keyColumn(column, alias))

    async def _eachByIdAsync(this, callback: Callable, count: int = 1000, column: str | None = None,
                            alias: str | None = None) -> bool:
        this._applyGlobalScopes()
        return await this.query._eachByIdAsync(callback, count, *this._keyColumn(column, alias))

    def _cursorAsync(this) -> AsyncIterator[ModelT]:
        """`async for post in Post.query().cursor()`: models one at a time, from one query."""
        this._applyGlobalScopes()
        return this.query._cursorAsync()

    def _lazyAsync(this, chunkSize: int = 1000) -> AsyncIterator[ModelT]:
        """`async for user in User.query().lazy()`: chunkSize rows per query, ordered by the
        primary key when the query has no orderBy."""
        this._orderByKeyUnlessOrdered()
        return this.query._lazyAsync(chunkSize)

    def _lazyByIdAsync(this, chunkSize: int = 1000, column: str | None = None, alias: str | None = None) -> AsyncIterator[ModelT]:
        this._applyGlobalScopes()
        return this.query._lazyByIdAsync(chunkSize, *this._keyColumn(column, alias))

    def _lazyByIdDescAsync(this, chunkSize: int = 1000, column: str | None = None,
                          alias: str | None = None) -> AsyncIterator[ModelT]:
        this._applyGlobalScopes()
        return this.query._lazyByIdDescAsync(chunkSize, *this._keyColumn(column, alias))

    async def _createAsync(this, attributes: dict[str, Any] | None = None) -> ModelT:
        model = this.newModelInstance(attributes)
        await model._saveAsync()
        return model

    async def _forceCreateAsync(this, attributes: dict[str, Any]) -> ModelT:
        model = this.newModelInstance()
        model.forceFill(attributes)
        await model._saveAsync()
        return model

    async def _firstOrNewAsync(this, attributes: dict[str, Any], values: dict[str, Any] | None = None) -> ModelT:
        model = await this.where(attributes)._firstAsync()
        if model is not None:
            return model
        return this.newModelInstance({**attributes, **(values or {})})

    async def _firstOrCreateAsync(this, attributes: dict[str, Any], values: dict[str, Any] | None = None) -> ModelT:
        model = await this.where(attributes)._firstAsync()
        if model is not None:
            return model
        return await this._createAsync({**attributes, **(values or {})})

    async def _updateOrCreateAsync(this, attributes: dict[str, Any], values: dict[str, Any] | None = None) -> ModelT:
        model = await this._firstOrNewAsync(attributes)
        model.fill(values or {})
        await model._saveAsync()
        return model

    async def _updateAsync(this, values: dict[str, Any]) -> int:
        return await this.query._updateAsync(this._valuesForUpdate(values))

    async def _deleteAsync(this) -> int:
        this._applyGlobalScopes()
        if this.modelClass.usesSoftDeletes():
            return await this.query._updateAsync(this._softDeleteValues())
        return await this.query._deleteAsync()

    async def _forceDeleteAsync(this) -> int:
        return await this.query._deleteAsync()

    async def _restoreAsync(this) -> int:
        this.withTrashed()
        return await this.query._updateAsync({this.modelClass.DELETED_AT: None})

    # Copies ----------------------------------------------------------------

    def clone(this) -> Self:
        duplicate = EloquentBuilder(this.query.clone(), this.modelClass)
        duplicate.eagerLoad = dict(this.eagerLoad)
        duplicate._removedScopes = set(this._removedScopes)
        duplicate._existsAliases = set(this._existsAliases)
        duplicate._queryCasts = dict(this._queryCasts)
        return duplicate

    def __repr__(this) -> str:
        return f"<{this.modelClass.__name__}Query {this.query.toSql()} {this.query.getBindings()}>"


def aggregateAlias(name: str, column: str, function: str) -> str:
    """Laravel's naming: comments_count, orders_sum_price, comments_exists."""
    parts = [snake(name), function]
    if column != "*":
        parts.append(snake(column.split(".")[-1]))
    return "_".join(parts)


def _relationItems(relations: Any, column: str, function: str) -> list[tuple[str, str, Callable | None]]:
    if isinstance(relations, dict):
        pairs = list(relations.items())
    elif isinstance(relations, (list, tuple)):
        pairs = [(relation, None) for relation in relations]
    else:
        pairs = [(relations, None)]
    items = []
    for name, constraint in pairs:
        if " as " in name:
            name, alias = [part.strip() for part in name.split(" as ")]
        else:
            alias = aggregateAlias(name, column, function)
        items.append((name, alias, constraint))
    return items


def _qualified(column: str, related: "EloquentBuilder") -> str:
    return column if "." in column else f"{related.modelClass.getTable()}.{column}"


def _callWithType(callback: Callable, query: Any, relatedClass: Any) -> None:
    """whereHasMorph callbacks may take (query) or (query, type), as in Laravel."""
    import inspect

    try:
        positional = [parameter for parameter in inspect.signature(callback).parameters.values()
                      if parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD)]
    except (TypeError, ValueError):
        positional = []
    if len(positional) >= 2:
        callback(query, relatedClass)
    else:
        callback(query)


def _negatedGroup(query: Any, group: Callable) -> tuple[str, list]:
    """not (...) around a nested group of wheres, compiled with the query's grammar."""
    nested = query.forNestedWhere() if hasattr(query, "forNestedWhere") else type(query)(query.connection)
    group(nested)
    sql = nested.toSql()
    condition = sql.split(" where ", 1)[1] if " where " in sql else "1 = 1"
    return f"not ({condition})", nested.getBindings()


def _groupWheres(query: Builder, start: int) -> None:
    """Wrap the wheres added from `start` on into one nested group. The flat where bindings
    keep their order either way, so only the where list changes, as in Laravel."""
    nested = query.forNestedWhere()
    nested.wheres = query.wheres[start:]
    query.wheres = query.wheres[:start] + [{"type": "Nested", "query": nested, "boolean": "and"}]
