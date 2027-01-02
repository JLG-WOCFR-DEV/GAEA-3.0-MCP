"""Looking after what the MCP wrote: sandbox items, pins, promote, clean-up, archive, rename.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

An **item** is one thing a user would keep or throw away as a whole: a terrain of a
day folder together with its build folders and their previews; a build folder without a terrain in
that day folder; a loose preview; a prepared input. Pins live in ``.pins.json`` of the day folder and
protect the whole item.

Nothing here runs by itself. ``remove_items`` is the only function that deletes, it is only called by
``files sandbox_clean`` after the user confirmed, and it refuses every path outside ``SANDBOX_DIR``.
Promote copies, archive moves into ``WORKSPACE\\_archive``, rename renames in place.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ..config import Config, get_config
from . import imaging, tiles
from .errors import GaeaError
from .sandbox import (
    DAY,
    HISTORY_FILE,
    _read_json,
    _write_json,
    clean_name,
    clean_run_name,
    day_dirs,
    in_promote_dirs,
    next_version,
    record_history,
    resolve_terrain,
    split_version,
    target_dir,
)
from .serializer import glob_escape, read_terrain
from .swarm import ACTIVE, BUILD_ARTIFACTS_DIR, JOB_FILE, SIDE_FILES, get_manager
from .views import output_kinds

log = logging.getLogger("gaea_mcp.housekeeping")

PINS_FILE = ".pins.json"
ARCHIVE_DIR = "_archive"
PARTS = ("builds", "previews", "inputs", "packages")  # sub-folders of a day folder
OWN_FILES = (HISTORY_FILE, PINS_FILE)
COPY_WAIT_S = 3.5  # a promote answers within this time; a large copy goes on in the background
SIZE_CACHE_S = 60.0


@dataclass
class Item:
    """One thing in a sandbox day folder (see the module text)."""

    folder: Path  # the day folder
    kind: str  # terrain | build | preview | input | other
    path: Path
    parts: list[Path] = field(default_factory=list)  # everything that belongs to it, ``path`` first
    pinned: bool = False
    size: int = 0

    @property
    def day(self) -> str:
        return self.folder.name

    @property
    def key(self) -> str:
        """The name of the item inside its day folder (the key in ``.pins.json``)."""
        return self.path.relative_to(self.folder).as_posix()

    @property
    def builds(self) -> list[Path]:
        return [p for p in self.parts if p.parent.name == "builds" and p.is_dir()]

    @property
    def has_build(self) -> bool:
        return bool(self.builds)

    def as_dict(self) -> dict[str, Any]:
        return {
            "date": self.day,
            "name": self.key,
            "kind": self.kind,
            "size": self.size,
            "pinned": self.pinned,
            "has_build": self.has_build,
            "path": str(self.path),
        }


# -- sizes -----------------------------------------------------------------------------------------


def tree_size(path: Path) -> int:
    """Bytes of a file, or of every file below a folder (links are not followed)."""
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            return path.stat().st_size
        total = 0
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if not _is_link(Path(root) / d)]
            for name in files:
                try:
                    total += (Path(root) / name).stat().st_size
                except OSError:
                    continue
        return total
    except OSError:
        return 0


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def show_size(size: float) -> str:
    for unit, step in (("GB", 1 << 30), ("MB", 1 << 20)):
        if size >= step:
            return f"{size / step:.1f} {unit}"
    return f"{max(1, round(size / 1024)) if size else 0} KB"


# -- items -----------------------------------------------------------------------------------------


def _entries(folder: Path) -> list[Path]:
    try:
        return sorted(folder.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []


def read_pins(folder: Path) -> dict[str, Any]:
    return _read_json(folder / PINS_FILE)


def _is_build_of(name: str, stem: str) -> bool:
    run = clean_run_name(stem)
    return name == run or re.fullmatch(re.escape(run) + r"_r\d{2,}", name) is not None


def day_items(folder: Path, sizes: bool = True) -> list[Item]:
    """The items of one day folder: terrains first (with their builds and previews), then the rest."""
    pins = read_pins(folder)
    builds = _entries(folder / "builds")
    previews = _entries(folder / "previews")
    taken: set[Path] = set()
    items: list[Item] = []

    def claim(paths: list[Path]) -> list[Path]:
        taken.update(paths)
        return paths

    def previews_of(folders: list[Path]) -> list[Path]:
        names = tuple(b.name + "__" for b in folders)
        return [p for p in previews if p not in taken and names and p.name.startswith(names)]

    def add(kind: str, path: Path, parts: list[Path]) -> None:
        item = Item(folder, kind, path, [path, *parts])
        item.pinned = item.key in pins
        if sizes:
            item.size = sum(tree_size(p) for p in item.parts)
        items.append(item)

    top = _entries(folder)
    for path in top:
        if path.is_file() and path.suffix.lower() == ".terrain":
            own = claim([b for b in builds if b not in taken and _is_build_of(b.name, path.stem)])
            add("terrain", path, own + claim(previews_of(own)))
    for path in builds:
        if path not in taken:
            add("build", path, claim(previews_of([path])))
    for path in previews:
        if path not in taken:
            add("preview", path, [])
    for path in _entries(folder / "inputs"):
        add("input", path, [])
    for path in _entries(folder / "packages"):
        add("package", path, [])
    for path in top:
        known = path.name in PARTS or path.name in OWN_FILES or path.suffix.lower() in (".terrain", ".tmp")
        if not known:
            add("other", path, [])
    return items


def _age(folder: Path, today: date) -> int:
    return (today - date.fromisoformat(folder.name)).days


def all_items(
    cfg: Config | None = None, days: int | None = None, sizes: bool = True, today: date | None = None
) -> list[Item]:
    """Items of the day folders, newest day first; ``days`` = only the last N days (today is day 1)."""
    cfg = cfg or get_config()
    today = today or date.today()
    out: list[Item] = []
    for folder in day_dirs(cfg):
        if days is None or _age(folder, today) < days:
            out += day_items(folder, sizes)
    return out


def _day_folder(path: Path, cfg: Config) -> Path:
    """The day folder a path lies in; ``not_in_sandbox`` for every other path."""
    root = cfg.sandbox_dir.resolve()
    try:
        inside = path.resolve().relative_to(root)
    except (ValueError, OSError):
        inside = None
    if inside is None or len(inside.parts) < 2 or not DAY.match(inside.parts[0]):
        raise GaeaError(
            "not_in_sandbox", f"{path} is not an item of the sandbox", "files sandbox_list shows the items"
        )
    return root / inside.parts[0]


def find_item(ref: str, cfg: Config | None = None, sizes: bool = False) -> Item:
    """The item a path (anything inside it) or a name (terrain, build folder, file) stands for."""
    cfg = cfg or get_config()
    text = ref.strip().strip('"')
    if not text:
        raise GaeaError("missing_argument", "No item was named", "pass path")
    path = Path(text)
    if path.is_absolute() or len(path.parts) > 1:
        folder = _day_folder(path, cfg)
        wanted = path.resolve()
        for item in day_items(folder, sizes):
            if any(wanted == p.resolve() or wanted.is_relative_to(p.resolve()) for p in item.parts):
                return item
        raise GaeaError("file_not_found", f"{path} does not exist", "files sandbox_list shows the items")
    key = text.lower()
    stem = key.removesuffix(".terrain")
    base, version = split_version(stem)
    for folder in day_dirs(cfg):
        items = day_items(folder, sizes)
        exact = [i for i in items if key in (i.path.name.lower(), i.path.stem.lower(), i.key.lower())]
        exact = exact or [i for i in items if any(key == p.name.lower() for p in i.parts)]
        if exact:
            return exact[0]
        if not version:
            same = [i for i in items if i.kind == "terrain" and split_version(i.path.stem.lower())[0] == base]
            if same:
                return max(same, key=lambda i: split_version(i.path.stem)[1])
    raise GaeaError("file_not_found", f"No sandbox item named {ref!r}", "files sandbox_list shows the items")


def set_pin(item: Item, on: bool) -> bool:
    """Pin or unpin an item; False when nothing changed."""
    pins = read_pins(item.folder)
    if on == (item.key in pins):
        return False
    if on:
        pins[item.key] = {"at": datetime.now().isoformat(timespec="seconds")}
    else:
        del pins[item.key]
    _write_json(item.folder / PINS_FILE, pins)
    item.pinned = on
    return True


# -- size of the whole sandbox ---------------------------------------------------------------------

_size_cache: dict[str, tuple[float, int]] = {}


def sandbox_bytes(cfg: Config | None = None, fresh: bool = False) -> int:
    """Bytes in the sandbox (remembered for a minute: every writing tool asks)."""
    cfg = cfg or get_config()
    key = str(cfg.sandbox_dir)
    cached = _size_cache.get(key)
    if cached and not fresh and time.time() - cached[0] < SIZE_CACHE_S:
        return cached[1]
    total = tree_size(cfg.sandbox_dir) if cfg.sandbox_dir.is_dir() else 0
    _size_cache[key] = (time.time(), total)
    return total


def size_warning(cfg: Config | None = None, fresh: bool = False) -> str | None:
    """The one-line warning for tool results once the sandbox is above ``SANDBOX_MAX_GB``."""
    cfg = cfg or get_config()
    total = sandbox_bytes(cfg, fresh)
    if total <= cfg.sandbox_max_gb * (1 << 30):
        return None
    limit = f"{cfg.sandbox_max_gb:g} GB"
    return f"sandbox holds {show_size(total)} (limit {limit}): files sandbox_clean lists what can go"


def sandbox_size(cfg: Config | None = None) -> dict[str, Any]:
    cfg = cfg or get_config()
    folders = day_dirs(cfg)
    items = all_items(cfg, sizes=False)
    return {
        "bytes": sandbox_bytes(cfg, fresh=True),
        "items": len(items),
        "pinned": sum(1 for i in items if i.pinned),
        "days": len(folders),
        "oldest": folders[-1].name if folders else None,
    }


# -- clean-up --------------------------------------------------------------------------------------


def clean_plan(
    older_than_days: int, cfg: Config | None = None, today: date | None = None
) -> tuple[list[Item], list[Item]]:
    """(items a clean-up would remove, pinned items it keeps) for day folders older than N days.

    Today's folder is never part of it, whatever N is.
    """
    cfg = cfg or get_config()
    today = today or date.today()
    remove: list[Item] = []
    keep: list[Item] = []
    for folder in day_dirs(cfg):
        if _age(folder, today) > max(0, older_than_days):
            for item in day_items(folder):
                (keep if item.pinned else remove).append(item)
    return remove, keep


def _busy(paths: list[Path]) -> str | None:
    """The id of a queued or running build that uses one of these paths."""
    wanted = [p.resolve() for p in paths]
    for job in get_manager().all():
        if job.state in ACTIVE:
            used = [Path(job.terrain).resolve(), Path(job.buildpath).resolve()]
            if any(u == w or u.is_relative_to(w) for u in used for w in wanted):
                return job.id
    return None


def remove_items(items: list[Item], cfg: Config | None = None) -> tuple[int, int, list[str]]:
    """Delete items for good: (items removed, bytes freed, what was skipped and why).

    Only for ``files sandbox_clean`` after the user said yes. Pins are read again, every path is checked
    to lie inside a day folder of ``SANDBOX_DIR``, links are never followed, and a day folder goes only
    when nothing is left in it.
    """
    cfg = cfg or get_config()
    removed = freed = 0
    skipped: list[str] = []
    folders: set[Path] = set()
    for item in items:
        try:  # first of all: every path is a plain path inside the item's own day folder
            for part in item.parts:
                if _day_folder(part, cfg) != item.folder.resolve() or _is_link(part):
                    raise GaeaError("path_not_allowed", f"{part} is not a plain sandbox path", "left alone")
        except GaeaError as exc:
            log.warning("clean: %s left alone: %s", item.path, exc.message)
            skipped.append(f"{item.day} {item.path.name}: {exc.message}")
            continue
        if item.key in read_pins(item.folder):
            skipped.append(f"{item.day} {item.key}: pinned")
            continue
        if _busy(item.parts):
            skipped.append(f"{item.day} {item.key}: a build is using it")
            continue
        try:
            size = sum(tree_size(p) for p in item.parts)
            for part in reversed(item.parts):
                if part.is_dir():
                    shutil.rmtree(part)
                elif part.exists():
                    part.unlink()
        except (OSError, GaeaError) as exc:
            log.warning("clean: %s not removed: %s", item.path, exc)
            skipped.append(f"{item.day} {item.key}: {exc}")
            continue
        removed += 1
        freed += size
        folders.add(item.folder)
        log.info("clean: removed %s (%d bytes)", item.path, size)
    for folder in folders:
        _tidy_day(folder)
    _size_cache.clear()
    return removed, freed, skipped


def _tidy_day(folder: Path) -> None:
    """Drop the emptied sub-folders; drop the day folder with its own records once no item is left."""
    for name in PARTS:
        try:
            (folder / name).rmdir()  # only when empty
        except OSError:
            pass
    if day_items(folder, sizes=False):
        return
    for name in OWN_FILES:
        (folder / name).unlink(missing_ok=True)
    try:
        folder.rmdir()
    except OSError:
        pass


# -- promote ---------------------------------------------------------------------------------------


def _job_record(build: Path) -> dict[str, Any]:
    return _read_json(build / JOB_FILE)


def find_build(terrain: Path, cfg: Config) -> Path | None:
    """The build folder of the newest finished build of ``terrain``."""
    wanted = terrain.resolve()
    found: list[tuple[float, Path]] = []
    for record in cfg.sandbox_dir.glob(f"*/builds/*/{JOB_FILE}"):
        data = _read_json(record)
        if data.get("state") == "done" and data.get("terrain") and Path(data["terrain"]).resolve() == wanted:
            found.append((float(data.get("finished") or 0), record.parent))
    return max(found)[1] if found else None


def build_files(build: Path) -> list[Path]:
    """The output files of a build folder (not the MCP's own records, not a swept terrain copy)."""
    return sorted(
        p
        for p in build.rglob("*")
        if p.is_file()
        and p.name not in SIDE_FILES
        and p.suffix.lower() != ".terrain"
        and not any(part.lower() == BUILD_ARTIFACTS_DIR for part in p.relative_to(build).parts)
    )


def select_outputs(
    build: Path,
    terrain: Path,
    outputs: str | list[str],
    tiles_x: list[int] | None = None,
    tiles_y: list[int] | None = None,
) -> list[Path]:
    """``all`` | ``height`` | ``color`` | file names, optionally filtered to 0-based tile cols/rows."""
    files = tiles.filter_files_by_tiles(build_files(build), tiles_x, tiles_y)
    if outputs == "all":
        return files
    if isinstance(outputs, str) and outputs not in ("height", "color"):
        outputs = [outputs]
    if isinstance(outputs, list):
        chosen: list[Path] = []
        for name in outputs:
            key = name.lower()
            match = [p for p in files if key in (p.name.lower(), p.stem.lower())]
            match = match or [p for p in files if key in p.stem.lower()]
            if not match:
                have = ", ".join(p.name for p in files) or "none"
                raise GaeaError("unknown_output", f"No output matches {name!r}", f"have: {have}")
            chosen += match
        return list(dict.fromkeys(chosen))
    try:
        kinds = output_kinds(read_terrain(terrain))
    except GaeaError:
        kinds = {}
    chosen = []
    for path in files:
        if path.suffix.lower() not in imaging.IMAGE_SUFFIXES:
            continue
        parsed = tiles.parse_tile_stem(path.stem)
        stem_key = (parsed[0] if parsed else path.stem).lower()
        kind = kinds.get(stem_key, "height")
        if kind != "mask" and imaging.is_color_file(path):
            kind = "color"
        if kind == outputs:
            chosen.append(path)
    return chosen


def promote(
    ref: str,
    project: str,
    outputs: str | list[str] | None = None,
    name: str | None = None,
    cfg: Config | None = None,
    overwrite: bool = False,
    tiles_x: list[int] | None = None,
    tiles_y: list[int] | None = None,
) -> dict[str, Any]:
    """Copy a sandbox terrain (and outputs of its build) into a project folder as the next version.

    ``ref`` names a terrain or one of its build folders. The sandbox original stays. Outputs default to
    all files of the newest finished build, when there is one. With ``overwrite`` the newest version
    the project already has of that name is replaced, with its outputs folder (the caller has asked
    the user); a project without one gets a first version as usual.
    """
    cfg = cfg or get_config()
    plan = promote_plan(ref, project, outputs, name, cfg, tiles_x=tiles_x, tiles_y=tiles_y)
    terrain, build, folder, base, chosen = (plan[k] for k in ("terrain", "build", "folder", "base", "chosen"))
    replaced: Path | None = plan["existing"] if overwrite else None
    if replaced is not None:
        target = replaced
        old_outputs = folder / "outputs" / target.stem
        if old_outputs.is_dir():
            shutil.rmtree(old_outputs)
        temp = target.with_name(target.name + ".tmp")
        temp.write_bytes(terrain.read_bytes())
        os.replace(temp, target)
    else:
        target = next_version(folder, base, plan["floor"])
        folder.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as handle:  # never over an existing file
            handle.write(terrain.read_bytes())
    record_history(target, terrain, "promote")
    result: dict[str, Any] = {
        "terrain": target, "source": terrain, "outputs": None, "files": [], "bytes": 0,
        "replaced": replaced is not None,
    }  # fmt: skip
    if chosen and build is not None:
        out_dir = folder / "outputs" / target.stem
        out_dir.mkdir(parents=True)
        pairs = [(p, out_dir / p.relative_to(build)) for p in chosen]
        worker = threading.Thread(target=_copy_all, args=(pairs,), name="gaea-promote", daemon=True)
        worker.start()
        worker.join(COPY_WAIT_S)
        result.update(
            outputs=out_dir,
            files=[p.name for p in chosen],
            bytes=sum(p.stat().st_size for p in chosen),
            copying=worker.is_alive(),
        )
    _size_cache.clear()
    return result


def promote_plan(
    ref: str,
    project: str,
    outputs: str | list[str] | None = None,
    name: str | None = None,
    cfg: Config | None = None,
    tiles_x: list[int] | None = None,
    tiles_y: list[int] | None = None,
) -> dict[str, Any]:
    """What ``promote`` would do, without doing it: source terrain, build, project folder, base name,
    chosen outputs, ``existing`` (the newest version of that name already in the project, or None)."""
    cfg = cfg or get_config()
    item = find_item(ref, cfg)
    given = Path(ref.strip().strip('"'))
    build: Path | None = None  # naming one build folder (by path or by name) picks that build
    if given.is_absolute():
        build = next((b for b in item.builds if given.resolve().is_relative_to(b.resolve())), None)
    else:
        build = next((b for b in item.builds if b.name.lower() == given.name.lower()), None)
    if item.kind == "terrain":
        terrain = item.path
        build = build or find_build(terrain, cfg)
    elif item.kind == "build":
        build = item.path
        terrain = Path(str(_job_record(build).get("terrain") or ""))
        if not terrain.is_file():
            raise GaeaError("file_not_found", f"The terrain of {build.name} is gone", "promote a terrain")
    else:
        raise GaeaError("not_promotable", f"{item.key} is a {item.kind}", "promote a terrain or a build")
    if build is not None:
        swept = sorted(build.glob("*.terrain"))  # a sweep builds an edited copy that lives in its folder
        terrain = swept[0] if swept else terrain
    folder = target_dir(project, cfg, check=False)
    if cfg.is_protected(folder):
        raise GaeaError("path_read_only", f"{folder} is never written", "name a folder of your own")
    base = clean_name(name or terrain.stem)
    chosen: list[Path] = []
    if build is not None:
        chosen = select_outputs(build, terrain, outputs or "all", tiles_x=tiles_x, tiles_y=tiles_y)
    elif outputs or tiles_x is not None or tiles_y is not None:
        raise GaeaError("no_outputs", f"{terrain.name} has no finished build", "build start, then promote")
    floor = 0
    for path in (folder / "outputs").glob(f"{glob_escape(base)}_v*"):
        if split_version(path.name)[0].lower() == base.lower():
            floor = max(floor, split_version(path.name)[1])
    have = [
        p
        for p in folder.glob(f"{glob_escape(base)}_v*.terrain")
        if p.is_file() and split_version(p.stem)[0].lower() == base.lower()
    ]
    existing = max(have, key=lambda p: split_version(p.stem)[1], default=None)
    return {
        "terrain": terrain, "build": build, "folder": folder, "base": base, "chosen": chosen,
        "floor": floor, "existing": existing,
    }  # fmt: skip


def _copy_all(pairs: list[tuple[Path, Path]]) -> None:
    for source, target in pairs:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        except OSError as exc:
            log.error("promote: %s not copied: %s", source, exc)


# -- archive and rename ----------------------------------------------------------------------------


def _family(ref: str, cfg: Config) -> tuple[list[Path], str]:
    """The terrain files a name stands for: one version when it names one, else every version of that
    name in the folder of the newest. Only files in the sandbox or in a project folder."""
    newest = resolve_terrain(ref, cfg)
    if not _in_sandbox(newest, cfg) and not in_promote_dirs(newest, cfg):
        raise GaeaError(
            "not_in_workspace",
            f"{newest} is not in the sandbox or a project folder",
            "only files the MCP wrote can be renamed or archived",
        )
    text = Path(ref.strip().strip('"'))
    base = split_version(newest.stem)[0]
    if text.is_absolute() or len(text.parts) > 1 or split_version(text.name.removesuffix(".terrain"))[1]:
        return [newest], base
    return _versions(newest), base


def _versions(terrain: Path) -> list[Path]:
    """Every version of this terrain's name in its folder."""
    base = split_version(terrain.stem)[0].lower()
    return sorted(p for p in terrain.parent.glob("*.terrain") if split_version(p.stem)[0].lower() == base)


def _in_sandbox(path: Path, cfg: Config) -> bool:
    try:
        return path.resolve().is_relative_to(cfg.sandbox_dir.resolve())
    except OSError:
        return False


def _with_parts(terrains: list[Path], cfg: Config) -> list[tuple[Path, list[Path], bool]]:
    """(terrain, what belongs to it, pinned) for each file."""
    out = []
    for terrain in terrains:
        if _in_sandbox(terrain, cfg):
            item = find_item(str(terrain), cfg)
            out.append((terrain, item.parts[1:], item.pinned))
        else:
            outputs = terrain.parent / "outputs" / terrain.stem
            out.append((terrain, [outputs] if outputs.is_dir() else [], False))
    return out


def _free(path: Path) -> Path:
    number, free = 2, path
    while free.exists():
        free = path.with_name(f"{path.stem}_{number}{path.suffix}")
        number += 1
    return free


def archive_plan(ref: str, cfg: Config | None = None) -> list[Path]:
    """The paths ``archive`` would move (terrains, their builds and previews); refuses pinned and busy."""
    cfg = cfg or get_config()
    terrains, _ = _family(ref, cfg)
    family = _with_parts(terrains, cfg)
    pinned = [t.name for t, _, pin in family if pin]
    if pinned:
        raise GaeaError("pinned", f"{', '.join(pinned)} is pinned", "files unpin first")
    paths = [p for terrain, parts, _ in family for p in (terrain, *parts)]
    job = _busy(paths)
    if job:
        raise GaeaError("busy", f"Build {job} is using it", f"wait for it or jobs cancel job={job}")
    return paths


def archive(ref: str, cfg: Config | None = None) -> list[tuple[Path, Path]]:
    """Move a terrain (all its versions when no version is named) with its builds and previews into
    ``WORKSPACE\\_archive\\<today>\\…``; returns (from, to) per moved path. Nothing is deleted."""
    cfg = cfg or get_config()
    paths = archive_plan(ref, cfg)
    root = cfg.workspace / ARCHIVE_DIR / date.today().isoformat()
    moved: list[tuple[Path, Path]] = []
    for path in paths:
        resolved = path.resolve()
        if _in_sandbox(path, cfg):
            inside = Path("sandbox") / resolved.relative_to(cfg.sandbox_dir.resolve())
        else:
            home = next(d for d in cfg.promote_dirs if resolved.is_relative_to(d.resolve()))
            inside = Path("projects") / resolved.relative_to(home.resolve())
        target = _free(root / inside)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(target))
        moved.append((path, target))
    log.info("archive: %d paths moved to %s", len(moved), root)
    _size_cache.clear()
    return moved


