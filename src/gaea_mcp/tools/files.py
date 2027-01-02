"""Tool ``files``: terrain files and versions, the sandbox (pin, promote, clean), presets, macros.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Nothing is deleted except by ``sandbox_clean`` with
``dry_run=false``, and only after the user confirmed the list in an elicitation dialog (the resolver
``confirm_files``); a client without elicitation gets ``confirm_required`` until the call carries
``confirm=true`` (tools/confirm.py). ``archive`` moves into ``WORKSPACE\\_archive`` (``unarchive`` moves
one item back), ``promote`` copies into a project folder or any folder the user names, ``restore`` copies
an old version to a new one.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import shutil
import subprocess
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import psutil
from mcp.server.elicitation import ElicitationResult
from mcp.server.mcpserver import Context, Elicit, MCPServer, Resolve
from pydantic import Field

from ..config import Config, get_config
from ..core import cache as project_cache
from ..core import graph as g
from ..core import housekeeping as hk
from ..core import sandbox as sb
from ..core.errors import GaeaError
from ..core.housekeeping import show_size
from ..core.sandbox import (
    HISTORY_FILE,
    _read_json,
    clean_name,
    day_dirs,
    next_version,
    record_history,
    resolve_terrain,
    split_version,
    today_dir,
)
from ..core.templates import get_templates
from ..core.validator import check
from ..core.views import summary
from ..strict import make_strict
from . import macros
from .common import guard, need, open_terrain, reply, size_lines, to_json, warning_lines
from .confirm import RISKY, Confirm, ask, can_ask, must_confirm
from .create import GraphSpec

log = logging.getLogger("gaea_mcp.tools.files")

FilesAction = Literal[
    "list",
    "versions",
    "restore",
    "rename",
    "archive",
    "unarchive",
    "open_in_gaea",
    "open_folder",
    "save_as_preset",
    "list_macros",
    "inspect_macro",
    "install_macro",
    "sandbox_list",
    "pin",
    "unpin",
    "promote",
    "sandbox_clean",
    "sandbox_size",
    "cache_clean",
    "allow_folder",
]
PRESET_DIR = "presets"
MACRO_DIR = "macros"
LIST_DAYS = 7


# -- where things are ------------------------------------------------------------------------------


def _place(folder: Path, cfg: Config) -> str:
    """``sandbox\\2026-12-09`` or ``projects\\alps`` for a folder, the full path for any other."""
    resolved = folder.resolve()
    for label, roots in (("sandbox", (cfg.sandbox_dir,)), ("projects", cfg.promote_dirs)):
        for root in roots:
            if resolved.is_relative_to(root.resolve()):
                return str(Path(label) / resolved.relative_to(root.resolve()))
    return str(folder)


def _project_dirs(cfg: Config) -> list[Path]:
    out: list[Path] = []
    for root in cfg.promote_dirs:
        if root.is_dir():
            out += sorted(p for p in root.iterdir() if p.is_dir())
    return out


def _terrain_folders(cfg: Config, project: str | None, days: int | None) -> list[Path]:
    if project:
        folder = Path(project) if Path(project).is_absolute() else cfg.promote_dirs[0] / clean_name(project)
        if not folder.is_dir() or not any(
            folder.resolve().is_relative_to(r.resolve()) for r in cfg.promote_dirs
        ):
            names = ", ".join(p.name for p in _project_dirs(cfg)) or "none yet"
            raise GaeaError("unknown_project", f"No project folder {project!r}", f"projects: {names}")
        return [folder]
    recent = [p for p in day_dirs(cfg) if days is None or hk._age(p, datetime.now().date()) < days]
    return recent + _project_dirs(cfg)


def _stamp(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")


# -- list, versions, restore, rename, archive ------------------------------------------------------


def list_terrains(project: str | None, days: int | None, detail: bool) -> str:
    cfg = get_config()
    rows: list[dict[str, Any]] = []
    for folder in _terrain_folders(cfg, project, days or LIST_DAYS):
        names: dict[str, list[Path]] = {}
        for path in folder.glob("*.terrain"):
            names.setdefault(split_version(path.stem)[0].lower(), []).append(path)
        for paths in names.values():
            newest = max(paths, key=lambda p: split_version(p.stem)[1])
            rows.append(
                {
                    "name": split_version(newest.stem)[0],
                    "newest": newest.stem,
                    "versions": len(paths),
                    "where": _place(folder, cfg),
                    "changed": _stamp(newest),
                    "path": str(newest),
                }
            )
    rows.sort(key=lambda r: r["changed"], reverse=True)
    if detail:
        return to_json(rows)
    if not rows:
        return "no terrains yet: create from_spec makes one (it lands in the sandbox)"
    scope = (
        f"project {project}"
        if project
        else f"the last {days or LIST_DAYS} days of the sandbox and the projects"
    )
    lines = [f"{len(rows)} terrains in {scope}:"]
    lines += [f"{r['newest']} ({r['versions']} versions) | {r['where']} | {r['changed']}" for r in rows]
    return reply(lines)


def list_versions(path: str, detail: bool) -> str:
    cfg = get_config()
    base = split_version(resolve_terrain(path, cfg).stem)[0]
    rows: list[dict[str, Any]] = []
    for folder in [*day_dirs(cfg), *_project_dirs(cfg)]:
        history = _read_json(folder / HISTORY_FILE)
        for file in folder.glob("*.terrain"):
            if split_version(file.stem)[0].lower() != base.lower():
                continue
            entry = history.get(file.name) or {}
            parent = Path(entry["parent"]).stem if entry.get("parent") else None
            rows.append(
                {
                    "name": file.stem,
                    "where": _place(folder, cfg),
                    "changed": _stamp(file),
                    "action": entry.get("action"),
                    "from": parent,
                    "path": str(file),
                }
            )
    rows.sort(key=lambda r: (r["changed"], r["name"]), reverse=True)
    if detail:
        return to_json(rows)
    lines = [f"{len(rows)} versions of {base}, newest first:"]
    for row in rows:
        made = f" | {row['action']}" + (f" <- {row['from']}" if row["from"] else "") if row["action"] else ""
        lines.append(f"{row['name']} | {row['where']} | {row['changed']}{made}")
    return reply(lines)


def restore(path: str, version: int | None) -> str:
    """Copy an old version to a new newest version in today's sandbox folder."""
    cfg = get_config()
    source = resolve_terrain(path, cfg)
    name = split_version(source.stem)[0]
    if version:
        source = resolve_terrain(f"{name}_v{version:03d}", cfg)
    floor = 0
    for folder in day_dirs(cfg):
        for file in folder.glob("*.terrain"):
            if split_version(file.stem)[0].lower() == name.lower():
                floor = max(floor, split_version(file.stem)[1])
    folder = today_dir(cfg)
    folder.mkdir(parents=True, exist_ok=True)
    target = next_version(folder, name, floor)
    with target.open("xb") as handle:
        handle.write(source.read_bytes())
    record_history(target, source, "restore")
    return reply(
        [f"restored: {source.stem} -> {target}", f"{target.stem} is now the newest {name}", *size_lines(cfg)]
    )


