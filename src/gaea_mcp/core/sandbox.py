"""Where the MCP writes: the sandbox, or next to the user's own files.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Everything the MCP creates goes to ``SANDBOX_DIR\\<YYYY-MM-DD>\\`` (local date): terrains in the day
folder, build outputs in ``builds\\<name>_vNNN\\``, previews in ``previews\\``. Names are versioned
(``name_v001``) and nothing is overwritten. An edit of a file that lives outside the data folder is saved
next to that file; ``save_to`` names any other folder. A folder outside the data folder is written into
only after the user agreed to it once (``files allow_folder``). Never written: the Gaea install and the
folder of this code. Nothing here deletes anything.

Each folder keeps ``.history.json``: for every terrain written there, the file it was made from and
the action that made it. ``graph undo`` / ``redo`` walk that record; no file is changed by them.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from ..config import KNOWN_FOLDERS_FILE, Config, get_config
from .errors import GaeaError
from .serializer import glob_escape, write_terrain
from .skeleton import DATE_FORMAT

log = logging.getLogger("gaea_mcp.sandbox")

HISTORY_FILE = ".history.json"
DAY = re.compile(r"^\d{4}-\d\d-\d\d$")
VERSION = re.compile(r"_v(\d{3,})$")
BAD_NAME = set('<>:"/\\|?*')


def today_dir(cfg: Config | None = None, today: date | None = None) -> Path:
    """Today's sandbox folder (not created here)."""
    cfg = cfg or get_config()
    return cfg.sandbox_dir / (today or date.today()).isoformat()


def day_dirs(cfg: Config | None = None) -> list[Path]:
    """The sandbox day folders, newest first."""
    cfg = cfg or get_config()
    try:
        found = [p for p in cfg.sandbox_dir.iterdir() if p.is_dir() and DAY.match(p.name)]
    except OSError:
        return []
    return sorted(found, key=lambda p: p.name, reverse=True)


def split_version(stem: str) -> tuple[str, int]:
    """``("alpine", 3)`` from ``alpine_v003``; version 0 when the name has none."""
    match = VERSION.search(stem)
    return (stem[: match.start()], int(match.group(1))) if match else (stem, 0)


def clean_name(name: str) -> str:
    """A base name without version suffix and extension; ``bad_name`` when it cannot be a file name."""
    stem = split_version(name.strip().removesuffix(".terrain"))[0].strip()
    if not stem.strip(". ") or BAD_NAME & set(stem) or len(stem) > 80:
        raise GaeaError("bad_name", f"{name!r} is not a usable name", "use letters, digits, - and _ (max 80)")
    return stem


def in_promote_dirs(path: Path, cfg: Config) -> bool:
    resolved = path.resolve()
    return any(resolved.is_relative_to(folder.resolve()) for folder in cfg.promote_dirs)


def known_folders(cfg: Config | None = None) -> list[Path]:
    """Folders outside the data folder that the user has agreed to have written into."""
    cfg = cfg or get_config()
    found = _read_json(cfg.data_dir / KNOWN_FOLDERS_FILE).get("folders", [])
    return [Path(p) for p in found if isinstance(p, str)]


def is_known(folder: Path, cfg: Config | None = None) -> bool:
    """True when ``folder`` is, or lies inside, a folder the user agreed to."""
    resolved = folder.resolve()
    return any(resolved.is_relative_to(known.resolve()) for known in known_folders(cfg))


def allow_folder(folder: Path, cfg: Config | None = None) -> bool:
    """Remember that the user agreed to writing into ``folder``; False when it was known already."""
    cfg = cfg or get_config()
    if not folder.is_absolute():
        raise GaeaError("bad_path", f"{folder} is not a full path", "pass a full folder path")
    if cfg.is_protected(folder):
        raise GaeaError("path_read_only", f"{folder} is never written", "pick a folder of your own")
    if cfg.in_home(folder) or is_known(folder, cfg):
        return False
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    folders = [str(p) for p in known_folders(cfg)] + [str(folder.resolve())]
    _write_json(cfg.data_dir / KNOWN_FOLDERS_FILE, {"folders": folders})
    log.info("folder allowed for writing: %s", folder)
    return True


