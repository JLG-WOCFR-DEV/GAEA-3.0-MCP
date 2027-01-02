"""Read build outputs and turn them into small previews and height statistics.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Formats read: PNG (8 and 16 bit), TIFF (8, 16, 32 bit, via tifffile), JPEG, and OpenEXR as Gaea writes
it: scan lines, FLOAT/HALF/UINT channels, no compression or ZIP (a 512 px Gaea EXR is 4 bytes a pixel
plus header: channel ``Y``, compression 0). Other EXR kinds are refused with a hint to export PNG16.

A height map is shown as a hillshade (sun from 315°, 45° high) blended with the height; a mask as
plain grey; a colour map as it is. Slopes and shading use the terrain's own width and relief
(``scale.for_output``), so a preview shows the proportions the build has.
Previews are 512 px JPEG at quality 80 unless asked otherwise.
"""

from __future__ import annotations

import io
import math
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image as PILImage

from .errors import GaeaError
from .scale import DEFAULT, TerrainScale

IMAGE_SUFFIXES = (".png", ".tif", ".tiff", ".exr", ".jpg", ".jpeg")
EXR_MAGIC = 20000630
EXR_TYPES = {0: np.dtype("<u4"), 1: np.dtype("<f2"), 2: np.dtype("<f4")}
SUN_AZIMUTH, SUN_ALTITUDE = 315.0, 45.0
FLAT_SLOPE_DEG = 0.5
LOW_RANGE = 0.05
PERCENTILES = (1, 5, 25, 50, 75, 95, 99)
COVER_LEVELS = (0.1, 0.5, 0.9)  # mask coverage: the share of pixels at or above these values
CONSTANT_RANGE = 1.5 / 65535.0  # one 16-bit step: anything narrower is a constant picture
FAINT_P99 = 0.25  # a mask whose brightest 1% starts below this reads as black


@dataclass
class Loaded:
    data: np.ndarray  # float32, H×W (one channel) or H×W×3 (colour), values as stored / scaled to 0..1
    source: str  # "uint8", "uint16", "float32", …
    channels: int

    @property
    def is_color(self) -> bool:
        return self.data.ndim == 3


def _bad(path: Path, why: str, fix: str = "export the node as PNG16 or TIFF16") -> GaeaError:
    return GaeaError("image_unreadable", f"{path.name}: {why}", fix)


def _parse_exr_header(buf: bytes, path: Path) -> tuple[dict[str, bytes], list[tuple[str, np.dtype]], int]:
    if len(buf) < 16 or struct.unpack_from("<i", buf, 0)[0] != EXR_MAGIC:
        raise _bad(path, "not an OpenEXR file")
    flags = struct.unpack_from("<i", buf, 4)[0]
    if flags & 0x1E00:  # tiled, long names, deep data, multi-part
        raise _bad(path, "tiled or multi-part EXR is not supported")
    pos = 8
    attrs: dict[str, bytes] = {}
    while buf[pos] != 0:
        end = buf.index(b"\0", pos)
        name = buf[pos:end].decode("latin-1")
        pos = end + 1
        end = buf.index(b"\0", pos)
        pos = end + 1
        size = struct.unpack_from("<i", buf, pos)[0]
        attrs[name] = buf[pos + 4 : pos + 4 + size]
        pos += 4 + size
    pos += 1
    channels: list[tuple[str, np.dtype]] = []
    block, at = attrs["channels"], 0
    while block[at] != 0:
        end = block.index(b"\0", at)
        kind = struct.unpack_from("<i", block, end + 1)[0]
        x_step, y_step = struct.unpack_from("<ii", block, end + 9)
        if x_step != 1 or y_step != 1 or kind not in EXR_TYPES:
            raise _bad(path, "sub-sampled or unknown channel type")
        channels.append((block[at:end].decode("latin-1"), EXR_TYPES[kind]))
        at = end + 17
    return attrs, channels, pos