def rename(path: str, name: str) -> str:
    pairs = hk.rename(path, name)
    newest = max((target for _, target in pairs), key=lambda p: split_version(p.stem)[1])
    old = split_version(pairs[0][0].stem)[0]
    return reply(
        [
            f"renamed: {old} -> {split_version(newest.stem)[0]} "
            f"({len(pairs)} versions, with builds and previews)",
            f"newest: {newest}",
        ]
    )


def _archive_question(path: str) -> str:
    cfg = get_config()
    paths = hk.archive_plan(path, cfg)
    terrains = [p.name for p in paths if p.suffix == ".terrain"]
    size = show_size(sum(hk.tree_size(p) for p in paths))
    shown = ", ".join(terrains[:6]) + (f" +{len(terrains) - 6} more" if len(terrains) > 6 else "")
    return (
        f"Archive {shown} ({len(paths)} paths, {size})?\n"
        f"They are moved to {cfg.workspace / hk.ARCHIVE_DIR}; nothing is deleted."
    )


def archive(path: str, answer: Any = None, confirm: bool = False) -> str:
    question = _archive_question(path)  # pinned, busy or missing: say so before anything else
    if not must_confirm(answer, question, confirm):
        return "not confirmed: nothing was archived"
    moved = hk.archive(path)
    size = sum(hk.tree_size(target) for _, target in moved)
    cfg = get_config()
    lines = [f"archived: {len(moved)} paths ({show_size(size)}) -> {cfg.workspace / hk.ARCHIVE_DIR}"]
    lines += [f"{source.name} -> {target}" for source, target in moved]
    lines.append("nothing was deleted; files unarchive path=<archived path> brings one back")
    return reply(lines, 8)


def unarchive(path: str) -> str:
    source, target = hk.unarchive(path)
    lines = [f"unarchived: {source} -> {target}"]
    if target.name != source.name:
        lines.append(f"its old place was taken: it came back as {target.name}")
    return reply(lines)


# -- Gaea and Explorer -----------------------------------------------------------------------------


