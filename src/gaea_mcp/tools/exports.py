"""Tool ``exports``: what a build writes: export marks, exported ports, Export nodes, engine presets.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Shapes: a mark is the node's ``SaveDefinition`` (F3, capture 00), its format is
``Format`` (capture 19), an output port is written while it has ``IsExporting`` (capture 18), the render
intent is ``RenderIntentOverride`` (capture 20). One port on its own is an Export node fed from it and
marked (capture 09); an Export node with ``Location: Custom`` writes into its own folder and carries no
mark (capture 16). Export enable is global: nothing here is per build profile.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..config import Config, get_config
from ..core import blender, formats, houdini, unreal, views
from ..core import features as ft
from ..core import graph as g
from ..core import housekeeping as hk
from ..core.errors import GaeaError
from ..core.sandbox import check_write_folder, clean_name, resolve_terrain, split_version, target_dir
from ..core.skeleton import nodes
from ..core.swarm import ACTIVE, get_manager
from ..core.templates import get_templates
from ..strict import make_strict
from .common import guard, need, open_terrain, reply, save, to_json

ExportsAction = Literal[
    "list",
    "mark_node",
    "mark_port",
    "add_export_node",
    "apply_preset",
    "to_blender",
    "to_houdini",
    "to_unreal",
]
Preset = Literal["unreal", "unity", "blender", "houdini"]
Intent = Literal["Heightfield", "Mask", "Color"]
# File extensions Swarm 2.3.0.1 and 3.0.0.3000 wrote in test builds; other formats are shown by name only.
EXTENSIONS = {
    "EXR": "exr",
    "PNG8": "png",
    "PNG16": "png",
    "PNG64": "png",  # Gaea 3: 16 bits per channel
    "TIFF16": "tif",
    "UshortRaw": "raw",
    "UshortRaw16": "r16",
    "FloatRaw32": "r32",
}
# Engine presets: one format per kind of output (height map, mask / weightmap, colour map).
PRESETS: dict[str, dict[str, str]] = {
    "unreal": {"height": "PNG16", "mask": "PNG8", "color": "PNG8"},  # landscape: 16-bit height, 8-bit layers
    "unity": {"height": "UshortRaw", "mask": "PNG8", "color": "PNG8"},  # terrain: 16-bit .raw, little-endian
    "blender": {"height": "EXR", "mask": "EXR", "color": "EXR"},  # 32-bit float for displacement
    "houdini": {"height": "EXR", "mask": "EXR", "color": "EXR"},  # heightfield file reads EXR
}
PRESET_NOTES = {
    "unreal": "import the height PNG as a landscape, the 8-bit masks as layer weightmaps",
    "unity": "Import Raw: 16 bit, Windows byte order, the build resolution",
    "blender": "use the height EXR as displacement (Non-Color)",
    "houdini": "read the EXRs with HeightField File",
}
# Gaea 2 colour nodes, plus Gaea 3's Colorize (replaces SatMap, Tint, CLUTer, SuperColor, Synth)
COLOR_NODES = (
    "CLUTer",
    "ColorErosion",
    "Colorize",
    "Mixer",
    "RGB",
    "RGBMerge",
    "Render",
    "SatMap",
    "SuperColor",
    "Synth",
    "Tint",
    "WaterColor",
    "Weathering",
)
COLOR_FORMATS = ("PNG8", "JPEG", "TIFF8")
BAD_FILE_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _is_export_node(node: dict[str, Any]) -> bool:
    return g.node_kind(node) == "Export"


def _outs(node: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in node["Ports"]["$values"] if "Out" in p["Type"]]


def _exported(node: dict[str, Any]) -> list[str]:
    return [p["Name"] for p in _outs(node) if p.get("IsExporting")]


def _kind(node: dict[str, Any]) -> str:
    """height | mask | color for one marked node (one format per node, as in Gaea)."""
    intent = {"Mask": "mask", "Color": "color", "Heightfield": "height"}.get(
        str(node.get("RenderIntentOverride"))
    )
    if intent:
        return intent
    fmt = formats.name(node.get("SaveDefinition", {}).get("Format"), formats.g3_node(node))
    if g.node_kind(node) in COLOR_NODES or fmt in COLOR_FORMATS:
        return "color"
    primary = [p["Name"] for p in _outs(node) if p["Type"].startswith("Primary")]
    return "height" if set(primary) & set(_exported(node)) or _is_export_node(node) else "mask"


def _files(node: dict[str, Any]) -> str:
    save_def = node["SaveDefinition"]
    ext = EXTENSIONS.get(save_def.get("Format"), "")
    dot = f".{ext}" if ext else ""
    if _is_export_node(node):  # Swarm writes <Filename>.<ext> for an Export node (test build)
        return f"{save_def['Filename']}{dot}"
    return ", ".join(f"{save_def['Filename']}_{port}{dot}" for port in _exported(node)) or "no port"


def _line(node: dict[str, Any]) -> str:
    save_def = node["SaveDefinition"]
    off = "" if save_def.get("IsEnabled") else " (off)"
    fmt = formats.name(save_def.get("Format"), formats.g3_node(node))
    return f"{views.label(node)}: {_files(node)} [{fmt}, {_kind(node)}]{off}"


def _custom(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [n for n in nodes(doc).values() if _is_export_node(n) and n.get("Location") == "Custom"]


def list_exports(doc: dict[str, Any], detail: bool) -> str:
    marked = [n for n in nodes(doc).values() if isinstance(n.get("SaveDefinition"), dict)]
    custom = _custom(doc)
    if detail:
        rows = [
            {
                "node": n["Id"],
                "name": n["Name"],
                "filename": n["SaveDefinition"]["Filename"],
                "format": formats.name(n["SaveDefinition"].get("Format"), formats.g3_node(n)),
                "ports": _exported(n),
                "kind": _kind(n),
                "enabled": bool(n["SaveDefinition"].get("IsEnabled")),
            }
            for n in marked
        ]
        folders = [{"node": n["Id"], "name": n["Name"], "folder": n.get("OutputPath")} for n in custom]
        return to_json({"exports": rows, "export_nodes_with_folder": folders})
    lines = [f"{len(marked)} export marks, {len(custom)} Export nodes with their own folder"]
    lines += [_line(n) for n in marked]
    lines += [
        f"{views.label(n)}: {n['Name']}.{EXTENSIONS.get(n.get('Format', 'EXR'), '?')} in "
        f"{n.get('OutputPath')} (not in the build folder)"
        for n in custom
    ]
    if not marked:
        lines.append("nothing is marked: a build would write no files (exports mark_node)")
    return reply(lines)


def _set_format(doc: dict[str, Any], node: dict[str, Any], fmt: str) -> None:
    """The file format of a mark. An Export node has a ``Format`` parameter of its own, and that is the
    one Swarm reads (test builds: ``SaveDefinition.Format`` alone leaves its file an EXR), so both
    are set; EXR is the parameter's default and is not written (capture 09)."""
    if fmt not in ft.EXPORT_FORMATS:
        raise GaeaError(
            "bad_format", f"Unknown export format {fmt!r}", "use: " + ", ".join(ft.EXPORT_FORMATS)
        )
    if "SaveDefinition" in node:
        ft.set_export_format(doc, node["Id"], fmt)
    if _is_export_node(node):
        node.pop("Format", None)
        if fmt != "EXR":
            native = formats.stored(doc, fmt)
            g.set_params(node, g.lookup_template(get_templates(), "Export"), {"Format": native})


