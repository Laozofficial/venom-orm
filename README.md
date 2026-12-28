# VenomORM

> Install with `pip install venom-orm`, import with `from venomorm import Model`.

Eloquent for Python. The database layer of [Venom](https://github.com/Laozofficial/venom),
usable on its own.

```python
from venomorm import Model, HasMany, BelongsTo, Scope

class Post(Model):
    fillable = ['title', 'body', 'published']
    casts = {'published': 'bool'}

    author   = BelongsTo('User')
    comments = HasMany('Comment')
    published = Scope(lambda query: query.where('published', True))

posts = Post.published().with_('author').latest().take(10).get()
post = Post.findOrFail(1)
post.comments().create({'body': 'Nice one'})
Post.where('views', '>', 100).orderBy('created_at', 'desc').paginate(15)
```

Models are declarations: no `def`, no `this`, until you want an accessor or a custom
method. Relationships load lazily on attribute access and eagerly with `with_()`, which
runs one extra query per relationship, not one per row.

`post.comments` is the loaded collection. `post.comments()` is the relationship itself,
for `create`, `attach`, `sync`, `where` and friends, and it forgets the cached value so the
next `post.comments` is fresh. `post.relation('comments')` is the explicit spelling.

Every kind Laravel has, declared the same way:

```python
class Country(Model):
    posts = HasManyThrough('Post', 'User')            # countries -> users -> posts

class User(Model):
    profile    = HasOne('Profile')
    latestPost = HasOne('Post').latestOfMany()        # newest of many, picked in SQL
    avatar     = MorphOne('Image', 'imageable')

class Post(Model):
    comments = MorphMany('Comment', 'commentable')    # commentable_id + commentable_type
    tags     = MorphToMany('Tag', 'taggable')         # pivot table taggables

class Comment(Model):
    commentable = MorphTo()                           # a Post, a Video, whatever the type says

class Tag(Model):
    posts = MorphedByMany('Post', 'taggable')

Relation.morphMap({'post': 'Post', 'video': 'Video'})  # store short names in *_type columns
```

## Outside Venom

VenomORM does not need the framework. Configure a connection once and use models anywhere:
a Flask or FastAPI app, a Django project, a Celery worker or a script.

```python
from venomorm import DB

DB.configure({"default": "main", "connections": {"main": {"driver": "sqlite", "database": "app.sqlite"}}})
```

Each thread gets its own connection, so threaded servers are safe, and a dropped connection is
reopened on the next query. The `venomorm` command runs migrations, seeders and generators
without Venom, reading the same dictionary from a `database.py` (`config = {...}`) or from
`[tool.venomorm]` in `pyproject.toml`:

```shell
venomorm make:migration create_posts_table --create=posts
venomorm migrate
venomorm db:seed
```

The full guide, with Flask, FastAPI and Django examples:
[VenomORM outside Venom](https://venom.twelveai.app/docs/1.x/venomorm-standalone).

## Migrations

Declarative, the Venom default:

```python
from venomorm import Migration
from venomorm.schema import id, foreignId, string, text, boolean, timestamps, softDeletes

class CreatePostsTable(Migration):
    create = 'posts'
    columns = {
        'id':         id(),
        'user_id':    foreignId().constrained().cascadeOnDelete(),
        'title':      string(),
        'body':       text().nullable(),
        'published':  boolean().default(False),
        'timestamps': timestamps(),
        'deleted_at': softDeletes(),
    }
```

Or exactly as Laravel writes them:

```python
from venomorm import Migration, Schema

class AddSlugToPosts(Migration):
    def up(this):
        with Schema.table('posts') as table:
            table.string('slug', 100).nullable().after('title')

    def down(this):
        with Schema.table('posts') as table:
            table.dropColumn('slug')
```

`Migrator('database/migrations').run()`, `.rollback()`, `.reset()`, `.fresh()`, `.status()`
and `run(pretend=True)` do what `php artisan migrate` and friends do; inside a Venom app they are the
`migrate`, `migrate:rollback`, `migrate:fresh` and `migrate:status` commands.

## Connections

```python
from venomorm import DB

DB.configure({
    'default': 'sqlite',
    'connections': {
        'sqlite': {'driver': 'sqlite', 'database': 'database/database.sqlite'},
        'mysql':  {'driver': 'mysql', 'host': '127.0.0.1', 'database': 'app', 'username': 'root', 'password': ''},
        'pgsql':  {'driver': 'pgsql', 'host': '127.0.0.1', 'database': 'app', 'username': 'postgres', 'password': ''},
    },
})

DB.table('users').where('active', True).get()
DB.transaction(lambda: Post.create({...}))
DB.enableQueryLog(); DB.getQueryLog()
```

SQLite uses the standard library. For a server, install the extra that names it:

```
pip install venom-orm[mysql]      # also: venomorm[mariadb]
pip install venom-orm[pgsql]      # also: venomorm[postgres]
pip install venom-orm[all]
```

The test suite runs unchanged on all three; `tests/conftest.py` explains the
`VENOMORM_TEST_DRIVER` switch. The query and schema grammars are VenomORM's own, written
against the DB-API drivers directly, so what you see in `toSql()` is exactly what runs.

## What is inside

- `DB`: connections from a Laravel-shaped config dict, raw queries, transactions, a query log
- The query builder: `where`, `orWhere`, `whereIn`, `whereNull`, `whereBetween`, `whereHas`,
  joins, `orderBy`, `latest`, `groupBy`, `having`, `limit`, `offset`, aggregates, `exists`,
  `insert`, `insertGetId`, `update`, `delete`, `increment`, `paginate`, `toSql`
- Grammars for SQLite, MySQL and PostgreSQL
- `Model`: fillable and guarded, casts, timestamps, `find`, `findOrFail`, `create`, `save`,
  `update`, `delete`, `fresh`, soft deletes, accessors, scopes, `toDict`, `toJson`
- `Collection`: Laravel's collection methods over query results
- Relationships: `HasOne`, `HasMany`, `BelongsTo`, `BelongsToMany`, `HasOneThrough`,
  `HasManyThrough`, `MorphOne`, `MorphMany`, `MorphTo`, `MorphToMany`, `MorphedByMany`,
  `latestOfMany` / `oldestOfMany` / `ofMany`, and `Relation.morphMap()`
- Schema builder: `Schema.create`, `Schema.table`, `Blueprint` with Laravel's column types
- Migrations: declarative create-migrations, `up`/`down` alter-migrations, a runner with
  batches, rollback, status and fresh
- Seeders and factories: `Seeder` with `call()`, `Factory` with states, sequences,
  relationships (`has`, `for_`) and `fake()` (Faker when installed, a built-in generator otherwise)

## Inside a Venom app

VenomORM is Venom's default ORM, not a part of it: the framework never imports it, and an app
can use another ORM instead. Installed next to Venom, `venomorm.venom.DatabaseServiceProvider`
is discovered through the `venom.providers` entry point, the way Laravel discovers a package's
providers, and it:

- configures `DB` from `config/database.py`, with SQLite paths relative to the project
- makes model dates Carbon in the app timezone, with timestamps from `Carbon.now()`
- gives Venom's cache, sessions, queue, notifications and `exists`/`unique` rules their connection
- turns `ModelNotFound` into a 404, and fires every model event on Venom's `Event` dispatcher
- reads the page and URL for paginators from the current request
- runs `RefreshDatabase` (migrate fresh, then `DatabaseSeeder` when `seed = True`)
- adds `migrate`, `migrate:rollback`, `migrate:reset`, `migrate:refresh`, `migrate:fresh`,
  `migrate:status` and `db:seed` to the `venom` command, and `DB`, `Schema` and the models to
  `venom tinker`

An app that wants another ORM adds `dontDiscover = ['venomorm']` to `bootstrap/providers.py`.

## Design

VenomORM follows the Venom constitution:
[docs/design.md](https://github.com/Laozofficial/venom/blob/main/docs/design.md).
camelCase API, `this` not `self`, Laravel's names everywhere. Reserved words get a trailing
underscore: `with_()` (also `load()`), `exclude()` for `except()`.

## Development

```
git clone https://github.com/Laozofficial/venom-orm
cd venomorm
pip install -e ".[dev]"
pytest
```

MIT licensed, like Laravel.
