import os
import sys

import pytest
from fastapi.testclient import TestClient

# Make the repo root importable (hub/, upload.py) no matter where pytest runs.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub import hubconfig  # noqa: E402
from hub.app import create_app  # noqa: E402


@pytest.fixture()
def cfg(tmp_path):
    """A hub config rooted in a temp dir: temp db, temp limsDocs, fixed secrets."""
    cfg = hubconfig.load(
        str(tmp_path / "hub-config.json"),
        defaults={
            "limsdocs_path": str(tmp_path / "limsDocs"),
            "super_admin_password": "admin-pw",
            "forward_enabled": False,
        },
    )
    return cfg


@pytest.fixture()
def client(cfg):
    app = create_app(cfg)
    with TestClient(app) as c:
        yield c