def _filename(doc: dict[str, Any], wanted: str | None, default: str, node_id: int) -> str:
    """A file name without path characters that no other mark uses (two marks would overwrite each other)."""
    name = (wanted or default).strip()
    if not name or BAD_FILE_CHARS.search(name):
        raise GaeaError("bad_filename", f"{name!r} is not a file name", "letters, digits, _ and - only")
    taken = {
        n["SaveDefinition"]["Filename"].lower()
        for n in nodes(doc).values()
        if isinstance(n.get("SaveDefinition"), dict) and n["Id"] != node_id
    }
    if name.lower() not in taken:
        return name
    if wanted:
        raise GaeaError(
            "duplicate_filename", f"Another export already writes {name!r}", "pass another filename"
        )
    return next(f"{name}{n}" for n in range(2, 1000) if f"{name}{n}".lower() not in taken)


def _select_ports(doc: dict[str, Any], node: dict[str, Any], ports: str | list[str]) -> None:
    outs = _outs(node)
    if ports == "all":
        wanted = [p["Name"] for p in outs]
    elif ports == "primary":
        wanted = [p["Name"] for p in outs if p["Type"].startswith("Primary")] or [outs[0]["Name"]]
    else:
        names = [ports] if isinstance(ports, str) else list(ports)
        wanted = [g.find_port(node, name, "Out")["Name"] for name in names]
    for port in outs:
        ft.set_port_export(doc, node["Id"], port["Name"], port["Name"] in wanted)


