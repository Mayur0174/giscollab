#!/usr/bin/env python3
"""Create a ZIP of the whole project (source, docs, deployment, tests).

    python scripts/make_project_zip.py          # -> dist/giscollab-project-<version>.zip

Files are taken from git (tracked files plus untracked files that are not
ignored), so everything listed in ``.gitignore`` – deployment secrets,
``.env``, backups, caches, ``dist/`` – is never included.  Without git, a
conservative directory walk with the same exclusions is used.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = ("deployment/secrets/db_password", "deployment/secrets/secret_pepper",
             "deployment/secrets/backup_passphrase", "deployment/.env")
WALK_EXCLUDE_DIRS = {".git", "__pycache__", ".pytest_cache", "dist", "build", ".venv", "venv", "backups"}


def version() -> str:
    for line in (ROOT / "qgis_plugin/qgis_collab/metadata.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith("version="):
            return line.split("=", 1)[1].strip()
    return "dev"


def git_files():
    out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                         cwd=ROOT, capture_output=True, check=True).stdout
    return sorted({p for p in out.decode("utf-8").split("\0") if p and (ROOT / p).is_file()})


def walk_files():
    files = []
    for path in ROOT.rglob("*"):
        rel = path.relative_to(ROOT)
        if any(part in WALK_EXCLUDE_DIRS for part in rel.parts) or not path.is_file():
            continue
        if path.suffix in (".pyc", ".log") or rel.as_posix().startswith("deployment/secrets/") and \
                path.name not in ("README.md", "generate-secrets.sh"):
            continue
        files.append(rel.as_posix())
    return sorted(files)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(ROOT / "dist"))
    args = ap.parse_args()
    try:
        files = git_files()
    except (OSError, subprocess.CalledProcessError):
        files = walk_files()
    leaked = [f for f in files if f in FORBIDDEN]
    if leaked:
        raise SystemExit(f"refusing to package secrets: {leaked}")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"giscollab-project-{version()}.zip"
    prefix = "giscollab"
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel in files:
            src = ROOT / rel
            info = zipfile.ZipInfo.from_file(src, f"{prefix}/{rel}")
            info.compress_type = zipfile.ZIP_DEFLATED
            with open(src, "rb") as fh:
                zf.writestr(info, fh.read())
    with zipfile.ZipFile(target) as zf:
        if zf.testzip():
            raise SystemExit("archive verification failed")
    print(f"{target} ({len(files)} files, {target.stat().st_size // 1024} KiB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
