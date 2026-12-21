"""GeoTIFF metadata reader: geotransform, CRS, linear/angular units, pixel spacing and NoData.

Author: Jérôme Le Gousse (JLG-WOCFR-DEV)

Distinguishes three separate quantities for DEM imports:
- raster dimensions in pixels (width_px, height_px)
- sample spacing (pixel_spacing in native CRS units, pixel_spacing_m in metres when projected)
- physical square terrain width in metres (auto_width_m, set only when CRS units and fit allow it)
"""

from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import Any

from .errors import GaeaError

# GeoTIFF tag IDs
TAG_MODEL_PIXEL_SCALE = 33550
TAG_MODEL_TIEPOINT = 33922
TAG_MODEL_TRANSFORMATION = 34264
TAG_GEO_KEY_DIRECTORY = 34735
TAG_GEO_DOUBLE_PARAMS = 34736
TAG_GEO_ASCII_PARAMS = 34737
TAG_GDAL_NODATA = 42113

# GeoKey IDs
KEY_MODEL_TYPE = 1024
KEY_RASTER_TYPE = 1025
KEY_GT_CITATION = 1026
KEY_GEOGRAPHIC_TYPE = 2048
KEY_GEOG_CITATION = 2049
KEY_GEOG_ANGULAR_UNITS = 2054
KEY_PROJECTED_CS_TYPE = 3072
KEY_PCS_CITATION = 3073
KEY_PROJ_LINEAR_UNITS = 3076

MODEL_TYPES: dict[int, str] = {1: "projected", 2: "geographic", 3: "geocentric"}
RASTER_TYPES: dict[int, str] = {1: "area", 2: "point"}
LINEAR_UNITS: dict[int, tuple[str, float]] = {
    9001: ("metre", 1.0),
    9002: ("foot", 0.3048),
    9003: ("us_survey_foot", 1200.0 / 3937.0),
    9036: ("kilometre", 1000.0),
}
ANGULAR_UNITS: dict[int, str] = {
    9101: "radian",
    9102: "degree",
    9103: "arc_minute",
    9104: "arc_second",
}