def _mark_node(
    doc: dict[str, Any],
    node: dict[str, Any],
    fmt: str | None,
    filename: str | None,
    ports: str | list[str] | None,
    intent: str | None,
    on: bool,
) -> str:
    if not on:
        if "SaveDefinition" not in node:
            raise GaeaError("not_marked", f"{views.label(node)} has no export mark", "use exports list")
        g.unmark_export(doc, node["Id"])
        return f"{views.label(node)}: export mark removed"
    if not _outs(node):
        raise GaeaError("no_output", f"{views.label(node)} has no output port", "mark its input node")
    save_def = node.get("SaveDefinition")
    if save_def is None:
        name = _filename(doc, filename, node["Name"], node["Id"])
        ft.export_node(doc, node["Id"], name, "EXR", "primary" if ports is None else ports, intent)
        _set_format(doc, node, fmt or "EXR")
    else:  # an existing mark: only what was asked for changes (capture 19: the format alone)
        if not save_def.get("IsEnabled"):
            ft.set_export_enabled(doc, node["Id"], True)
        if fmt:
            _set_format(doc, node, fmt)
        if filename:
            save_def["Filename"] = _filename(doc, filename, node["Name"], node["Id"])
        if ports is not None:
            _select_ports(doc, node, ports)
        if intent:
            ft.set_render_intent(doc, node["Id"], intent)
    return _line(node)


def _add_export_node(
    doc: dict[str, Any],
    source: dict[str, Any],
    port: str | None,
    fmt: str | None,
    filename: str | None,
    folder: str | None,
    intent: str | None,
    warnings: list[str],
) -> str:
    cfg = get_config()
    templates = get_templates()
    template = g.lookup_template(templates, "Export")
    primary = g.primary_port(source, "Out")
    out = g.find_port(source, port, "Out")["Name"] if port else primary
    params: dict[str, Any] = {}
    if folder:
        target = Path(folder)
        if not target.is_absolute():
            raise GaeaError("bad_path", f"{folder} is not a full path", "pass a full folder path")
        check_write_folder(target, cfg)
        params = {"Location": "Custom", "OutputPath": str(target)}
    new, more = g.create_node(doc, template, params, name=filename if folder else None)
    warnings += more
    spot = source["Position"]
    new["Position"] = {"X": g.f32(spot.get("X", 0.0) + g.X_STEP), "Y": spot.get("Y", g.ORIGIN[1])}
    g.connect(doc, source["Id"], new["Id"], out, "In")
    intent = intent or (None if out == primary else "Mask")  # capture 09: Mask on Erosion2's Flow
    if intent:
        ft.set_render_intent(doc, new["Id"], intent, templates)
    head = f"added {views.label(new)} <- {source['Id']}.{out}"
    if folder:
        _set_format(doc, new, fmt or "EXR")
        warnings.append(
            "an Export node with its own folder writes there, not into the build folder: jobs and preview "
            "do not see its file"
        )
        return f"{head}, writes into {params['OutputPath']}"
    g.mark_export(doc, new["Id"], template, _filename(doc, filename, new["Name"], new["Id"]), "EXR")
    _set_format(doc, new, fmt or "EXR")
    return f"{head}: {_files(new)} [{new['SaveDefinition']['Format']}]"


