"""Atomic JSON checkpoint helpers (spec 00 §3).

Writes go to a uniquely named temp file in the destination directory followed by `os.replace()`, so a
reader never observes a half-written checkpoint and concurrent writers never share a temp file.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)


def atomic_write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def write_model(path: Path, model: BaseModel) -> None:
    atomic_write_json(path, model.model_dump(mode="json"))


def load_json(path: Path) -> Any | None:
    """Return parsed JSON, or None if the file is missing or not valid JSON."""
    path = Path(path)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        log.warning("ignoring unreadable checkpoint %s: %s", path, exc)
        return None


def load_model[M: BaseModel](path: Path, model_cls: type[M]) -> M | None:
    """Return the validated checkpoint, or None if it is missing or fails validation."""
    data = load_json(path)
    if data is None:
        return None
    try:
        return model_cls.model_validate(data)
    except ValidationError as exc:
        log.warning("ignoring invalid %s checkpoint %s: %s", model_cls.__name__, path, exc.error_count())
        return None
