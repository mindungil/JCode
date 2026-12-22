import importlib
import os
import sys
from pathlib import Path

import pytest
from kubernetes import config


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture()
def generator(monkeypatch):
    monkeypatch.setenv("GENERATOR_SERVICE_SECRET", "0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("CONTROLLER_MODE", "workspace")
    monkeypatch.setenv("WORKSPACE_ROOT", "/home/coder/project")
    monkeypatch.setattr(config, "load_incluster_config", lambda: None)
    module = importlib.import_module("main")
    return importlib.reload(module)


@pytest.fixture(autouse=True)
def host_independent_storage(monkeypatch):
    """The generator runs as uid 1000 next to a dedicated archive volume; tests run as any user on a shared disk.

    Ownership changes become no-ops and the archive free-space margin is dropped. A test that checks the
    margin sets its own value.
    """
    monkeypatch.setattr(os, "chown", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("WORKSPACE_ARCHIVE_FREE_MARGIN_BYTES", "0")
    monkeypatch.setenv("WORKSPACE_ARCHIVE_FREE_MARGIN_RATIO", "0")