def _apply_preset(doc: dict[str, Any], preset: str) -> list[str]:
    preset_formats = PRESETS[preset]
    marked = [n for n in nodes(doc).values() if isinstance(n.get("SaveDefinition"), dict)]
    lines = []
    if not marked:  # nothing chosen yet: the ends of the graph are what the terrain is
        fed = {source for source, _, _, _ in g.edges(doc)}
        ends = [n for n in nodes(doc).values() if n["Id"] not in fed and _outs(n) and not _is_export_node(n)]
        if not ends:
            raise GaeaError("nothing_to_export", "The terrain has no node to export", "add nodes first")
        for node in ends:
            ft.export_node(doc, node["Id"], _filename(doc, None, node["Name"], node["Id"]), "EXR", "primary")
        marked = ends
        lines.append(f"nothing was marked: marked the {len(ends)} end nodes of the graph")
    for node in marked:
        kind = _kind(node)  # before the format changes: an 8-bit format is one of the signs of a colour map
        before = formats.name(node["SaveDefinition"].get("Format"), formats.g3_node(node))
        target = preset_formats[kind]
        _set_format(doc, node, target)
        change = target if before == target else f"{before} -> {target}"
        lines.append(f"{views.label(node)}: {kind}, {change}, {_files(node)}")
    return [f"preset {preset}: {len(marked)} exports. {PRESET_NOTES[preset]}", *lines]


def _build_of(file: str, cfg: Config) -> Path:
    """The finished build meant by a job id, a build folder, one of its files, or a terrain name."""
    text = file.strip().strip('"')
    path = Path(text)
    if path.is_absolute() and path.suffix.lower() != ".terrain":
        folder = path if path.is_dir() else path.parent
        if folder.is_dir():
            return folder
        raise GaeaError("file_not_found", f"{path} not found", "pass a build folder, a job id or a terrain")
    if re.fullmatch(r"j[0-9a-f]{4,12}", text):
        job = get_manager().get(text)
        if job.state in ACTIVE:
            raise GaeaError("job_not_finished", f"{job.id} is {job.state}", f"jobs status job={job.id}")
        return Path(job.buildpath)
    terrain = resolve_terrain(text, cfg)
    build = hk.find_build(terrain, cfg)
    if build is None:
        raise GaeaError("no_build", f"{terrain.name} has no finished build", "build start, then try again")
    return build


def to_houdini(
    file: str,
    save_to: str | None = None,
    name: str | None = None,
    usd: bool = True,
    mesh_lod: float | None = None,
    tiles_x: list[int] | None = None,
    tiles_y: list[int] | None = None,
    copy_maps: bool = False,
    houdini_version: str | None = None,
    horizon_file: str | None = None,
    detail: bool = False,
) -> str:
    """Assemble a single or tiled build into a verified Houdini SOP HeightField + Solaris USD scene."""
    cfg = get_config()
    build = _build_of(file, cfg)
    label = clean_name(name or build.name)
    folder = target_dir(save_to, cfg) / f"{label}_houdini"
    check_write_folder(folder, cfg)
    made = houdini.make_scene(
        build,
        folder,
        label,
        usd=usd,
        mesh_lod=mesh_lod,
        tiles_x=tiles_x,
        tiles_y=tiles_y,
        copy_maps=copy_maps,
        houdini_version=houdini_version,
        horizon_file=horizon_file,
        cfg=cfg,
    )
    if detail:
        return to_json(made)
    sc_info = made["scale"]
    mesh = made["mesh"]
    bad = [k for k, ok in made["checks"].items() if not ok]
    lines = [
        f"hip: {made['hip_file']} (Houdini {made['houdini_version']})",
        f"usd: {made['usd_file']} ({hk.show_size(made['usd']['bytes'])})"
        if made.get("usd_file") and made.get("usd")
        else "",
        f"tiles: {made['assembled_tiles']} of {made['grid_tiles'][0]}x{made['grid_tiles'][1]} "
        f"({made['tile_px'][0]}x{made['tile_px'][1]} px each), layers: {', '.join(made['layers'])}",
        f"measured mesh: {mesh['span_x_m']:g} x {mesh['span_z_m']:g} m, "
        f"Y {mesh['y_min_m']:g}..{mesh['y_max_m']:g} m ({mesh['prims']:,} polys @ lod {made['mesh_lod']:g}) "
        f"[expected {sc_info['expected_span_x_m']:g} x {sc_info['expected_span_z_m']:g} m]",
        f"checks: {'PASS' if not bad else 'WARN (' + ', '.join(bad) + ')'}",
    ]
    return reply([line for line in lines if line])


