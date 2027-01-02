"""Tool ``images``: pictures for the File node, masks, crops, converted outputs and packages.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

All work is in core/images; everything is written to today's sandbox folder (``inputs\\``,
``packages\\``, ``converted\\`` next to a build output) under a new name.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..config import get_config
from ..core import canopy, facets
from ..core import housekeeping as hk
from ..core import images as im
from ..core.errors import GaeaError
from ..core.sandbox import clean_name, resolve_terrain
from ..core.swarm import ACTIVE, get_manager
from ..strict import make_strict
from .common import guard, need, reply, size_lines, to_json
from .preview import pick_output

ImagesAction = Literal["prepare", "inspect_dem", "make_mask", "crop", "convert_output", "package"]


def _made(made: im.Prepared, head: str, extra: list[str], detail: bool) -> str:
    if detail:
        data = {
            "file": str(made.path),
            "width": made.width,
            "height": made.height,
            "source": made.source,
            "low": made.low,
            "high": made.high,
            "notes": made.notes,
            **({"metadata": made.metadata} if made.metadata else {}),
        }
        return to_json(data)
    lines = [f"{head}: {made.path}", *extra, *(f"note: {n}" for n in made.notes)]
    return reply(lines + size_lines())


def inspect_dem(image_path: str, fit: str, detail: bool) -> str:
    info = im.inspect_dem(image_path, fit=fit)
    if detail:
        return to_json(info)
    w, h = info["raster_px"]
    crs = info["crs"]
    crs_parts = [
        p
        for p in (
            crs.get("model_type"),
            f"EPSG:{crs['epsg']}" if crs.get("epsg") else None,
            crs.get("citation"),
        )
        if p
    ]
    lines = [
        f"dem: {info['file']} ({w}x{h} px {info['dtype']})",
        f"elevation: {info['base_altitude_m']:g}..{info['max_altitude_m']:g} m "
        f"(relief {info['relief_m']:g} m, 16-bit step {info['uint16_step_m']:.5f} m)",
        "crs: " + (", ".join(crs_parts) if crs_parts else "unknown"),
    ]
    if info["pixel_spacing_m"]:
        dx, dy = info["pixel_spacing_m"]
        ex, ey = info["extent_m"]
        lines.append(f"spacing: {dx:g} x {dy:g} m | extent: {ex:g} x {ey:g} m")
    elif info["pixel_spacing"]:
        dx, dy = info["pixel_spacing"]
        unit = crs.get("angular_unit") or crs.get("linear_unit") or "units"
        lines.append(f"spacing: {dx:g} x {dy:g} {unit}")
    if info["nodata_count"] or info["nodata_tag"] is not None:
        lines.append(f"nodata: tag={info['nodata_tag']}, empty cells={info['nodata_count']}")
    if info["auto_width_m"] is not None:
        lines.append(f"auto width ({fit}): {info['auto_width_m']:g} m ({info['auto_scale_reason']})")
    else:
        lines.append(f"auto width ({fit}): none ({info['auto_scale_reason']})")
    return reply(lines)


def prepare(
    image_path: str | None,
    image_base64: str | None,
    name: str | None,
    kind: str,
    size: int | None,
    blur: float | None,
    invert: bool,
    fit: str,
    normalise: bool,
    detail: bool,
) -> str:
    if image_path and image_path.lower().endswith((".tif", ".tiff")) and kind == "dem":
        made = im.prepare_dem(image_path, name, size, "crop" if fit == "pad" else fit)
    else:
        made = im.prepare(image_path, image_base64, name, size, blur, invert, fit, normalise, kind)
    extra = [
        f"{made.width}x{made.height} 16-bit grey from {made.source}, values {made.low:g}..{made.high:g}",
        f"use: create from_heightmap image_path={made.path}",
    ]
    return _made(made, "prepared", extra, detail)


def make_mask(
    image_path: str,
    mode: str,
    low: float | None,
    high: float | None,
    feather: float,
    invert: bool,
    name: str | None,
    detail: bool,
    width_m: float | None = None,
    relief_m: float | None = None,
) -> str:
    made, cover = im.make_mask(
        image_path, mode, low, high, feather, invert, name, width_m=width_m, relief_m=relief_m
    )
    unit = "deg" if mode == "slope" else "of the height"
    span = f"{0 if low is None else low:g}..{'top' if high is None else f'{high:g}'} {unit}"
    extra = [f"{made.width}x{made.height} {mode} mask {span}, covers {cover}%"]
    if cover in (0.0, 100.0):
        extra.append("warning: the mask is empty" if cover == 0.0 else "warning: the mask covers everything")
    return _made(made, "mask", extra, detail)


def river_mask(
    image_path: str,
    name: str | None,
    depth_m: float,
    start: list[float] | None,
    end: list[float] | None,
    width_m: float | None,
    relief_m: float | None,
    detail: bool,
) -> str:
    """The bed of the river as a mask, and the height map with that bed opened."""
    made, opened, found = im.make_river(image_path, name, depth_m, start, end, width_m, relief_m)
    extra = [
        f"river: {found.length_m:.0f} m long, falls {found.fall_m:.1f} m, bed "
        f"{made.metadata['area_m2'] / found.length_m:.0f} m wide on average",
        f"from {_place(found.course[0], made)} to {_place(found.course[-1], made)} "
        "(x,y as 0..1 from the top left)",
        f"height map with the bed opened: {opened}",
    ]
    return _made(made, "mask", extra, detail)


def _place(point: tuple[int, int], made: im.Prepared) -> str:
    return f"{point[1] / (made.width - 1):.3f},{point[0] / (made.height - 1):.3f}"


def convert_output(
    image_path: str | None, job: str | None, output: str | None, fmt: str, size: int | None, detail: bool
) -> str:
    source = pick_output(job, image_path, output)[0]
    made = im.convert(source, fmt, size)
    weight = hk.show_size(made.path.stat().st_size)
    extra = [f"{source.name} -> {fmt.upper()}, {made.width}x{made.height}, {weight}"]
    return _made(made, "converted", extra, detail)


def package(file: str | None, job: str | None, name: str | None, detail: bool) -> str:
    cfg = get_config()
    extra: dict[str, object] = {}
    if job or not file:
        manager = get_manager()
        jobs = manager.all()
        if not job and not jobs:
            raise GaeaError(
                "missing_argument", "package needs file or job", "pass a terrain name or a job id"
            )
        found = manager.get(job) if job else jobs[-1]
        if found.state in ACTIVE:
            raise GaeaError("job_not_finished", f"{found.id} is {found.state}", f"jobs status job={found.id}")
        terrain, build = Path(found.terrain), Path(found.buildpath)
        extra = {"job": found.id, "resolution": found.resolution}
    else:
        terrain = resolve_terrain(file, cfg)
        build = hk.find_build(terrain, cfg)
    terrain = hk.built_terrain(build, terrain) if build else terrain
    files = hk.build_files(build) if build and build.is_dir() else []
    made = im.package(terrain if terrain.is_file() else None, files, build, name or terrain.stem, extra, cfg)
    if detail:
        return to_json({**made, "path": str(made["path"]), "build": str(build) if build else None})
    lines = [
        f"package: {made['path']}",
        f"{made['files']} files, {hk.show_size(made['bytes'])}: {terrain.name}"
        + (
            f" + {len(files)} outputs of {build.name}"
            if files and build
            else " (no finished build: terrain only)"
        ),
        "still writing in the background (large package)" if made["writing"] else "",
    ]
    return reply(lines + size_lines(cfg))


def register(mcp: MCPServer) -> None:
    """Register the ``images`` tool on ``mcp``."""

    @mcp.tool(name="images", structured_output=False)
    def images(
        action: Annotated[
            ImagesAction,
            Field(description="prepare | inspect_dem | make_mask | crop | convert_output | package"),
        ],
        image_path: Annotated[
            str | None, Field(max_length=260, description="full path of a picture or build output")
        ] = None,
        image_base64: Annotated[
            str | None, Field(max_length=im.MAX_BASE64, description="prepare: picture data instead of a path")
        ] = None,
        name: Annotated[str | None, Field(max_length=80, description="name of the new file")] = None,
        kind: Annotated[
            Literal["heightmap", "sketch", "aerial", "dem"], Field(description="prepare: what the picture is")
        ] = "heightmap",
        size: Annotated[
            int | None, Field(ge=64, le=8192, description="prepare: 512|1024|2048|4096; convert: longer side")
        ] = None,
        blur: Annotated[
            float | None, Field(ge=0, le=256, description="prepare: px; default: light for 8-bit sources")
        ] = None,
        invert: Annotated[bool, Field(description="prepare, make_mask: turn dark and bright round")] = False,
        fit: Annotated[
            Literal["pad", "crop", "stretch"], Field(description="prepare: how a picture becomes square")
        ] = "pad",
        normalise: Annotated[bool, Field(description="prepare: stretch the values to 0..1")] = False,
        mode: Annotated[
            Literal["height", "slope", "river", "canopy", "facets"],
            Field(
                description="make_mask: height | slope | river | canopy (CHM mask+CSV) | facets (TIN mask)"
            ),
        ] = "height",
        min_height_m: Annotated[
            float, Field(ge=0, le=200, description="canopy: minimum tree height in metres")
        ] = 2.0,
        min_spacing_m: Annotated[
            float, Field(gt=0, le=200, description="canopy: minimum scatter spacing in metres")
        ] = 4.0,
        max_height_m: Annotated[
            float | None, Field(gt=0, le=500, description="canopy: height scale for non-GeoTIFF CHM")
        ] = None,
        river_from: Annotated[
            list[float] | None,
            Field(
                min_length=2,
                max_length=2,
                description="river: where it enters, [x, y] as 0..1; default: found",
            ),
        ] = None,
        river_to: Annotated[
            list[float] | None,
            Field(min_length=2, max_length=2, description="river: where it leaves, [x, y] as 0..1"),
        ] = None,
        depth_m: Annotated[
            float,
            Field(gt=0, le=50, description="river: ground up to this far above the water belongs to it"),
        ] = 0.6,
        low: Annotated[
            float | None, Field(ge=0, le=90, description="make_mask: from (height 0..1, slope in deg)")
        ] = None,
        high: Annotated[float | None, Field(ge=0, le=90, description="make_mask: to")] = None,
        feather: Annotated[float, Field(ge=0, le=90, description="make_mask: soft edge, same unit")] = 0.0,
        box: Annotated[
            list[float] | None,
            Field(min_length=4, max_length=4, description="crop: [left, top, width, height] as 0..1"),
        ] = None,
        format: Annotated[  # noqa: A002 - the argument name the user sees
            Literal["PNG16", "PNG8", "TIFF16", "TIFF32", "JPEG", "RAW16"],
            Field(description="convert_output: target format"),
        ] = "PNG16",
        job: Annotated[
            str | None, Field(max_length=20, description="convert_output, package: build job id")
        ] = None,
        output: Annotated[
            str | None, Field(max_length=80, description="convert_output: which output of the job")
        ] = None,
        file: Annotated[
            str | None, Field(max_length=260, description="package: terrain name or path")
        ] = None,
        width_m: Annotated[
            float | None, Field(gt=0, description="make_mask slope, river: terrain width if unknown")
        ] = None,
        relief_m: Annotated[
            float | None, Field(gt=0, description="make_mask slope, river: metres between height 0 and 1")
        ] = None,
        detail: Annotated[bool, Field(description="JSON result")] = False,
    ) -> str:
        """Prepare a picture as height map, make a mask, crop, convert a build output, or zip a package."""

        def work() -> str:
            if action == "prepare":
                return prepare(
                    image_path, image_base64, name, kind, size, blur, invert, fit, normalise, detail
                )
            if action == "inspect_dem":
                return inspect_dem(
                    need(image_path, "image_path", action), "crop" if fit == "pad" else fit, detail
                )
            if action == "make_mask":
                source = need(image_path, "image_path", action)
                if mode == "river":
                    return river_mask(source, name, depth_m, river_from, river_to, width_m, relief_m, detail)
                if mode == "canopy":
                    cfg = get_config()
                    folder = im.inputs_dir(cfg)
                    base_name = clean_name(name) if name else clean_name(Path(source).stem)
                    out_name = base_name
                    n = 2
                    while (folder / f"{out_name}_canopy_mask.png").exists() or (
                        folder / f"{out_name}_canopy_points.csv"
                    ).exists():
                        out_name = f"{base_name}_{n}"
                        n += 1
                    res = canopy.process_canopy(
                        source,
                        folder,
                        out_name,
                        min_height_m=min_height_m,
                        min_spacing_m=min_spacing_m,
                        width_m=width_m,
                        max_height_m=max_height_m,
                        cfg=cfg,
                    )
                    if detail:
                        return to_json(res)
                    return reply(
                        [
                            f"canopy mask: {res['mask_file']} ({res['width_px']}x{res['height_px']})",
                            f"points csv: {res['points_csv']} ({res['point_count']} crown peaks, "
                            f"max {res['max_canopy_m']:g} m)",
                            f"coverage >= {res['min_height_m']:g} m: source {res['source_cover_pct']:g}%, "
                            f"mask {res['mask_cover_pct']:g}% (delta {res['coverage_delta_pct']:g}%, "
                            f"{'PASS' if res['coverage_within_2pct'] else 'WARN'})",
                            *(f"note: {n}" for n in res["notes"]),
                        ]
                    )
                if mode == "facets":
                    cfg = get_config()
                    folder = im.inputs_dir(cfg)
                    base_name = clean_name(name) if name else clean_name(Path(source).stem)
                    out_name = base_name
                    n = 2
                    while (folder / f"{out_name}_facet_mask.png").exists():
                        out_name = f"{base_name}_{n}"
                        n += 1
                    res = facets.detect_dem_facets(
                        source,
                        folder,
                        out_name,
                        width_m=width_m,
                        relief_m=relief_m,
                        cfg=cfg,
                    )
                    if detail:
                        return to_json(res)
                    return reply(
                        [
                            f"facet mask: {res['mask_file']} ({res['width_px']}x{res['height_px']})",
                            f"regions: {res['facet_regions']} ({res['facet_pixels']} px, "
                            f"{res['facet_cover_pct']:g}%), mean slope {res['mean_facet_slope_deg']:g} deg",
                            f"recommended blur: {res['recommended_blur_px']:g} px",
                            *(f"note: {n}" for n in res["notes"]),
                        ]
                    )
                return make_mask(source, mode, low, high, feather, invert, name, detail, width_m, relief_m)
            if action == "crop":
                made = im.crop(need(image_path, "image_path", action), need(box, "box", action), name)
                return _made(made, "cropped", [f"{made.width}x{made.height} from {made.source}"], detail)
            if action == "convert_output":
                if not image_path and size is not None and size < 64:
                    raise GaeaError("bad_size", f"size {size}", "use 64 or more")
                return convert_output(image_path, job, output, format, size, detail)
            return package(file, job, name, detail)

        return guard("images", action, work)

    make_strict(mcp, "images")