def needs_consent(folder: Path, cfg: Config | None = None) -> bool:
    """True for a folder outside the data folder that the user has not agreed to yet."""
    cfg = cfg or get_config()
    return not cfg.in_home(folder) and not is_known(folder, cfg)


def check_write_folder(folder: Path, cfg: Config | None = None) -> Path:
    """``folder`` when the MCP may write there; ``path_read_only`` or ``confirm_required`` when not.

    Never written: the Gaea install and the gaea-mcp code folder. A folder outside the data folder that
    was not used before needs the user's yes once (``files allow_folder path=… confirm=true``).
    """
    cfg = cfg or get_config()
    if cfg.is_protected(folder):
        raise GaeaError(
            "path_read_only",
            f"{folder} is never written (the Gaea install and the gaea-mcp code folder are read-only)",
            "omit save_to (sandbox) or name another folder",
        )
    if needs_consent(folder, cfg):
        raise GaeaError(
            "confirm_required",
            f"Needs the user's yes: write into {folder} (a folder outside the data folder, not used before)",
            f'Ask the user in chat; after their yes: files allow_folder path="{folder}" confirm=true, '
            "then repeat this call.",
        )
    return folder


def target_dir(
    save_to: str | None, cfg: Config | None = None, source: Path | None = None, check: bool = True
) -> Path:
    """The folder a terrain is saved in.

    - ``save_to``: a full folder path anywhere, or a project name (a folder in the first ``PROMOTE_DIRS``).
    - no ``save_to``, and ``source`` is a file outside the data folder: next to that file.
    - otherwise today's sandbox folder.
    """
    cfg = cfg or get_config()
    if save_to:
        folder = Path(save_to.strip().strip('"'))
        if not folder.is_absolute():  # a project name
            folder = cfg.promote_dirs[0] / clean_name(save_to)
    elif source is not None and not cfg.in_home(source) and not cfg.is_protected(source):
        folder = source.parent
    else:
        return today_dir(cfg)
    return check_write_folder(folder, cfg) if check else folder


def next_version(folder: Path, name: str, floor: int = 0, suffix: str = ".terrain") -> Path:
    """Next free ``<name>_vNNN<suffix>`` in ``folder``, numbered above ``floor`` and everything there."""
    stem = clean_name(name)
    used = [floor]
    if folder.is_dir():
        for path in folder.glob(f"{glob_escape(stem)}_v*"):
            base, version = split_version(path.stem if path.is_file() else path.name)
            if base.lower() == stem.lower():
                used.append(version)
    return folder / f"{stem}_v{max(used) + 1:03d}{suffix}"


def _terrains(folder: Path) -> list[Path]:
    try:
        return [p for p in folder.glob("*.terrain") if p.is_file()]
    except OSError:
        return []


def resolve_terrain(ref: str, cfg: Config | None = None) -> Path:
    """The terrain a tool argument names: a full path, or a name looked up in the sandbox and projects.

    ``alpine_v003`` is that version; ``alpine`` is the newest version in the newest folder that has one.
    Day folders are searched newest first, then the project folders.
    """
    cfg = cfg or get_config()
    text = ref.strip().strip('"')
    if not text:
        raise GaeaError("missing_file", "No terrain file was named", "pass file")
    path = Path(text)
    if not path.is_absolute() and len(path.parts) > 1:
        raise GaeaError("bad_path", f"{path} is not a full path", "pass a terrain name or a full path")
    if path.is_absolute():
        if path.suffix.lower() != ".terrain" or not path.is_file():
            raise GaeaError("file_not_found", f"{path} is not an existing .terrain file", "use files list")
        return path.resolve()
    stem = text.removesuffix(".terrain")
    base, version = split_version(stem)
    folders = day_dirs(cfg)
    for root in cfg.promote_dirs:
        if root.is_dir():
            folders += sorted(p for p in root.iterdir() if p.is_dir())
    names: list[str] = []
    for folder in folders:
        found = _terrains(folder)
        names += [p.stem for p in found]
        if version:
            exact = [p for p in found if p.stem.lower() == stem.lower()]
            if exact:
                return exact[0].resolve()
            continue
        same = [p for p in found if split_version(p.stem)[0].lower() == base.lower()]
        if same:
            return max(same, key=lambda p: split_version(p.stem)[1]).resolve()
    close = difflib.get_close_matches(stem, sorted(set(names)), n=5, cutoff=0.4)
    raise GaeaError(
        "file_not_found",
        f"No terrain named {ref!r} in the sandbox or the projects",
        ("close: " + ", ".join(close)) if close else "pass a full path, or use files sandbox_list",
    )