def sha256_file(path: Path) -> str:
    """Streaming SHA-256 hex digest of a file on disk."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_known_metric_epsg(epsg: int | None) -> bool:
    if epsg is None:
        return False
    # Common projected metric CRS codes when GDAL omits ProjLinearUnitsGeoKey (9001):
    # IGN Lambert-93 (2154), Web Mercator (3857), ETRS89 / LAEA (3035),
    # WGS84 UTM North (32601..32660), WGS84 UTM South (32701..32760),
    # ETRS89 UTM (25828..25838), RGF93 CC42..CC50 (3942..3950).
    return (
        epsg in (2154, 3857, 3035, 27572)
        or 32601 <= epsg <= 32660
        or 32701 <= epsg <= 32760
        or 25828 <= epsg <= 25838
        or 3942 <= epsg <= 3950
    )


def _tag_value(tags: Any, code: int) -> Any:
    if tags is None:
        return None
    tag = tags.get(code)
    return tag.value if tag is not None else None


def _parse_geokeys(tags: Any) -> dict[int, Any]:
    raw = _tag_value(tags, TAG_GEO_KEY_DIRECTORY)
    if not raw or len(raw) < 4:
        return {}
    values = [int(v) for v in raw]
    num_keys = values[3]
    doubles = _tag_value(tags, TAG_GEO_DOUBLE_PARAMS)
    ascii_raw = _tag_value(tags, TAG_GEO_ASCII_PARAMS)
    if isinstance(ascii_raw, bytes):
        ascii_text = ascii_raw.decode("ascii", errors="replace")
    elif isinstance(ascii_raw, str):
        ascii_text = ascii_raw
    else:
        ascii_text = ""

    keys: dict[int, Any] = {}
    for index in range(num_keys):
        base = 4 + index * 4
        if base + 3 >= len(values):
            break
        key_id, location, count, offset = values[base : base + 4]
        if location == 0:
            keys[key_id] = offset
        elif location == TAG_GEO_DOUBLE_PARAMS and doubles is not None:
            chunk = [float(doubles[i]) for i in range(offset, min(offset + count, len(doubles)))]
            keys[key_id] = chunk[0] if count == 1 and chunk else chunk
        elif location == TAG_GEO_ASCII_PARAMS and ascii_text:
            keys[key_id] = ascii_text[offset : offset + count].rstrip("|\x00").strip()
    return keys


def _parse_nodata(tags: Any) -> float | None:
    raw = _tag_value(tags, TAG_GDAL_NODATA)
    if raw is None:
        return None
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    text = text.strip().strip("\x00")
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _parse_crs(keys: dict[int, Any]) -> tuple[dict[str, Any], float | None]:
    model_code = keys.get(KEY_MODEL_TYPE)
    model_type = MODEL_TYPES.get(int(model_code)) if isinstance(model_code, int) else None
    raster_code = keys.get(KEY_RASTER_TYPE)
    raster_type = RASTER_TYPES.get(int(raster_code)) if isinstance(raster_code, int) else None

    epsg: int | None = None
    if model_type == "projected" and isinstance(keys.get(KEY_PROJECTED_CS_TYPE), int):
        code = int(keys[KEY_PROJECTED_CS_TYPE])
        if 1024 <= code <= 32766:
            epsg = code
    elif model_type == "geographic" and isinstance(keys.get(KEY_GEOGRAPHIC_TYPE), int):
        code = int(keys[KEY_GEOGRAPHIC_TYPE])
        if 1024 <= code <= 32766:
            epsg = code
    elif isinstance(keys.get(KEY_PROJECTED_CS_TYPE), int):
        code = int(keys[KEY_PROJECTED_CS_TYPE])
        if 1024 <= code <= 32766:
            epsg = code
            model_type = "projected"
    elif isinstance(keys.get(KEY_GEOGRAPHIC_TYPE), int):
        code = int(keys[KEY_GEOGRAPHIC_TYPE])
        if 1024 <= code <= 32766:
            epsg = code
            model_type = "geographic"

    citation = keys.get(KEY_PCS_CITATION) or keys.get(KEY_GEOG_CITATION) or keys.get(KEY_GT_CITATION)
    citation_str = str(citation) if isinstance(citation, str) and citation else None

    linear_unit: str | None = None
    to_metres: float | None = None
    angular_unit: str | None = None

    if model_type == "geographic":
        ang_code = keys.get(KEY_GEOG_ANGULAR_UNITS)
        angular_unit = ANGULAR_UNITS.get(int(ang_code), "degree") if isinstance(ang_code, int) else "degree"
    elif model_type == "projected":
        lin_code = keys.get(KEY_PROJ_LINEAR_UNITS)
        if isinstance(lin_code, int) and lin_code in LINEAR_UNITS:
            linear_unit, to_metres = LINEAR_UNITS[lin_code]
        elif _is_known_metric_epsg(epsg):
            linear_unit, to_metres = "metre", 1.0

    crs = {
        "model_type": model_type,
        "epsg": epsg,
        "citation": citation_str,
        "linear_unit": linear_unit,
        "angular_unit": angular_unit,
        "raster_type": raster_type,
    }
    return crs, to_metres


def _parse_geotransform(tags: Any) -> tuple[list[float] | None, list[float] | None, bool]:
    """Returns (pixel_spacing [dx, dy], origin [x0, y0], has_rotation) in native CRS units."""
    pixel_scale = _tag_value(tags, TAG_MODEL_PIXEL_SCALE)
    tiepoints = _tag_value(tags, TAG_MODEL_TIEPOINT)
    transform = _tag_value(tags, TAG_MODEL_TRANSFORMATION)

    if pixel_scale is not None and len(pixel_scale) >= 2:
        sx, sy = abs(float(pixel_scale[0])), abs(float(pixel_scale[1]))
        spacing = [sx, sy] if sx > 0 and sy > 0 and math.isfinite(sx) and math.isfinite(sy) else None
        origin: list[float] | None = None
        if tiepoints is not None and len(tiepoints) >= 6:
            i, j, _, x, y, _ = (float(v) for v in tiepoints[:6])
            if spacing is not None and all(math.isfinite(v) for v in (i, j, x, y)):
                origin = [x - i * spacing[0], y + j * spacing[1]]
            elif math.isfinite(x) and math.isfinite(y):
                origin = [x, y]
        return spacing, origin, False

    if transform is not None and len(transform) >= 16:
        m = [float(v) for v in transform[:16]]
        a, b, c = m[0], m[1], m[3]
        d, e, f = m[4], m[5], m[7]
        if all(math.isfinite(v) for v in (a, b, c, d, e, f)):
            dx = math.hypot(a, d)
            dy = math.hypot(b, e)
            has_rot = abs(b) > 1e-12 or abs(d) > 1e-12
            spacing = [dx, dy] if dx > 0 and dy > 0 else None
            return spacing, [c, f], has_rot

    return None, None, False


def inspect_geotiff(path: Path) -> dict[str, Any]:
    """Read GeoTIFF geometry, geotransform, CRS, units and NoData tag without modifying the file."""
    import tifffile

    if path.suffix.lower() not in (".tif", ".tiff") or not path.is_file():
        raise GaeaError("file_not_found", f"{path} is not an existing .tif file", "pass a GeoTIFF")
    try:
        with tifffile.TiffFile(path) as tif:
            page = tif.pages[0]
            shape = page.shape
            dtype = str(page.dtype)
            tags = getattr(page, "tags", None)
            keys = _parse_geokeys(tags)
            nodata_tag = _parse_nodata(tags)
            spacing, origin, has_rotation = _parse_geotransform(tags)
    except Exception as exc:  # noqa: BLE001 - wrap decoder errors cleanly
        raise GaeaError(
            "bad_image", f"{path.name} cannot be read ({exc})", "export the DEM as GeoTIFF"
        ) from exc

    if len(shape) == 2:
        height_px, width_px = int(shape[0]), int(shape[1])
    elif len(shape) == 3:
        if shape[2] <= 4:
            height_px, width_px = int(shape[0]), int(shape[1])
        else:
            height_px, width_px = int(shape[1]), int(shape[2])
    else:
        raise GaeaError("bad_image", f"{path.name} has unsupported shape {shape}", "use a 2D GeoTIFF")

    crs, to_metres = _parse_crs(keys)
    pixel_spacing_m: list[float] | None = None
    extent_m: list[float] | None = None
    if spacing is not None and to_metres is not None:
        dx_m = round(spacing[0] * to_metres, 6)
        dy_m = round(spacing[1] * to_metres, 6)
        pixel_spacing_m = [dx_m, dy_m]
        extent_m = [round(width_px * dx_m, 4), round(height_px * dy_m, 4)]

    return {
        "file": str(path),
        "raster_px": [width_px, height_px],
        "dtype": dtype,
        "crs": crs,
        "pixel_spacing": spacing,
        "pixel_spacing_m": pixel_spacing_m,
        "extent_m": extent_m,
        "origin": origin,
        "has_rotation": has_rotation,
        "nodata_tag": nodata_tag,
    }


def auto_width_for_fit(geo: dict[str, Any], fit: str) -> tuple[float | None, str]:
    """Return (auto_width_m, reason) for squaring a GeoTIFF with ``fit`` (crop | pad | stretch).

    Returns a positive width in metres ONLY when the CRS is projected with a known linear unit,
    pixels are isotropic without rotation, and the chosen fit preserves a single well-defined metre
    extent. Geographic (degree) rasters and stretched rectangular rasters always return None.
    """
    crs = geo.get("crs") or {}
    model = crs.get("model_type")
    if model == "geographic":
        return None, "geographic CRS in degrees: reproject to metres or pass width_m explicitly"
    if model != "projected":
        return None, "no projected CRS found: pass width_m and relief_m explicitly"
    spacing_m = geo.get("pixel_spacing_m")
    if not spacing_m or len(spacing_m) != 2:
        return None, "missing geotransform or linear unit: pass width_m explicitly"
    if geo.get("has_rotation"):
        return None, "rotated/sheared geotransform: pass width_m explicitly"
    dx_m, dy_m = float(spacing_m[0]), float(spacing_m[1])
    if dx_m <= 0 or dy_m <= 0 or not (math.isfinite(dx_m) and math.isfinite(dy_m)):
        return None, "invalid pixel spacing: pass width_m explicitly"
    if abs(dx_m - dy_m) / max(dx_m, dy_m) > 0.01:
        return None, f"anisotropic pixel spacing ({dx_m:g} m x {dy_m:g} m): pass width_m explicitly"

    width_px, height_px = int(geo["raster_px"][0]), int(geo["raster_px"][1])
    if width_px != height_px and fit == "stretch":
        return None, "rectangular DEM stretched to square: pass width_m explicitly"

    side_px = min(width_px, height_px) if fit == "crop" else max(width_px, height_px)
    avg_spacing = (dx_m + dy_m) / 2.0
    width_m = round(side_px * avg_spacing, 4)
    if width_px == height_px:
        return width_m, f"projected square DEM ({width_px} px x {avg_spacing:g} m)"
    return (
        width_m,
        f"projected rectangular DEM ({width_px}x{height_px} px, {fit} to {side_px} px x {avg_spacing:g} m)",
    )
