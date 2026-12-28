# Changelog

Every release of venomorm is listed here, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow
[Semantic Versioning](https://semver.org/). Releases live on the branch of their line
(`0.x`, `1.x`) and each one is tagged, so any version can be installed,
read and patched:

    pip install "venom-orm==0.0.2"   # imported as venomorm
    git checkout v0.0.1

## [Unreleased]

## [1.0.0] - 2026-12-28

The first stable release. Everything documented keeps working in every 1.x release; the
[API stability page](https://venom.twelveai.app/docs/1.x/stability) says exactly what that covers.

### Added

- `serializeDate()` on a model decides how its dates are serialized.
- `select()` on a collection picks fields from every item.

### Changed

- **Breaking.** A model that declares neither `fillable` nor `guarded` refuses `create`, `update` and `fill` with
  `MassAssignmentException`. With a `guarded` list, keys that are not columns are left out.
- **Breaking.** Date and time attributes are serialized as UTC, `2026-05-01T12:00:00.000000Z`.
- **Breaking.** A collection made from a dict keeps its keys through `map`, `filter`, `sortBy`, `take` and the like, and
  `only` picks keys from it.
- **Breaking.** `pluck` applies casts, a `json` cast stores a string as a JSON string, and `firstOrFail()` on a query
  without a model raises `RecordsNotFoundException`.
- Casts are taken from the column types for every model, also one that declares `fillable`.
- The Venom packages it asks for are the 1.x ones.
- Tested on Python 3.11 to 3.15.

### Fixed

- A date with a timezone is converted to the app's timezone when it is stored.
- `merge`, `concat`, `push` and `prepend` on a collection made from a dict.
- A `union` works on SQLite.
- `replicate()` copies what the row stores, so an `encrypted` value is not encrypted a second time.

## [0.0.14] - 2026-12-22

### Fixed

- `.primary()` on a column makes it the primary key: `table.string('id').primary()`. It was ignored on every column
  that does not count up, so the table had no key and accepted two rows with the same id. Tables made before this stay
  without a key until a migration adds it. Remove duplicate rows first, or the database refuses the key:

      with Schema.table('sessions') as table:
          table.primary('id')

## [0.0.13] - 2026-12-22

### Security

- Operators are checked against the list the query builder knows before they are written into
  the SQL. `where()`, `having()`, `whereColumn()`, the date wheres and join conditions passed an
  operator through as written when a value was given, so `where('price', request.input('op'), 5)`
  could carry SQL. An unknown operator now raises `QueryException`.

## [0.0.12] - 2026-12-20

### Changed

- Async works the way AdonisJS does it: one name for each call. Inside async code you await the call you already know, `await User.find(1)`, `await Post.where("published", True).paginate(15)`, `await user.save()`; everywhere else the same call runs sync, `User.find(1)`, as it always has. The `...Async` names from 0.0.11 (`findAsync`, `paginateAsync`, `saveAsync` and the rest) are gone: drop the `Async` and keep the `await`.
- "Inside async code" means an event loop runs in this thread. Sync code on a worker thread (where Venom and Starlette run sync handlers) gets plain results even while the app serves async requests. `with syncCode():` from `venomorm.awaitable` asks for plain results on the loop's thread, for framework code that must answer right away.
- A model or builder subclass that overrides a sync method only (`def save(this)`) keeps working in async code: awaiting it runs the override on a worker thread.

### Added

- `MissingAwait`. Forgetting the await in async code is an error, never a silent bug: using what came back (`user.name`, `if user:`, `for post in posts`) raises it, naming the call (`User.first() was called in async code without await`), and a call whose result is dropped (`User.where(...).delete()` with no await) raises it at the next await in the same task. `missedAwaits()` and `raiseMissedAwaits()` let a framework check at the end of a request.
- Async versions of the calls 0.0.11 left out, under their plain names: the quiet writes (`updateQuietly`, `touchQuietly`...), `loadAggregate`, `loadSum`, `loadAvg`, `loadMin`, `loadMax`, `loadExists`, `resolveRouteBinding`, `Model.withoutTouching`, collection `loadMorph` and `fresh`, builder `explain`, `implode`, `chunkByIdDesc`, `orderedChunkById`, `insertOrIgnoreUsing`, `updateFrom`, `DB.unprepared`, `syncWithPivotValues`, and `DatabaseNotification.markAsRead` / `markAsUnread`.
- `DB.affectingStatement(sql, bindings)`, the number of rows a statement changed.

### Fixed

- Saving through a morphOne or morphMany relation in async code sets the `*_type` column, as the sync save does. It used to set only the id.

## [0.0.11] - 2026-12-20

### Added

- Async queries. Every method that runs SQL has an `Async` version: `getAsync`, `firstAsync`, `findAsync`, `countAsync` and the other aggregates, `paginateAsync`, `chunkAsync`, `lazyAsync`, `insertAsync`, `updateAsync`, `deleteAsync`, `upsertAsync`, `Model.createAsync`, `model.saveAsync()`, `refreshAsync`, `loadAsync`, relation reads and writes (`attachAsync`, `syncAsync`...), raw `DB.selectAsync` and the rest, and `DB.transactionAsync` (a callback or `async with`). Queries are compiled exactly as the sync ones are; only running them is async.
- Drivers through new extras: `async-sqlite` (aiosqlite), `async-pgsql` (asyncpg), `async-mysql` and `async-mariadb` (aiomysql), and `async` for all three. SQL Server runs its async queries on a worker thread. Drivers are imported on the first async query only.
- A pool per connection, sized by the connection's `pool` setting or Venom's `config('async.pool')`; `DB.disconnectAsync()` closes it.
- Async model events and observers are awaited by the async save path.
- `LazyLoadingInAsyncCode`: reading a relationship that is not loaded, on a model fetched by an async query while an event loop runs, raises it instead of blocking. Eager load or `await model.loadAsync(...)`.
- `AsyncNotInstalled` when a driver is missing, naming the package and `venom install:async`.

## [0.0.10] - 2026-12-12

### Added

- Typed query chains. The builder, the relations, the paginators and `Collection` are generic in the model, and the package ships `py.typed`: `User.where(...).first()` is `User | None`, `.get()` is `Collection[User]`, `findOrFail` is `User`, `paginate()` is `LengthAwarePaginator[User]`, and `user.posts().where(...).first()` is `Post | None`. Nothing changes at runtime.
- A model boots its mixins: `boot{MixinName}` is called on each mixin when the model boots, as Laravel boots a trait. Venom's model broadcasting is built on it.

### Fixed

- A model with a loaded relationship can be pickled, so it can be handed to a queued job.

## [0.0.9] - 2026-12-12

### Changed

- Reading an attribute of a model is faster. The model's casts are no longer worked out again on every read, and a date is parsed once per stored value instead of on every read: a template that prints `created_at` for twenty rows parses twenty dates, not forty or more.
- Reading rows is faster. The `onRetrieved` hook is looked for on the model's classes, so a model without one no longer goes through the attribute and column lookup once for every row.
- Dates stored as `Y-m-d H:i:s` are read without the slower search through other layouts.

## [0.0.8] - 2026-12-12

### Added

- Read and write connections. A connection with `read` and `write` in its configuration sends `select` statements to the read side and every other statement to the write side. Each side holds only what differs (usually `host`, which may be a list to pick from at random). Reads inside a transaction, queries with `lockForUpdate()` or `sharedLock()`, `useWritePdo()` on the query builder and `Model.onWriteConnection()` use the write side. With `sticky`, a request that has written reads from the write side until it ends.
- `Connection.selectFromWriteConnection()`, `recordsHaveBeenModified()`, `hasModifiedRecords()` and `forgetRecordModificationState()`. `select`, `selectOne`, `scalar` and `cursor` accept `useReadPdo=False`.
- SQL Server: the `sqlsrv` driver (also `sqlserver` and `mssql`), through pymssql. The query builder writes `top` and `offset ... fetch next`, lock hints, `MERGE` for `upsert()`, `output inserted.id` for new ids, and SQL Server's JSON functions. The schema builder creates and alters tables and reads tables, columns, indexes and foreign keys back. Install the driver with `pip install "venom-orm[sqlsrv]"`.

### Changed

- Transaction statements come from the grammar (`beginStatement`, `savepointStatement()` and so on), so a database can word them its own way.

## [0.0.7] - 2026-12-11

### Added

- `Factory.useNamespace('db.factories')` and `Factory.useModelNamespace('src.models')` say where factories and models live, as Laravel's `Factory::useNamespace()`. `Factory.guessFactoryNamesUsing(callback)` and `Factory.guessModelNamesUsing(callback)` replace the guessing entirely. A missing factory's error names the folder that was searched.
- In a Venom app, the ORM reads `[tool.venom.paths]` for its migrations, schema dump, seeders, factories and models, so `migrate`, `db:seed`, `RefreshDatabase`, `model:types` and `Model.factory()` follow a moved folder. With a framework older than 0.0.14 every folder stays at its default.

## [0.0.6] - 2026-12-10

VenomORM stands on its own: everything below works in Flask, FastAPI, Django or a script, and the
new `venomorm` command runs migrations, seeders and generators without Venom.

### Added

- The `venomorm` command: `migrate` and every `migrate:*` command, `db:seed`, `db:wipe`, `db:show`, `db:table`, `make:migration`, `make:model`, `make:seeder`, `make:factory`, `model:show`, `model:prune`, `model:types` and `schema:dump`. It reads the connection configuration from `--config module:attribute`, `VENOMORM_CONFIG`, `[tool.venomorm]` in pyproject.toml or a `database.py`.
- Connections: one connection per thread (in-memory SQLite shared), reconnect after a lost connection outside a transaction, `DB.listen` with `QueryExecuted`, `DB.afterCommit`, `DB.disconnect`, `DB.reconnect`, `Connection.cursor`. SQLite `busy_timeout` (default 5000 ms), `journal_mode` and `synchronous`; MySQL `unix_socket` and `options`; PostgreSQL `sslmode`, `search_path` and `options`.
- Strict mode: `Model.preventLazyLoading()`, `preventAccessingMissingAttributes()`, `shouldBeStrict()` and their violation handlers.
- Global scopes: `GlobalScope` classes, `addGlobalScope`, the `booted` hook, `withoutGlobalScope`, `withoutGlobalScopes`, `withoutGlobalScopesExcept`. Scopes also apply to `lazyById`, `cursor`, `sole` and the other forwarded query methods.
- Events: `trashed` (registered with `softDeleted`) and `replicating`; `withoutEvents`; `saveQuietly`, `deleteQuietly` and the other quiet methods; `afterCommit` observers; `touches` with `withoutTouching`.
- `Prunable` and `MassPrunable`.
- `HasUuids` (ordered UUIDv7), `HasVersion4Uuids` and `HasUlids`.
- Casts: Enum classes, `CastsAttributes` and `CastsInboundAttributes` classes, `Castable`, `AsArrayObject`, `AsCollection`, `AsEnumCollection`, `AsEnumArrayObject`, `encrypted` casts, the `hashed` cast (`Pbkdf2Hasher` when no hasher is set), `withCasts` and `mergeCasts`.
- Relationships: `has()` with dotted names, `whereRelation`, `whereDoesntHaveRelation`, `withWhereHas`, `whereBelongsTo`, `whereAttachedTo`, the morph queries (`whereHasMorph`, `whereMorphRelation`, `whereMorphedTo` and their forms), `withCount`, `withSum`, `withAvg`, `withMin`, `withMax`, `withExists`, `withAggregate`, `loadAggregate` and its forms. Constraints chained on a relationship declaration apply to every query it builds. `limit()` and `offset()` inside an eager load count per parent.
- Pivots: `using()` pivot classes (a Model pivot gets its casts and events), `as_()`, `wherePivotIn`, `wherePivotNotIn`, `wherePivotNull`, `wherePivotNotNull`, `wherePivotBetween` and their `or` forms, `orderByPivot`, `withPivotValue`, `syncWithPivotValues`.
- Model collections: `load`, `loadMissing`, `loadMorph`, `loadCount` and the other aggregates, `modelKeys`, `find`, `fresh`, `toQuery`, `except_`, `diff`, `intersect`, `makeHidden`, `makeVisible`, `appendAttributes`. Models gain `append`, `setAppends` and `getAppends`.
- The query builder: JSON paths and `whereJsonContains`, `whereJsonContainsKey`, `whereJsonLength`; date conditions and `wherePast`, `whereFuture`, `whereToday` and their family; `whereFullText`, `whereLike`, `whereAny`, `whereAll`, `whereNone`, `whereNot`, `whereBetweenColumns`, `whereValueBetween`; `selectSub`, `fromSub`, `joinSub`, lateral joins, `insertUsing`, `updateFrom`; `sole`, `soleValue`, `implode`, `incrementEach`, `decrementEach`, `explain`, `toRawSql`, `inRandomOrder`, `lockWith`, `beforeQuery`.
- Streaming: `chunkById`, `chunkByIdDesc`, `eachById`, `lazy`, `lazyById`, `lazyByIdDesc` and `cursor` return a `LazyCollection`. `cursorPaginate` with `CursorPaginator`; a model query with no order is ordered by its key.
- Schema: timezone columns, `ulid`, `ulidMorphs`, `uuidMorphs`, `geometry`, `geography`, `storedAs`, `virtualAs`, `invisible`, `charset`, `collation`, `startingValue`, `fullText`, `spatialIndex`, `renameIndex`, and introspection (`getTables`, `getViews`, `getIndexes`, `getForeignKeys`, `hasIndex`, `whenTableHasColumn`). `schema:dump` and loading the dump on `migrate`.
- Seeders: `callWith`, `callOnce`, `callSilent` parameters and `WithoutModelEvents`.

### Changed

- On SQLite, `change()`, `dropForeign`, `dropPrimary`, adding a foreign or primary key and dropping an indexed column now rebuild the table instead of raising or being skipped. Rows, indexes, triggers and views are kept.
- Inside Venom, the encrypted casts use the app's `Crypt` and the hashed cast the app's `Hash`, and `Model.withoutEvents()` also keeps events away from the app's dispatcher.

## [0.0.5] - 2026-12-10

### Added

- Under `venom serve`, model types follow your models: when the server starts or reloads after a file in `app/Models` changed, the stubs in `.venom/types` are written again. Only in a project that already ran `venom model:types`, and only under the reloading development server.

## [0.0.4] - 2026-12-10

### Added

- `venom model:types` writes type stubs for the app's models into a hidden `.venom/types` folder. An editor then knows each model's columns (typed from the table and the casts), its relationships (`post.author` is a User, `post.comments` a collection of Comments), and that `Post.find()` returns a Post. A name that is neither a column nor a relationship, such as `post.author_id`, is flagged. It is opt-in: nothing is written until the command runs, and Python never reads the stubs.
- The command points pyright and Pylance at the folder (`[tool.pyright] stubPath` in pyproject.toml) and keeps the folder out of git. `venom migrate` refreshes the stubs, but only in an app that already uses them.
- `Schema.getColumns(table)` lists each column with its type and whether it takes NULL.
- `Collection` is generic: `Collection[Post]` in a type hint. `RelatedCollection` is what a to-many relationship reads as, and is now public.

## [0.0.2] - 2026-12-09

### Added

- A model that sets neither `fillable` nor `guarded` takes its columns from its table, as the migration built it. Every column except the primary key and the timestamps can be mass assigned, and keys that are not columns (`_token`, `_method`, a typo) are left out.
- Such a model also gets casts from its column types: boolean, date, datetime, timestamp and json columns come back typed. Casts written on the model win.
- `Model.columns()` and `Model.columnTypes()` list the table's columns, read once and read again after any schema change.
- `SchemaBuilder.getColumnTypes(table)`.

### Changed

- Reading a column the instance has not loaded returns `None` instead of raising.

## [0.0.1] - 2026-12-09

The first release. The ORM.

[Unreleased]: https://github.com/Laozofficial/venom-orm/compare/v0.0.6...0.x
[0.0.6]: https://github.com/Laozofficial/venom-orm/compare/v0.0.5...v0.0.6
[0.0.5]: https://github.com/Laozofficial/venom-orm/compare/v0.0.4...v0.0.5
[0.0.4]: https://github.com/Laozofficial/venom-orm/compare/v0.0.2...v0.0.4
[0.0.2]: https://github.com/Laozofficial/venom-orm/compare/v0.0.1...v0.0.2
[0.0.1]: https://github.com/Laozofficial/venom-orm/releases/tag/v0.0.1
