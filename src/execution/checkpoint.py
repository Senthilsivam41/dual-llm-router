"""Atomic run checkpoints written at planner/executor boundaries."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

CHECKPOINT_DIRNAME = ".execution"
CHECKPOINT_FILENAME = "checkpoint.json"
SCHEMA_VERSION = 1
_SKIP_DIRNAMES = {CHECKPOINT_DIRNAME, "__pycache__"}


def checkpoint_path(workspace_root: str | Path) -> Path:
    return Path(workspace_root) / CHECKPOINT_DIRNAME / CHECKPOINT_FILENAME


def workspace_hash(workspace_root: str | Path) -> str:
    root = Path(workspace_root)
    digest = hashlib.sha256()
    if not root.exists():
        return digest.hexdigest()
    for path in sorted(root.rglob("*")):
        relative_parts = path.relative_to(root).parts
        if any(part in _SKIP_DIRNAMES for part in relative_parts):
            continue
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            digest.update(b"L")
            digest.update(relative.encode("utf-8"))
            digest.update(b"\0")
            digest.update(os.readlink(path).encode("utf-8"))
            digest.update(b"\0")
            continue
        if path.is_dir():
            digest.update(b"D")
            digest.update(relative.encode("utf-8"))
            digest.update(b"\0")
            continue
        if not path.is_file():
            continue
        digest.update(b"F")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def save_checkpoint(workspace_root: str | Path, record: dict[str, Any]) -> Path:
    path = checkpoint_path(workspace_root)
    payload = {**record, "schema_version": SCHEMA_VERSION}
    _atomic_write_json(path, payload)
    return path


def load_checkpoint(workspace_root: str | Path) -> dict[str, Any]:
    path = checkpoint_path(workspace_root)
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Execution checkpoint must be a JSON object")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Unsupported execution checkpoint version")
    return payload


def clear_checkpoint(workspace_root: str | Path) -> None:
    path = checkpoint_path(workspace_root)
    if path.exists():
        path.unlink()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()