def gaea_windows() -> list[str]:
    """Titles of the visible windows of running Gaea.exe processes (window titles only)."""
    try:
        pids = {p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "gaea.exe"}
    except psutil.Error:
        pids = set()
    if not pids:
        return []
    titles: list[str] = []
    user32 = ctypes.windll.user32

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def each(window: int, _: int) -> bool:
        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(ctypes.c_void_p(window), ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(ctypes.c_void_p(window)):
            text = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(ctypes.c_void_p(window), text, 512)
            if text.value:
                titles.append(text.value)
        return True

    user32.EnumWindows(each, 0)
    return titles


def open_in_gaea(path: str) -> str:
    cfg = get_config()
    terrain = resolve_terrain(path, cfg)
    if not cfg.gaea_exe.is_file():
        raise GaeaError("gaea_not_found", f"{cfg.gaea_exe} does not exist", "check GAEA_PATH (gaea doctor)")
    titles = gaea_windows()
    already = [t for t in titles if terrain.stem.lower() in t.lower()]
    if already:
        return reply(
            [
                f"warning: {terrain.name} is already open in Gaea (window: {already[0][:80]})",
                "not opened a second time: two windows on one file overwrite each other",
            ]
        )
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(  # noqa: S603 - list args, no shell, no inherited handles
        [str(cfg.gaea_exe), str(terrain)], cwd=str(cfg.gaea_path), creationflags=flags, close_fds=True
    )
    log.info("open_in_gaea: %s", terrain)
    lines = [f"opening in Gaea: {terrain}"]
    if titles:
        lines.append(f"note: Gaea already has {len(titles)} window(s) open; this is one more")
    if terrain.is_relative_to(cfg.gaea_path.resolve()):
        lines.append("note: this is a read-only example; use Save As in Gaea")
    else:
        lines.append(
            "note: a save in Gaea changes this file; the MCP's next edit makes a new version from it"
        )
    return reply(lines)


def open_folder(path: str | None) -> str:
    cfg = get_config()
    if not path:
        days = day_dirs(cfg)
        folder = days[0] if days else cfg.sandbox_dir
    else:
        given = Path(path.strip().strip('"'))
        if given.is_absolute() or len(given.parts) > 1:
            folder = given if given.is_dir() else given.parent
        else:
            folder = resolve_terrain(path, cfg).parent
    if not folder.is_dir():
        raise GaeaError("file_not_found", f"{folder} is not a folder", "files sandbox_list shows what exists")
    os.startfile(str(folder))  # noqa: S606 - opens Explorer on a folder
    return f"opened in Explorer: {folder}"


# -- presets and macros ----------------------------------------------------------------------------


def save_as_preset(path: str, name: str | None) -> str:
    """Write the terrain's graph as a GraphSpec preset; refused unless the spec rebuilds and validates."""
    cfg = get_config()
    source, doc = open_terrain(path, cfg)
    preset = clean_name(name or source.stem)
    notes: list[str] = []
    templates = get_templates()
    spec = g.to_spec(doc, templates, preset, notes)
    GraphSpec.model_validate(spec)
    check(g.from_spec(spec, templates, cfg, []), cfg)
    folder = cfg.workspace / PRESET_DIR
    target = folder / f"{preset}.json"
    if target.exists():
        raise GaeaError("preset_exists", f"{target} already exists", "pass another name")
    folder.mkdir(parents=True, exist_ok=True)
    data = {
        "name": preset,
        "source": source.name,
        "created": datetime.now().isoformat(timespec="seconds"),
        "notes": notes,
        "spec": spec,
    }
    with target.open("x", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1, ensure_ascii=False)
    facts = summary(doc)
    lines = [
        f"preset: {target}",
        f"{len(spec['nodes'])} nodes, {len(spec['edges'])} wires, {len(spec.get('exports', []))} exports, "
        f"{len(spec.get('variables', []))} variables (of {facts['nodes']} nodes, {facts['wires']} wires)",
        f'use: create from_preset preset={preset} (seed and "<node id>.<Param>" overrides)',
    ]
    return reply(lines + warning_lines(notes))


def _macro_dirs(cfg: Config) -> list[Path]:
    return [cfg.workspace / MACRO_DIR, cfg.gaea_path / "Data" / "Macros"]


def _macro_info(path: Path) -> dict[str, Any]:
    """Name and description from ``metadata.json`` of a .macro (a zip); only that member is read."""
    info: dict[str, Any] = {"file": path.name, "path": str(path), "size": path.stat().st_size}
    if path.name.endswith(macros.SUFFIX):
        info["kind"] = "graph"
        try:
            fragment = macros.load(path)
            info.update(
                name=fragment.graph.name,
                nodes=[(n.id, n.type) for n in fragment.graph.nodes],
                inputs=fragment.inputs,
                output=fragment.output,
            )
        except GaeaError as exc:
            info["note"] = exc.message
        return info
    info["kind"] = "native"
    try:
        with zipfile.ZipFile(path) as archive_:
            members = [entry for entry in archive_.infolist() if entry.filename.casefold() == "metadata.json"]
            payload = [entry for entry in archive_.infolist() if entry.filename.casefold() == "data.bin"]
            if len(members) != 1 or members[0].file_size > 1_000_000:
                return {**info, "note": "expected one metadata.json up to 1 MB"}
            if len(payload) != 1 or not payload[0].file_size:
                info["note"] = "expected one nonempty data.bin"
            meta = json.loads(archive_.read(members[0]).decode("utf-8-sig"))
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, KeyError, RecursionError):
        return {**info, "note": "not a zip with metadata.json"}
    if isinstance(meta, dict):
        lower = {str(k).lower(): v for k, v in meta.items()}
        deps = lower.get("dependentmacros") or []
        if isinstance(deps, dict):
            deps = deps.get("$values", [])
        if isinstance(deps, list) and all(isinstance(d, str) for d in deps):
            info["dependencies"] = deps
        else:
            info["note"] = "invalid DependentMacros"
        for key in ("id", "gaeaversion", "name", "description", "author", "version", "category"):
            if isinstance(lower.get(key), str | int | float):
                info[key] = lower[key]
    if not info.get("id") or not info.get("name"):
        info["note"] = "expected Id and Name in metadata.json"
    return info


