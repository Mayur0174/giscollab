"""Local raster metadata extraction and validation.

The satellite image itself never leaves the user's machine: only metadata
(CRS, extent, size, pixel size, band count and a metadata fingerprint) is
shared so every participant can confirm they annotate the same image.
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Dict, List, Optional

from qgis.core import QgsRasterLayer


def raster_metadata(layer: QgsRasterLayer) -> Dict[str, Any]:
    ext = layer.extent()
    width, height = layer.width(), layer.height()
    px = ext.width() / width if width else 0.0
    py = ext.height() / height if height else 0.0
    meta = {
        "name": layer.name()[:200],
        "crs": layer.crs().authid() or layer.crs().toWkt()[:200],
        "extent": [ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()],
        "width": int(width),
        "height": int(height),
        "pixel_size_x": float(px),
        "pixel_size_y": float(py),
        "band_count": int(layer.bandCount()),
    }
    meta["fingerprint"] = fingerprint(meta, layer.source())
    return meta


def fingerprint(meta: Dict[str, Any], source: str = "") -> str:
    """Hash of geometry-defining metadata (+ file size when the source is a local file).

    The file name and path are deliberately excluded so the same image stored
    under different paths on different machines still matches.
    """
    key = {k: meta.get(k) for k in ("crs", "width", "height", "band_count")}
    key["extent"] = [round(float(v), 6) for v in meta.get("extent", [])]
    path = (source or "").split("|")[0]
    try:
        if path and os.path.isfile(path):
            key["size"] = os.path.getsize(path)
    except OSError:
        pass
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:32]


def compare_raster(expected: Optional[Dict[str, Any]], actual: Dict[str, Any]) -> List[str]:
    """Return human-readable differences (empty list = matches)."""
    if not expected:
        return []
    problems: List[str] = []
    if (expected.get("crs") or "").upper() != (actual.get("crs") or "").upper():
        problems.append(f"Coordinate system differs: room uses {expected.get('crs')}, your image is {actual.get('crs')}.")
    if expected.get("width") != actual.get("width") or expected.get("height") != actual.get("height"):
        problems.append(f"Image size differs: room expects {expected.get('width')}×{expected.get('height')} px, "
                        f"yours is {actual.get('width')}×{actual.get('height')} px.")
    if expected.get("band_count") and expected.get("band_count") != actual.get("band_count"):
        problems.append(f"Band count differs: {expected.get('band_count')} expected, {actual.get('band_count')} found.")
    ee, ae = expected.get("extent") or [], actual.get("extent") or []
    if len(ee) == 4 and len(ae) == 4:
        px = max(float(expected.get("pixel_size_x") or 0), float(expected.get("pixel_size_y") or 0), 1e-9)
        if max(abs(float(a) - float(b)) for a, b in zip(ee, ae)) > px * 0.5:
            problems.append("Image extent differs by more than half a pixel: the image may be a different scene "
                            "or georeferenced differently.")
    for key, label in (("pixel_size_x", "Pixel width"), ("pixel_size_y", "Pixel height")):
        e, a = float(expected.get(key) or 0), float(actual.get(key) or 0)
        if e and abs(e - a) > e * 1e-6:
            problems.append(f"{label} differs: {e:g} expected, {a:g} found.")
    if not problems and expected.get("fingerprint") and actual.get("fingerprint") \
            and expected["fingerprint"] != actual["fingerprint"]:
        problems.append("Metadata matches but the file fingerprint differs (the file size is different). "
                        "Make sure you loaded the same image file.")
    return problems