def image_dimensions(path: Path) -> tuple[int, int]:
    """Return ``(height, width)`` of an image output by reading only its header."""
    suffix = path.suffix.lower()
    if suffix == ".exr":
        with path.open("rb") as fh:
            head = fh.read(16384)
        attrs, _, _ = _parse_exr_header(head, path)
        x0, y0, x1, y1 = struct.unpack("<4i", attrs["dataWindow"])
        return (y1 - y0 + 1, x1 - x0 + 1)
    if suffix in (".tif", ".tiff"):
        import tifffile

        with tifffile.TiffFile(path) as tif:
            shape = tif.pages[0].shape
        return (int(shape[0]), int(shape[1]))
    with PILImage.open(path) as img:
        return (img.height, img.width)


def read_exr(path: Path, step: int = 1) -> np.ndarray:
    """An OpenEXR scan-line image as float32, H×W×C with channels in file (alphabetical) order."""
    if step > 1:
        with path.open("rb") as fh:
            head = fh.read(16384)
            attrs, channels, pos = _parse_exr_header(head, path)
            compression = attrs["compression"][0]
            if compression == 0:
                x0, y0, x1, y1 = struct.unpack("<4i", attrs["dataWindow"])
                width, height = x1 - x0 + 1, y1 - y0 + 1
                fh.seek(pos)
                offsets = struct.unpack(f"<{height}Q", fh.read(height * 8))
                row_bytes = sum(kind.itemsize for _, kind in channels) * width
                sampled_rows = range(0, height, step)
                out_w = len(range(0, width, step))
                out = np.zeros((len(sampled_rows), out_w, len(channels)), dtype=np.float32)
                for out_r, src_r in enumerate(sampled_rows):
                    fh.seek(offsets[src_r] + 8)
                    row_buf = fh.read(row_bytes)
                    at = 0
                    for index, (_, kind) in enumerate(channels):
                        line = np.frombuffer(row_buf, dtype=kind, count=width, offset=at)
                        out[out_r, :, index] = line[::step]
                        at += kind.itemsize * width
                return out
    raw = path.read_bytes()
    attrs, channels, pos = _parse_exr_header(raw, path)
    compression = attrs["compression"][0]
    if compression not in (0, 2, 3):
        raise _bad(path, f"EXR compression {compression} is not supported")
    x0, y0, x1, y1 = struct.unpack("<4i", attrs["dataWindow"])
    width, height = x1 - x0 + 1, y1 - y0 + 1
    lines_per_block = 16 if compression == 3 else 1
    blocks = math.ceil(height / lines_per_block)
    offsets = struct.unpack_from(f"<{blocks}Q", raw, pos)
    row_bytes = sum(kind.itemsize for _, kind in channels) * width
    out = np.zeros((height, width, len(channels)), dtype=np.float32)
    for offset in offsets:
        y, size = struct.unpack_from("<ii", raw, offset)
        data = raw[offset + 8 : offset + 8 + size]
        rows = min(lines_per_block, height - (y - y0))
        if compression and size < rows * row_bytes:
            flat = np.frombuffer(zlib.decompress(data), dtype=np.uint8)
            flat = np.cumsum(flat.astype(np.int64) - np.r_[0, np.full(flat.size - 1, 128)]).astype(np.uint8)
            half = (flat.size + 1) // 2
            mixed = np.empty(flat.size, dtype=np.uint8)
            mixed[0::2], mixed[1::2] = flat[:half], flat[half:]
            data = mixed.tobytes()
        at = 0
        for row in range(rows):
            for index, (_, kind) in enumerate(channels):
                out[y - y0 + row, :, index] = np.frombuffer(data, dtype=kind, count=width, offset=at)
                at += kind.itemsize * width
    return out[::step, ::step] if step > 1 else out