def inspect_macro(path: str) -> str:
    source = Path(path.strip().strip('"'))
    if not source.is_file() or not source.name.lower().endswith((".macro", macros.SUFFIX)):
        raise GaeaError("file_not_found", "Pass a .macro or .graph.json path")
    if source.name.lower().endswith(".macro"):
        from ..core.native_macro import validate_native_macro

        return to_json(validate_native_macro(source, get_config()))
    return to_json(_macro_info(source))


def list_macros(detail: bool) -> str:
    cfg = get_config()
    rows = [
        _macro_info(p)
        for folder in _macro_dirs(cfg)
        if folder.is_dir()
        for p in sorted([*folder.glob("*.macro"), *folder.glob("*" + macros.SUFFIX)])
        if p.is_file()
    ]
    if detail:
        return to_json(rows)
    if not rows:
        return reply(["no macros in:", *(str(p) for p in _macro_dirs(cfg))])
    lines = [f"{len(rows)} macros:"]
    for row in rows:
        about = " | ".join(str(row[k])[:60] for k in ("name", "author", "description", "note") if row.get(k))
        lines.append(f"{row['file']} ({show_size(row['size'])}) | {about} | {Path(row['path']).parent}")
    return reply(lines)


def install_macro(path: str) -> str:
    cfg = get_config()
    source = Path(path.strip().strip('"'))
    if source.suffix.lower() != ".macro" or not source.is_file():
        raise GaeaError("file_not_found", f"{source} is not an existing .macro file", "pass the .macro path")
    info = _macro_info(source)
    if info.get("note"):
        raise GaeaError("bad_macro", info["note"])
    folder = cfg.workspace / MACRO_DIR
    target = folder / source.name
    if not cfg.is_allowed(target) or target.resolve().parent != cfg.workspace.resolve() / MACRO_DIR:
        raise GaeaError("bad_path", "Use a local macro directory")
    if target.exists():
        raise GaeaError("macro_exists", f"{target} already exists", "rename the file, or archive the old one")
    folder.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as src, target.open("xb") as dest:
        shutil.copyfileobj(src, dest)
    return reply(
        [
            f"installed: {target}" + (f" ({info['name']})" if info.get("name") else ""),
            f"note: Gaea reads macros from {_macro_dirs(cfg)[1]}; the MCP does not write into the Gaea "
            "folder, copy the file there yourself to see it in Gaea",
        ]
    )


# -- sandbox ---------------------------------------------------------------------------------------


def _item_line(item: hk.Item) -> str:
    marks = [
        m for m, on in (("pinned", item.pinned), ("build", item.has_build and item.kind != "build")) if on
    ]
    kind = "" if item.kind == "terrain" else f" [{item.kind}]"
    return " | ".join([item.day, item.key + kind, show_size(item.size), *marks])


