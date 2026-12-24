# License AGPL-3.0-or-later
"""Private batches outside the restored DB and filestore. One file per transaction."""
import hashlib
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

from odoo import tools


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def directory(env, source_db=None):
    database = source_db or env.cr.dbname
    uid = UUID(env["ir.config_parameter"].sudo().get_param("database.uuid"))
    scope = _digest(f"{uid}/{database}".encode())
    return Path(tools.config["data_dir"]) / "cc-retention" / scope


def identity(msg):
    # Stable across dump/restore. Never include content or remote addresses.
    key = (msg.id, msg.cc_channel_id.id, msg.cc_channel_id.cc_box_id.id,
           msg.cc_direction, str(msg.create_date), msg.message_id)
    return _digest(json.dumps(key).encode())


def _sync(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prepare(folder, entries):
    for directory in (folder.parent, folder):
        if not directory.is_dir():
            directory.mkdir(mode=0o700, exist_ok=True)
            _sync(directory.parent)
    data = json.dumps([folder.name, entries], separators=(",", ":")).encode()
    pending = folder / f"{uuid4().hex}-{_digest(data)}.pending"
    with open(pending, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    _sync(folder)
    return pending


def publish(pending):
    pending.rename(pending.with_suffix(".json"))
    _sync(pending.parent)


def batches(folder):
    paths = sorted(folder.iterdir())
    if not paths or any(p.suffix != ".json" or p.is_symlink() for p in paths):
        raise ValueError("Empty or unresolved retention journal")
    for path in paths:
        data = path.read_bytes()
        if path.stem.split("-")[-1] != _digest(data):
            raise ValueError("Corrupt retention batch")
        scope, rows = json.loads(data)
        if scope != folder.name or not 1 <= len(rows) <= 100:
            raise ValueError("Invalid retention scope or batch size")
        yield rows
