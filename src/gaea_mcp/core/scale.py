"""Physical dimensions in metres. Independent of build resolution, regions and base altitude."""

from __future__ import annotations

import math
from typing import Any

from .errors import GaeaError
from .serializer import f32
from .skeleton import asset


def _positive(value: Any) -> bool:
    return (
        isinstance(value, int | float) and not isinstance(value, bool) and 0 < value <= 3.4028234663852886e38
    )


def dimensions(width_m: Any, relief_m: Any) -> dict[str, float]:
    """Validate all three values before a terrain or prepared input is written."""
    if width_m is None or relief_m is None:
        raise GaeaError("missing_argument", "Terrain scale requires both width_m and relief_m")
    if _positive(width_m) and _positive(relief_m):
        width, relief = f32(float(width_m)), f32(float(relief_m))
        if width and relief and _positive(relief / width):
            ratio = f32(relief / width)
            if ratio:
                return {"Width": width, "Height": relief, "Ratio": ratio}
    raise GaeaError(
        "bad_scale",
        "Width, relief and their ratio must be positive finite single-precision numbers",
        "Use metres, e.g. width_m=4096 and relief_m=705.86",
    )


def read(doc: dict[str, Any]) -> dict[str, Any]:
    terrain = asset(doc)["Terrain"]
    return {"width_m": terrain.get("Width"), "relief_m": terrain.get("Height"), "ratio": terrain.get("Ratio")}


def check(doc: dict[str, Any]) -> str | None:
    scale = read(doc)
    if all(value is None for value in scale.values()):
        return None
    try:
        expected = dimensions(scale["width_m"], scale["relief_m"])["Ratio"]
    except GaeaError as exc:
        return exc.message
    ratio = scale["ratio"]
    # Allow older documents rounded to six decimal places, including small ratios.
    if not _positive(ratio) or not math.isclose(
        ratio, expected, rel_tol=1e-6, abs_tol=min(5e-7, expected * 0.01)
    ):
        return f"Terrain.Ratio {ratio!r} differs from Height / Width ({expected})"
    return None