def sandbox_list(days: int | None, pinned_only: bool, detail: bool) -> str:
    cfg = get_config()
    span = days or LIST_DAYS
    items = [i for i in hk.all_items(cfg, span) if i.pinned or not pinned_only]
    if detail:
        return to_json([i.as_dict() for i in items])
    what = "pinned items" if pinned_only else "items"
    total = show_size(sum(i.size for i in items))
    lines = [f"{len(items)} {what} in the last {span} days ({total}): date | name | size | marks"]
    lines += [_item_line(i) for i in items]
    warning = size_lines(cfg, fresh=True)
    return reply([reply(lines, 15 - len(warning)), *warning])


def pin(path: str, on: bool) -> str:
    item = hk.find_item(path, sizes=True)
    changed = hk.set_pin(item, on)
    word = ("pinned" if on else "unpinned") if changed else ("already pinned" if on else "was not pinned")
    extra = f" with {len(item.builds)} builds" if item.builds and item.kind == "terrain" else ""
    lines = [f"{word}: {item.day} {item.key}{extra} ({show_size(item.size)})"]
    if on:
        lines.append("sandbox_clean leaves it alone until it is unpinned")
    return reply(lines)


def _replace_question(path: str, project: str, outputs: Any, name: str | None) -> str | None:
    """The question before ``promote overwrite=true``; None when the project has no version to replace."""
    plan = hk.promote_plan(path, project, outputs, name)
    old: Path | None = plan["existing"]
    if old is None:
        return None
    folder = old.parent / "outputs" / old.stem
    count = sum(1 for p in folder.rglob("*") if p.is_file()) if folder.is_dir() else 0
    parts = f" and its {count} output files" if count else ""
    return (
        f"Replace {old.name}{parts} in project {old.parent.name} with {plan['terrain'].name}?\n"
        f"The old copy cannot be brought back. Without overwrite a new version is added instead.\n{old}"
    )


def _outside_question(path: str, project: str, outputs: Any, name: str | None) -> str | None:
    """The question before a promote into a folder outside the data folder; None for a project folder."""
    cfg = get_config()
    folder = hk.promote_plan(path, project, outputs, name)["folder"]
    if cfg.in_home(folder):
        return None
    return f"Copy into {folder}? It is outside the gaea-mcp data folder ({cfg.home}). Nothing is overwritten."


def allow_folder(path: str, answer: Any = None, confirm: bool = False) -> str:
    """Remember the user's yes to writing new files into a folder outside the data folder."""
    cfg = get_config()
    folder = Path(path.strip().strip('"'))
    if folder.suffix.lower() == ".terrain":
        folder = folder.parent
    if not folder.is_absolute():
        raise GaeaError("bad_path", f"{folder} is not a full path", "pass a full folder path")
    if cfg.is_protected(folder):
        raise GaeaError("path_read_only", f"{folder} is never written", "name a folder of your own")
    if not sb.needs_consent(folder, cfg):
        return f"already allowed: {folder}"
    if not must_confirm(answer, _allow_question(folder), confirm):
        return "not confirmed: the folder was not added"
    sb.allow_folder(folder, cfg)
    return f"allowed: new versions may be written into {folder} (never over an existing file)"


def _allow_question(folder: Path) -> str:
    return (
        f"Let gaea-mcp write new files into {folder}? It is outside the gaea-mcp data folder. "
        "New versions are added next to your files; nothing is overwritten or deleted."
    )


def promote(
    path: str,
    project: str,
    outputs: str | list[str] | None,
    name: str | None,
    overwrite: bool = False,
    answer: Any = None,
    confirm: bool = False,
    tiles_x: list[int] | None = None,
    tiles_y: list[int] | None = None,
) -> str:
    question = _replace_question(path, project, outputs, name) if overwrite else None
    outside = _outside_question(path, project, outputs, name)
    if question is None:
        overwrite = False  # nothing there to replace: a plain promote
    asked = "\n".join(q for q in (question, outside) if q)
    if asked and not must_confirm(answer, asked, confirm):
        return "not confirmed: nothing was promoted"
    done = hk.promote(path, project, outputs, name, overwrite=overwrite, tiles_x=tiles_x, tiles_y=tiles_y)
    if outside:
        sb.allow_folder(done["terrain"].parent)
    lines = [("replaced: " if done["replaced"] else "terrain: ") + str(done["terrain"])]
    if done["outputs"]:
        state = ", still copying in the background" if done.get("copying") else ""
        lines.append(
            f"outputs: {done['outputs']} ({len(done['files'])} files, {show_size(done['bytes'])}{state})"
        )
        lines.append("files: " + ", ".join(done["files"][:8]) + (" …" if len(done["files"]) > 8 else ""))
    else:
        lines.append("outputs: none copied (no finished build of this terrain, or nothing matched)")
    lines.append(f"copied from {done['source']}; the sandbox original stays")
    return reply(lines)


