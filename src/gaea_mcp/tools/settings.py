"""Tool ``settings``: build settings, build profiles and build regions of a terrain.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Shapes (§11): the build settings are ``BuildDefinition`` as the Build Settings
dialog saves it (captures 12a, 08, 18, 19); a profile is a named copy of it (capture 08) and nothing
more, so there are no per-node options; a region is an entry of ``Terrain.Regions`` (captures 12, 12c).
Region facts from the GUI: ``Size`` is the region's output resolution, ``ProportionateWidth`` its share
of the terrain, positions sit on a 1/8 grid, and regions need a base resolution of 4096.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.elicitation import ElicitationResult
from mcp.server.mcpserver import Context, Elicit, MCPServer, Resolve
from pydantic import Field

from ..config import get_config
from ..core import bake, scale, views
from ..core import builddef as bd
from ..core import features as ft
from ..core.errors import GaeaError
from ..core.sandbox import split_version
from ..core.skeleton import asset
from ..strict import make_strict
from .common import guard, need, open_terrain, reply, save, to_json
from .confirm import RISKY, Confirm, ask, must_confirm

SettingsAction = Literal[
    "list",
    "set_build",
    "set_scale",
    "save_profile",
    "apply_profile",
    "add_region",
    "rename_region",
    "color_region",
    "delete_region",
]
Organisation = Literal["NodeSubFolder", "None"]
REGION_COLOR = (0.030713445, 0.43415368, 0.61049557)  # the colour Gaea gave "Region 001" (capture 12_region)
REGION_SIZE = 2048  # … and its size and share
REGION_WIDTH = 0.25
GRID = 8  # region positions sit on a 1/8 grid (GUI)


def _regions(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return asset(doc)["Terrain"].get("Regions", {}).get("$values", [])


def _build_line(build: dict[str, Any]) -> str:
    return (
        f"{bd.get(build, 'Resolution')} px, {bd.get(build, 'NumberOfTiles')} tiles of "
        f"{bd.get(build, 'TileResolution')}, organise {bd.get(build, 'OrganizeFiles')}"
    )


def _region_line(region: dict[str, Any]) -> str:
    spot = region.get("ProportionatePosition", {})
    color = region.get("Color", {})
    rgb = ", ".join(views.show(round(color.get(k, 0.0), 3)) for k in "RGB")
    return (
        f"region {region['Name']}: {region['Size']} px, {views.show(region['ProportionateWidth'])} of the "
        f"terrain at {views.show(spot.get('X', 0.0))}, {views.show(spot.get('Y', 0.0))}, colour {rgb}"
    )


def list_settings(doc: dict[str, Any], detail: bool) -> str:
    part = asset(doc)
    build, profiles, regions = part["BuildDefinition"], part.get("BuildProfiles", {}), _regions(doc)
    physical = scale.read(doc)
    bake_res = (build.get("Sizing") or {}).get("BakeResolution") or part.get("State", {}).get(
        "BakeResolution"
    )
    if detail:
        return to_json(
            {
                "build": build,
                "profiles": profiles,
                "regions": regions,
                "scale": physical,
                "bake_resolution": bake_res,
            }
        )
    lines = [f"build: {_build_line(build)}", f"{len(profiles)} profiles, {len(regions)} regions"]
    if bake_res is not None:
        lines.append(f"bake resolution: {bake_res} px")
    lines.append(f"width {physical['width_m']} m, relief {physical['relief_m']} m, ratio {physical['ratio']}")
    lines += [f"profile {name}: {_build_line(item)}" for name, item in profiles.items()]
    lines += [_region_line(region) for region in regions]
    return reply(lines)


def _keep_regions(doc: dict[str, Any], warnings: list[str]) -> None:
    """After the resolution changed: regions need 4096, and ``WorldWidth`` is the build resolution."""
    regions = _regions(doc)
    if not regions:
        return
    resolution = bd.resolution(doc)
    if resolution < ft.MIN_REGION_RESOLUTION:
        raise GaeaError(
            "regions_need_4096",
            f"The terrain has {len(regions)} regions; they need {ft.MIN_REGION_RESOLUTION} px or more",
            "delete the regions first (settings delete_region) or keep the resolution",
        )
    changed = [r for r in regions if r.get("WorldWidth") != resolution]
    for region in changed:
        if region["Size"] > resolution:
            raise GaeaError(
                "region_too_large",
                f"Region {region['Name']!r} is {region['Size']} px, more than {resolution}",
                "delete or re-add the region",
            )
        region["WorldWidth"] = resolution
    if changed:
        warnings.append(f"WorldWidth of {len(changed)} regions set to {resolution} (not captured)")


def _color(value: Any, action: str) -> tuple[float, float, float]:
    value = need(value, "color", action)
    if len(value) != 3 or not all(isinstance(c, int | float) and 0 <= c <= 1 for c in value):
        raise GaeaError("bad_color", f"{value!r} is not [r, g, b] with values 0..1", "e.g. [0.9, 0.3, 0.1]")
    return (float(value[0]), float(value[1]), float(value[2]))


def _add_region(
    doc: dict[str, Any],
    name: str | None,
    color: list[float] | None,
    size: int | None,
    width: float | None,
    position: list[float] | None,
) -> str:
    resolution = bd.resolution(doc)
    if resolution < ft.MIN_REGION_RESOLUTION:
        raise GaeaError(
            "resolution_too_low",
            f"Regions need a base resolution of {ft.MIN_REGION_RESOLUTION}; this terrain has {resolution}",
            f"settings set_build resolution={ft.MIN_REGION_RESOLUTION} first (a heavy build size)",
        )
    size = REGION_SIZE if size is None else size
    width = REGION_WIDTH if width is None else float(width)
    x, y = (0.0, 0.0) if position is None else (float(position[0]), float(position[1]))
    if size < 512 or size & (size - 1) or size > resolution:
        raise GaeaError("bad_size", f"size {size} is not a power of two in 512..{resolution}", "e.g. 2048")
    if not 0 < width <= 1:
        raise GaeaError("bad_width", f"width {width} is not a share in 0..1", "e.g. 0.25")
    for value in (x, y):
        if not 0 <= value < 1 or (value * GRID) % 1:
            raise GaeaError(
                "bad_position", f"{value} is not on the 1/{GRID} grid", "use 0, 0.125, 0.25 … 0.875"
            )
        if value + width > 1 + 1e-9:
            raise GaeaError(
                "bad_position", f"A region {width} wide at {value} leaves the terrain", "move it or shrink it"
            )
    name = name or ft.next_region_name(doc)
    rgb = REGION_COLOR if color is None else _color(color, "add_region")
    ft.add_region(doc, name, rgb, size=size, width=width, x=x, y=y)
    return "added " + _region_line(_regions(doc)[-1])


def edit_settings(
    action: str,
    file: str,
    resolution: int | None = None,
    tiles: int | None = None,
    organisation: str | None = None,
    name: str | None = None,
    new_name: str | None = None,
    color: list[float] | None = None,
    size: int | None = None,
    width: float | None = None,
    position: list[float] | None = None,
    save_to: str | None = None,
    detail: bool = False,
    answer: Any = None,
    confirm: bool = False,
    width_m: float | None = None,
    relief_m: float | None = None,
    bake_resolution: int | None = None,
) -> str:
    cfg = get_config()
    path, doc = open_terrain(file, cfg)
    if action != "set_scale" and (width_m is not None or relief_m is not None):
        raise GaeaError("bad_arguments", "Use set_scale for width_m and relief_m")
    if action != "set_build" and bake_resolution is not None:
        raise GaeaError("bad_arguments", "Use set_build for bake_resolution")
    if action == "list":
        return list_settings(doc, detail)
    warnings: list[str] = []
    build = asset(doc)["BuildDefinition"]
    if action == "set_scale":
        values = scale.dimensions(width_m, relief_m)
        asset(doc)["Terrain"].update(values)
        lines = [f"width {values['Width']} m, relief {values['Height']} m, ratio {values['Ratio']}"]
    elif action == "set_build":
        if resolution is None and tiles is None and organisation is None and bake_resolution is None:
            raise GaeaError(
                "missing_argument",
                "set_build needs a setting",
                "pass resolution, bake_resolution, tiles or organisation",
            )
        # the Build Settings dialog rewrites the tile fields whenever it is used (captures 18, 19)
        if resolution is not None or tiles is not None or organisation is not None:
            ft.set_resolution(doc, bd.get(build, "Resolution") if resolution is None else resolution)
        if bake_resolution is not None:
            bake.set_bake_resolution(doc, bake_resolution)
        if tiles is not None:
            ft.set_tiles(doc, tiles)
            warnings.append(
                "tiles: saved files only hold the dialog's own tile count; the build type stays Standard"
            )
        if organisation is not None:
            ft.set_organize(doc, organisation)
            if organisation != "NodeSubFolder":
                warnings.append(f"organisation {organisation}: Swarm loads it, but no saved file has it")
        _keep_regions(doc, warnings)
        lines = [f"build: {_build_line(build)}"]
        if bake_resolution is not None:
            lines.append(f"bake resolution: {bake_resolution} px")
    elif action == "save_profile":
        name = need(name, "name", action)
        existed = ft.save_profile(doc, name)
        lines = [f"profile {name} {'updated' if existed else 'saved'}: {_build_line(build)}"]
        lines.append(f"build with it: build start profile={name}")
    elif action == "apply_profile":
        ft.apply_profile(doc, need(name, "name", action))
        _keep_regions(doc, warnings)
        lines = [f"build settings now those of profile {name}: {_build_line(build)}"]
    elif action == "add_region":
        lines = [_add_region(doc, name, color, size, width, position)]
        lines.append("build it: build region (asks the user first: a region build is heavy)")
    elif action == "rename_region":
        ft.edit_region(doc, need(name, "name", action), new_name=need(new_name, "new_name", action))
        lines = [f"region {name} renamed to {new_name}"]
    elif action == "color_region":
        ft.edit_region(doc, need(name, "name", action), color=_color(color, action))
        lines = ["recoloured " + _region_line(next(r for r in _regions(doc) if r["Name"] == name))]
    else:  # delete_region
        name = need(name, "name", action)
        region = _region_named(doc, name)
        if not must_confirm(answer, _delete_question(region, path.name), confirm):
            return "not confirmed: nothing was deleted"
        ft.remove_region(doc, name)
        lines = [f"region {name} deleted ({len(_regions(doc))} left); graph undo gives the file before"]
    base = split_version(path.stem)[0]
    out_path, notes = save(doc, base, f"settings.{action}", path, save_to, warnings, cfg)
    if detail:
        return to_json({"file": str(out_path), "done": lines, "warnings": notes, "scale": scale.read(doc)})
    return reply([f"saved: {out_path}", *lines, *notes])


def _region_named(doc: dict[str, Any], name: str) -> dict[str, Any]:
    found = next((r for r in _regions(doc) if r["Name"] == name), None)
    if found is None:
        known = ", ".join(r["Name"] for r in _regions(doc)) or "none"
        raise GaeaError("unknown_region", f"No region {name!r}", f"known: {known}")
    return found


def _delete_question(region: dict[str, Any], file_name: str) -> str:
    return (
        f"Delete region {region['Name']!r} ({region['Size']} px) from {file_name}?\n"
        "A new version is written; graph undo gives the file before."
    )


def confirm_settings(action: str, file: str, name: str | None, ctx: Context) -> Elicit[Confirm] | str | None:
    """Resolver of the ``settings`` tool: the user is asked before a region is deleted (plan §1.3)."""
    if action != "delete_region" or not name:
        return None
    try:
        path, doc = open_terrain(file, get_config())
        region = _region_named(doc, name)
    except Exception:  # noqa: BLE001 - the tool body runs into the same error and reports it
        return None
    return ask(_delete_question(region, path.name), ctx)


def register(mcp: MCPServer) -> None:
    """Register the ``settings`` tool on ``mcp``."""

    @mcp.tool(name="settings", structured_output=False)
    def settings(
        action: Annotated[
            SettingsAction,
            Field(
                description="list | set_build | set_scale | save_profile | apply_profile"
                " | add_region | rename_region | color_region | delete_region"
            ),
        ],
        file: Annotated[
            str, Field(max_length=260, description="terrain name (alpine or alpine_v003) or path")
        ],
        resolution: Annotated[
            int | None, Field(ge=512, le=16384, description="set_build: 512, 1024, 2048 …")
        ] = None,
        bake_resolution: Annotated[
            int | None,
            Field(ge=512, le=16384, description="set_build: BakeResolution (512..16384 power of 2)"),
        ] = None,
        width_m: Annotated[
            float | None, Field(strict=True, description="set_scale: terrain width in metres")
        ] = None,
        relief_m: Annotated[
            float | None, Field(strict=True, description="set_scale: vertical span in metres, not altitude")
        ] = None,
        tiles: Annotated[int | None, Field(ge=1, le=64, description="set_build: tiles per side")] = None,
        organisation: Annotated[
            Organisation | None, Field(description="set_build: NodeSubFolder | None")
        ] = None,
        name: Annotated[
            str | None, Field(max_length=60, description="profile or region name (add_region: optional)")
        ] = None,
        new_name: Annotated[str | None, Field(max_length=60, description="rename_region")] = None,
        color: Annotated[
            list[float] | None,
            Field(min_length=3, max_length=3, description="region colour [r, g, b], 0..1"),
        ] = None,
        size: Annotated[
            int | None, Field(ge=512, le=16384, description="add_region: output resolution (2048)")
        ] = None,
        width: Annotated[
            float | None, Field(gt=0, le=1, description="add_region: share of the terrain (0.25)")
        ] = None,
        position: Annotated[
            list[float] | None,
            Field(min_length=2, max_length=2, description="add_region: [x, y] in steps of 0.125"),
        ] = None,
        save_to: Annotated[
            str | None,
            Field(
                max_length=200,
                description="project or full folder; default: sandbox, or next to an outside file",
            ),
        ] = None,
        detail: Annotated[bool, Field(description="JSON result")] = False,
        confirm: Annotated[bool, Field(description="delete_region. " + RISKY)] = False,
        confirmed: Annotated[ElicitationResult[Any], Resolve(confirm_settings)] = None,  # type: ignore[assignment]
    ) -> str:
        """Terrain scale, builds, profiles and regions. Ask the user before passing confirm=true."""  # noqa: E501
        return guard(
            "settings",
            action,
            lambda: edit_settings(
                action,
                file,
                resolution,
                tiles,
                organisation,
                name,
                new_name,
                color,
                size,
                width,
                position,
                save_to,
                detail,
                confirmed,
                confirm,
                width_m,
                relief_m,
                bake_resolution,
            ),
        )

    make_strict(mcp, "settings")
