"""make:migration, make:model, make:seeder and make:factory for the standalone `venomorm` command.

A Venom app has its own generators (venom make:model and friends); these write the same files
without anything from Venom, so a Flask, Django or FastAPI project can use them.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from venomorm.console.output import ConsoleError
from venomorm.console.project import ProjectSettings

MIGRATION_CREATE = '''from venomorm import Migration, Schema


class {className}(Migration):
    def up(this):
        with Schema.create('{table}') as table:
            table.id()
            table.timestamps()

    def down(this):
        Schema.dropIfExists('{table}')
'''

MIGRATION_UPDATE = '''from venomorm import Migration, Schema


class {className}(Migration):
    def up(this):
        with Schema.table('{table}') as table:
            pass

    def down(this):
        with Schema.table('{table}') as table:
            pass
'''

MIGRATION_BLANK = '''from venomorm import Migration, Schema


class {className}(Migration):
    def up(this):
        pass

    def down(this):
        pass
'''

MODEL = '''from venomorm import HasFactory, Model


class {className}(HasFactory, Model):
    # The table name comes from the class ({table}). Override it with: table = '{table}'

    # Mass assignment, as in Laravel: a model takes no values from create() or update() until it
    # says which columns a request may fill. guarded lists the ones it may not, instead.
    fillable = []
    # guarded = ['is_admin']

    # Casts written here win over the ones read from the column types.
    casts = {{}}

    # Relationships are methods, as in Laravel:
    #
    # def user(this):
    #     return this.belongsTo('User')
    #
    # def comments(this):
    #     return this.hasMany('Comment')
'''

SEEDER = '''from venomorm import Seeder


class {className}(Seeder):
    def run(this):
        """Run the database seeds."""
        pass
'''

FACTORY = '''from venomorm import Factory{modelImport}


class {className}(Factory):
    """Builds {model} records for seeders and tests: {model}.factory().count(5).create()."""

    model = {modelReference}

    def definition(this) -> dict:
        # One value per column, usually fake data: add `from venomorm import fake`, then
        #     'title': fake().sentence(),
        return {{}}
'''


def studly(value: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in re.split(r"[_\-\s]+", value) if part)


def snake(value: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", value).lower()


def pluralTable(className: str) -> str:
    from venomorm.support import plural

    return plural(snake(className))


def validClassName(name: str, kind: str) -> str:
    name = name.strip().replace("/", ".").replace("\\", ".").rsplit(".", 1)[-1]
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        raise ConsoleError(f"\"{name}\" is not a valid {kind} name. Use a class name like Post.")
    return name[:1].upper() + name[1:]


def writeNew(settings: ProjectSettings, io: Any, path: Path, content: str, kind: str) -> Path:
    if path.exists():
        raise ConsoleError(f"{kind} [{settings.relative(path)}] already exists.")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    io.info(f"{kind} [{settings.relative(path)}] created successfully.")
    return path


def makeMigration(settings: ProjectSettings, io: Any, name: str, create: str | None = None, table: str | None = None,
                  path: str | None = None) -> Path:
    """create_flights_table creates flights; add_gate_to_flights changes flights; --create and --table say so."""
    name = name.strip().lower().replace("-", "_")
    if not re.match(r"^[a-z_][a-z0-9_]*$", name):
        raise ConsoleError(f"\"{name}\" is not a valid migration name. Use snake_case, like add_slug_to_posts_table.")
    if not create and not table:
        match = re.match(r"^create_(\w+?)_table$", name) or re.match(r"^create_(\w+)$", name)
        if match:
            create = match.group(1)
        else:
            match = re.search(r"_(?:to|from|in|on)_(\w+?)_table$", name) or re.search(r"_(?:to|from|in|on)_(\w+)$", name)
            if match:
                table = match.group(1)
    if create:
        template, tableName = MIGRATION_CREATE, create
    elif table:
        template, tableName = MIGRATION_UPDATE, table
    else:
        template, tableName = MIGRATION_BLANK, ""
    folder = settings.resolvePath(path) if path else settings.migrations[0]
    folder.mkdir(parents=True, exist_ok=True)
    for existing in folder.glob(f"*_{name}.py"):
        raise ConsoleError(f"A migration named {name} already exists: {existing.name}")
    moment = datetime.now()
    stamp = moment.strftime("%Y_%m_%d_%H%M%S")
    while any(folder.glob(f"{stamp}_*.py")):
        # Two migrations made in the same second still run in the order they were made
        moment += timedelta(seconds=1)
        stamp = moment.strftime("%Y_%m_%d_%H%M%S")
    return writeNew(settings, io, folder / f"{stamp}_{name}.py",
                    template.format(className=studly(name), table=tableName), "Migration")


def modelsTarget(settings: ProjectSettings) -> tuple[str, Path]:
    """The models package and where it lives: a folder (one file per model) or a single models.py."""
    dotted = settings.models or "app.models"
    base = settings.root / Path(*dotted.split("."))
    if base.with_suffix(".py").is_file():
        return dotted, base.with_suffix(".py")
    return dotted, base


def makeModel(settings: ProjectSettings, io: Any, name: str, migration: bool = False, factory: bool = False,
              seeder: bool = False) -> Path:
    className = validClassName(name, "model")
    table = pluralTable(className)
    dotted, target = modelsTarget(settings)
    content = MODEL.format(className=className, table=table)
    if target.suffix == ".py":
        text = target.read_text(encoding="utf-8")
        if re.search(rf"^class {className}\b", text, flags=re.MULTILINE):
            raise ConsoleError(f"Model [{className}] already exists in {settings.relative(target)}.")
        body = content.split("\n\n\n", 1)[1]
        imports = "from venomorm import HasFactory, Model\n"
        prefix = "" if "HasFactory" in text and "Model" in text else imports
        target.write_text(prefix + text.rstrip("\n") + "\n\n\n" + body, encoding="utf-8", newline="\n")
        io.info(f"Model [{settings.relative(target)}:{className}] created successfully.")
        path = target
    else:
        path = writeNew(settings, io, target / f"{className}.py", content, "Model")
        exportFromPackage(target, className)
    if factory:
        makeFactory(settings, io, f"{className}Factory", className)
    if migration:
        makeMigration(settings, io, f"create_{table}_table", create=table)
    if seeder:
        makeSeeder(settings, io, f"{className}Seeder")
    return path


def exportFromPackage(folder: Path, className: str) -> None:
    """`from app.models import Post` works, as it does in a Venom app."""
    init = folder / "__init__.py"
    line = f"from .{className} import {className}\n"
    existing = init.read_text(encoding="utf-8") if init.is_file() else ""
    if line.strip() not in existing:
        init.write_text(existing + ("" if not existing or existing.endswith("\n") else "\n") + line, encoding="utf-8", newline="\n")


def makeSeeder(settings: ProjectSettings, io: Any, name: str) -> Path:
    className = validClassName(name, "seeder")
    if not className.endswith("Seeder"):
        className += "Seeder"
    return writeNew(settings, io, settings.seeders / f"{className}.py", SEEDER.format(className=className), "Seeder")


def makeFactory(settings: ProjectSettings, io: Any, name: str, model: str | None = None) -> Path:
    className = validClassName(name, "factory")
    if not className.endswith("Factory"):
        className += "Factory"
    modelName = validClassName(model, "model") if model else className[: -len("Factory")]
    if settings.models:
        modelImport, modelReference = f"\nfrom {settings.models} import {modelName}", modelName
    else:
        modelImport, modelReference = "", f"None  # the model class, for example: from app.models import {modelName}"
    content = FACTORY.format(className=className, model=modelName, modelImport=modelImport, modelReference=modelReference)
    return writeNew(settings, io, settings.factories / f"{className}.py", content, "Factory")
