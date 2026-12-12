"""The development server keeps model types up to date: rewritten only when a model changed."""

import os
import sys
import time

import pytest

from venomorm import Schema
from venomorm.venom.modeltypes import STUB_FOLDER, modelTypesAreStale, refreshStaleModelTypes, writeModelTypes

pytest.importorskip("venom")

ARCHIVE = '''from venomorm import Model


class Archive(Model):
    pass
'''


@pytest.fixture
def project(tmp_path):
    models = tmp_path / "app" / "Models"
    models.mkdir(parents=True)
    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    (models / "__init__.py").write_text("from app.Models.Archive import Archive\n", encoding="utf-8")
    (models / "Archive.py").write_text(ARCHIVE, encoding="utf-8")
    Schema.create("archives", lambda table: (table.id(), table.string("label")))
    sys.path.insert(0, str(tmp_path))
    yield tmp_path
    sys.path.remove(str(tmp_path))
    for name in [name for name in sys.modules if name == "app" or name.startswith("app.")]:
        del sys.modules[name]


def test_a_project_without_model_types_gets_nothing(project):
    assert refreshStaleModelTypes(project) is False
    assert not (project / STUB_FOLDER).exists()


def test_fresh_stubs_are_left_alone(project):
    writeModelTypes(project)
    assert modelTypesAreStale(project) is False
    assert refreshStaleModelTypes(project) is False


def test_editing_a_model_makes_the_stubs_stale_and_a_refresh_rewrites_them(project):
    writeModelTypes(project)
    model = project / "app" / "Models" / "Archive.py"
    model.write_text(ARCHIVE + "\n\ndef helper():\n    return 1\n", encoding="utf-8")
    later = time.time() + 5
    os.utime(model, (later, later))
    assert modelTypesAreStale(project) is True
    for name in [name for name in sys.modules if name.startswith("app.Models")]:
        del sys.modules[name]
    assert refreshStaleModelTypes(project) is True
    stub = (project / STUB_FOLDER / "app" / "Models" / "Archive.pyi").read_text(encoding="utf-8")
    assert "def helper(): ..." in stub
    assert modelTypesAreStale(project) is False


def test_the_provider_refreshes_only_under_the_development_server(project, monkeypatch):
    from venomorm.venom import DatabaseServiceProvider

    writeModelTypes(project)
    (project / STUB_FOLDER / ".models").write_text("out of date\n", encoding="utf-8")

    class FakeApp:
        basePath = project

    provider = DatabaseServiceProvider(FakeApp())
    monkeypatch.delenv("VENOM_DEV_SERVER", raising=False)
    provider.boot()
    assert modelTypesAreStale(project) is True

    monkeypatch.setenv("VENOM_DEV_SERVER", "1")
    provider.boot()
    assert modelTypesAreStale(project) is False


def test_the_logged_in_users_type_is_written_from_the_auth_config(project):
    from venom_auth.manager import manager

    before = manager.config
    try:
        manager.configure({"providers": {"users": {"driver": "model", "model": "app.Models.Archive"}}})
        writeModelTypes(project)
        stub = (project / STUB_FOLDER / "venom_types.pyi").read_text(encoding="utf-8")
        assert stub.splitlines()[-3:] == ["from app.Models.Archive import Archive", "", "CurrentUser = Archive"]
        # a provider without a model, such as the array provider, names no type
        manager.configure({"providers": {"users": {"driver": "array", "users": []}}})
        writeModelTypes(project)
        assert not (project / STUB_FOLDER / "venom_types.pyi").exists()
        assert (project / STUB_FOLDER / "app" / "Models" / "Archive.pyi").is_file()
    finally:
        manager.configure(before)