def unarchive(ref: str, cfg: Config | None = None) -> tuple[Path, Path]:
    """Move one archived file or folder back to where it came from; returns (from, to).

    ``ref`` is a path inside ``WORKSPACE\\_archive`` (full, or from the archive folder on), or the name
    of an archived terrain (the newest archive day that has it). A place that is taken again is left
    alone: a terrain comes back as the next version of its name, anything else as ``<name>_2``.
    """
    cfg = cfg or get_config()
    root = (cfg.workspace / ARCHIVE_DIR).resolve()
    given = Path(ref.strip().strip('"'))
    if given.is_absolute():
        source = given
    elif len(given.parts) > 1:
        source = root / given
    else:
        stem = given.name.removesuffix(".terrain").lower()
        found = [p for p in root.glob("*/**/*.terrain") if p.stem.lower() == stem] if root.is_dir() else []
        if not found:
            raise GaeaError(
                "not_archived", f"No archived terrain {ref!r}", f"pass the full path of a file under {root}"
            )
        source = max(found, key=lambda p: (p.relative_to(root).parts[0], p.stat().st_mtime))
    source = source.resolve()
    inside = source.relative_to(root).parts if source.is_relative_to(root) else ()
    if len(inside) < 3 or inside[1] not in ("sandbox", "projects"):
        raise GaeaError(
            "not_archived", f"{source} is not an archived item", f"pass a path under {root}\\<day>\\sandbox"
        )
    if not source.exists():
        raise GaeaError("file_not_found", f"{source} does not exist", f"look in {root}")
    if inside[1] == "sandbox":
        home = cfg.sandbox_dir
    else:
        home = next((d for d in cfg.promote_dirs if (d / inside[2]).is_dir()), cfg.promote_dirs[0])
    target = home.joinpath(*inside[2:])
    if target.exists():
        if source.is_file() and source.suffix == ".terrain":
            target = next_version(target.parent, split_version(target.stem)[0])
        else:
            target = _free(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(target))
    log.info("unarchive: %s -> %s", source, target)
    _size_cache.clear()
    return source, target


