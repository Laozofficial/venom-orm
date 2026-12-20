"""VenomORM inside a Venom app: the bridge, as illuminate/database's DatabaseServiceProvider is
Laravel's. Venom's core knows nothing about VenomORM; this provider tells it where the database is.

Installing venomorm next to venom is enough: the provider is discovered through the
venom.providers entry point, the way Laravel discovers a package's providers. To use another ORM,
leave venomorm out (or list it in dontDiscover in bootstrap/providers.py) and register your own.

What it wires up:
    config/database.py          becomes DB.configure(...), with relative SQLite paths inside the project
    model dates                 come back as Carbon in the app timezone, and timestamps follow Carbon.now()
    Database.connection()       the cache, session, queue, notification and exists/unique rules use it
    NotFound                    Post.findOrFail(7) in a controller answers 404
    model events                every VenomORM model event also reaches Event as eloquent.<event>: <Model>
    pagination                  paginators read ?page= and the URL from the current request
    RefreshDatabase             migrate:fresh on the test database, then DatabaseSeeder when seed = True
    notifications()             Notifiable models read the notifications table through DatabaseNotification
    venom tinker              DB, Schema, Model and the rest are already imported
"""

from __future__ import annotations

import datetime
import importlib
import os
import sys
from pathlib import Path
from typing import Any

from venomorm.casts import useDateClass, useEncrypter, useHasher, useNow
from venomorm.connection import DB
from venomorm.exceptions import ModelNotFound
from venomorm.factories import forgetFakers
from venomorm.migrations import Migrator
from venomorm.model import Model
from venomorm.pagination import Paginator
from venomorm.awaitable import awaitable


@awaitable
class DatabaseNotification(Model):
    """A row of the notifications table: $user->notifications in Laravel."""

    table = "notifications"
    keyType = "string"
    incrementing = False
    guarded: list[str] = []
    casts = {"data": "json", "read_at": "datetime"}

    def markAsRead(this) -> None:
        if this.getAttribute("read_at") is None:
            this.forceFill({"read_at": datetime.datetime.now()}).save()

    def markAsUnread(this) -> None:
        if this.getAttribute("read_at") is not None:
            this.forceFill({"read_at": None}).save()

    async def _markAsReadAsync(this) -> None:
        if this.getAttribute("read_at") is None:
            await this.forceFill({"read_at": datetime.datetime.now()})._saveAsync()

    async def _markAsUnreadAsync(this) -> None:
        if this.getAttribute("read_at") is not None:
            await this.forceFill({"read_at": None})._saveAsync()

    def read(this) -> bool:
        return this.getAttribute("read_at") is not None

    def unread(this) -> bool:
        return this.getAttribute("read_at") is None


class VenomormRefresher:
    """RefreshDatabase's work: every table dropped, every migration run, DatabaseSeeder if asked."""

    def refresh(this, app: Any, seed: bool) -> None:
        from venomorm.venom.paths import folderFor, moduleFor

        Migrator(folderFor("migrations", app.basePath), output=lambda *_messages: None).fresh()
        if seed:
            # In this process, on this connection: an in-memory database lives only here
            seeders = importlib.import_module(moduleFor("seeders", app.basePath) + ".DatabaseSeeder")
            seeders.DatabaseSeeder()()


@awaitable
def trackMissedAwaits() -> None:
    """A query made without await in an async action fails that request, as Venom's own calls do."""
    try:
        from venom.support.awaitable import trackAlso
    except ImportError:  # an older Venom: its checks only cover its own calls
        return
    from venomorm import awaitable as ormAwaitable

    trackAlso(ormAwaitable.freshMissedAwaits, ormAwaitable.raiseMissedAwaits)


