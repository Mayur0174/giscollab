#!/usr/bin/env python3
"""Build the installable QGIS plugin ZIP.

    python scripts/package_plugin.py            # -> dist/qgis_collab-<version>.zip

Install it in QGIS with Plugins > Manage and Install Plugins > Install from ZIP.
The archive contains a single top-level ``qgis_collab/`` folder, as QGIS
requires.  Byte-code, caches and test artefacts are excluded.
"""
from __future__ import annotations

import argparse
import configparser
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "qgis_plugin" / "qgis_collab"
REQUIRED_METADATA = ["name", "qgisMinimumVersion", "description", "about", "version", "author", "email",
                     "repository"]
EXCLUDE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", "tests"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".orig", ".rej", ".swp", ".log", ".sqlite"}


def read_metadata() -> configparser.SectionProxy:
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str  # keep camelCase keys
    cp.read(PLUGIN_DIR / "metadata.txt", encoding="utf-8")
    meta = cp["general"]
    missing = [k for k in REQUIRED_METADATA if not meta.get(k)]
    if missing:
        raise SystemExit(f"metadata.txt is missing: {', '.join(missing)}")
    icon = PLUGIN_DIR / meta.get("icon", "")
    if meta.get("icon") and not icon.is_file():
        raise SystemExit(f"icon {icon} not found")
    return meta


def files_to_package():
    for path in sorted(PLUGIN_DIR.rglob("*")):
        rel = path.relative_to(PLUGIN_DIR)
        if any(part in EXCLUDE_DIRS or part.startswith(".") for part in rel.parts):
            continue
        if path.is_file() and path.suffix not in EXCLUDE_SUFFIXES:
            yield path, Path("qgis_collab") / rel


def build(out_dir: Path) -> Path:
    meta = read_metadata()
    if not (PLUGIN_DIR / "__init__.py").read_text(encoding="utf-8").count("classFactory"):
        raise SystemExit("__init__.py does not define classFactory")
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"qgis_collab-{meta['version']}.zip"
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        count = 0
        for src, arc in files_to_package():
            zf.write(src, arc.as_posix())
            count += 1
    with zipfile.ZipFile(target) as zf:
        bad = zf.testzip()
        if bad:
            raise SystemExit(f"corrupt entry in archive: {bad}")
        names = zf.namelist()
    assert all(n.startswith("qgis_collab/") for n in names)
    assert "qgis_collab/metadata.txt" in names and "qgis_collab/__init__.py" in names
    print(f"{target} ({count} files, {target.stat().st_size // 1024} KiB) – {meta['name']} {meta['version']}")
    return target


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(ROOT / "dist"), help="output directory (default: dist/)")
    build(Path(ap.parse_args().out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