def _clean_lines(remove: list[hk.Item], keep: list[hk.Item], days: int, limit: int) -> list[str]:
    size = show_size(sum(i.size for i in remove))
    head = f"{len(remove)} items older than {days} days ({size})"
    if keep:
        head += f"; {len(keep)} pinned items stay"
    lines = [head + ":"] + [_item_line(i) for i in remove]
    return lines if len(lines) <= limit else [*lines[: limit - 1], f"+{len(lines) - limit + 1} more"]


def clean_dry_run(older_than_days: int | None) -> str:
    cfg = get_config()
    days = cfg.sandbox_retention_days if older_than_days is None else older_than_days
    remove, keep = hk.clean_plan(days, cfg)
    if not remove:
        kept = f" ({len(keep)} pinned items stay)" if keep else ""
        return f"dry run: nothing older than {days} days to remove{kept}"
    lines = ["dry run, nothing removed. " + _clean_lines(remove, keep, days, 13)[0]]
    lines += _clean_lines(remove, keep, days, 13)[1:]
    lines.append("to remove them: files sandbox_clean dry_run=false (the user is asked to confirm)")
    return reply(lines)


_can_ask = can_ask


def _clean_question(older_than_days: int | None) -> tuple[str | None, list[hk.Item], list[hk.Item], int]:
    """(the question for the user, items to remove, pinned items that stay, days)."""
    cfg = get_config()
    days = cfg.sandbox_retention_days if older_than_days is None else older_than_days
    remove, keep = hk.clean_plan(days, cfg)
    if not remove:
        return None, remove, keep, days
    lines = [
        "Remove these sandbox items for good?",
        *_clean_lines(remove, keep, days, 14),
        str(cfg.sandbox_dir),
    ]
    return "\n".join(lines), remove, keep, days


def _cache_clean_question(target: str) -> tuple[str | None, dict[str, Any]]:
    plan = project_cache.scan_project_cache(target)
    if not plan["removable"]:
        return None, plan
    summary_data = plan["summary"]
    lines = [
        f"Remove {summary_data['removable_count']} regenerable cache items "
        f"({show_size(summary_data['removable_bytes'])}) in {plan['project']}?",
        f"Protected: {summary_data['terrains_count']} terrains, {summary_data['inputs_count']} inputs, "
        f"{summary_data['outputs_count']} outputs.",
    ]
    for item in plan["removable"][:8]:
        lines.append(f"- {item['rel']} ({show_size(item['bytes'])}) [{item['reason']}]")
    if len(plan["removable"]) > 8:
        lines.append(f"+{len(plan['removable']) - 8} more cache items")
    return "\n".join(lines), plan


def cache_clean_preview(target: str, detail: bool) -> str:
    plan = project_cache.scan_project_cache(target)
    if detail:
        return to_json(plan)
    s = plan["summary"]
    lines = [
        f"cache dry run for {plan['project']} (nothing removed):",
        f"protected: {s['terrains_count']} terrains ({show_size(s['terrains_bytes'])}), "
        f"{s['inputs_count']} inputs ({show_size(s['inputs_bytes'])}), "
        f"{s['outputs_count']} outputs ({show_size(s['outputs_bytes'])})",
        f"regenerable cache: {s['removable_count']} items ({show_size(s['removable_bytes'])})",
    ]
    for item in plan["removable"][:6]:
        lines.append(f"cache: {item['rel']} ({show_size(item['bytes'])}) | {item['reason']}")
    if s["busy_skipped_count"]:
        lines.append(f"skipped (active build): {s['busy_skipped_count']} items")
    if s["refused_links_count"]:
        lines.append(f"refused symlinks/junctions: {s['refused_links_count']} (never followed or deleted)")
    if s["removable_count"]:
        lines.append("to delete regenerable cache: files cache_clean project=<name> dry_run=false")
    return reply(lines)


def cache_clean_for_real(target: str, answer: Any, confirm: bool, detail: bool) -> str:
    question, plan = _cache_clean_question(target)
    if question is None:
        if detail:
            return to_json({"removed": 0, "freed_bytes": 0, "project": plan["project"], "skipped": []})
        return f"no regenerable cache to remove in {plan['project']}"
    if not must_confirm(answer, question, confirm):
        return "not confirmed: no cache was removed"
    done = project_cache.clean_project_cache(target)
    if detail:
        return to_json(done)
    lines = [
        f"cache cleaned in {done['project']}: {done['removed']} items removed, {done['freed_human']} freed"
    ]
    lines += [f"skipped: {msg}" for msg in done["skipped"][:5]]
    return reply(lines)