def rename(ref: str, new_name: str, cfg: Config | None = None) -> list[tuple[Path, Path]]:
    """Give a terrain another name: every version in its folder, its build folders and previews, and
    the records that point at them (history, pins, job records). Returns (from, to) per terrain."""
    cfg = cfg or get_config()
    found, base = _family(ref, cfg)
    terrains = _versions(found[0])  # a path or one version was named: it is still the whole name
    new = clean_name(new_name)
    if new.lower() == base.lower():
        raise GaeaError("bad_name", f"It is already called {base}", "pass another name")
    moves: list[tuple[Path, Path]] = []  # every path, terrains first
    pairs: list[tuple[Path, Path]] = []
    for terrain, parts, _ in _with_parts(terrains, cfg):
        version = split_version(terrain.stem)[1]
        stem = f"{new}_v{version:03d}" if version else new
        pairs.append((terrain, terrain.with_name(stem + ".terrain")))
        old_run, new_run = clean_run_name(terrain.stem), clean_run_name(stem)
        for part in parts:
            if _in_sandbox(part, cfg):  # builds\<run>[_rNN] and previews\<run>[_rNN]__…
                moves.append((part, part.with_name(new_run + part.name[len(old_run) :])))
            else:  # a project's outputs\<stem>
                moves.append((part, part.with_name(stem)))
    moves = pairs + moves
    taken = [target.name for _, target in moves if target.exists()]
    if taken:
        raise GaeaError("name_taken", f"{', '.join(taken[:3])} already exists", "pass another name")
    job = _busy([source for source, _ in moves])
    if job:
        raise GaeaError("busy", f"Build {job} is using it", f"wait for it or jobs cancel job={job}")
    for source, target in moves:
        source.rename(target)
    _repoint(moves, pairs, cfg)
    return pairs


