#!/usr/bin/env python3
"""Forced-command receiver for off-machine Scylla backups (runs on the BACKUP host, e.g. Dhanush).

Installed as the ``command=`` of one dedicated, restricted authorized_keys entry (see docs/phases/current-phase-5-crawler-scylla-readiness/backup-schedule.md).
It is the ONLY thing that key can do. It never gives a shell and never touches anything outside BASE.

Accepted requests (SSH_ORIGINAL_COMMAND), everything else is refused with exit 126:
  rsync --server ...   a push of a backup set, handed to rrsync in write-only mode, jailed to BASE
  verify <TAG>         recompute every SHA-256 listed in BASE/<TAG>/MANIFEST.json; exit 0 only if all match, sizes match, nothing missing
  list                 print the tags present (newest last)
  prune <N>            keep the newest N complete sets (N >= 3 is enforced), delete older ones; a set that does not verify is never
                       counted as one of the kept sets
Environment: C2_BACKUP_BASE (default /mnt/data/backups/crawler2), C2_RRSYNC (default /usr/bin/rrsync).
Standard library only. Nothing secret is read or printed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path

BASE = Path(os.environ.get("C2_BACKUP_BASE", "/mnt/data/backups/crawler2"))
RRSYNC = os.environ.get("C2_RRSYNC", "/usr/bin/rrsync")
TAG = re.compile(r"^bk\d{8}T\d{6}Z$")
MIN_KEEP = 3


def _tags() -> list[str]:
    return sorted(p.name for p in BASE.iterdir() if p.is_dir() and TAG.match(p.name)) if BASE.is_dir() else []


def verify(tag: str) -> tuple[bool, str]:
    root = BASE / tag
    try:
        manifest = json.loads((root / "MANIFEST.json").read_text())
        files = manifest["files"]
    except Exception as exc:  # noqa: BLE001 - any failure means "not verified"
        return False, f"{tag}: no readable MANIFEST.json ({type(exc).__name__})"
    if not files:
        return False, f"{tag}: manifest lists no files"
    for rel, meta in files.items():
        p = (root / rel).resolve()
        if root.resolve() not in p.parents or not p.is_file():
            return False, f"{tag}: missing or out-of-set file {rel}"
        h, size = hashlib.sha256(), 0
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
                size += len(chunk)
        if h.hexdigest() != meta["sha256"] or size != meta["size"]:
            return False, f"{tag}: checksum or size mismatch for {rel}"
    return True, f"{tag}: ok ({len(files)} files)"


def main() -> int:
    cmd = os.environ.get("SSH_ORIGINAL_COMMAND", "").split()
    if not BASE.is_dir():
        print(f"refused: backup base {BASE} is missing", file=sys.stderr)
        return 126
    if cmd[:2] == ["rsync", "--server"]:
        os.environ["SSH_ORIGINAL_COMMAND"] = " ".join(cmd)
        os.execv(RRSYNC, [RRSYNC, "-wo", str(BASE)])  # rrsync validates every option and path itself
    if len(cmd) == 2 and cmd[0] == "verify" and TAG.match(cmd[1]):
        ok, msg = verify(cmd[1])
        print(("OK " if ok else "FAIL ") + msg)
        return 0 if ok else 1
    if cmd == ["list"]:
        print("\n".join(_tags()))
        return 0
    if len(cmd) == 2 and cmd[0] == "prune" and cmd[1].isdigit() and int(cmd[1]) >= MIN_KEEP:
        keep, good = int(cmd[1]), []
        for tag in reversed(_tags()):  # newest first
            if len(good) < keep and verify(tag)[0]:
                good.append(tag)
        if len(good) < MIN_KEEP:  # never prune when fewer than MIN_KEEP verified sets exist
            print(f"FAIL: only {len(good)} verified sets; nothing pruned")
            return 1
        oldest_kept = min(good)
        removed = [t for t in _tags() if t < oldest_kept]
        for t in removed:
            shutil.rmtree(BASE / t)
        print(f"OK kept {len(good)} verified sets, removed {len(removed)}")
        return 0
    print("refused: request not allowed for this key", file=sys.stderr)
    return 126


if __name__ == "__main__":
    sys.exit(main())