def build_dir(terrain: Path, cfg: Config | None = None) -> Path:
    """A new, empty folder for one build of ``terrain``: ``builds/<stem>`` of today, then ``<stem>_r02`` …

    The folder is created here, so two builds asked for at the same moment never share one.
    """
    cfg = cfg or get_config()
    base = today_dir(cfg) / "builds"
    base.mkdir(parents=True, exist_ok=True)
    stem = clean_run_name(terrain.stem)
    for run in range(1, 1000):
        folder = base / (stem if run == 1 else f"{stem}_r{run:02d}")
        try:
            folder.mkdir()
        except FileExistsError:
            continue
        return folder
    raise GaeaError("too_many_builds", f"{stem} has 999 build folders today", "use files sandbox_clean")


def clean_run_name(stem: str) -> str:
    text = "".join("_" if c in BAD_NAME else c for c in stem).strip(". ")
    return text[:80] or "build"


def previews_dir(cfg: Config | None = None) -> Path:
    """Today's folder for preview images (created)."""
    folder = today_dir(cfg or get_config()) / "previews"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


# -- history ---------------------------------------------------------------------------------------


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


def record_history(path: Path, parent: Path | None, action: str) -> None:
    """Note in the folder's history which file ``path`` was made from."""
    history = _read_json(path.parent / HISTORY_FILE)
    history[path.name] = {
        "parent": str(parent) if parent else None,
        "action": action,
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        _write_json(path.parent / HISTORY_FILE, history)
    except OSError as exc:
        log.warning("history not written for %s: %s", path, exc)


def parent_of(path: Path) -> Path | None:
    """The file ``path`` was made from (``graph undo``), when it still exists."""
    entry = _read_json(path.parent / HISTORY_FILE).get(path.name) or {}
    parent = entry.get("parent")
    return Path(parent) if parent and Path(parent).is_file() else None


def children_of(path: Path, cfg: Config | None = None) -> list[Path]:
    """Files made from ``path``, oldest first (``graph redo`` takes the newest)."""
    cfg = cfg or get_config()
    found: list[tuple[str, Path]] = []
    for folder in {path.parent, *day_dirs(cfg)}:
        for name, entry in _read_json(folder / HISTORY_FILE).items():
            if not isinstance(entry, dict) or not entry.get("parent"):
                continue
            if Path(entry["parent"]) == path and (folder / name).is_file():
                found.append((str(entry.get("at", "")), folder / name))
    return [p for _, p in sorted(found)]


# -- saving ----------------------------------------------------------------------------------------


def save_terrain(
    doc: dict[str, Any],
    name: str,
    action: str,
    source: Path | None = None,
    save_to: str | None = None,
    cfg: Config | None = None,
) -> Path:
    """Write ``doc`` as the next version of ``name``: next to ``source`` when that file lives outside the
    data folder, into ``save_to`` when given, else into today's sandbox folder. The version number
    continues from ``source``; nothing is overwritten. Stamps ``DateLastSaved``."""
    cfg = cfg or get_config()
    folder = target_dir(save_to, cfg, source)
    floor = split_version(source.stem)[1] if source is not None else 0
    path = next_version(folder, name, floor)
    doc["Metadata"]["DateLastSaved"] = datetime.now(UTC).strftime(DATE_FORMAT)
    write_terrain(doc, path, overwrite=False, cfg=cfg)
    record_history(path, source, action)
    return path
