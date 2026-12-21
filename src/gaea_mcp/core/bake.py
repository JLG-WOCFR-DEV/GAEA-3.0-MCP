"""Bake state inspection, BakeResolution editing and safe unbake for Gaea 3/2 terrains.

Author: Jérôme Le Gousse (JLG-WOCFR-DEV)

Empirical fact verified on Gaea 3.0.0.3000 Pro:
- ``Gaea.Swarm.exe`` does NOT populate ``Data\\Cache`` during headless builds.
- Marking a node ``StateOverride="Baked"`` without GUI-generated cache data causes Swarm to fail
  with exit code 1 when ``--IgnoreCache`` is omitted.
- Therefore, this module exposes read-only bake/cache state inspection, ``BakeResolution`` updates,
  and ``unbake`` (clearing ``StateOverride="Baked"``), and intentionally does NOT expose headless
  node baking.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import Config, get_config
from . import builddef as bd
from .errors import GaeaError
from .graph import node_kind
from .housekeeping import tree_size
from .skeleton import asset, is_gaea3, nodes

BAKE_RESOLUTIONS = (512, 1024, 2048, 4096, 8192, 16384)
CACHE_DIR_NAMES = frozenset({"cache", ".cache", ".gaea_cache", "bakecache"})


def _dir_inventory(folder: Path, read_only: bool) -> dict[str, Any]:
    if not folder.is_dir():
        return {"path": str(folder), "exists": False, "files": 0, "bytes": 0, "read_only": read_only}
    files = sum(1 for p in folder.rglob("*") if p.is_file() and not p.is_symlink())
    return {
        "path": str(folder),
        "exists": True,
        "files": files,
        "bytes": tree_size(folder),
        "read_only": read_only,
    }


def read_bake_state(
    doc: dict[str, Any], terrain_path: Path | None = None, cfg: Config | None = None
) -> dict[str, Any]:
    """Inspect build/bake/preview resolutions, runtime cache flags, baked nodes and cache files."""
    cfg = cfg or get_config()
    part = asset(doc)
    raw_build = part.get("BuildDefinition")
    build: dict[str, Any] = raw_build if isinstance(raw_build, dict) else {}
    raw_sizing = build.get("Sizing")
    sizing: dict[str, Any] = raw_sizing if isinstance(raw_sizing, dict) else {}
    raw_runtime = build.get("Runtime")
    runtime: dict[str, Any] = raw_runtime if isinstance(raw_runtime, dict) else {}
    raw_state = part.get("State")
    state: dict[str, Any] = raw_state if isinstance(raw_state, dict) else {}

    baked_nodes: list[dict[str, Any]] = []
    overridden_nodes: list[dict[str, Any]] = []
    for node in nodes(doc).values():
        state_ov = node.get("StateOverride")
        res_ov = node.get("OverrideResolution")
        locked = bool(node.get("IsLocked"))
        thumb = node.get("Thumbprint")
        entry = {
            "id": node.get("Id"),
            "name": node.get("Name"),
            "type": node_kind(node),
            "state_override": state_ov,
            "override_resolution": res_ov,
            "is_locked": locked,
            "thumbprint": thumb,
        }
        if state_ov == "Baked":
            baked_nodes.append(entry)
        elif state_ov == "Bypassed" or res_ov is not None or locked:
            overridden_nodes.append(entry)

    local_caches: list[dict[str, Any]] = []
    if terrain_path is not None and terrain_path.parent.is_dir():
        for child in sorted(terrain_path.parent.iterdir(), key=lambda p: p.name.lower()):
            if child.is_dir() and not child.is_symlink() and child.name.lower() in CACHE_DIR_NAMES:
                local_caches.append(_dir_inventory(child, read_only=False))

    return {
        "gaea_major": 3 if is_gaea3(doc) else 2,
        "build_sizing": {
            "resolution": bd.resolution(doc),
            "bake_resolution": sizing.get("BakeResolution") if sizing else build.get("BakeResolution"),
            "bucket_resolution": sizing.get("BucketResolution"),
            "edge_blending": sizing.get("EdgeBlending"),
        },
        "state_resolutions": {
            "bake_resolution": state.get("BakeResolution"),
            "preview_resolution": state.get("PreviewResolution"),
            "hd_resolution": state.get("HDResolution"),
        },
        "runtime_cache": {
            "preserve_tiled_cache": runtime.get("PreserveTiledCache"),
            "persist_on_save": runtime.get("PersistOnSave"),
        },
        "baked_nodes": baked_nodes,
        "overridden_nodes": overridden_nodes,
        "cache_inventory": {
            "gaea_global_cache": _dir_inventory(cfg.gaea_path / "Data" / "Cache", read_only=True),
            "local_caches": local_caches,
        },
        "swarm_note": (
            "Swarm 3.0.0.3000 runs headless builds with --IgnoreCache and does not write bake cache "
            "data to disk; node baking must be performed inside the Gaea GUI."
        ),
    }


def set_bake_resolution(doc: dict[str, Any], resolution: int) -> dict[str, int]:
    """Update ``BakeResolution`` in both ``BuildDefinition.Sizing`` (Gaea 3) and ``State``."""
    if resolution not in BAKE_RESOLUTIONS:
        raise GaeaError(
            "bad_resolution",
            f"BakeResolution {resolution} is not valid",
            "use one of " + ", ".join(str(r) for r in BAKE_RESOLUTIONS),
        )
    part = asset(doc)
    build = part.get("BuildDefinition")
    if isinstance(build, dict):
        if isinstance(build.get("Sizing"), dict):
            build["Sizing"]["BakeResolution"] = resolution
        elif "BakeResolution" in build:
            build["BakeResolution"] = resolution
    state = part.get("State")
    if isinstance(state, dict):
        state["BakeResolution"] = resolution
    return {"bake_resolution": resolution}


def unbake_node(doc: dict[str, Any], node: dict[str, Any]) -> str:
    """Clear ``StateOverride='Baked'`` on a node so it rebuilds cleanly."""
    if node.get("StateOverride") != "Baked":
        raise GaeaError(
            "not_baked",
            f"Node {node.get('Id')} ({node.get('Name')}) is not marked as Baked",
            "use inspect bake_state to list baked nodes",
        )
    del node["StateOverride"]
    return f"unbaked node {node.get('Id')} ({node.get('Name')})"