def confirm_files(
    action: str,
    dry_run: bool,
    older_than_days: int | None,
    path: str | None,
    project: str | None,
    outputs: Any,
    name: str | None,
    overwrite: bool,
    ctx: Context,
) -> Elicit[Confirm] | str | None:
    """Resolver of the ``files`` tool: the user is asked before a real ``sandbox_clean`` (with the
    list), before ``archive`` and before ``promote overwrite=true`` replaces a project version.

    The MCP SDK puts the question to the user in the way the negotiated protocol has (an
    ``InputRequiredResult`` round from 2026-07-28 on, ``elicitation/create`` before) and hands the
    outcome to the tool. The answer only counts for the exact text that was shown: when the list has
    changed in between, the user is asked again. The model cannot supply this value.
    """
    try:
        if action == "sandbox_clean" and not dry_run:
            question = _clean_question(older_than_days)[0]
        elif action == "cache_clean" and not dry_run and (project or path):
            question = _cache_clean_question(project or path or "")[0]
        elif action == "archive" and path:
            question = _archive_question(path)
        elif action == "promote" and path and project:
            parts = (
                _replace_question(path, project, outputs, name) if overwrite else None,
                _outside_question(path, project, outputs, name),
            )
            question = "\n".join(p for p in parts if p)
        elif action == "allow_folder" and path:
            folder = Path(path.strip().strip('"'))
            folder = folder.parent if folder.suffix.lower() == ".terrain" else folder
            cfg = get_config()
            wanted = folder.is_absolute() and not cfg.is_protected(folder) and sb.needs_consent(folder, cfg)
            question = _allow_question(folder) if wanted else None
        else:
            return None
    except Exception:  # noqa: BLE001 - the tool body runs into the same error and reports it
        return None
    return ask(question, ctx) if question else None


def clean_for_real(older_than_days: int | None, answer: Any, confirm: bool = False) -> str:
    """``sandbox_clean dry_run=false``: remove what the user confirmed; anything else removes nothing."""
    question, remove, keep, days = _clean_question(older_than_days)
    if question is None:
        return f"nothing older than {days} days to remove"
    what = "Remove for good, from {}: {}".format(
        get_config().sandbox_dir, "; ".join(_clean_lines(remove, keep, days, 8))
    )
    if not must_confirm(answer, what, confirm):
        return "not confirmed: nothing was removed"
    removed, freed, skipped = hk.remove_items(remove, get_config())
    lines = [f"removed: {removed} items, {show_size(freed)} freed"]
    lines += [f"skipped: {line}" for line in skipped[:5]]
    if keep:
        lines.append(f"{len(keep)} pinned items stay")
    return reply(lines)


def sandbox_size() -> str:
    cfg = get_config()
    found = hk.sandbox_size(cfg)
    if not found["days"]:
        return f"sandbox is empty: {cfg.sandbox_dir}"
    lines = [
        f"sandbox: {show_size(found['bytes'])} in {found['items']} items ({found['pinned']} pinned), "
        f"{found['days']} days, oldest {found['oldest']}",
        f"limit {cfg.sandbox_max_gb:g} GB (warning only), retention {cfg.sandbox_retention_days} days: "
        f"{cfg.sandbox_dir}",
    ]
    return reply(lines + size_lines(cfg, fresh=True))


# -- the tool --------------------------------------------------------------------------------------