def to_blender(
    file: str,
    save_to: str | None = None,
    name: str | None = None,
    river: bool = True,
    sun: list[float] | None = None,
    vertices: int | None = None,
    horizon_file: str | None = None,
    detail: bool = False,
) -> str:
    """A build as a Blender scene; the saved file is opened again and measured."""
    cfg = get_config()
    build = _build_of(file, cfg)
    label = clean_name(name or build.name)
    folder = target_dir(save_to, cfg) / f"{label}_blender"
    check_write_folder(folder, cfg)
    made = blender.make_scene(
        build,
        folder,
        label,
        river,
        (sun[0], sun[1]) if sun else (161.0, 55.0),
        vertices,
        horizon_file=horizon_file,
        cfg=cfg,
    )
    if detail:
        return to_json(made)
    origin, water = made["origin"], made["river"]
    failed = [key for key, good in made["checks"].items() if not good]
    corners = " ".join(f"{key} {gap:+g}" for key, gap in made["corners_m"].items())
    return reply(
        [
            f"blender: {made['blend']}",
            f"{made['width_m']:g} m wide, relief {made['relief_m']:g} m, {made['vertices']} vertices, "
            f"{made['maps']} maps, Blender {made['blender']}",
            f"z = 0 is {origin['base_altitude_m']:g} m of altitude"
            if origin.get("base_altitude_m") is not None
            else "",
            f"centre: EPSG:{origin['epsg']} {origin['center_easting']:.1f}, {origin['center_northing']:.1f}"
            if "epsg" in origin
            else "",
            f"river: {water['length_m']} m long, falls {water['fall_m']} m; the ground covered it on "
            f"{water['covered_pct']}% of the course and was opened ({water['lowered_pct']}% of the terrain)"
            if water
            else "",
            f"reopened and measured: heights within {made['max_gap_m']:g} m, corners (m) {corners}",
            f"warning: these checks failed: {', '.join(failed)}" if failed else "all checks passed",
            f"picture: {made['preview']}" if made["preview"] else "",
            *(f"note: {note}" for note in made["notes"]),
        ]
    )


def to_unreal(
    file: str,
    save_to: str | None = None,
    name: str | None = None,
    ue_size: int | None = None,
    tiles_x: list[int] | None = None,
    tiles_y: list[int] | None = None,
    ue_tiled: bool = False,
    detail: bool = False,
) -> str:
    """Export a Gaea build as a verified UE5 Landscape package (single or tiled)."""
    cfg = get_config()
    build = _build_of(file, cfg)
    label = clean_name(name or build.name)
    folder = target_dir(save_to, cfg) / f"{label}_unreal"
    check_write_folder(folder, cfg)
    made = unreal.export_unreal(
        build,
        folder,
        label,
        ue_size=ue_size,
        tiles_x=tiles_x,
        tiles_y=tiles_y,
        ue_tiled=ue_tiled,
        cfg=cfg,
    )
    if detail:
        return to_json(made)
    bad = [k for k, ok in made["checks"].items() if not ok]
    notes = [f"note: {n}" for n in made.get("notes", [])]
    if made["mode"] == "world_partition_tiled":
        return reply(
            [
                f"unreal meta: {made['meta_file']} (tiled Landscapes, {made['exported_tiles']} tiles)",
                f"ue_size: {made['ue_size']} per tile, scale_cm: {made['scale_cm']}",
                f"seams: median {made['seam_median_m']:g} m, max {made['seam_max_m']:g} m",
                f"checks: {'PASS' if not bad else 'WARN (' + ', '.join(bad) + ')'}",
                *notes,
            ]
        )
    return reply(
        [
            f"unreal meta: {made['meta_file']} (single Landscape)",
            f"height: {made['r16']} (+ .png), ue_size: {made['ue_size']}, scale_cm: {made['scale_cm']}",
            f"normal: {made['macro_normal']}, max_delta_m: {made['max_delta_m']:g}",
            f"checks: {'PASS' if not bad else 'WARN (' + ', '.join(bad) + ')'}",
            *notes,
        ]
    )
