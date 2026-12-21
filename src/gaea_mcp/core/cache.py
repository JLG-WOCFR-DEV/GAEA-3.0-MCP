"""Project-scoped cache inspection and confirmed cleanup.

Author: Jérôme Le Gousse (JLG-WOCFR-DEV)

Separates every file inside a known project or sandbox day folder into four explicit categories:
- ``terrains``: saved ``.terrain`` files (protected)
- ``inputs``: imported/prepared heightmaps, DEMs and ``.meta.json`` sidecars (protected)
- ``outputs``: build outputs, manifests and job records (protected)
- ``regenerable_cache``: previews, ``.build.terrain`` copies, ``.tmp`` files and project-local
  cache directories (removable only after preview and explicit user confirmation)

Safety guardrails:
- Refuses shared directories (Gaea install, global cache, code repo, home/workspace/sandbox/promote
  roots) and unknown outside folders.
- Refuses symlinks and junctions escaping the project directory (never follows or deletes links).
- Refuses any cache path currently used by a queued or running Swarm build.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from ..config import Config, get_config
from .errors import GaeaError
from .graph import node_kind
from .housekeeping import ARCHIVE_DIR, _is_link, show_size, tree_size
from .sandbox import DAY, clean_name
from .serializer import read_terrain
from .skeleton import nodes
from .swarm import ACTIVE, BUILD_COPY, SIDE_FILES, get_manager

CACHE_DIR_NAMES = frozenset({"cache", ".cache", ".gaea_cache", "bakecache", "thumbnails"})
CACHE_SUFFIXES = frozenset({".tmp", ".cache", ".bak"})
INPUT_NODE_KINDS = frozenset({"File", "Import"})


def _shared_roots(cfg: Config) -> set[Path]:
    roots = {
        cfg.home.resolve(),
        cfg.workspace.resolve(),
        cfg.sandbox_dir.resolve(),
        cfg.data_dir.resolve(),
        cfg.log_dir.resolve(),
        cfg.code_dir.resolve(),
        (cfg.workspace / ARCHIVE_DIR).resolve(),
        (cfg.workspace / "macros").resolve(),
        (cfg.workspace / "presets").resolve(),
    }
    if cfg.gaea_found:
        roots.add(cfg.gaea_path.resolve())
        roots.add((cfg.gaea_path / "Data").resolve())
        roots.add((cfg.gaea_path / "Data" / "Cache").resolve())
    for promote_root in cfg.promote_dirs:
        roots.add(promote_root.resolve())
    return roots


def resolve_project_dir(target: str, cfg: Config | None = None) -> Path:
    """Resolve a project name, sandbox day name, or explicit project folder path.

    Refuses shared roots, Gaea install folders, unknown external folders, and links.
    """
    cfg = cfg or get_config()
    text = target.strip().strip('"')
    if not text:
        raise GaeaError("missing_argument", "No project was named", "pass project name or sandbox day folder")

    raw = Path(text)
    if raw.is_absolute():
        candidate = raw
    elif DAY.fullmatch(text):
        candidate = cfg.sandbox_dir / text
    else:
        candidate = cfg.promote_dirs[0] / clean_name(text)

    if _is_link(candidate):
        raise GaeaError(
            "cache_path_refused",
            f"{candidate} is a symlink or junction",
            "pass a real project folder inside the workspace",
        )
    resolved = candidate.resolve()
    if cfg.is_protected(resolved) or resolved in _shared_roots(cfg):
        raise GaeaError(
            "cache_path_refused",
            f"{resolved} is a shared or protected directory and cannot be cleaned",
            "pass a single project subfolder or sandbox day folder",
        )
    if not candidate.is_dir():
        raise GaeaError(
            "unknown_project",
            f"Project folder {candidate} does not exist",
            "pass an existing project name or sandbox day (YYYY-MM-DD)",
        )

    in_sandbox_day = (
        resolved.is_relative_to(cfg.sandbox_dir.resolve())
        and resolved.parent == cfg.sandbox_dir.resolve()
        and DAY.fullmatch(resolved.name) is not None
    )
    in_project = any(
        resolved.is_relative_to(root.resolve()) and resolved != root.resolve() for root in cfg.promote_dirs
    )
    if not (in_sandbox_day or in_project):
        raise GaeaError(
            "cache_path_refused",
            f"{resolved} is outside known project folders and sandbox day folders",
            "pass a project under projects/ or a sandbox day folder (YYYY-MM-DD)",
        )
    return resolved


def _referenced_inputs(project_root: Path) -> set[Path]:
    """Files referenced by File/Import nodes of any .terrain inside ``project_root``."""
    refs: set[Path] = set()
    for terrain in project_root.glob("*.terrain"):
        if _is_link(terrain):
            continue
        try:
            doc = read_terrain(terrain)
        except GaeaError:
            continue
        for node in nodes(doc).values():
            if node_kind(node) not in INPUT_NODE_KINDS:
                continue
            val = node.get("FileName") or node.get("Filename") or node.get("Path")
            if isinstance(val, str) and val:
                try:
                    refs.add(Path(val).resolve())
                except OSError:
                    continue
    return refs


def _busy_path(path: Path) -> str | None:
    """Return active job ID if ``path`` equals, contains, or lies inside a running/queued build."""
    target = path.resolve()
    for job in get_manager().all():
        if job.state not in ACTIVE:
            continue
        for used in (Path(job.terrain).resolve(), Path(job.buildpath).resolve()):
            if used == target or used.is_relative_to(target) or target.is_relative_to(used):
                return job.id
    return None


def scan_project_cache(target: str, cfg: Config | None = None) -> dict[str, Any]:
    """Inspect a project or sandbox day folder and classify terrains, inputs, outputs and cache."""
    cfg = cfg or get_config()
    root = resolve_project_dir(target, cfg)
    referenced = _referenced_inputs(root)

    terrains: list[dict[str, Any]] = []
    inputs: list[dict[str, Any]] = []
    outputs: list[dict[str, Any]] = []
    removable: list[dict[str, Any]] = []
    busy_skipped: list[dict[str, Any]] = []
    refused_links: list[dict[str, Any]] = []

    def record_link(path: Path) -> None:
        try:
            dest = str(path.resolve())
        except OSError:
            dest = "<unresolvable>"
        refused_links.append({"path": str(path), "rel": path.relative_to(root).as_posix(), "target": dest})

    def add_cache(path: Path, reason: str, size: int) -> None:
        rel = path.relative_to(root).as_posix()
        job_id = _busy_path(path)
        if job_id:
            busy_skipped.append(
                {"path": str(path), "rel": rel, "bytes": size, "job": job_id, "reason": reason}
            )
        else:
            removable.append({"path": str(path), "rel": rel, "bytes": size, "reason": reason})

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(root)
        parts_lower = [p.lower() for p in rel_dir.parts]

        # Detect and skip symlinked/junctioned subdirectories (never descend or delete)
        keep_dirs: list[str] = []
        for dname in sorted(dirnames):
            dpath = current / dname
            if _is_link(dpath):
                record_link(dpath)
                continue
            if dname.lower() in CACHE_DIR_NAMES:
                # Verify no escaping link hides inside this local cache dir before listing it
                has_link = False
                for sub_root, sub_dirs, sub_files in os.walk(dpath, followlinks=False):
                    for entry in [*sub_dirs, *sub_files]:
                        ep = Path(sub_root) / entry
                        if _is_link(ep):
                            record_link(ep)
                            has_link = True
                if not has_link:
                    add_cache(dpath, "project cache directory", tree_size(dpath))
                continue
            keep_dirs.append(dname)
        dirnames[:] = keep_dirs

        for fname in sorted(filenames):
            fpath = current / fname
            if _is_link(fpath):
                record_link(fpath)
                continue
            try:
                resolved_file = fpath.resolve()
                if not resolved_file.is_relative_to(root):
                    record_link(fpath)
                    continue
                size = fpath.stat().st_size
            except OSError:
                continue

            rel = fpath.relative_to(root).as_posix()
            suffix = fpath.suffix.lower()

            if fname == BUILD_COPY:
                add_cache(fpath, "Swarm build copy (.build.terrain)", size)
            elif "previews" in parts_lower:
                add_cache(fpath, "regenerable preview thumbnail", size)
            elif suffix in CACHE_SUFFIXES:
                add_cache(fpath, f"temporary/cache file ({suffix})", size)
            elif "inputs" in parts_lower or resolved_file in referenced:
                inputs.append({"path": str(fpath), "rel": rel, "bytes": size})
            elif suffix == ".terrain" and "builds" not in parts_lower:
                terrains.append({"path": str(fpath), "rel": rel, "bytes": size})
            elif "builds" in parts_lower or "outputs" in parts_lower or fname in SIDE_FILES:
                outputs.append({"path": str(fpath), "rel": rel, "bytes": size})
            else:
                # Unknown non-cache files stay protected in outputs/other rather than being deleted
                outputs.append({"path": str(fpath), "rel": rel, "bytes": size})

    return {
        "project": str(root),
        "summary": {
            "terrains_count": len(terrains),
            "terrains_bytes": sum(x["bytes"] for x in terrains),
            "inputs_count": len(inputs),
            "inputs_bytes": sum(x["bytes"] for x in inputs),
            "outputs_count": len(outputs),
            "outputs_bytes": sum(x["bytes"] for x in outputs),
            "removable_count": len(removable),
            "removable_bytes": sum(x["bytes"] for x in removable),
            "busy_skipped_count": len(busy_skipped),
            "refused_links_count": len(refused_links),
        },
        "terrains": terrains,
        "inputs": inputs,
        "outputs": outputs,
        "removable": removable,
        "busy_skipped": busy_skipped,
        "refused_links": refused_links,
    }


def clean_project_cache(target: str, cfg: Config | None = None) -> dict[str, Any]:
    """Delete ONLY verified regenerable cache items inside ``target`` after confirmation."""
    cfg = cfg or get_config()
    plan = scan_project_cache(target, cfg)
    root = Path(plan["project"]).resolve()
    removed = 0
    freed = 0
    skipped: list[str] = [f"{item['rel']}: in use by build {item['job']}" for item in plan["busy_skipped"]]
    skipped += [f"{item['rel']}: refused symlink/junction" for item in plan["refused_links"]]

    for item in plan["removable"]:
        path = Path(item["path"])
        if _is_link(path):
            skipped.append(f"{item['rel']}: symlink/junction refused")
            continue
        try:
            resolved = path.resolve()
        except OSError:
            skipped.append(f"{item['rel']}: unresolvable path")
            continue
        if not resolved.is_relative_to(root) or resolved == root:
            skipped.append(f"{item['rel']}: escapes project root")
            continue
        job_id = _busy_path(resolved)
        if job_id:
            skipped.append(f"{item['rel']}: in use by build {job_id}")
            continue
        try:
            size = tree_size(path)
            if path.is_dir():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
            removed += 1
            freed += size
        except OSError as exc:
            skipped.append(f"{item['rel']}: {exc}")

    # Clean emptied previews/ directory if present
    previews_dir = root / "previews"
    if previews_dir.is_dir() and not _is_link(previews_dir):
        try:
            previews_dir.rmdir()
        except OSError:
            pass

    return {
        "project": str(root),
        "removed": removed,
        "freed_bytes": freed,
        "freed_human": show_size(freed),
        "skipped": skipped,
    }
