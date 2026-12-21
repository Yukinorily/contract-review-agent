#!/usr/bin/env python3
"""Fail CI / local checks when API keys, PATs or private key material appear in tracked files.

Scans git-tracked files (or walks the repo if git is unavailable). Only reports
the file path, line and matched pattern *type* — never the matched value itself.
`.env` is expected to be untracked and is not part of the scan.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATTERNS: dict[str, re.Pattern] = {
    "dashscope_sk_ws": re.compile(r"sk-ws-[A-Za-z0-9._-]{8,}"),
    "openai_style_sk": re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    "github_pat_classic": re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    "github_pat_fine": re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    "aws_access_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "google_api_key": re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    "private_key_block": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
}
EXCLUDE_NAMES = {".env"}
EXCLUDE_DIRS = {".git", ".venv", "venv", "data", "__pycache__", "node_modules", ".pytest_cache"}


def tracked_files() -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        if out.returncode == 0 and out.stdout.strip():
            return [ROOT / item for item in out.stdout.splitlines() if item]
    except (OSError, subprocess.SubprocessError):
        pass
    files: list[Path] = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel_parts = set(path.relative_to(ROOT).parts)
        if rel_parts & EXCLUDE_DIRS or path.name in EXCLUDE_NAMES:
            continue
        files.append(path)
    return files


def main() -> int:
    hits: list[str] = []
    scanned = 0
    for path in tracked_files():
        if not path.exists() or path.name in EXCLUDE_NAMES:
            continue
        try:
            rel = path.relative_to(ROOT).as_posix()
        except ValueError:
            continue
        if any(part in EXCLUDE_DIRS for part in Path(rel).parts):
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        scanned += 1
        text = data.decode("utf-8", "ignore")
        for name, pattern in PATTERNS.items():
            match = pattern.search(text)
            if match:
                line_no = text.count("\n", 0, match.start()) + 1
                hits.append(f"{rel}:{line_no} [{name}]")
    print(f"secret scan: {scanned} files scanned, {len(hits)} hit(s)")
    for hit in hits:
        print(f"  HIT {hit}")
    if hits:
        print("FAIL: potential secret detected in tracked files; remove it and rotate the credential.")
        return 1
    print("OK: no API keys or tokens detected in tracked files.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