def edit_exports(
    action: str,
    file: str,
    node: int | str | None = None,
    port: str | None = None,
    format: str | None = None,  # noqa: A002 - the argument name the model sees
    filename: str | None = None,
    ports: str | list[str] | None = None,
    intent: str | None = None,
    on: bool = True,
    folder: str | None = None,
    preset: str | None = None,
    save_to: str | None = None,
    detail: bool = False,
) -> str:
    cfg = get_config()
    path, doc = open_terrain(file, cfg)
    if action == "list":
        return list_exports(doc, detail)
    warnings: list[str] = []
    if action == "apply_preset":
        lines = _apply_preset(doc, need(preset, "preset", action))
    else:
        target = g.find_node(doc, need(node, "node", action))
        if action == "mark_node":
            lines = [_mark_node(doc, target, format, filename, ports, intent, on)]
        elif action == "mark_port":
            name = g.find_port(target, need(port, "port", action), "Out")["Name"]
            if "SaveDefinition" not in target:
                if not on:
                    raise GaeaError(
                        "not_marked", f"{views.label(target)} has no export mark", "nothing to do"
                    )
                marked_as = _filename(doc, filename, target["Name"], target["Id"])
                ft.export_node(doc, target["Id"], marked_as, "EXR", [name])
                _set_format(doc, target, format or "EXR")
            else:
                ft.set_port_export(doc, target["Id"], name, on)
                if format:
                    _set_format(doc, target, format)
            if not _exported(target):
                warnings.append(f"no port of {views.label(target)} is exported now")
            lines = [_line(target)]
        else:  # add_export_node
            lines = [_add_export_node(doc, target, port, format, filename, folder, intent, warnings)]
    base = split_version(path.stem)[0]
    out_path, notes = save(doc, base, f"exports.{action}", path, save_to, warnings, cfg)
    if detail:
        return to_json({"file": str(out_path), "done": lines, "warnings": notes})
    return reply([f"saved: {out_path}", *lines, *notes])