class DatabaseServiceProvider:
    def __init__(this, app: Any) -> None:
        this.app = app

    def register(this) -> None:
        from venom.database import Database
        from venom.http.exceptions import NotFound
        from venom.notifications import useDatabaseNotificationModel

        this.configureConnections()
        this.useAppFolders()
        this.useCarbonDates()
        this.useAppEncrypterAndHasher()
        Database.resolveConnectionsUsing(lambda name=None: DB.connection(name))
        Database.refreshUsing(VenomormRefresher())
        NotFound.register(ModelNotFound)
        useDatabaseNotificationModel(DatabaseNotification)
        bridgeModelEvents()
        connectPaginators()
        trackMissedAwaits()
        # A new app gets a new fake(), as Laravel's does: unique() starts over for every test
        forgetFakers()

    def boot(this) -> None:
        this.refreshModelTypesForTheDevelopmentServer()

    def useAppFolders(this) -> None:
        """Model.factory() and factories without `model` look where [tool.venom.paths] says."""
        from venomorm.factories import Factory
        from venomorm.venom.paths import moduleFor

        Factory.useNamespace(moduleFor("factories", this.app.basePath))
        Factory.useModelNamespace(moduleFor("models", this.app.basePath))

    def refreshModelTypesForTheDevelopmentServer(this) -> None:
        """Under `venom serve`, which sets VENOM_DEV_SERVER and boots again after every reload: when a
        model changed since `venom model:types` last ran, its stubs are written again. Never anywhere
        else, and never in a project that does not use model types."""
        if os.environ.get("VENOM_DEV_SERVER") != "1":
            return
        from venomorm.venom.modeltypes import refreshStaleModelTypes

        try:
            if refreshStaleModelTypes(Path(this.app.basePath)):
                print("Model types refreshed: a model changed.", file=sys.stderr)
        except Exception as problem:  # noqa: BLE001  (stale stubs must never stop the server)
            print(f"Model types were not refreshed: {problem}", file=sys.stderr)

    def tinkerNames(this) -> dict[str, Any]:
        """What `venom tinker` has imported already: DB, Schema, Model, the relations, factories."""
        import venomorm

        return {name: getattr(venomorm, name) for name in venomorm.__all__ if not name.startswith("_")}

    def configureConnections(this) -> None:
        """config/database.py in, DB.connection() out. A relative SQLite path is inside the project."""
        from venom.support.config import config
        from venom.support.env import env

        settings = config("database")
        if not isinstance(settings, dict) or not settings.get("connections"):
            # No config/database.py: SQLite, still steered by DB_DATABASE like the published config
            settings = {"default": "sqlite", "connections": {"sqlite": {
                "driver": "sqlite", "database": env("DB_DATABASE", "database/database.sqlite")}}}
        connections = {}
        for name, options in settings["connections"].items():
            options = dict(options)
            if options.get("driver") == "sqlite":
                database = str(options.get("database", "database/database.sqlite"))
                if database != ":memory:" and not Path(database).is_absolute():
                    options["database"] = str(this.app.path(database))
            connections[name] = options
        DB.purge()
        DB.configure({**settings, "connections": connections})

    def useAppEncrypterAndHasher(this) -> None:
        """The encrypted casts use the app's Crypt (APP_KEY) and the hashed cast its Hash, both
        resolved when a value is cast, so a key set after boot is still the one used."""
        useEncrypter(_AppEncrypter())
        useHasher(_AppHasher())

    def useCarbonDates(this) -> None:
        """Model dates are Carbon in the app timezone, as in Laravel: $post->created_at->diffForHumans().
        Timestamps come from Carbon.now(), so Carbon.setTestNow() freezes them too."""
        from venom.support.carbon import Carbon, fromStorage

        useDateClass(fromStorage)
        useNow(Carbon.now)


_modelEventsBridged = False


def bridgeModelEvents() -> None:
    """VenomORM fires its own model events; every one also reaches Venom's dispatcher as
    `eloquent.<event>: <module>.<Model>` and, when the model lists `dispatchesEvents`, as that class."""
    global _modelEventsBridged
    if _modelEventsBridged:
        return
    from venom.events import Event

    original = Model._fireEvent
    originalAsync = Model._fireEventAsync

    def fireEvent(this: Any, eventKind: str) -> Any:
        from venomorm.model import _eventsMuted

        if _eventsMuted.get():
            return True   # Model.withoutEvents() mutes the app's dispatcher too
        result = original(this, eventKind)
        if result is False:
            return False
        return dispatchToApp(this, eventKind, result)

    async def _fireEventAsync(this: Any, eventKind: str) -> Any:
        """The async save path reaches the app's dispatcher too, after the model's own listeners."""
        from venomorm.model import _eventsMuted

        if _eventsMuted.get():
            return True
        result = await originalAsync(this, eventKind)
        if result is False:
            return False
        return dispatchToApp(this, eventKind, result)

    def dispatchToApp(this: Any, eventKind: str, result: Any) -> Any:
        modelClass = type(this)
        # Read from the class dictionaries: an unknown attribute on a model class starts a query
        declared = next((base.__dict__["dispatchesEvents"] for base in modelClass.__mro__ if "dispatchesEvents" in base.__dict__), None)
        mapped = (declared or {}).get(eventKind)
        if mapped is not None:
            if Event.until(mapped(this)) is False:
                return False
        if Event.until(f"eloquent.{eventKind}: {modelClass.__module__}.{modelClass.__name__}", this) is False:
            return False
        return result

    Model._fireEvent = fireEvent
    Model._fireEventAsync = _fireEventAsync
    _modelEventsBridged = True


class _AppEncrypter:
    def encryptString(this, value: str) -> str:
        from venom.encryption import Crypt

        return Crypt.encryptString(value)

    def decryptString(this, payload: str) -> str:
        from venom.encryption import Crypt

        return Crypt.decryptString(payload)


class _AppHasher:
    def make(this, value: str) -> str:
        from venom_auth.hashing import Hash

        return Hash.make(value)

    def isHashed(this, value: str) -> bool:
        from venom_auth.hashing import Hash

        return Hash.isHashed(value)


def connectPaginators() -> None:
    """Paginators read the page, path and query string of the request being handled."""
    from venom.http.resources import currentPage, currentPath, currentQueryString

    Paginator.currentPageResolver(currentPage)
    Paginator.currentPathResolver(currentPath)
    Paginator.queryStringResolver(currentQueryString)


__all__ = ["DatabaseNotification", "DatabaseServiceProvider", "VenomormRefresher", "bridgeModelEvents",
           "connectPaginators"]
