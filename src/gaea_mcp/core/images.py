"""Pictures in and out: prepare a height map for the File node, masks, crops, converted outputs, packages.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Everything written here goes to today's sandbox folder: prepared pictures to
``inputs\\``, packages to ``packages\\``, a converted build output next to its source in ``converted\\``.
Names are versioned and nothing is overwritten. A prepared height map is a 16-bit grey PNG, square, with
a power-of-two side: that is what the File node reads without stretching or terraces.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import logging
import threading
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image as PILImage

from ..config import Config, get_config
from . import geo, imaging, scale
from .errors import GaeaError
from .river import River, find_river
from .sandbox import clean_name, clean_run_name, next_version, today_dir

log = logging.getLogger("gaea_mcp.images")

SIZES = (512, 1024, 2048, 4096)
MAX_BASE64 = 24_000_000  # characters (about 18 MB of picture)
MAX_SOURCE_PX = 16384
KINDS = ("heightmap", "sketch", "aerial", "photo")
FITS = ("pad", "crop", "stretch")
FORMATS = {
    "PNG16": ".png",
    "PNG8": ".png",
    "TIFF16": ".tif",
    "TIFF32": ".tif",
    "JPEG": ".jpg",
    "RAW16": ".r16",
}
ZIP_WAIT_S = 3.5  # a package answers within this time; a large one goes on in the background
ROUGH_SLOPE_DEG = 60.0  # a prepared height map steeper than this on average is noise, not relief
LUMA = np.array([0.299, 0.587, 0.114], dtype=np.float32)


@dataclass
class Prepared:
    """A picture written by this module."""

    path: Path
    width: int
    height: int
    source: str  # e.g. "960x960 uint8"
    low: float = 0.0
    high: float = 1.0
    notes: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


META_SUFFIX = ".meta.json"


def sidecar_path(path: Path) -> Path:
    """Sidecar metadata file stored next to a prepared input PNG."""
    return path.with_suffix(META_SUFFIX)


def write_sidecar(path: Path, metadata: dict[str, Any]) -> Path:
    target = sidecar_path(path)
    target.write_text(json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8")
    return target


def read_sidecar(path: Path) -> dict[str, Any] | None:
    target = sidecar_path(path)
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def inputs_dir(cfg: Config | None = None) -> Path:
    """Today's folder for prepared pictures (created)."""
    folder = today_dir(cfg or get_config()) / "inputs"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _allowed(path: Path, cfg: Config) -> Path:
    """A picture may be read from any folder; only a full path is asked for (never the current folder)."""
    if not path.is_absolute():
        raise GaeaError("bad_path", f"{path} is not a full path", "pass the full path of the picture")
    return path


def read_source(
    image_path: str | None, image_base64: str | None, cfg: Config | None = None
) -> tuple[np.ndarray, str, str]:
    """A picture as float data (H×W or H×W×3): (data, "<w>x<h> <dtype>", a base name)."""
    cfg = cfg or get_config()
    if image_path:
        path = _allowed(Path(image_path.strip().strip('"')), cfg)
        loaded = imaging.load_image(path)
        data, kind, name = loaded.data, loaded.source, path.stem
    elif image_base64:
        if len(image_base64) > MAX_BASE64:
            raise GaeaError(
                "image_too_large", "image_base64 is too long", "save the picture and pass image_path"
            )
        text = image_base64.split(",", 1)[1] if image_base64.startswith("data:") else image_base64
        try:
            raw = base64.b64decode(text, validate=False)
            with PILImage.open(io.BytesIO(raw)) as image:
                if image.mode not in ("L", "I;16", "I", "F", "RGB"):
                    image = image.convert("RGB")
                pixels = np.asarray(image)
        except (binascii.Error, ValueError, OSError) as exc:
            raise GaeaError("bad_image", f"image_base64 cannot be read ({exc})", "pass image_path") from exc
        data, kind, name = imaging._scale(pixels), str(pixels.dtype), "image"  # noqa: SLF001
    else:
        raise GaeaError("missing_argument", "No picture was named", "pass image_path (or image_base64)")
    if max(data.shape[:2]) > MAX_SOURCE_PX:
        raise GaeaError("image_too_large", f"{data.shape[1]}x{data.shape[0]} px", "use at most 16384 px")
    return data, f"{data.shape[1]}x{data.shape[0]} {kind}", name