def load_image(path: str | Path, step: int = 1) -> Loaded:
    """A build output as float data: integers scaled to 0..1, floats as stored."""
    path = Path(path)
    suffix = path.suffix.lower()
    step = max(1, int(step))
    if not path.is_file():
        raise GaeaError("file_not_found", f"{path} not found", "use jobs outputs for the file names")
    try:
        if suffix == ".exr":
            data, source = read_exr(path, step=step), "float32"
            if data.shape[2] >= 3:  # channels are stored alphabetically: (A) B G R
                names = [name for name, _ in _exr_channels(path)]
                order = [names.index(c) for c in ("R", "G", "B") if c in names]
                data = data[:, :, order] if len(order) == 3 else data[:, :, :3]
        elif suffix in (".tif", ".tiff"):
            import tifffile

            raw = np.asarray(tifffile.imread(path))
            if step > 1:
                raw = raw[::step, ::step]
            data, source = _scale(raw), str(raw.dtype)
        elif suffix in (".png", ".jpg", ".jpeg"):
            with PILImage.open(path) as image:
                if image.mode in ("P", "LA", "PA", "1"):
                    image = image.convert("RGBA" if "A" in image.mode else "RGB")
                raw = np.asarray(image)
            if step > 1:
                raw = raw[::step, ::step]
            data, source = _scale(raw), str(raw.dtype)
        else:
            raise _bad(path, f"{suffix or 'this'} files cannot be previewed")
    except GaeaError:
        raise
    except Exception as exc:  # noqa: BLE001 - any decoder failure is one error for the caller
        raise _bad(path, f"cannot be read ({exc})") from exc
    if data.ndim == 3 and data.shape[2] == 1:
        data = data[:, :, 0]
    if data.ndim == 3:
        data = data[:, :, :3] if data.shape[2] >= 3 else data[:, :, 0]
    if (
        data.ndim == 3
        and np.array_equal(data[:, :, 0], data[:, :, 1])
        and np.array_equal(data[:, :, 1], data[:, :, 2])
    ):
        data = data[:, :, 0]  # a grey image stored as RGB
    data = np.ascontiguousarray(data, dtype=np.float32)
    if source.startswith("float"):  # whole numbers cannot hold NaN or infinity
        data = np.nan_to_num(data, nan=0.0, posinf=1.0, neginf=0.0)
    return Loaded(data, source, 1 if data.ndim == 2 else 3)


def is_color_file(path: Path) -> bool:
    """True when the file holds three or more channels (read from the header only)."""
    suffix = path.suffix.lower()
    try:
        if suffix == ".exr":
            return len(_exr_channels(path)) >= 3
        if suffix in (".tif", ".tiff"):
            import tifffile

            with tifffile.TiffFile(path) as tif:
                shape = tif.pages[0].shape
            return len(shape) == 3 and shape[-1] >= 3
        with PILImage.open(path) as image:
            return image.mode in ("RGB", "RGBA", "P")
    except Exception:  # noqa: BLE001 - an unreadable file is reported when it is loaded
        return False


def _exr_channels(path: Path) -> list[tuple[str, int]]:
    raw = path.read_bytes()[:4096]
    at = raw.index(b"channels\0chlist\0") + 16 + 4
    out = []
    while raw[at] != 0:
        end = raw.index(b"\0", at)
        out.append((raw[at:end].decode("latin-1"), 0))
        at = end + 17
    return out


def _scale(raw: np.ndarray) -> np.ndarray:
    if raw.dtype == np.uint8:
        return raw.astype(np.float32) / 255.0
    if raw.dtype == np.uint16:
        return raw.astype(np.float32) / 65535.0
    if raw.dtype.kind in "iu":
        return raw.astype(np.float32) / float(np.iinfo(raw.dtype).max)
    return raw.astype(np.float32)


def slope_deg(height: np.ndarray, scale: TerrainScale = DEFAULT) -> np.ndarray:
    """The slope of every pixel in degrees, from the terrain's width and relief in metres."""
    cell = scale.width_m / height.shape[1]
    dy, dx = np.gradient(height.astype(np.float32) * np.float32(scale.relief_m), cell)
    return np.degrees(np.arctan(np.hypot(dx, dy)))


def _pct(part: np.ndarray, digits: int = 1) -> float:
    return round(100.0 * float(np.count_nonzero(part)) / part.size, digits)


