"""Model types in a Venom project: where `venom model:types` writes them, and when they are stale.

The stubs live in the project's hidden .venom/types folder, next to a fingerprint of app/Models
taken when they were written, and the type of the logged-in user (venom_types.pyi). `venom migrate`
rewrites them after a table changes, and the development server (`venom serve`) rewrites them when
it starts or reloads after a model changed.
A project that never ran `venom model:types` has no such folder, and nothing is ever written.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

STUB_FOLDER = ".venom/types"
FINGERPRINT_FILE = ".models"


def modelsFingerprint(basePath: Path) -> str:
    """Changes whenever a file in the models folder is added, removed or edited."""
    from venomorm.venom.paths import folderFor

    digest = hashlib.sha256()
    models = folderFor("models", basePath)
    for path in sorted(models.rglob("*.py")):
        stat = path.stat()
        digest.update(f"{path.relative_to(models).as_posix()}:{stat.st_mtime_ns}:{stat.st_size};".encode())
    return digest.hexdigest()


def usesModelTypes(basePath: Path) -> bool:
    return (Path(basePath) / STUB_FOLDER).is_dir()


def writeModelTypes(basePath: Path) -> list[Path]:
    """Write the stubs for the app's models, with the fingerprint they were written from, and
    the type of the logged-in user. Returns the model stubs."""
    from venomorm.stubs import writeModelStubs
    from venomorm.venom.paths import moduleFor

    folder = Path(basePath) / STUB_FOLDER
    written = writeModelStubs(moduleFor("models", basePath), folder, dateType=("venom", "Carbon"))
    (folder / FINGERPRINT_FILE).write_text(modelsFingerprint(basePath) + "\n", encoding="utf-8")
    writeCurrentUserType(folder)
    return written


def writeCurrentUserType(folder: Path) -> Path | None:
    """auth().user() and request.user() read as the user model config/auth.py names: Venom writes
    that type next to the model stubs. An older Venom has nothing to write."""
    try:
        from venom.auth.user_type import writeCurrentUserType as write
    except ImportError:
        return None
    return write(folder)


def modelTypesAreStale(basePath: Path) -> bool:
    fingerprint = Path(basePath) / STUB_FOLDER / FINGERPRINT_FILE
    if not fingerprint.is_file():
        return True
    return fingerprint.read_text(encoding="utf-8").strip() != modelsFingerprint(basePath)


def refreshStaleModelTypes(basePath: Path) -> bool:
    """For the development server: rewrite the stubs when a model changed since they were
    written. True when they were rewritten."""
    basePath = Path(basePath)
    from venomorm.venom.paths import folderFor

    if not usesModelTypes(basePath) or not folderFor("models", basePath).is_dir():
        return False
    if not modelTypesAreStale(basePath):
        return False
    writeModelTypes(basePath)
    return True