def to_gray(data: np.ndarray) -> np.ndarray:
    """Brightness of a colour picture; a grey one as it is."""
    return data @ LUMA if data.ndim == 3 else data


def box_blur(data: np.ndarray, radius: float) -> np.ndarray:
    """A soft blur (three box passes, close to a Gaussian of ``radius`` px); the edges are repeated."""
    if radius <= 0:
        return data
    if radius >= 8:  # a wide blur is done on a smaller copy: same picture, a fraction of the work
        step = int(radius // 4)
        rows, cols = data.shape
        small = resize(data, max(8, cols // step), max(8, rows // step))
        return resize(box_blur(small, radius / step), cols, rows)
    width = max(1, round(radius * 1.2))
    out = data.astype(np.float64)
    for axis in (0, 1):
        for _ in range(3):
            pad = [(0, 0), (0, 0)]
            pad[axis] = (width + 1, width)
            total = np.cumsum(np.pad(out, pad, mode="edge"), axis=axis)
            size = out.shape[axis]
            upper = np.take(total, range(2 * width + 1, 2 * width + 1 + size), axis=axis)
            lower = np.take(total, range(size), axis=axis)
            out = (upper - lower) / (2 * width + 1)
    return out.astype(np.float32)


def resize(data: np.ndarray, width: int, height: int) -> np.ndarray:
    """Resize float data (grey or colour) with a smooth filter."""
    if (data.shape[1], data.shape[0]) == (width, height):
        return data
    if data.ndim == 3:
        return np.dstack([resize(data[:, :, c], width, height) for c in range(data.shape[2])])
    image = PILImage.fromarray(np.ascontiguousarray(data, dtype=np.float32), mode="F")
    smaller = width < data.shape[1]
    return np.asarray(
        image.resize((width, height), PILImage.Resampling.LANCZOS if smaller else PILImage.Resampling.BICUBIC)
    )


def square(data: np.ndarray, fit: str = "pad") -> np.ndarray:
    """Make a picture square: pad with its lowest value, crop the middle, or leave it to be stretched."""
    height, width = data.shape[:2]
    if width == height or fit == "stretch":
        return data
    if fit == "crop":
        side = min(width, height)
        top, left = (height - side) // 2, (width - side) // 2
        return data[top : top + side, left : left + side]
    side = max(width, height)
    top, left = (side - height) // 2, (side - width) // 2
    out = np.full((side, side, *data.shape[2:]), float(data.min()), dtype=np.float32)
    out[top : top + height, left : left + width] = data
    return out


def pick_size(side: int, size: int | None = None) -> int:
    """The power-of-two side for a picture: the one asked for, or the nearest one from 512 to 4096."""
    if size is not None:
        if size not in SIZES:
            raise GaeaError("bad_size", f"size {size}", "use " + ", ".join(str(s) for s in SIZES))
        return size
    return min(SIZES, key=lambda s: (abs(s - side), s))


def save_gray16(data: np.ndarray, folder: Path, name: str) -> Path:
    """Write 0..1 data as the next ``<name>_vNNN.png`` (16-bit grey) in ``folder``."""
    path = next_version(folder, name, suffix=".png")
    pixels = (np.clip(data, 0.0, 1.0) * 65535.0 + 0.5).astype(np.uint16)
    with path.open("xb") as handle:  # never over an existing file
        PILImage.fromarray(pixels).save(handle, format="PNG", compress_level=1)
    return path


def prepare(
    image_path: str | None = None,
    image_base64: str | None = None,
    name: str | None = None,
    size: int | None = None,
    blur: float | None = None,
    invert: bool = False,
    fit: str = "pad",
    normalise: bool = False,
    kind: str = "heightmap",
    cfg: Config | None = None,
) -> Prepared:
    """Turn a picture into a height map the File node can read (16-bit grey PNG, square, power of two).

    ``kind`` sets what is done to it: ``heightmap`` keeps the values (bright = high); ``sketch`` blurs a
    drawing into soft shapes (dark lines on bright paper are turned round) and stretches it to 0..1;
    ``aerial`` takes brightness as a rough height, blurred and stretched. ``blur`` is in px of the
    result; left out, an 8-bit source gets a light blur against terraces.
    """
    cfg = cfg or get_config()
    if kind not in ("heightmap", "sketch", "aerial"):
        raise GaeaError("bad_kind", f"kind {kind!r} cannot be prepared", "use heightmap, sketch or aerial")
    if fit not in FITS:
        raise GaeaError("bad_fit", f"fit {fit!r}", "use " + ", ".join(FITS))
    data, source, stem = read_source(image_path, image_base64, cfg)
    eight_bit = source.endswith("uint8")
    notes: list[str] = []
    gray = to_gray(data).astype(np.float32)
    if kind == "sketch" and float(np.median(gray)) > 0.6:
        gray = 1.0 - gray  # dark lines on paper: the lines become the high ground
        notes.append("bright paper with dark lines: turned round, so the lines are high")
    if kind == "aerial":
        notes.append("brightness is used as height: a rough guess, not a measurement")
    orig_h, orig_w = gray.shape[:2]
    transforms: list[dict[str, Any]] = []
    if gray.shape[0] != gray.shape[1]:
        notes.append(f"not square: {fit}" + (" (filled with the lowest value)" if fit == "pad" else ""))
        transforms.append({"op": fit, "from_px": [orig_w, orig_h]})
    gray = square(gray, fit)
    sq_h, sq_w = gray.shape[:2]
    side = pick_size(max(gray.shape), size)
    if (sq_w, sq_h) != (side, side):
        interp = "lanczos" if side < sq_w else "bicubic"
        transforms.append(
            {"op": "resize", "from_px": [sq_w, sq_h], "to_px": [side, side], "interpolation": interp}
        )
    if blur is None:
        blur = {"sketch": side / 48.0, "aerial": side / 128.0}.get(kind, side / 512.0 if eight_bit else 0.0)
        if blur and kind == "heightmap":
            notes.append(f"8-bit source: blurred {blur:g} px against terraces")
    if blur:
        transforms.append({"op": "box_blur", "radius_px": round(float(blur), 4)})
    if blur >= 8 and side > gray.shape[0]:  # wide blur, small source: blur first, then enlarge
        gray = box_blur(gray, blur * gray.shape[0] / side)
        gray = np.clip(resize(gray, side, side), 0.0, None)
    else:
        gray = box_blur(np.clip(resize(gray, side, side), 0.0, None), blur)
    if invert:
        gray = float(gray.max()) - gray + float(gray.min())
        transforms.append({"op": "invert"})
    low, high = float(gray.min()), float(gray.max())
    if high - low < 1e-6:
        raise GaeaError("flat_image", "The picture has one value only", "use a picture with light and dark")
    if normalise or kind != "heightmap":
        gray = (gray - low) / (high - low)
        transforms.append({"op": "normalise_0_1", "source_low": round(low, 6), "source_high": round(high, 6)})
    elif high > 1.0:
        gray = gray / high
        notes.append(f"values above 1 (max {high:g}): scaled down")
    if kind == "heightmap":
        step = max(1, side // 512)
        rough = imaging.stats(gray[::step, ::step])["mean_slope_deg"]
        if rough > ROUGH_SLOPE_DEG:
            notes.append(
                f"very rough (mean slope {rough:g} deg): more a texture than a height map; "
                f"blur={side // 64} gives calmer ground"
            )
    path = save_gray16(gray, inputs_dir(cfg), clean_name(name or stem))
    src_file = Path(image_path.strip().strip('"')) if image_path else None
    meta: dict[str, Any] = {
        "kind": kind,
        "source_path": str(src_file.resolve()) if src_file and src_file.is_file() else None,
        "source_sha256": geo.sha256_file(src_file) if src_file and src_file.is_file() else None,
        "raster_px": [orig_w, orig_h],
        "output_px": [side, side],
        "fit": fit,
        "normalization": {
            "mode": "linear_0_1" if (normalise or kind != "heightmap") else "preserved_0_1",
            "dtype": "uint16",
            "min_norm": 0.0,
            "max_norm": 1.0,
        },
        "transforms": transforms,
    }
    write_sidecar(path, meta)
    return Prepared(path, side, side, source, round(low, 4), round(high, 4), notes, meta)


def is_prepared(path: Path) -> bool:
    """True for a 16-bit grey, square, power-of-two PNG (nothing left to prepare)."""
    if path.suffix.lower() != ".png" or not path.is_file():
        return False
    try:
        with PILImage.open(path) as image:
            return image.mode.startswith("I;16") and image.width == image.height and image.width in SIZES
    except OSError:
        return False


def image_size(path: Path) -> tuple[int, int]:
    """Width and height of a picture file, read from its header."""
    try:
        with PILImage.open(path) as image:
            return image.size
    except OSError as exc:
        raise GaeaError("bad_image", f"{path.name} cannot be read ({exc})", "use PNG, JPEG or TIFF") from exc


def read_dem_detailed(
    image_path: str, cfg: Config | None = None
) -> tuple[np.ndarray, float, float, int, dict[str, Any]]:
    """A GeoTIFF elevation grid as 0..1 data plus parsed GeoTIFF metadata."""
    import tifffile

    cfg = cfg or get_config()
    path = _allowed(Path(image_path.strip().strip('"')), cfg)
    info = geo.inspect_geotiff(path)
    try:
        with tifffile.TiffFile(path) as tif:
            grid = np.asarray(tif.pages[0].asarray(), dtype=np.float64)
    except Exception as exc:  # noqa: BLE001 - any decoder failure is one error for the caller
        raise GaeaError(
            "bad_image", f"{path.name} cannot be read ({exc})", "export the DEM as GeoTIFF"
        ) from exc
    if grid.ndim == 3:
        grid = grid[:, :, 0] if grid.shape[2] <= 4 else grid[0]
    if max(grid.shape) > MAX_SOURCE_PX:
        raise GaeaError("image_too_large", f"{grid.shape[1]}x{grid.shape[0]} px", "crop the DEM first")
    nodata = info["nodata_tag"]
    empty = ~np.isfinite(grid) | (grid < -11000.0) | (grid > 9000.0)
    if nodata is not None and np.isfinite(nodata):
        empty |= grid == nodata
    if empty.all():
        raise GaeaError("bad_image", f"{path.name} holds no elevation data", "check the file")
    low, high = float(grid[~empty].min()), float(grid[~empty].max())
    if high - low < 1e-6:
        raise GaeaError("flat_image", f"{path.name} is flat ({low:g} m)", "use a DEM with relief")
    grid[empty] = low
    return ((grid - low) / (high - low)).astype(np.float32), low, high, int(empty.sum()), info


def read_dem(image_path: str, cfg: Config | None = None) -> tuple[np.ndarray, float, float, int]:
    """A GeoTIFF elevation grid as 0..1 data: (data, lowest m, highest m, cells without data)."""
    data, low, high, empty, _ = read_dem_detailed(image_path, cfg)
    return data, low, high, empty


def inspect_dem(image_path: str, fit: str = "crop", cfg: Config | None = None) -> dict[str, Any]:
    """Inspect a GeoTIFF DEM without writing files: CRS, spacing, NoData, relief and auto scale."""
    cfg = cfg or get_config()
    if fit not in FITS:
        raise GaeaError("bad_fit", f"fit {fit!r}", "use " + ", ".join(FITS))
    path = _allowed(Path(image_path.strip().strip('"')), cfg)
    _, low, high, empty, info = read_dem_detailed(str(path), cfg)
    auto_width_m, reason = geo.auto_width_for_fit(info, fit)
    relief_m = high - low
    return {
        **info,
        "sha256": geo.sha256_file(path),
        "nodata_count": empty,
        "base_altitude_m": low,
        "max_altitude_m": high,
        "relief_m": relief_m,
        "uint16_step_m": relief_m / 65535.0,
        "fit": fit,
        "auto_width_m": auto_width_m,
        "auto_scale_reason": reason,
    }


def prepare_dem(
    image_path: str,
    name: str | None = None,
    size: int | None = None,
    fit: str = "crop",
    cfg: Config | None = None,
) -> Prepared:
    """A GeoTIFF DEM as a prepared height map with sidecar metadata (CRS, spacing, transforms, NoData)."""
    cfg = cfg or get_config()
    if fit not in FITS:
        raise GaeaError("bad_fit", f"fit {fit!r}", "use " + ", ".join(FITS))
    src_path = _allowed(Path(image_path.strip().strip('"')), cfg)
    data, low, high, empty, info = read_dem_detailed(str(src_path), cfg)
    orig_h, orig_w = data.shape[:2]
    relief_m = high - low
    source = f"{orig_w}x{orig_h} DEM"
    notes = [f"elevation {low:g} to {high:g} m ({relief_m:g} m of relief)"]
    transforms: list[dict[str, Any]] = []
    if empty:
        notes.append(f"{empty} cells without data: set to the lowest elevation ({low:g} m)")
        transforms.append(
            {
                "op": "nodata_fill",
                "count": empty,
                "nodata_tag": info["nodata_tag"],
                "fill_value_m": low,
            }
        )
    if orig_h != orig_w:
        if fit == "crop":
            sq_side = min(orig_w, orig_h)
            top, left = (orig_h - sq_side) // 2, (orig_w - sq_side) // 2
            transforms.append(
                {
                    "op": "crop",
                    "from_px": [orig_w, orig_h],
                    "to_px": [sq_side, sq_side],
                    "box_px": [left, top, sq_side, sq_side],
                }
            )
            notes.append(f"not square ({orig_w}x{orig_h}): center-cropped to {sq_side}x{sq_side} px")
        elif fit == "pad":
            sq_side = max(orig_w, orig_h)
            top, left = (sq_side - orig_h) // 2, (sq_side - orig_w) // 2
            transforms.append(
                {
                    "op": "pad",
                    "from_px": [orig_w, orig_h],
                    "to_px": [sq_side, sq_side],
                    "offset_px": [left, top],
                    "pad_value_m": low,
                }
            )
            notes.append(f"not square ({orig_w}x{orig_h}): padded to {sq_side}x{sq_side} px with {low:g} m")
        else:
            transforms.append({"op": "stretch", "from_px": [orig_w, orig_h]})
            notes.append(f"not square ({orig_w}x{orig_h}): stretched to square")
    data = square(data, fit)
    sq_h, sq_w = data.shape[:2]
    side = pick_size(max(data.shape), size)
    if (sq_w, sq_h) != (side, side):
        interp = "lanczos" if side < sq_w else "bicubic"
        transforms.append(
            {"op": "resize", "from_px": [sq_w, sq_h], "to_px": [side, side], "interpolation": interp}
        )
        notes.append(f"resampled {sq_w}x{sq_h} -> {side}x{side} px ({interp})")
        data = np.clip(resize(data, side, side), 0.0, 1.0)
    else:
        transforms.append(
            {"op": "resize", "from_px": [sq_w, sq_h], "to_px": [side, side], "interpolation": "none"}
        )

    auto_width_m, reason = geo.auto_width_for_fit(info, fit)
    if info["pixel_spacing_m"]:
        dx_m, dy_m = info["pixel_spacing_m"]
        notes.append(f"sample spacing {dx_m:g} x {dy_m:g} m (raster {orig_w}x{orig_h} px)")
    elif info["pixel_spacing"]:
        dx, dy = info["pixel_spacing"]
        unit = info["crs"].get("angular_unit") or info["crs"].get("linear_unit") or "units"
        notes.append(f"sample spacing {dx:g} x {dy:g} {unit} (raster {orig_w}x{orig_h} px)")
    if auto_width_m is not None:
        notes.append(f"auto width {auto_width_m:g} m ({reason})")
    else:
        notes.append(f"width not auto-applied: {reason}")

    path = save_gray16(data, inputs_dir(cfg), clean_name(name or src_path.stem))
    meta: dict[str, Any] = {
        "kind": "dem",
        "source_path": str(src_path.resolve()),
        "source_sha256": geo.sha256_file(src_path),
        "raster_px": [orig_w, orig_h],
        "output_px": [side, side],
        "crs": info["crs"],
        "pixel_spacing": info["pixel_spacing"],
        "pixel_spacing_m": info["pixel_spacing_m"],
        "extent_m": info["extent_m"],
        "origin": info["origin"],
        "has_rotation": info["has_rotation"],
        "nodata_tag": info["nodata_tag"],
        "nodata_count": empty,
        "base_altitude_m": low,
        "max_altitude_m": high,
        "relief_m": relief_m,
        "normalization": {
            "mode": "linear_0_1",
            "dtype": "uint16",
            "min_norm": 0.0,
            "max_norm": 1.0,
            "step_m": relief_m / 65535.0,
        },
        "fit": fit,
        "transforms": transforms,
        "auto_width_m": auto_width_m,
        "auto_scale_reason": reason,
    }
    write_sidecar(path, meta)
    return Prepared(path, side, side, source, low, high, notes, meta)


def make_mask(
    image_path: str,
    mode: str = "height",
    low: float | None = None,
    high: float | None = None,
    feather: float = 0.0,
    invert: bool = False,
    name: str | None = None,
    cfg: Config | None = None,
    width_m: float | None = None,
    relief_m: float | None = None,
) -> tuple[Prepared, float]:
    """A mask (16-bit grey PNG) from a height map: where the height (0..1) or the slope (degrees) lies
    between ``low`` and ``high``, with a soft edge of ``feather`` (same unit). Returns it and its cover %.

    Slopes are measured at the scale of the build or DEM the picture comes from, unless given here."""
    cfg = cfg or get_config()
    if mode not in ("height", "slope"):
        raise GaeaError("bad_mode", f"mode {mode!r}", "use height or slope")
    data, source, stem = read_source(image_path, None, cfg)
    height = to_gray(data).astype(np.float64)
    notes: list[str] = []
    if mode == "slope":
        measured = scale.for_output(Path(image_path.strip().strip('"')), width_m, relief_m)
        notes.append(f"slope at {measured.text()}")
        value = imaging.slope_deg(height, measured).astype(np.float64)
        full = 90.0
    else:
        value, full = height, 1.0
    low = 0.0 if low is None else low
    high = full if high is None else high
    if not 0.0 <= low < high <= full:
        raise GaeaError("bad_range", f"low {low:g}, high {high:g}", f"use 0 <= low < high <= {full:g}")
    if feather > 0:
        rise = np.clip((value - (low - feather)) / feather, 0.0, 1.0) if low > 0 else 1.0
        fall = np.clip(((high + feather) - value) / feather, 0.0, 1.0) if high < full else 1.0
        mask = np.minimum(rise, fall) * np.ones_like(value)
    else:
        mask = ((value >= low) & (value <= high)).astype(np.float64)
    if invert:
        mask = 1.0 - mask
    path = save_gray16(mask.astype(np.float32), inputs_dir(cfg), clean_name(name or f"{stem}_{mode}_mask"))
    made = Prepared(path, mask.shape[1], mask.shape[0], source, notes=notes)
    return made, round(100.0 * float(mask.mean()), 1)


def crop(image_path: str, box: list[float], name: str | None = None, cfg: Config | None = None) -> Prepared:
    """Cut ``box`` = [left, top, width, height] (fractions 0..1 of the picture) out of a picture.

    A grey picture is written as 16-bit PNG, a colour one as 8-bit RGB PNG."""
    cfg = cfg or get_config()
    data, source, stem = read_source(image_path, None, cfg)
    if len(box) != 4 or not all(isinstance(v, int | float) for v in box):
        raise GaeaError("bad_box", "box needs four numbers", "box=[left, top, width, height] as 0..1")
    left, top, width, height = (float(v) for v in box)
    if not (0 <= left < 1 and 0 <= top < 1 and width > 0 and height > 0 and left + width <= 1.0001):
        raise GaeaError("bad_box", f"box {box}", "fractions of the picture: left + width <= 1")
    if top + height > 1.0001:
        raise GaeaError("bad_box", f"box {box}", "fractions of the picture: top + height <= 1")
    rows, cols = data.shape[:2]
    x0, y0 = round(left * cols), round(top * rows)
    x1, y1 = min(cols, round((left + width) * cols)), min(rows, round((top + height) * rows))
    if x1 - x0 < 2 or y1 - y0 < 2:
        raise GaeaError("bad_box", "The box is smaller than 2 px", "use a larger box")
    cut = data[y0:y1, x0:x1]
    folder, base = inputs_dir(cfg), clean_name(name or f"{stem}_crop")
    if cut.ndim == 2:
        path = save_gray16(cut, folder, base)
    else:
        path = next_version(folder, base, suffix=".png")
        with path.open("xb") as handle:
            pixels = (np.clip(cut, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)
            PILImage.fromarray(pixels).save(handle, format="PNG", compress_level=1)
    return Prepared(path, x1 - x0, y1 - y0, source)


def _free(path: Path) -> Path:
    """``path``, or ``<stem>_2``, ``_3`` … when it exists."""
    number, found = 2, path
    while found.exists():
        found = path.with_name(f"{path.stem}_{number}{path.suffix}")
        number += 1
    return found


def convert(source: Path, fmt: str, size: int | None = None, cfg: Config | None = None) -> Prepared:
    """Write a build output in another format. The file goes to ``converted\\`` next to a sandbox source,
    else to today's ``inputs\\``. ``size`` = longer side in px (smaller or larger)."""
    cfg = cfg or get_config()
    fmt = fmt.upper().replace("TIF16", "TIFF16").replace("TIF32", "TIFF32").replace("JPG", "JPEG")
    fmt = {"R16": "RAW16", "RAW": "RAW16", "PNG": "PNG16", "TIFF": "TIFF16"}.get(fmt, fmt)
    if fmt not in FORMATS:
        raise GaeaError("bad_format", f"format {fmt!r}", "use " + ", ".join(FORMATS))
    source = _allowed(source, cfg)
    loaded = imaging.load_image(source)
    data = loaded.data
    notes: list[str] = []
    if size is not None and size != max(data.shape[:2]):
        scale = size / max(data.shape[:2])
        low, high = float(data.min()), float(data.max())
        data = resize(data, max(1, round(data.shape[1] * scale)), max(1, round(data.shape[0] * scale)))
        data = np.clip(data, low, high)  # the resize filter must not invent values outside the source's
    if fmt in ("RAW16", "TIFF32") and data.ndim == 3:
        data = to_gray(data)
        notes.append("colour turned to grey")
    low, high = float(data.min()), float(data.max())
    if fmt != "TIFF32" and (low < 0.0 or high > 1.0):
        notes.append(f"values {low:g}..{high:g} clipped to 0..1")
    in_sandbox = source.resolve().is_relative_to(cfg.sandbox_dir.resolve())
    folder = source.parent / "converted" if in_sandbox else inputs_dir(cfg)
    folder.mkdir(parents=True, exist_ok=True)
    target = _free(folder / f"{clean_run_name(source.stem)}{FORMATS[fmt]}")
    unit = np.clip(data, 0.0, 1.0)
    with target.open("xb") as handle:
        if fmt == "RAW16":
            handle.write((unit * 65535.0 + 0.5).astype("<u2").tobytes())
            notes.append(f"raw 16-bit little-endian, {data.shape[1]}x{data.shape[0]}, no header")
        elif fmt in ("TIFF16", "TIFF32"):
            import tifffile

            pixels = data.astype(np.float32) if fmt == "TIFF32" else (unit * 65535.0 + 0.5).astype(np.uint16)
            tifffile.imwrite(handle, pixels, photometric="rgb" if pixels.ndim == 3 else "minisblack")
        elif fmt == "PNG16" and data.ndim == 2:
            PILImage.fromarray((unit * 65535.0 + 0.5).astype(np.uint16)).save(handle, "PNG", compress_level=1)
        else:
            if fmt == "PNG16":
                notes.append("colour is written as 8-bit PNG")
            image = PILImage.fromarray((unit * 255.0 + 0.5).astype(np.uint8))
            if fmt == "JPEG":
                image.convert("RGB").save(handle, "JPEG", quality=92)
            else:
                image.save(handle, "PNG", compress_level=1)
    return Prepared(target, data.shape[1], data.shape[0], loaded.source, round(low, 4), round(high, 4), notes)


def _zip_all(target: Path, temp: Path, entries: list[tuple[Path, str]], manifest: dict[str, Any]) -> None:
    try:
        with zipfile.ZipFile(temp, "x", zipfile.ZIP_STORED) as archive:
            archive.writestr("manifest.json", json.dumps(manifest, indent=1, ensure_ascii=False))
            for path, name in entries:
                archive.write(path, name)
        temp.replace(target)
    except OSError as exc:
        log.error("package %s not written: %s", target, exc)
        temp.unlink(missing_ok=True)


def package(
    terrain: Path | None,
    files: list[Path],
    root: Path | None,
    name: str,
    extra: dict[str, Any] | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Zip a terrain and build outputs into ``packages\\<name>_vNNN.zip`` of today's sandbox folder.

    The zip holds ``manifest.json``, the terrain and the outputs under ``outputs/`` (not compressed:
    it is a container, and writing stays fast). A large one goes on in the background."""
    cfg = cfg or get_config()
    if terrain is None and not files:
        raise GaeaError("nothing_to_package", "No terrain and no outputs", "name a terrain or a finished job")
    folder = today_dir(cfg) / "packages"
    folder.mkdir(parents=True, exist_ok=True)
    target = next_version(folder, clean_name(name), suffix=".zip")
    entries: list[tuple[Path, str]] = []
    if terrain is not None:
        entries.append((terrain, terrain.name))
    for path in files:
        inside = path.relative_to(root).as_posix() if root and path.is_relative_to(root) else path.name
        entries.append((path, f"outputs/{inside}"))
    total = sum(p.stat().st_size for p, _ in entries)
    manifest = {
        "name": target.stem,
        "created": datetime.now().isoformat(timespec="seconds"),
        "made_by": "gaea-mcp",
        "terrain": terrain.name if terrain else None,
        "files": [{"name": n, "bytes": p.stat().st_size} for p, n in entries],
        **(extra or {}),
    }
    temp = target.with_name(target.name + ".tmp")
    target.touch(exist_ok=False)  # the name is taken from now on
    worker = threading.Thread(
        target=_zip_all, args=(target, temp, entries, manifest), name="gaea-package", daemon=True
    )
    worker.start()
    worker.join(ZIP_WAIT_S)
    return {"path": target, "files": len(entries), "bytes": total, "writing": worker.is_alive()}


def make_river(
    image_path: str,
    name: str | None = None,
    depth_m: float = 0.6,
    start: list[float] | None = None,
    end: list[float] | None = None,
    width_m: float | None = None,
    relief_m: float | None = None,
    cfg: Config | None = None,
) -> tuple[Prepared, Path, River]:
    """The river of a height map: its mask, the height map with the bed opened, and the measures.

    The opened map keeps the sidecar of its source, so its scale and altitudes stay known."""
    cfg = cfg or get_config()
    data, source, stem = read_source(image_path, None, cfg)
    path = Path(image_path.strip().strip('"'))
    measured = scale.for_output(path, width_m, relief_m)
    if not measured.known:
        raise GaeaError("no_scale", "The width and relief are unknown", "pass width_m and relief_m")
    height = np.clip(to_gray(data), 0.0, 1.0).astype(np.float32)
    height_m = height * measured.relief_m
    found = find_river(
        height_m,
        measured.width_m,
        depth_m,
        inlet=(start[0], start[1]) if start else None,
        outlet=(end[0], end[1]) if end else None,
    )
    opened = found.carve(height_m, measured.width_m / height.shape[1]) / measured.relief_m
    base = clean_name(name or f"{stem}_river")
    mask = save_gray16(found.mask.astype(np.float32), inputs_dir(cfg), f"{base}_mask")
    ground = save_gray16(opened, inputs_dir(cfg), f"{base}_height")
    meta = dict(read_sidecar(path) or {})
    if meta:
        meta["transforms"] = [*meta.get("transforms", []), {"op": "open_river_bed", "depth_m": depth_m}]
    else:
        meta = {
            "kind": "heightmap",
            "auto_width_m": measured.width_m,
            "relief_m": measured.relief_m,
            "base_altitude_m": measured.base_m,
            "max_altitude_m": None if measured.base_m is None else measured.base_m + measured.relief_m,
        }
    write_sidecar(ground, meta)
    numbers = {
        "width_m": measured.width_m,
        "opened_height": str(ground),
        "length_m": round(found.length_m, 1),
        "fall_m": round(found.fall_m, 2),
        "covered_pct": round(100 * found.covered, 1),
        "area_m2": round(float(found.mask.sum()) * (measured.width_m / height.shape[1]) ** 2),
    }
    made = Prepared(mask, height.shape[1], height.shape[0], source, notes=list(found.notes), metadata=numbers)
    return made, ground, found