def _spread(data: np.ndarray, digits: int) -> dict[str, float]:
    return {
        f"p{q}": round(float(v), digits)
        for q, v in zip(PERCENTILES, np.percentile(data, PERCENTILES), strict=True)
    }


def stats(height: np.ndarray, scale: TerrainScale = DEFAULT) -> dict[str, Any]:
    """Numbers of a height map: range, percentiles, pixels stuck at 0 and at 1, slopes at the real scale."""
    if height.ndim == 3:
        height = height.mean(axis=2)
    low, high = float(height.min()), float(height.max())
    slope = slope_deg(height, scale)
    at_zero, at_one = height <= 0.0, height >= 1.0
    return {
        "min": round(low, 4),
        "max": round(high, 4),
        "mean": round(float(height.mean()), 4),
        "range": round(high - low, 4),
        **_spread(height, 4),
        "at_zero_pct": _pct(at_zero, 2),
        "at_one_pct": _pct(at_one, 2),
        "clipped_pct": _pct(at_zero | at_one),
        "constant": high - low < CONSTANT_RANGE,
        "relief_used_m": round((high - low) * scale.relief_m, 2),
        "flat_pct": _pct(slope < FLAT_SLOPE_DEG),
        "mean_slope_deg": round(float(slope.mean()), 1),
        "p95_slope_deg": round(float(np.percentile(slope, 95)), 1),
        "max_slope_deg": round(float(slope.max()), 1),
    }


def stats_warnings(found: dict[str, Any]) -> list[str]:
    out = []
    if found["constant"]:
        out.append(f"every pixel is {found['min']}: the output is constant (is its node connected?)")
    elif found["range"] < LOW_RANGE:
        out.append(f"height range is only {found['range']}: the terrain is nearly flat (add Autolevel)")
    if not found["constant"]:
        if found["at_zero_pct"] > 5.0:
            out.append(f"{found['at_zero_pct']}% of the pixels are clipped at 0")
        if found["at_one_pct"] > 1.0:
            out.append(f"{found['at_one_pct']}% of the pixels are clipped at 1 (cut-off summits)")
    return out


def mask_stats(mask: np.ndarray) -> dict[str, Any]:
    """Numbers of a mask: coverage at three levels, percentiles, pixels at 0 and at 1."""
    if mask.ndim == 3:
        mask = mask.mean(axis=2)
    low, high = float(mask.min()), float(mask.max())
    return {
        "min": round(low, 4),
        "max": round(high, 4),
        "mean": round(float(mask.mean()), 4),
        **_spread(mask, 4),
        **{f"cover_{round(level * 100)}_pct": _pct(mask >= level, 2) for level in COVER_LEVELS},
        "at_zero_pct": _pct(mask <= 0.0, 2),
        "at_one_pct": _pct(mask >= 1.0, 2),
        "constant": high - low < CONSTANT_RANGE,
    }


def mask_warnings(found: dict[str, Any]) -> list[str]:
    if found["constant"]:
        return [f"every pixel is {found['min']}: the mask is constant and selects nothing"]
    if found["cover_10_pct"] == 0.0:
        return [f"the mask never reaches 0.1 (max {found['max']}): as good as empty"]
    if found["p99"] < FAINT_P99 and found["cover_50_pct"] < 0.5:
        return [
            f"faint mask: 99% of it is below {found['p99']} and {found['cover_50_pct']}% reaches 0.5 "
            "(raise it with a Gamma or Curve node: a few bright pixels keep Autolevel from helping)"
        ]
    if found["cover_50_pct"] > 99.0:
        return ["the mask covers almost everything"]
    return []


def color_stats(color: np.ndarray) -> dict[str, Any]:
    """Numbers of a colour map: mean colour (0-255), brightness and how much the colour varies."""
    data = color if color.ndim == 3 else np.repeat(color[:, :, None], 3, axis=2)
    light = data.mean(axis=2)
    return {
        "mean_rgb": [round(float(v) * 255.0) for v in data.mean(axis=(0, 1))],
        "mean": round(float(light.mean()), 4),
        **_spread(light, 4),
        "variation": round(float(data.std(axis=(0, 1)).max()), 4),
        "constant": float(np.ptp(data, axis=(0, 1)).max()) < 1.5 / 255.0,
        "black_pct": _pct(data.max(axis=2) <= 0.0, 2),
        "white_pct": _pct(data.min(axis=2) >= 1.0, 2),
    }


