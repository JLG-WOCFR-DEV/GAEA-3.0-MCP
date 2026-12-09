"""Tool ``preview``: a small picture or the height statistics of a build output.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

``image`` returns one line of text and the picture (512 px JPEG, quality 80, unless asked otherwise);
the file is also kept in ``SANDBOX_DIR\\<today>\\previews\\``. A height map is shown as a hillshade, a
mask as grey, a colour map as it is. ``stats`` returns numbers only.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from pydantic import Field

from ..config import get_config
from ..core import imaging
from ..core.errors import GaeaError
from ..core.sandbox import previews_dir
from ..core.serializer import read_terrain
from ..core.swarm import ACTIVE, get_manager
from ..core.views import output_kinds
from ..strict import make_strict
from .common import failed, reply, require_gaea, size_lines, to_json

log = logging.getLogger("gaea_mcp.tools.preview")

PreviewAction = Literal["image", "stats"]
PreviewMode = Literal["auto", "hillshade", "gray", "color"]


def _kinds(terrain: Path) -> dict[str, str]:
    """Output file stem (lower case) -> "height" | "mask" | "color" (``views.output_kinds``)."""
    try:
        return output_kinds(read_terrain(terrain))
    except GaeaError:
        return {}


def pick_output(job: str | None, file: str | None, output: str | None) -> tuple[Path, str | None, str]:
    """The image to show: (path, kind from the terrain's export marks, a short name for the preview)."""
    if file:
        path = Path(file.strip().strip('"'))
        if not path.is_absolute():
            raise GaeaError("bad_path", f"{path} is not a full path", "pass a full path, or job")
        return path, None, path.parent.name
    manager = get_manager()
    jobs = manager.all()
    if job is None and not jobs:
        raise GaeaError("missing_argument", "preview needs job or file", "pass the job id build returned")
    found = manager.get(job) if job else jobs[-1]
    if found.state in ACTIVE:
        raise GaeaError("job_not_finished", f"{found.id} is {found.state}", f"jobs status job={found.id}")
    images = [Path(p) for p in found.outputs if Path(p).suffix.lower() in imaging.IMAGE_SUFFIXES]
    if not images:
        raise GaeaError(
            "no_outputs", f"{found.id} ({found.state}) has no image outputs", f"jobs report job={found.id}"
        )
    kinds = _kinds(Path(found.terrain))
    if output:
        key = output.lower()
        match = [p for p in images if key == p.name.lower() or key == p.stem.lower()]
        match = match or [p for p in images if key in p.stem.lower()]
        if not match:
            raise GaeaError(
                "unknown_output",
                f"No output matches {output!r}",
                "have: " + ", ".join(p.name for p in images),
            )
        chosen = match[0]
    else:  # a height map first, then colour, then masks

        def rank(path: Path) -> tuple[int, str]:
            kind = kinds.get(path.stem.lower(), "height")
            if kind != "mask" and imaging.is_color_file(path):
                kind = "color"
            return ({"height": 0, "color": 1}.get(kind, 2), path.name)

        chosen = min(images, key=rank)
    return chosen, kinds.get(chosen.stem.lower()), Path(found.buildpath).name


def make_preview(
    action: str,
    job: str | None = None,
    file: str | None = None,
    output: str | None = None,
    size: int | None = None,
    png: bool = False,
    mode: str = "auto",
    detail: bool = False,
) -> Any:
    cfg = get_config()
    path, kind, name = pick_output(job, file, output)
    if action == "stats":
        loaded = imaging.load_image(path)
        found = imaging.stats(loaded.data)
        width, height = loaded.data.shape[1], loaded.data.shape[0]
        if detail:
            return to_json({"file": str(path), "width": width, "height": height, **found})
        lines = [
            f"{path.name}: {width}x{height} {loaded.source}"
            + (", colour (stats of the brightness)" if loaded.is_color else ""),
            f"min {found['min']} max {found['max']} mean {found['mean']} range {found['range']}",
            f"flat {found['flat_pct']}% clipped {found['clipped_pct']}% "
            f"mean slope {found['mean_slope_deg']} deg",
            *(
                f"warning: {w}"
                for w in imaging.stats_warnings(found)
                if kind != "mask" and not loaded.is_color
            ),
        ]
        return reply(lines)
    if mode == "auto" and kind == "mask":
        mode = "gray"
    made = imaging.preview(path, size or cfg.preview_size, png, mode)
    suffix = ".png" if png else ".jpg"
    target = previews_dir(cfg) / f"{name}__{path.stem}_{made['width']}{suffix}"
    number = 2
    while target.exists() and target.read_bytes() != made["data"]:  # never overwrite another picture
        target = target.with_name(f"{name}__{path.stem}_{made['width']}_{number}{suffix}")
        number += 1
    if not target.exists():
        target.write_bytes(made["data"])
    source = "x".join(str(v) for v in made["source_size"])
    shown = "colour" if made["kind"] == "color" else ("mask" if mode == "gray" else "hillshade")
    picture = f"{made['width']}x{made['height']} {made['format']}"
    lines = [f"{path.name} ({source} {made['source']}) as {shown}, {picture}", f"saved: {target}"]
    if made["stats"] and shown == "hillshade":
        lines += [f"warning: {w}" for w in imaging.stats_warnings(made["stats"])]
    return [reply(lines + size_lines(cfg)), Image(data=made["data"], format=made["format"])]


def register(mcp: MCPServer) -> None:
    """Register the ``preview`` tool on ``mcp``."""

    @mcp.tool(name="preview", structured_output=False)
    def preview(
        action: Annotated[PreviewAction, Field(description="image | stats")],
        job: Annotated[
            str | None, Field(max_length=20, description="build job id; default: the newest")
        ] = None,
        file: Annotated[
            str | None, Field(max_length=260, description="path of an output image instead")
        ] = None,
        output: Annotated[
            str | None, Field(max_length=80, description="which output of the job, e.g. Flow or Color_Out")
        ] = None,
        size: Annotated[
            int | None, Field(ge=64, le=2048, description="longer side in px; default 512")
        ] = None,
        png: Annotated[bool, Field(description="PNG instead of JPEG")] = False,
        mode: Annotated[PreviewMode, Field(description="auto | hillshade | gray | color")] = "auto",
        detail: Annotated[bool, Field(description="stats: JSON result")] = False,
    ) -> list[Any] | str:
        """Look at a build output: image (hillshade/colour preview, 512 px JPEG) or stats (height numbers)."""

        def work() -> Any:
            return make_preview(action, job, file, output, size, png, mode, detail)

        log.info("preview action=%s", action)
        try:
            require_gaea()
            return work()
        except Exception as exc:  # noqa: BLE001 - a tool never raises
            return failed("preview", action, exc)

    make_strict(mcp, "preview")