def _swap(text: str, moves: list[tuple[Path, Path]]) -> str:
    """``text`` (a path) with the renamed part replaced; unchanged when it is not below a moved path."""
    path = Path(text)
    for source, target in moves:
        if path == source:
            return str(target)
        if path.is_relative_to(source):
            return str(target / path.relative_to(source))
    return text


def _repoint(moves: list[tuple[Path, Path]], pairs: list[tuple[Path, Path]], cfg: Config) -> None:
    """After a rename: history, pins and job records name the new paths."""
    folder = pairs[0][0].parent
    names = {source.name: target.name for source, target in pairs}
    folders = {folder, *day_dirs(cfg)}
    for root in cfg.promote_dirs:
        folders.update(p for p in _entries(root) if p.is_dir())
    for place in folders:
        history = _read_json(place / HISTORY_FILE)
        if not history:
            continue
        fresh: dict[str, Any] = {}
        for name, entry in history.items():
            if isinstance(entry, dict) and entry.get("parent"):
                entry["parent"] = _swap(entry["parent"], moves)
            fresh[names.get(name, name) if place == folder else name] = entry
        if fresh != history or list(fresh) != list(history):
            _write_json(place / HISTORY_FILE, fresh)
    pins = read_pins(folder)
    if pins:
        keys = {s.relative_to(folder).as_posix(): t.relative_to(folder).as_posix() for s, t in moves}
        _write_json(folder / PINS_FILE, {keys.get(k, k): v for k, v in pins.items()})
    for _, target in moves:
        record = target / JOB_FILE
        if target.is_dir() and record.is_file():
            data = _read_json(record)
            for key in ("terrain", "buildpath"):
                if data.get(key):
                    data[key] = _swap(data[key], moves)
            data["outputs"] = [_swap(p, moves) for p in data.get("outputs", [])]
            record.write_text(json.dumps(data, indent=1), encoding="utf-8")
    for job in get_manager().all():  # finished jobs of this session
        job.terrain, job.buildpath = _swap(job.terrain, moves), _swap(job.buildpath, moves)
        job.outputs = [_swap(p, moves) for p in job.outputs]
