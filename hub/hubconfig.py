"""Hub configuration: hub-config.json load/auto-create.

The config lives OUTSIDE version control (it holds the ingest token, the
super-admin password and the Supabase secret). On first run it is created with
a generated ingest token; interactive first-run values (super-admin password,
limsDocs path) are filled in by hub.app.__main__ or passed via `defaults`.
"""

import json
import os
import secrets

DEFAULTS = {
    "host": "0.0.0.0",
    "port": 8000,
    "ingest_token": "",
    "limsdocs_path": "",
    "super_admin_password": "",
    "supabase": {"function_url": "", "ingest_secret": ""},
    "forward_enabled": True,
    "data_dir": "",
}


def load(path, defaults=None):
    """Load hub-config.json, creating it (with a fresh ingest token) if missing.

    Returns a dict with every DEFAULTS key present. `defaults` overrides the
    built-in defaults for keys absent from an existing file / used at creation.
    """
    cfg = dict(DEFAULTS)
    cfg["supabase"] = dict(DEFAULTS["supabase"])
    if defaults:
        for k, v in defaults.items():
            if k == "supabase" and isinstance(v, dict):
                cfg["supabase"].update(v)
            else:
                cfg[k] = v

    existing = {}
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8-sig") as fh:
            existing = json.load(fh)
    for k, v in existing.items():
        if k == "supabase" and isinstance(v, dict):
            cfg["supabase"].update(v)
        else:
            cfg[k] = v

    changed = not os.path.isfile(path)
    if not cfg["ingest_token"]:
        cfg["ingest_token"] = secrets.token_urlsafe(18)
        changed = True
    if not cfg["data_dir"]:
        cfg["data_dir"] = os.path.dirname(os.path.abspath(path)) or "."
    if changed:
        save(path, cfg)
    return cfg


def save(path, cfg):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(cfg, fh, indent=2)


def db_path(cfg):
    return os.path.join(cfg["data_dir"], "hub.db")
