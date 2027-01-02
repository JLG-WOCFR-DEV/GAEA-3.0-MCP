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
CACHE_DIR_NAMES = frozenset({"cache", ".cache", ".gaea_cache", "bakecache", ".buildartifacts"})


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


def terrain_bake_dir(doc: dict[str, Any], terrain_path: Path | None) -> Path | None:
    """Gaea 3's per-terrain bake folder: ``<terrain.parent>/Cache/Bakes/<terrain.stem>_<doc['Id']>``."""
    if terrain_path is None or not is_gaea3(doc):
        return None
    doc_id = str(doc.get("Id") or "").strip()
    if not doc_id:
        return None
    return terrain_path.parent / "Cache" / "Bakes" / f"{terrain_path.stem}_{doc_id}"


def valid_bake_dir(doc: dict[str, Any], terrain_path: Path | None) -> Path | None:
    """Return ``terrain_bake_dir`` when every ``Baked`` node has non-empty, up-to-date cache on disk.

    Returns ``None`` if any ``Baked`` node is missing its ``.bin``/``.meta`` files, or if the
    ``.terrain`` file on disk is newer than any bake file (meaning the terrain was edited after baking).
    """
    bdir = terrain_bake_dir(doc, terrain_path)
    if bdir is None or terrain_path is None or not bdir.is_dir() or bdir.is_symlink() or bdir.is_junction():
        return None
    baked_ids = [
        node.get("Id")
        for node in nodes(doc).values()
        if node.get("StateOverride") == "Baked" and node.get("Id") is not None
    ]
    if not baked_ids:
        return None
    try:
        terrain_mtime = terrain_path.stat().st_mtime
    except OSError:
        return None
    for nid in baked_ids:
        bin_file = bdir / f"{nid}_Out.bin"
        meta_file = bdir / f"{nid}_Out.meta"
        try:
            if not bin_file.is_file() or not meta_file.is_file():
                return None
            bin_stat = bin_file.stat()
            meta_stat = meta_file.stat()
            if bin_stat.st_size <= 0 or meta_stat.st_size <= 0:
                return None
            if terrain_mtime > bin_stat.st_mtime or terrain_mtime > meta_stat.st_mtime:
                return None
        except OSError:
            return None
    return bdir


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

    bdir = terrain_bake_dir(doc, terrain_path)
    bakes_ready = valid_bake_dir(doc, terrain_path) is not None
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
        "bakes_ready_for_swarm": bakes_ready,
        "terrain_bake_dir": str(bdir) if bdir is not None else None,
        "cache_inventory": {
            "gaea_global_cache": _dir_inventory(cfg.gaea_path / "Data" / "Cache", read_only=True),
            "local_caches": local_caches,
        },
        "swarm_note": (
            "GUI bakes verified on disk and ready for Swarm reuse (use_cache=true; skipped when seed or "
            "variables override the graph)."
            if bakes_ready
            else "Swarm 3.0.0.3000 does not write bake cache data to disk; bake in the Gaea GUI to reuse "
            "(Gaea keys Cache/Bakes by <terrain.stem>_<Id>, so saving a new _vNNN version needs a re-bake)."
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
