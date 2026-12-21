"""Read build outputs and turn them into small previews and height statistics.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Formats read: PNG (8 and 16 bit), TIFF (8, 16, 32 bit, via tifffile), JPEG, and OpenEXR as Gaea writes
it: scan lines, FLOAT/HALF/UINT channels, no compression or ZIP (a 512 px Gaea EXR is 4 bytes a pixel
plus header: channel ``Y``, compression 0). Other EXR kinds are refused with a hint to export PNG16.

A height map is shown as a hillshade (sun from 315°, 45° high) blended with the height; a mask as
plain grey; a colour map as it is. Previews are 512 px JPEG at quality 80 unless asked otherwise.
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

IMAGE_SUFFIXES = (".png", ".tif", ".tiff", ".exr", ".jpg", ".jpeg")
EXR_MAGIC = 20000630
EXR_TYPES = {0: np.dtype("<u4"), 1: np.dtype("<f2"), 2: np.dtype("<f4")}
SUN_AZIMUTH, SUN_ALTITUDE = 315.0, 45.0
TERRAIN_WIDTH_M, TERRAIN_HEIGHT_M = 5000.0, 2500.0  # Terrain.Width / Terrain.Height of a new file
FLAT_SLOPE_DEG = 0.5
LOW_RANGE = 0.05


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


def read_exr(path: Path) -> np.ndarray:
    """An OpenEXR scan-line image as float32, H×W×C with channels in file (alphabetical) order."""
    raw = path.read_bytes()
    if len(raw) < 16 or struct.unpack_from("<i", raw, 0)[0] != EXR_MAGIC:
        raise _bad(path, "not an OpenEXR file")
    flags = struct.unpack_from("<i", raw, 4)[0]
    if flags & 0x1E00:  # tiled, long names, deep data, multi-part
        raise _bad(path, "tiled or multi-part EXR is not supported")
    pos = 8
    attrs: dict[str, bytes] = {}
    while raw[pos] != 0:
        end = raw.index(b"\0", pos)
        name = raw[pos:end].decode("latin-1")
        pos = end + 1
        end = raw.index(b"\0", pos)
        pos = end + 1
        size = struct.unpack_from("<i", raw, pos)[0]
        attrs[name] = raw[pos + 4 : pos + 4 + size]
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
    return out


def load_image(path: str | Path) -> Loaded:
    """A build output as float data: integers scaled to 0..1, floats as stored."""
    path = Path(path)
    suffix = path.suffix.lower()
    if not path.is_file():
        raise GaeaError("file_not_found", f"{path} not found", "use jobs outputs for the file names")
    try:
        if suffix == ".exr":
            data, source = read_exr(path), "float32"
            if data.shape[2] >= 3:  # channels are stored alphabetically: (A) B G R
                names = [name for name, _ in _exr_channels(path)]
                order = [names.index(c) for c in ("R", "G", "B") if c in names]
                data = data[:, :, order] if len(order) == 3 else data[:, :, :3]
        elif suffix in (".tif", ".tiff"):
            import tifffile

            raw = np.asarray(tifffile.imread(path))
            data, source = _scale(raw), str(raw.dtype)
        elif suffix in (".png", ".jpg", ".jpeg"):
            with PILImage.open(path) as image:
                if image.mode in ("P", "LA", "PA", "1"):
                    image = image.convert("RGBA" if "A" in image.mode else "RGB")
                raw = np.asarray(image)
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
    data = np.nan_to_num(np.ascontiguousarray(data, dtype=np.float32), nan=0.0, posinf=1.0, neginf=0.0)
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


def stats(height: np.ndarray) -> dict[str, float]:
    """min, max, mean, flat % (slope under 0.5°) and clipped % (at 0 or below, at 1 or above)."""
    if height.ndim == 3:
        height = height.mean(axis=2)
    low, high = float(height.min()), float(height.max())
    cell = TERRAIN_WIDTH_M / height.shape[1]
    dy, dx = np.gradient(height.astype(np.float64) * TERRAIN_HEIGHT_M, cell)
    slope = np.degrees(np.arctan(np.hypot(dx, dy)))
    clipped = np.count_nonzero((height <= 0.0) | (height >= 1.0)) / height.size
    return {
        "min": round(low, 4),
        "max": round(high, 4),
        "mean": round(float(height.mean()), 4),
        "range": round(high - low, 4),
        "flat_pct": round(100.0 * float(np.count_nonzero(slope < FLAT_SLOPE_DEG)) / height.size, 1),
        "clipped_pct": round(100.0 * clipped, 1),
        "mean_slope_deg": round(float(slope.mean()), 1),
    }


def stats_warnings(found: dict[str, float]) -> list[str]:
    out = []
    if found["range"] < LOW_RANGE:
        out.append(f"height range is only {found['range']}: the terrain is nearly flat (add Autolevel)")
    if found["clipped_pct"] > 5.0:
        out.append(f"{found['clipped_pct']}% of the pixels are clipped at 0 or 1")
    return out


def hillshade(height: np.ndarray, azimuth: float = SUN_AZIMUTH, altitude: float = SUN_ALTITUDE) -> np.ndarray:
    """Shaded relief 0..1 of a height map, with the terrain's real proportions (5000 m wide, 2500 m high)."""
    cell = TERRAIN_WIDTH_M / height.shape[1]
    dy, dx = np.gradient(height.astype(np.float64) * TERRAIN_HEIGHT_M, cell)
    slope = np.arctan(np.hypot(dx, dy))
    aspect = np.arctan2(dy, -dx)
    sun = math.radians(360.0 - azimuth + 90.0)
    zenith = math.radians(90.0 - altitude)
    shade = np.cos(zenith) * np.cos(slope) + np.sin(zenith) * np.sin(slope) * np.cos(sun - aspect)
    return np.clip(shade, 0.0, 1.0).astype(np.float32)


def _normalise(data: np.ndarray) -> np.ndarray:
    low, high = float(data.min()), float(data.max())
    return (data - low) / (high - low) if high > low else np.zeros_like(data)


def render(loaded: Loaded, mode: str = "auto") -> np.ndarray:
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
            picture = 0.75 * hillshade(data) + 0.25 * _normalise(data)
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


def preview(path: str | Path, size: int = 512, png: bool = False, mode: str = "auto") -> dict[str, Any]:
    """Load an output and make its preview; returns bytes, format, sizes and (for height maps) stats."""
    loaded = load_image(path)
    data, width, height = encode(render(loaded, mode), size, png)
    return {
        "data": data,
        "format": "png" if png else "jpeg",
        "width": width,
        "height": height,
        "source_size": (loaded.data.shape[1], loaded.data.shape[0]),
        "source": loaded.source,
        "kind": "color" if loaded.is_color else "height",
        "stats": None if loaded.is_color else stats(loaded.data),
    }