def register(mcp: MCPServer) -> None:
    """Register the ``exports`` tool on ``mcp``."""

    @mcp.tool(name="exports", structured_output=False)
    def exports(
        action: Annotated[
            ExportsAction,
            Field(
                description="list | mark_node | mark_port | add_export_node | apply_preset"
                " | to_blender | to_houdini | to_unreal"
            ),
        ],
        file: Annotated[
            str,
            Field(
                max_length=260,
                description="terrain name or path; to_blender / to_houdini / to_unreal: also job/build",
            ),
        ],
        node: Annotated[int | str | None, Field(description="node id or name")] = None,
        port: Annotated[
            str | None, Field(max_length=40, description="mark_port, add_export_node: output port")
        ] = None,
        format: Annotated[  # noqa: A002
            str | None,
            Field(max_length=12, description="EXR (default), PNG16, PNG8, TIFF16, UshortRaw, FloatRaw32 …"),
        ] = None,
        filename: Annotated[
            str | None, Field(max_length=60, description="file name without extension; default: node name")
        ] = None,
        ports: Annotated[
            str | list[str] | None,
            Field(description="mark_node: primary (default) | all | port names"),
        ] = None,
        intent: Annotated[
            Intent | None, Field(description="render intent: Heightfield | Mask | Color")
        ] = None,
        on: Annotated[bool, Field(description="false: remove the mark / stop exporting the port")] = True,
        folder: Annotated[
            str | None, Field(max_length=260, description="add_export_node: its own output folder")
        ] = None,
        preset: Annotated[
            Preset | None, Field(description="apply_preset: unreal | unity | blender | houdini")
        ] = None,
        save_to: Annotated[
            str | None,
            Field(
                max_length=200,
                description="project or full folder; default: sandbox, or next to an outside file",
            ),
        ] = None,
        name: Annotated[
            str | None, Field(max_length=80, description="to_blender: scene name; default: the build's")
        ] = None,
        river: Annotated[
            bool, Field(description="to_blender: find the river, open its bed and add its water")
        ] = True,
        sun: Annotated[
            list[float] | None,
            Field(
                min_length=2,
                max_length=2,
                description="to_blender: [azimuth, elevation] in degrees, 180 = south; default [161, 55]",
            ),
        ] = None,
        vertices: Annotated[
            int | None,
            Field(
                ge=64, le=4096, description="to_blender: grid points per side; default: map size, max 2048"
            ),
        ] = None,
        usd: Annotated[
            bool, Field(description="to_houdini: export flattened Solaris USD (.usdc) alongside .hip*")
        ] = True,
        mesh_lod: Annotated[
            float | None,
            Field(ge=0.01, le=1.0, description="to_houdini: polygon mesh density 0.01..1.0 (default auto)"),
        ] = None,
        tiles_x: Annotated[
            list[int] | None,
            Field(max_length=64, description="to_houdini (tiled): 0-based tile X columns to assemble"),
        ] = None,
        tiles_y: Annotated[
            list[int] | None,
            Field(max_length=64, description="to_houdini (tiled): 0-based tile Y rows to assemble"),
        ] = None,
        copy_maps: Annotated[
            bool, Field(description="to_houdini: copy textures/EXRs into scene maps/ folder")
        ] = False,
        houdini_version: Annotated[
            str | None, Field(max_length=20, description="to_houdini: e.g. '21.0' to target Houdini 21.0")
        ] = None,
        ue_size: Annotated[
            int | None,
            Field(description="to_unreal: UE5 Landscape size (127, 253, 505, 1009, 2017, 4033, 8129)"),
        ] = None,
        ue_tiled: Annotated[
            bool, Field(description="to_unreal: export per-tile Landscape heightmaps with shared borders")
        ] = False,
        horizon_file: Annotated[
            str | None,
            Field(
                max_length=260,
                description="to_houdini / to_blender: 'auto' or path to outer horizon heightmap/build",
            ),
        ] = None,
        detail: Annotated[bool, Field(description="JSON result")] = False,
    ) -> str:
        """What a build writes: list, mark nodes or ports, Export nodes, presets, Blender/Houdini/Unreal."""
        if action == "to_blender":
            return guard(
                "exports",
                action,
                lambda: to_blender(file, save_to, name, river, sun, vertices, horizon_file, detail),
            )
        if action == "to_houdini":
            return guard(
                "exports",
                action,
                lambda: to_houdini(
                    file,
                    save_to,
                    name,
                    usd,
                    mesh_lod,
                    tiles_x,
                    tiles_y,
                    copy_maps,
                    houdini_version,
                    horizon_file,
                    detail,
                ),
            )
        if action == "to_unreal":
            return guard(
                "exports",
                action,
                lambda: to_unreal(file, save_to, name, ue_size, tiles_x, tiles_y, ue_tiled, detail),
            )
        return guard(
            "exports",
            action,
            lambda: edit_exports(
                action,
                file,
                node,
                port,
                format,
                filename,
                ports,
                intent,
                on,
                folder,
                preset,
                save_to,
                detail,
            ),
        )

    make_strict(mcp, "exports")
