"""Config loading. Paths can be overridden by TQ_CONFIG / TQ_DB."""
import os
from importlib.resources import files
from pathlib import Path

import yaml

EXAMPLE = files("tq") / "config.example.yaml"


def path():
    return Path(os.environ.get("TQ_CONFIG", "~/.config/tq/config.yaml")).expanduser()


def load():
    p = path()
    return yaml.safe_load(p.read_text()) if p.exists() else yaml.safe_load(EXAMPLE.read_text())


def db_path(cfg):
    return Path(os.environ.get("TQ_DB") or cfg.get("service", {}).get("db", "~/.tq/tq.db")).expanduser()
