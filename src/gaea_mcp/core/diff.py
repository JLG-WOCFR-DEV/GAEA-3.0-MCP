"""Structural comparison of two terrain documents (shared-object graphs from the serializer).

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Two documents are graph-equal when they have the same keys in the same order, the same values with the
same JSON types (``1`` is not ``1.0``) and the same sharing: wherever one refers back to an object, the
other refers back to the matching object. ``$id`` numbers play no part (they do not exist in memory).
"""

from __future__ import annotations

from typing import Any

from .serializer import format_float


def diff_docs(a: Any, b: Any, limit: int = 20) -> list[str]:
    """Differences between two documents as short lines (empty list: graph-equal)."""
    out: list[str] = []
    pairs: dict[int, int] = {}
    reverse: dict[int, int] = {}

    def show(value: Any) -> str:
        if isinstance(value, dict):
            return "{…}"
        if isinstance(value, list):
            return f"[{len(value)} items]"
        if isinstance(value, float) and not isinstance(value, bool):
            return format_float(value)
        return repr(value)

    def walk(x: Any, y: Any, where: str) -> None:
        if len(out) >= limit:
            return
        if isinstance(x, dict) and isinstance(y, dict):
            seen_x, seen_y = pairs.get(id(x)), reverse.get(id(y))
            if seen_x is not None or seen_y is not None:
                if seen_x != id(y) or seen_y != id(x):
                    out.append(f"{where}: refers to a different object")
                return
            pairs[id(x)], reverse[id(y)] = id(y), id(x)
            if list(x) != list(y):
                gone = [k for k in x if k not in y]
                new = [k for k in y if k not in x]
                if gone or new:
                    out.append(f"{where}: keys removed {gone} added {new}")
                else:
                    out.append(f"{where}: key order {list(x)} -> {list(y)}")
            for key in x:
                if key in y:
                    walk(x[key], y[key], f"{where}/{key}")
        elif isinstance(x, list) and isinstance(y, list):
            if len(x) != len(y):
                out.append(f"{where}: {len(x)} items -> {len(y)} items")
            for index, (i, j) in enumerate(zip(x, y, strict=False)):
                walk(i, j, f"{where}[{index}]")
        elif type(x) is not type(y) and not (isinstance(x, float) and isinstance(y, float)):
            out.append(f"{where}: {type(x).__name__} {show(x)} -> {type(y).__name__} {show(y)}")
        elif x != y:
            out.append(f"{where}: {show(x)} -> {show(y)}")

    walk(a, b, "")
    return out
