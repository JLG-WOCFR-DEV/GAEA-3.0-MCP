"""Build settings (``Asset.BuildDefinition``) in both file layouts, read and written by Gaea 2 key name.

Gaea 2 keeps the build settings flat (``Resolution``, ``TileResolution``, ``NumberOfTiles`` …). Gaea 3.0
nests them into ``Mode``, ``Scope``, ``Sizing``, ``Tiles`` (with ``Naming``), ``Output`` and ``Runtime``
(seen in all 37 example files of Gaea 3.0.0.3000). The rest of gaea-mcp uses the Gaea 2 names; this
module maps them onto the nested layout when the document has it.
"""

from __future__ import annotations

from typing import Any

from .skeleton import asset

# Gaea 2 key -> path in Gaea 3's nested BuildDefinition
G3_PATHS: dict[str, tuple[str, ...]] = {
    "Type": ("Mode", "Type"),
    "Destination": ("Output", "Destination"),
    "OrganizeFiles": ("Output", "OrganizeFiles"),
    "ColorSpace": ("Output", "ColorSpace"),
    "PostBuildScript": ("Output", "PostBuildScript"),  # unconfirmed in Gaea 3 (no saved file has it)
    "Resolution": ("Sizing", "Resolution"),
    "BakeResolution": ("Sizing", "BakeResolution"),
    "BucketResolution": ("Sizing", "BucketResolution"),
    "EdgeBlending": ("Sizing", "EdgeBlending"),
    "TileResolution": ("Tiles", "Resolution"),
    "NumberOfTiles": ("Tiles", "CountPerAxis"),
    "TileZeroIndex": ("Tiles", "Naming", "ZeroIndex"),
    "TilePattern": ("Tiles", "Naming", "Pattern"),
}


def nested(build: dict[str, Any]) -> bool:
    """True for Gaea 3's layout."""
    return isinstance(build.get("Sizing"), dict)


def definition(doc: dict[str, Any]) -> dict[str, Any]:
    return asset(doc)["BuildDefinition"]


def get(build: dict[str, Any], key: str, default: Any = None) -> Any:
    """A build setting by its Gaea 2 name, from either layout."""
    if not nested(build) or key not in G3_PATHS:
        return build.get(key, default)
    node: Any = build
    for part in G3_PATHS[key]:
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def put(build: dict[str, Any], **values: Any) -> None:
    """Set build settings by their Gaea 2 names, in either layout (missing Gaea 3 sections are created)."""
    if not nested(build):
        build.update(values)
        return
    for key, value in values.items():
        path = G3_PATHS.get(key)
        if path is None:
            build[key] = value
            continue
        node = build
        for part in path[:-1]:
            node = node.setdefault(part, {})
        node[path[-1]] = value


def has(build: dict[str, Any], key: str) -> bool:
    sentinel = object()
    return get(build, key, sentinel) is not sentinel


def resolution(doc: dict[str, Any]) -> int:
    value = get(definition(doc), "Resolution")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def flat(build: dict[str, Any]) -> dict[str, Any]:
    """The settings under their Gaea 2 names (for showing and comparing)."""
    if not nested(build):
        return {k: v for k, v in build.items() if not k.startswith("$")}
    return {key: get(build, key) for key in G3_PATHS if has(build, key)}