def color_warnings(found: dict[str, Any]) -> list[str]:
    if found["constant"]:
        return [f"one single colour, rgb {found['mean_rgb']}: the layers or masks have no effect"]
    out = []
    if found["mean"] < 0.1:
        out.append(f"very dark colour map (mean brightness {found['mean']})")
    if found["white_pct"] > 5.0:
        out.append(f"{found['white_pct']}% of the pixels are pure white")
    return out


def hillshade(
    height: np.ndarray,
    azimuth: float = SUN_AZIMUTH,
    altitude: float = SUN_ALTITUDE,
    scale: TerrainScale = DEFAULT,
) -> np.ndarray:
    """Shaded relief 0..1 of a height map with the terrain's real proportions."""
    cell = scale.width_m / height.shape[1]
    dy, dx = np.gradient(height.astype(np.float32) * np.float32(scale.relief_m), cell)
    slope = np.arctan(np.hypot(dx, dy))
    aspect = np.arctan2(dy, -dx)
    sun = math.radians(360.0 - azimuth + 90.0)
    zenith = math.radians(90.0 - altitude)
    shade = np.cos(zenith) * np.cos(slope) + np.sin(zenith) * np.sin(slope) * np.cos(sun - aspect)
    return np.clip(shade, 0.0, 1.0).astype(np.float32)


def _normalise(data: np.ndarray) -> np.ndarray:
    low, high = float(data.min()), float(data.max())
    return (data - low) / (high - low) if high > low else np.zeros_like(data)


def render(loaded: Loaded, mode: str = "auto", scale: TerrainScale = DEFAULT) -> np.ndarray:
    """An 8-bit picture (H×W or H×W×3) of a loaded output. ``mode``: auto | hillshade | gray | color."""
    data = loaded.data
    if mode == "auto":
        mode = "color" if loaded.is_color else "hillshade"
    if mode == "color" and loaded.is_color:
        picture = np.clip(data, 0.0, 1.0)
    else:
        if data.ndim == 3:
            data = data.mean(axis=2)
        if mode == "hillshade":
            picture = 0.75 * hillshade(data, scale=scale) + 0.25 * _normalise(data)
        else:
            picture = _normalise(data)
    return (np.clip(picture, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)


def encode(
    picture: np.ndarray, size: int = 512, png: bool = False, quality: int = 80
) -> tuple[bytes, int, int]:
    """Downscale so the longer side is at most ``size`` and encode; returns (bytes, width, height)."""
    image = PILImage.fromarray(picture)
    if max(image.size) > size:
        scale = size / max(image.size)
        image = image.resize(
            (max(1, round(image.width * scale)), max(1, round(image.height * scale))),
            PILImage.Resampling.LANCZOS,
        )
    buffer = io.BytesIO()
    if png:
        image.save(buffer, format="PNG", optimize=True)
    else:
        image.convert("RGB").save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue(), image.width, image.height


def preview(
    path: str | Path,
    size: int = 512,
    png: bool = False,
    mode: str = "auto",
    scale: TerrainScale = DEFAULT,
) -> dict[str, Any]:
    """Load an output and make its preview; returns bytes, format, sizes and (for height maps) stats."""
    loaded = load_image(path)
    data, width, height = encode(render(loaded, mode, scale), size, png)
    return {
        "data": data,
        "format": "png" if png else "jpeg",
        "width": width,
        "height": height,
        "source_size": (loaded.data.shape[1], loaded.data.shape[0]),
        "source": loaded.source,
        "kind": "color" if loaded.is_color else "height",
        "stats": None if loaded.is_color else stats(loaded.data, scale),
    }