def manage_files(
    action: str,
    path: str | None = None,
    name: str | None = None,
    project: str | None = None,
    version: int | None = None,
    outputs: str | list[str] | None = None,
    days: int | None = None,
    older_than_days: int | None = None,
    pinned_only: bool = False,
    detail: bool = False,
    overwrite: bool = False,
    answer: Any = None,
    confirm: bool = False,
    tiles_x: list[int] | None = None,
    tiles_y: list[int] | None = None,
) -> str:
    """Every action except the confirmed clean-up (``clean_for_real``)."""
    if action == "list":
        return list_terrains(project, days, detail)
    if action == "list_macros":
        return list_macros(detail)
    if action == "sandbox_list":
        return sandbox_list(days, pinned_only, detail)
    if action == "sandbox_size":
        return sandbox_size()
    if action == "sandbox_clean":
        return clean_dry_run(older_than_days)
    if action == "cache_clean":
        return cache_clean_preview(need(project or path, "project (or path)", action), detail)
    if action == "open_folder":
        return open_folder(path)
    target = need(path, "path", action)
    if action == "versions":
        return list_versions(target, detail)
    if action == "restore":
        return restore(target, version)
    if action == "rename":
        return rename(target, need(name, "name", action))
    if action == "archive":
        return archive(target, answer, confirm)
    if action == "unarchive":
        return unarchive(target)
    if action == "open_in_gaea":
        return open_in_gaea(target)
    if action == "save_as_preset":
        return save_as_preset(target, name)
    if action == "inspect_macro":
        return inspect_macro(target)
    if action == "install_macro":
        return install_macro(target)
    if action in ("pin", "unpin"):
        return pin(target, action == "pin")
    if action == "allow_folder":
        return allow_folder(target, answer, confirm)
    if action == "promote":
        return promote(
            target,
            need(project, "project", action),
            outputs,
            name,
            overwrite,
            answer,
            confirm,
            tiles_x=tiles_x,
            tiles_y=tiles_y,
        )
    raise GaeaError("unknown_action", f"files has no action {action!r}", "see the action list")


def register(mcp: MCPServer) -> None:
    """Register the ``files`` tool on ``mcp``."""

    @mcp.tool(name="files", structured_output=False)
    def files(
        action: Annotated[
            FilesAction,
            Field(
                description="list | versions | restore | rename | archive | unarchive | open_in_gaea | "
                "open_folder | save_as_preset | list_macros | inspect_macro | install_macro | "
                "sandbox_list | pin | unpin | "
                "promote | sandbox_clean | sandbox_size | cache_clean | allow_folder"
            ),
        ],
        path: Annotated[
            str | None,
            Field(
                max_length=260,
                description="terrain name (alpine, alpine_v003) or full path; sandbox item; folder",
            ),
        ] = None,
        name: Annotated[
            str | None, Field(max_length=80, description="rename / promote / save_as_preset: the new name")
        ] = None,
        project: Annotated[
            str | None,
            Field(max_length=200, description="promote / list: project name, or any full folder path"),
        ] = None,
        version: Annotated[
            int | None, Field(ge=1, le=9999, description="restore: the version to bring back")
        ] = None,
        outputs: Annotated[
            Literal["all", "height", "color"] | list[str] | None,
            Field(description="promote: build outputs to copy; default all"),
        ] = None,
        tiles_x: Annotated[
            list[int] | None,
            Field(max_length=64, description="promote (tiled build): 0-based tile X columns to keep"),
        ] = None,
        tiles_y: Annotated[
            list[int] | None,
            Field(max_length=64, description="promote (tiled build): 0-based tile Y rows to keep"),
        ] = None,
        days: Annotated[
            int | None, Field(ge=1, le=3650, description="list / sandbox_list: last N days (7)")
        ] = None,
        older_than_days: Annotated[
            int | None, Field(ge=0, le=3650, description="sandbox_clean: default SANDBOX_RETENTION_DAYS")
        ] = None,
        pinned_only: Annotated[bool, Field(description="sandbox_list: pinned items only")] = False,
        dry_run: Annotated[
            bool,
            Field(description="sandbox_clean / cache_clean: true previews only; false asks, then removes"),
        ] = True,
        overwrite: Annotated[
            bool, Field(description="promote: replace the project's newest version (the user is asked)")
        ] = False,
        detail: Annotated[bool, Field(description="full JSON")] = False,
        confirm: Annotated[
            bool,
            Field(
                description="archive, promote overwrite / outside, real sandbox_clean, allow_folder. " + RISKY
            ),
        ] = False,
        confirmed: Annotated[ElicitationResult[Any], Resolve(confirm_files)] = None,  # type: ignore[assignment]
    ) -> str:
        """Terrain files, versions, sandbox upkeep, presets, macros. Risky: ask the user before passing confirm=true."""  # noqa: E501
        if action == "sandbox_clean" and not dry_run:
            return guard("files", action, lambda: clean_for_real(older_than_days, confirmed, confirm))
        if action == "cache_clean" and not dry_run:
            return guard(
                "files",
                action,
                lambda: cache_clean_for_real(
                    need(project or path, "project (or path)", action), confirmed, confirm, detail
                ),
            )
        return guard(
            "files",
            action,
            lambda: manage_files(
                action,
                path,
                name,
                project,
                version,
                outputs,
                days,
                older_than_days,
                pinned_only,
                detail,
                overwrite,
                confirmed,
                confirm,
                tiles_x,
                tiles_y,
            ),  # fmt: skip
        )

    make_strict(mcp, "files")
