"""Finding a project's models, and describing one for `model:show`."""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from typing import Any

from venomorm.console.output import ConsoleError
from venomorm.console.project import ProjectSettings


def discoverModels(settings: ProjectSettings) -> list[type]:
    """Every Model subclass defined in the models package (or module), sorted by name."""
    from venomorm.model import Model

    if not settings.models:
        raise ConsoleError(
            "No models were found. Set models = \"myapp.models\" under [tool.venomorm] in pyproject.toml, "
            "or keep them in app/models.")
    settings.useProjectImports()
    try:
        root = importlib.import_module(settings.models)
    except ModuleNotFoundError as missing:
        raise ConsoleError(f"The models module [{settings.models}] could not be imported: {missing}") from missing
    modules = [root]
    for info in pkgutil.walk_packages(getattr(root, "__path__", []), prefix=f"{settings.models}."):
        modules.append(importlib.import_module(info.name))
    found: dict[str, type] = {}
    for module in modules:
        for value in vars(module).values():
            if (isinstance(value, type) and issubclass(value, Model) and value is not Model
                    and value.__module__.startswith(settings.models)):
                found[f"{value.__module__}.{value.__name__}"] = value
    return sorted(found.values(), key=lambda model: (model.__name__, model.__module__))


def findModel(settings: ProjectSettings, name: str) -> type:
    """`Post`, `app.models.Post` or `app.models.post.Post`."""
    models = discoverModels(settings)
    wanted = name.replace("\\", ".").replace("/", ".")
    exact = [model for model in models if wanted in (model.__name__, f"{model.__module__}.{model.__name__}",
                                                       f"{settings.models}.{model.__name__}")]
    if not exact:
        exact = [model for model in models if model.__name__.lower() == wanted.rsplit(".", 1)[-1].lower()]
    if not exact:
        known = ", ".join(model.__name__ for model in models) or "none"
        raise ConsoleError(f"Model [{name}] was not found in {settings.models}. Models found: {known}.")
    if len(exact) > 1:
        raise ConsoleError(f"[{name}] names several models: "
                           f"{', '.join(model.__module__ + '.' + model.__name__ for model in exact)}. Use the full name.")
    return exact[0]


def describeModel(model: type) -> dict[str, Any]:
    """What `model:show` prints: table, connection, attributes, relations and observers."""
    from venomorm.connection import DB

    connectionName = model.getConnectionName() or DB.getDefaultConnection()
    connection = DB.connection(model.getConnectionName())
    schema = connection.getSchemaBuilder()
    table = model.getTable()
    columns = schema.getColumns(table) if schema.hasTable(table) else []
    uniqueColumns: set[str] = set()
    if columns:
        for index in schema.getIndexes(table):
            if index["unique"] and len(index["columns"]) == 1:
                uniqueColumns.add(index["columns"][0])
    casts = dict(model.getCasts())
    fillable = list(getattr(model, "fillable", []) or [])
    guarded = list(getattr(model, "guarded", []) or [])
    hidden = list(getattr(model, "hidden", []) or [])
    appends = list(getattr(model, "appends", []) or [])
    attributes = []
    for column in columns:
        name = column["name"]
        attributes.append({
            "name": name,
            "type": column["type"],
            "increments": bool(column.get("auto_increment")),
            "nullable": bool(column["nullable"]),
            "default": column.get("default"),
            "unique": name in uniqueColumns,
            "fillable": isFillable(model, name, fillable, guarded),
            "hidden": name in hidden,
            "appended": False,
            "cast": castName(casts.get(name)),
        })
    for name in appends:
        attributes.append({"name": name, "type": None, "increments": False, "nullable": True, "default": None,
                           "unique": False, "fillable": False, "hidden": name in hidden, "appended": True,
                           "cast": "accessor"})
    return {
        "class": f"{model.__module__}.{model.__name__}",
        "database": connectionName,
        "driver": connection.driver,
        "table": table,
        "primaryKey": model.getKeyName(),
        "fillable": fillable,
        "guarded": guarded,
        "hidden": hidden,
        "casts": {key: castName(value) for key, value in casts.items()},
        "attributes": attributes,
        "relations": describeRelations(model),
        "observers": describeObservers(model),
    }


def isFillable(model: type, column: str, fillable: list[str], guarded: list[str]) -> bool:
    if fillable:
        return column in fillable
    if guarded == ["*"]:
        return False
    return column not in guarded


def castName(cast: Any) -> str | None:
    if cast is None:
        return None
    if isinstance(cast, str):
        return cast
    return getattr(cast, "__name__", None) or type(cast).__name__


def describeRelations(model: type) -> list[dict[str, Any]]:
    """The relationships a model declares. Each is built on an unsaved instance; one that cannot be
    built without a row is still listed, with its type unknown."""
    from venomorm.relations import Relation

    relations = []
    seen: set[str] = set()
    for name in sorted(getattr(model, "_relationDeclarations", {}) or {}):
        seen.add(name)
        try:
            relation = model._relationFor(name)
        except Exception:  # noqa: BLE001  (a relation that needs a saved row to build)
            relation = None
        relations.append(relationEntry(name, relation))
    # Methods the declaration scan missed: only those that start a relationship are called
    from venomorm.model import _RELATIONSHIP_BUILDERS

    instance = None
    candidates: dict[str, Any] = {}
    for klass in reversed(model.__mro__):
        if klass is object or klass.__module__.startswith("venomorm."):
            continue
        candidates.update({name: value for name, value in vars(klass).items() if inspect.isfunction(value)})
    for name, function in sorted(candidates.items()):
        if name in seen or name.startswith("_"):
            continue
        seen.add(name)
        if not _RELATIONSHIP_BUILDERS & set(function.__code__.co_names):
            continue
        try:
            instance = instance or model()
            result = function(instance)
        except Exception:  # noqa: BLE001  (a method that needs arguments or a saved row)
            continue
        if isinstance(result, Relation):
            relations.append(relationEntry(name, result))
    return relations


def relationEntry(name: str, relation: Any) -> dict[str, Any]:
    if relation is None:
        return {"name": name, "type": "Relation", "related": None}
    related = getattr(relation, "relatedClass", None)
    relationType = type(relation).__name__
    if relationType.endswith("Relation"):
        relationType = relationType[: -len("Relation")]
    return {"name": name, "type": relationType,
            "related": f"{related.__module__}.{related.__name__}" if isinstance(related, type) else None}


def describeObservers(model: type) -> list[dict[str, Any]]:
    observers = []
    for event, callbacks in sorted((getattr(model, "_listeners", {}) or {}).items()):
        names = []
        for callback in callbacks:
            owner = getattr(callback, "__self__", None)
            if owner is not None:
                names.append(f"{type(owner).__module__}.{type(owner).__name__}.{callback.__name__}")
            else:
                names.append(getattr(callback, "__qualname__", repr(callback)))
        observers.append({"event": event, "observer": names})
    return observers
