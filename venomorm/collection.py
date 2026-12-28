"""Laravel's Collection: a list that knows the useful verbs.

Works for plain values, dict rows from the query builder and Model instances alike, since
`_get(item, key)` reads either. A collection made from a dict has keys, and keeps them through
every method that keeps, drops, orders or changes items.
"""

from __future__ import annotations

import enum
import json
import random
from typing import Any, Callable, Iterable, SupportsIndex, TypeVar, overload
from venomorm.awaitable import awaitable


def _get(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    getter = getattr(item, "getAttribute", None)
    if callable(getter):
        value = getter(key)
        return default if value is None else value
    return getattr(item, key, default)


def _jsonDefault(value: Any) -> Any:
    if isinstance(value, enum.Enum):
        return value.value
    if hasattr(value, "toDict"):
        return value.toDict()
    return str(value)


def _blank(collectionClass: type) -> Any:
    return collectionClass.__new__(collectionClass)


class _AnyCollection(type):
    """venom.Collection and venomorm.Collection are the same class in two packages, so that Venom runs
    without VenomORM. isinstance() accepts either."""

    def __instancecheck__(cls, instance: Any) -> bool:
        if type.__instancecheck__(cls, instance):
            return True
        return cls.__name__ == "Collection" and any(
            base.__name__ == "Collection" and isinstance(base, type) and type(base).__name__ == "_AnyCollection"
            for base in type(instance).__mro__)


T = TypeVar("T")
Default = TypeVar("Default")


@awaitable
class Collection(list[T], metaclass=_AnyCollection):
    """A list with Laravel's collection methods. Collection[Post] is a collection of posts, for type hints."""

    _keys: list[Any] | None = None

    def __init__(this, items: Iterable[Any] | dict | None = None) -> None:
        if isinstance(items, Collection) and items._keys is not None:
            items = dict(zip(items._keys, list(items)))
        if isinstance(items, dict):
            this._keys = list(items.keys())
            super().__init__(items.values())
        else:
            this._keys = None
            super().__init__(items or [])

    @classmethod
    def make(cls, items: Iterable[Any] | None = None) -> "Collection":
        return cls(items)

    def __reduce__(this) -> tuple:
        """Pickled and copied with its items and keys together, so they arrive in step."""
        state = {**this.__dict__, "_items": list(this)}
        if this._keys is not None:
            state["_keys"] = list(this._keys)
        return _blank, (type(this),), state

    def __setstate__(this, state: dict[str, Any]) -> None:
        state = dict(state)
        list.extend(this, state.pop("_items", ()))
        this.__dict__.update(state)

    # Keys ----------------------------------------------------------------

    def _pick(this, positions: Iterable[int]) -> "Collection[T]":
        """The items at these positions, each still under its key when the collection has keys."""
        items = list(this)
        if this._keys is None:
            return Collection([items[position] for position in positions])
        return Collection({this._keys[position]: items[position] for position in positions})

    def _where(this, check: Callable[[Any], Any]) -> "Collection[T]":
        return this._pick([position for position, item in enumerate(this) if check(item)])

    def _nextKey(this) -> int:
        """The key an item without one gets, as PHP numbers it: one more than the highest number used."""
        return max((key for key in this._keys or [] if isinstance(key, int) and not isinstance(key, bool)), default=-1) + 1

    # The list methods that add and remove items keep the keys in step with them.

    def append(this, item: Any) -> None:
        if this._keys is not None:
            this._keys.append(this._nextKey())
        list.append(this, item)

    def extend(this, items: Iterable[Any]) -> None:
        for item in list(items):
            this.append(item)

    def __iadd__(this, items: Iterable[Any]) -> "Collection[T]":  # type: ignore[override,misc]
        this.extend(items)
        return this

    def insert(this, position: SupportsIndex, item: Any) -> None:
        if this._keys is not None:
            this._keys.insert(position, this._nextKey())
        list.insert(this, position, item)

    def _position(this, key: Any) -> int:
        """Where a key's item is. A plain collection is indexed by position already."""
        if this._keys is None:
            return key
        try:
            return this._keys.index(key)
        except ValueError:
            raise KeyError(key) from None

    def pop(this, key: Any = -1) -> Any:
        """The last item, or the item under a key (a position, for a plain collection), taken out."""
        if this._keys is None:
            return list.pop(this, key)
        position = len(this) - 1 if key == -1 and -1 not in this._keys else this._position(key)
        this._keys.pop(position)
        return list.pop(this, position)

    def remove(this, item: Any) -> None:
        position = list.index(this, item)
        if this._keys is not None:
            this._keys.pop(position)
        list.pop(this, position)

    def clear(this) -> None:
        if this._keys is not None:
            this._keys.clear()
        list.clear(this)

    def sort(this, *, key: Callable[[Any], Any] | None = None, reverse: bool = False) -> None:
        if this._keys is None:
            list.sort(this, key=key, reverse=reverse)
            return
        items = list(this)
        order = sorted(range(len(items)), key=lambda position: key(items[position]) if key else items[position], reverse=reverse)
        this._keys = [this._keys[position] for position in order]
        list.__setitem__(this, slice(None), [items[position] for position in order])

    def __setitem__(this, key: Any, item: Any) -> None:
        if this._keys is None:
            list.__setitem__(this, key, item)
        elif isinstance(key, slice):
            raise TypeError("A collection with keys cannot be assigned to by slice. Set each key, or call values() first.")
        elif key in this._keys:
            list.__setitem__(this, this._keys.index(key), item)
        else:
            this._keys.append(key)
            list.append(this, item)

    def __delitem__(this, key: Any) -> None:
        if this._keys is None:
            list.__delitem__(this, key)
        elif isinstance(key, slice):
            del this._keys[key]
            list.__delitem__(this, key)
        else:
            position = this._position(key)
            this._keys.pop(position)
            list.__delitem__(this, position)

    # Access --------------------------------------------------------------

    def all(this) -> Any:
        if this._keys is not None:
            return dict(zip(this._keys, this))
        return list(this)

    @overload
    def first(this, callback: Callable[[Any], bool] | None = None) -> T | None: ...
    @overload
    def first(this, callback: Callable[[Any], bool] | None, default: Default) -> T | Default: ...
    def first(this, callback: Callable[[Any], bool] | None = None, default: Any = None) -> Any:
        for item in this:
            if callback is None or callback(item):
                return item
        return default

    @overload
    def last(this, callback: Callable[[Any], bool] | None = None) -> T | None: ...
    @overload
    def last(this, callback: Callable[[Any], bool] | None, default: Default) -> T | Default: ...
    def last(this, callback: Callable[[Any], bool] | None = None, default: Any = None) -> Any:
        for item in reversed(this):
            if callback is None or callback(item):
                return item
        return default

    @overload
    def __getitem__(this, key: slice) -> list[T]: ...
    @overload
    def __getitem__(this, key: SupportsIndex | str) -> T: ...
    def __getitem__(this, key: Any) -> Any:
        """A keyed collection (from keyBy, groupBy or a dict) indexes by key; a plain one by position."""
        if this._keys is not None and not isinstance(key, slice):
            try:
                return list.__getitem__(this, this._keys.index(key))
            except ValueError:
                raise KeyError(key) from None
        return list.__getitem__(this, key)

    def __contains__(this, item: Any) -> bool:
        if this._keys is not None:
            return item in this._keys
        return list.__contains__(this, item)

    def get(this, key: Any, default: Any = None) -> Any:
        if this._keys is not None:
            try:
                return list.__getitem__(this, this._keys.index(key))
            except ValueError:
                return default
        try:
            return this[key]
        except (IndexError, TypeError):
            return default

    def isEmpty(this) -> bool:
        return len(this) == 0

    def isNotEmpty(this) -> bool:
        return len(this) > 0

    def count(this) -> int:  # type: ignore[override]
        return len(this)

    def random(this, number: int | None = None) -> Any:
        if number is None:
            return random.choice(this) if this else None
        return Collection(random.sample(list(this), min(number, len(this))))

    def take(this, limit: int) -> "Collection[T]":
        return this._pick(range(len(this))[:limit] if limit >= 0 else range(len(this))[limit:])

    def skip(this, count: int) -> "Collection[T]":
        return this._pick(range(len(this))[count:])

    def chunk(this, size: int) -> "Collection":
        return Collection([this._pick(range(len(this))[index:index + size]) for index in range(0, len(this), size)])

    # Transforming --------------------------------------------------------

    def map(this, callback: Callable[[Any], Any]) -> "Collection":
        changed = [callback(item) for item in this]
        return Collection(changed if this._keys is None else dict(zip(this._keys, changed)))

    def mapWithKeys(this, callback: Callable[[Any], dict]) -> "Collection":
        merged: dict = {}
        for item in this:
            merged.update(callback(item))
        return Collection(merged)

    def flatMap(this, callback: Callable[[Any], Iterable[Any]]) -> "Collection":
        return Collection([inner for item in this for inner in callback(item)])

    def each(this, callback: Callable[[Any], Any]) -> "Collection[T]":
        for item in this:
            if callback(item) is False:
                break
        return this

    def filter(this, callback: Callable[[Any], bool] | None = None) -> "Collection[T]":
        return this._where(callback if callback is not None else bool)

    def reject(this, callback: Callable[[Any], bool]) -> "Collection[T]":
        return this._where(lambda item: not callback(item))

    def where(this, key: str, operator: Any = None, value: Any = None) -> "Collection[T]":
        if value is None and operator is not None and not isinstance(operator, str):
            operator, value = "=", operator
        elif value is None and operator is not None and operator not in ("=", "!=", "<>", ">", ">=", "<", "<="):
            operator, value = "=", operator
        checks = {
            "=": lambda actual: actual == value, "!=": lambda actual: actual != value, "<>": lambda actual: actual != value,
            ">": lambda actual: actual is not None and actual > value, ">=": lambda actual: actual is not None and actual >= value,
            "<": lambda actual: actual is not None and actual < value, "<=": lambda actual: actual is not None and actual <= value,
        }
        check = checks.get(operator or "=", checks["="])
        return this._where(lambda item: check(_get(item, key)))

    def whereIn(this, key: str, values: Iterable[Any]) -> "Collection[T]":
        allowed = set(values)
        return this._where(lambda item: _get(item, key) in allowed)

    def whereNotIn(this, key: str, values: Iterable[Any]) -> "Collection[T]":
        blocked = set(values)
        return this._where(lambda item: _get(item, key) not in blocked)

    def whereNull(this, key: str) -> "Collection[T]":
        return this._where(lambda item: _get(item, key) is None)

    def whereNotNull(this, key: str) -> "Collection[T]":
        return this._where(lambda item: _get(item, key) is not None)

    def pluck(this, value: str, key: str | None = None) -> "Collection":
        if key is None:
            return Collection([_get(item, value) for item in this])
        return Collection({_get(item, key): _get(item, value) for item in this})

    def keyBy(this, key: str | Callable[[Any], Any]) -> "Collection":
        keyed = {}
        for item in this:
            keyed[key(item) if callable(key) else _get(item, key)] = item
        return Collection(keyed)

    def groupBy(this, key: str | Callable[[Any], Any]) -> "Collection":
        groups: dict[Any, Collection] = {}
        for item in this:
            groupKey = key(item) if callable(key) else _get(item, key)
            groups.setdefault(groupKey, Collection()).append(item)
        return Collection(groups)

    def sortBy(this, key: str | Callable[[Any], Any], descending: bool = False) -> "Collection[T]":
        keyFunction = key if callable(key) else (lambda item: _get(item, key))
        items = list(this)
        return this._pick(sorted(range(len(items)), key=lambda position: keyFunction(items[position]), reverse=descending))

    def sortByDesc(this, key: str | Callable[[Any], Any]) -> "Collection[T]":
        return this.sortBy(key, descending=True)

    def reverse(this) -> "Collection[T]":  # type: ignore[override]
        return this._pick(reversed(range(len(this))))

    def unique(this, key: str | None = None) -> "Collection[T]":
        seen = set()
        kept = []
        for position, item in enumerate(this):
            marker = item if key is None else _get(item, key)
            if isinstance(marker, (dict, list)):
                marker = json.dumps(marker, sort_keys=True, default=str)
            if marker in seen:
                continue
            seen.add(marker)
            kept.append(position)
        return this._pick(kept)

    def values(this) -> "Collection[T]":
        return Collection(list(this))

    def keys(this) -> "Collection":
        return Collection(this._keys if this._keys is not None else list(range(len(this))))

    def merge(this, other: Iterable[Any]) -> "Collection":
        """Both sets of items. Where both have keys, a named key of `other` replaces the same key here."""
        others = Collection(other)
        if this._keys is None and others._keys is None:
            return Collection(list(this) + list(others))
        merged = Collection({})
        for part in (this, others):
            for key, item in zip(part._keys if part._keys is not None else range(len(part)), part):
                if isinstance(key, int):
                    merged.append(item)
                else:
                    merged[key] = item
        return merged

    def concat(this, other: Iterable[Any]) -> "Collection":
        """The items of `other` after these ones. Nothing is replaced: they get new numbers for keys."""
        joined = this._pick(range(len(this)))
        joined.extend(Collection(other))
        return joined

    def push(this, item: Any) -> "Collection[T]":
        this.append(item)
        return this

    def prepend(this, item: Any) -> "Collection[T]":
        if this._keys is not None:
            # The numbers move up one, as in PHP; named keys stay as they are
            numbers = iter(range(1, len(this._keys) + 1))
            this._keys = [0] + [next(numbers) if isinstance(key, int) else key for key in this._keys]
        list.insert(this, 0, item)
        return this

    def flatten(this) -> "Collection":
        flat = []
        for item in this:
            if isinstance(item, (list, tuple)):
                flat += Collection(item).flatten()
            else:
                flat.append(item)
        return Collection(flat)

    def collapse(this) -> "Collection":
        return Collection([inner for item in this for inner in item])

    def only(this, keys: Iterable[str]) -> "Collection":
        """From a collection with keys, the items under these keys. From rows or models, these fields of each."""
        wanted = list(keys)
        if this._keys is not None:
            return this._pick([position for position, key in enumerate(this._keys) if key in wanted])
        return this.select(wanted)

    def select(this, keys: Iterable[str]) -> "Collection":
        """Each item reduced to these fields, as a dict."""
        wanted = list(keys)
        return this.map(lambda item: {key: _get(item, key) for key in wanted})

    # Reducing ------------------------------------------------------------

    def sum(this, key: str | Callable[[Any], Any] | None = None) -> Any:
        total = 0
        for item in this:
            total += item if key is None else (key(item) if callable(key) else (_get(item, key) or 0))
        return total

    def avg(this, key: str | None = None) -> Any:
        if not this:
            return None
        return this.sum(key) / len(this)

    def average(this, key: str | None = None) -> Any:
        return this.avg(key)

    def max(this, key: str | None = None) -> Any:
        values = [item if key is None else _get(item, key) for item in this]
        values = [value for value in values if value is not None]
        return max(values) if values else None

    def min(this, key: str | None = None) -> Any:
        values = [item if key is None else _get(item, key) for item in this]
        values = [value for value in values if value is not None]
        return min(values) if values else None

    def reduce(this, callback: Callable[[Any, Any], Any], initial: Any = None) -> Any:
        carry = initial
        for item in this:
            carry = callback(carry, item)
        return carry

    def contains(this, key: Any, value: Any = None) -> bool:
        if callable(key):
            return any(key(item) for item in this)
        if value is None:
            return key in this
        return any(_get(item, key) == value for item in this)

    def implode(this, key: str | None, glue: str = "") -> str:
        if key is None or glue == "" and isinstance(key, str) and not this:
            glue = key or glue
            return glue.join(str(item) for item in this)
        return glue.join(str(_get(item, key)) for item in this)

    def partition(this, callback: Callable[[Any], bool]) -> tuple["Collection[T]", "Collection[T]"]:
        passed, failed = [], []
        for position, item in enumerate(this):
            (passed if callback(item) else failed).append(position)
        return this._pick(passed), this._pick(failed)

    def every(this, callback: Callable[[Any], bool]) -> bool:
        return all(callback(item) for item in this)

    def some(this, callback: Callable[[Any], bool]) -> bool:
        return any(callback(item) for item in this)

    # Output --------------------------------------------------------------

    # Models ----------------------------------------------------------------
    # What Laravel's Eloquent\Collection adds: these expect a collection of models.

    def _modelClass(this) -> Any:
        for item in this:
            if hasattr(item, "getKey") and hasattr(type(item), "query"):
                return type(item)
        return None

    def load(this, *relations: Any) -> "Collection[T]":
        """Eager load relations on models already fetched: posts.load('author', 'comments')."""
        modelClass = this._modelClass()
        if modelClass is not None and relations:
            modelClass.query().with_(*relations).eagerLoadRelations(this)
        return this

    async def _loadAsync(this, *relations: Any) -> "Collection[T]":
        """load(), awaited: `await posts.load('author', 'comments')`."""
        modelClass = this._modelClass()
        if modelClass is not None and relations:
            for item in this:
                item.__dict__["_loadedAsync"] = True
            await modelClass.query().with_(*relations)._eagerLoadRelationsAsync(this)
        return this

    def loadMissing(this, *relations: Any) -> "Collection[T]":
        """load() only the relations some model in the collection has not loaded yet."""
        missing = this._missingRelations(relations)
        return this.load(*missing) if missing else this

    async def _loadMissingAsync(this, *relations: Any) -> "Collection[T]":
        missing = this._missingRelations(relations)
        return await this._loadAsync(*missing) if missing else this

    def _missingRelations(this, relations: tuple) -> list[Any]:
        missing = []
        for relation in relations:
            name = relation if isinstance(relation, str) else next(iter(relation))
            if any(not item.relationLoaded(name.split(".")[0]) for item in this):
                missing.append(relation)
        return missing

    def loadAggregate(this, relations: Any, column: str, function: str) -> "Collection[T]":
        """One query for every model: posts.loadSum('comments', 'votes') fills comments_sum_votes."""
        query = this._aggregateQuery(relations, column, function)
        if query is not None:
            this._fillAggregates(query.get(), relations, column, function)
        return this

    async def _loadAggregateAsync(this, relations: Any, column: str, function: str) -> "Collection[T]":
        query = this._aggregateQuery(relations, column, function)
        if query is not None:
            this._fillAggregates(await query._getAsync(), relations, column, function)
        return this

    async def _loadCountAsync(this, *relations: Any) -> "Collection[T]":
        for relation in relations:
            await this._loadAggregateAsync(relation, "*", "count")
        return this

    def _aggregateQuery(this, relations: Any, column: str, function: str) -> Any:
        modelClass = this._modelClass()
        if modelClass is None:
            return None
        keyName = modelClass().getKeyName()
        keys = [item.getKey() for item in this if item.getKey() is not None]
        if not keys:
            return None
        return modelClass.query().withoutGlobalScope("softDeletes").select(f"{modelClass.getTable()}.{keyName}") \
            .withAggregate(relations, column, function).whereIn(f"{modelClass.getTable()}.{keyName}", keys)

    def _fillAggregates(this, rows: Any, relations: Any, column: str, function: str) -> None:
        from venomorm.eloquent import _relationItems

        aliases = [alias for _, alias, _ in _relationItems(relations, column, function)]
        found = {row.getKey(): row for row in rows}
        for item in this:
            row = found.get(item.getKey())
            for alias in aliases:
                value = row.attributes.get(alias) if row is not None else None
                item.attributes[alias] = value
                item.original[alias] = value

    def loadCount(this, *relations: Any) -> "Collection[T]":
        for relation in relations:
            this.loadAggregate(relation, "*", "count")
        return this

    def loadSum(this, relations: Any, column: str) -> "Collection[T]":
        return this.loadAggregate(relations, column, "sum")

    def loadAvg(this, relations: Any, column: str) -> "Collection[T]":
        return this.loadAggregate(relations, column, "avg")

    def loadMin(this, relations: Any, column: str) -> "Collection[T]":
        return this.loadAggregate(relations, column, "min")

    def loadMax(this, relations: Any, column: str) -> "Collection[T]":
        return this.loadAggregate(relations, column, "max")

    def loadExists(this, *relations: Any) -> "Collection[T]":
        for relation in relations:
            this.loadAggregate(relation, "*", "exists")
        return this

    async def _loadSumAsync(this, relations: Any, column: str) -> "Collection[T]":
        return await this._loadAggregateAsync(relations, column, "sum")

    async def _loadAvgAsync(this, relations: Any, column: str) -> "Collection[T]":
        return await this._loadAggregateAsync(relations, column, "avg")

    async def _loadMinAsync(this, relations: Any, column: str) -> "Collection[T]":
        return await this._loadAggregateAsync(relations, column, "min")

    async def _loadMaxAsync(this, relations: Any, column: str) -> "Collection[T]":
        return await this._loadAggregateAsync(relations, column, "max")

    async def _loadExistsAsync(this, *relations: Any) -> "Collection[T]":
        for relation in relations:
            await this._loadAggregateAsync(relation, "*", "exists")
        return this

    def loadMorph(this, relation: str, relations: dict) -> "Collection[T]":
        """For a morphTo: load different relations per related type.
        activities.loadMorph('subject', {Post: ['author'], Video: ['channel']})"""
        for models, wanted in this._morphLoads(relation, relations):
            Collection(models).load(*wanted)
        return this

    async def _loadMorphAsync(this, relation: str, relations: dict) -> "Collection[T]":
        """loadMorph(), awaited. The morphTo itself is eager loaded first when some model has
        not loaded it, since async code cannot read it lazily."""
        await this._loadMissingAsync(relation)
        for models, wanted in this._morphLoads(relation, relations):
            await Collection(models)._loadAsync(*wanted)
        return this

    def _morphLoads(this, relation: str, relations: dict) -> list[tuple[list, list]]:
        """The related models of a morphTo grouped by class, each group with the relations to load on it."""
        groups: dict[Any, list] = {}
        for item in this:
            related = item.getAttribute(relation)
            if related is not None:
                groups.setdefault(type(related), []).append(related)
        loads = []
        for relatedClass, models in groups.items():
            wanted = relations.get(relatedClass) or relations.get(relatedClass.__name__)
            if wanted:
                loads.append((models, [wanted] if isinstance(wanted, str) else list(wanted)))
        return loads

    def modelKeys(this) -> list:
        return [item.getKey() for item in this]

    def find(this, key: Any, default: Any = None) -> Any:
        """The model with this primary key (or a model instance's key); a list of keys gives a collection."""
        if isinstance(key, (list, tuple, set, Collection)):
            wanted = {k.getKey() if hasattr(k, "getKey") else k for k in key}
            return Collection([item for item in this if item.getKey() in wanted])
        wanted = key.getKey() if hasattr(key, "getKey") else key
        for item in this:
            if item.getKey() == wanted:
                return item
        return default

    def fresh(this, *relations: Any) -> "Collection[T]":
        """The same models read again from the database, in the same order; deleted ones drop out."""
        query = this._freshQuery(relations)
        if query is None:
            return Collection([])
        return this._inThisOrder(query.get())

    async def _freshAsync(this, *relations: Any) -> "Collection[T]":
        query = this._freshQuery(relations)
        if query is None:
            return Collection([])
        return this._inThisOrder(await query._getAsync())

    def _freshQuery(this, relations: tuple) -> Any:
        modelClass = this._modelClass()
        if modelClass is None:
            return None
        keyName = modelClass().getKeyName()
        query = modelClass.query()
        if relations:
            query = query.with_(*relations)
        return query.whereIn(keyName, this.modelKeys())

    def _inThisOrder(this, models: Iterable[Any]) -> "Collection[T]":
        found = {model.getKey(): model for model in models}
        return Collection([found[item.getKey()] for item in this if item.getKey() in found])

    def toQuery(this) -> Any:
        """A query for exactly these models: users.toQuery().update({'status': 'Administrator'})."""
        modelClass = this._modelClass()
        if modelClass is None:
            raise ValueError("toQuery() needs a collection of models.")
        keyName = modelClass().getKeyName()
        return modelClass.query().whereIn(f"{modelClass.getTable()}.{keyName}", this.modelKeys())

    def except_(this, keys: Iterable[Any]) -> "Collection[T]":
        """Every model except those with these primary keys."""
        unwanted = {key.getKey() if hasattr(key, "getKey") else key for key in keys}
        return Collection([item for item in this if item.getKey() not in unwanted])

    def diff(this, items: Iterable[Any]) -> "Collection[T]":
        """Items not in `items`; models compare by key, everything else by value."""
        others = list(items)
        if this._modelClass() is not None:
            otherKeys = {item.getKey() for item in others}
            return Collection([item for item in this if item.getKey() not in otherKeys])
        return Collection([item for item in this if item not in others])

    def intersect(this, items: Iterable[Any]) -> "Collection[T]":
        others = list(items)
        if this._modelClass() is not None:
            otherKeys = {item.getKey() for item in others}
            return Collection([item for item in this if item.getKey() in otherKeys])
        return Collection([item for item in this if item in others])

    def makeHidden(this, *attributes: Any) -> "Collection[T]":
        for item in this:
            item.makeHidden(*attributes)
        return this

    def makeVisible(this, *attributes: Any) -> "Collection[T]":
        for item in this:
            item.makeVisible(*attributes)
        return this

    def appendAttributes(this, *attributes: Any) -> "Collection[T]":
        """Laravel's Eloquent Collection append(): add accessors to every model's serialised output.
        Named appendAttributes so list.append keeps its meaning."""
        for item in this:
            item.append(*attributes)
        return this

    def toDict(this) -> list | dict:
        def convert(item: Any) -> Any:
            if hasattr(item, "toDict"):
                return item.toDict()
            if isinstance(item, Collection):
                return item.toDict()
            return item

        if this._keys is not None:
            return {key: convert(item) for key, item in zip(this._keys, this)}
        return [convert(item) for item in this]

    def toArray(this) -> list | dict:
        return this.toDict()

    def toJson(this, **options: Any) -> str:
        return json.dumps(this.toDict(), default=_jsonDefault, **options)

    def __repr__(this) -> str:
        return f"Collection({this.toDict()!r})"
