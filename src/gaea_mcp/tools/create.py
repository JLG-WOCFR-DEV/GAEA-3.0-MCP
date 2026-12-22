"""Tool ``create``: a new terrain file from a GraphSpec, a preset or a picture.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

The spec is turned into a document by core/graph (templates only), checked by core/validator and
written as ``<name>_v001.terrain`` into today's sandbox folder. ``from_preset`` takes
the spec from core/recipes, applies the knobs and the seed (same seed = same terrain).
``from_heightmap`` / ``from_dem`` / ``from_reference`` prepare a picture (core/images, written to the
sandbox ``inputs\\`` folder) and build the File-node pipeline of core/reference; a photo gets a checklist.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.elicitation import ElicitationResult
from mcp.server.mcpserver import Context, Elicit, MCPServer, Resolve
from pydantic import BaseModel, ConfigDict, Field, create_model

from ..config import get_config
from ..core import builddef as bd
from ..core import images as im
from ..core import scale
from ..core.catalog import norm
from ..core.errors import GaeaError
from ..core.graph import edges, exports, from_spec
from ..core.recipes import build_spec, get_preset, load_presets, rank_presets
from ..core.reference import FAITHFUL, heightmap_spec, photo_checklist
from ..core.sandbox import clean_name
from ..core.skeleton import nodes
from ..core.templates import get_templates
from ..strict import make_strict
from .common import guard, need, reply, save, to_json
from .confirm import answer_data, can_ask, verdict

CreateAction = Literal["from_spec", "from_preset", "from_heightmap", "from_dem", "from_reference"]
Kind = Literal["heightmap", "sketch", "aerial", "photo"]
Style = Literal["faithful", "natural", "dramatic", "subtle"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class SpecNode(_Strict):
    id: str = Field(max_length=40, description="your own short id, used by edges and exports")
    type: str = Field(max_length=60, description="node type, e.g. Mountain")
    params: dict[str, Any] = Field(default_factory=dict, description="GUI name or JSON key -> value")
    name: str | None = Field(default=None, max_length=80)


class SpecEdge(_Strict):
    source: str = Field(alias="from", max_length=40)
    to: str = Field(max_length=40)
    from_port: str = Field(default="Out", max_length=40)
    to_port: str = Field(default="In", max_length=40)


class SpecExport(_Strict):
    node: str = Field(max_length=40)
    port: str | None = Field(default=None, max_length=40, description="one output port to write")
    ports: Literal["primary", "all"] | list[str] | None = Field(
        default=None, description="ports to write: primary (default), all, or names"
    )
    intent: Literal["Heightfield", "Mask", "Color"] | None = Field(default=None, description="render intent")
    filename: str | None = Field(default=None, max_length=80)
    format: str | None = Field(default=None, max_length=12, description="EXR (default), PNG16, TIFF16 …")


class SpecVariable(_Strict):
    name: str = Field(max_length=60)
    type: Literal["Int", "Float", "Bool", "Choice", "Text", "Color"] = "Float"
    value: Any
    min: float | None = None
    max: float | None = None
    choices: list[str] | None = None
    bind: list[str] = Field(default_factory=list, description='"<node id>.<Param>" entries')


class GraphSpec(_Strict):
    name: str = Field(max_length=80, description="file name without version or extension")
    resolution: int | None = Field(default=None, description="power of two, 512 or more")
    width_m: float | None = Field(
        default=None, strict=True, description="Terrain width in metres, with relief_m"
    )
    relief_m: float | None = Field(
        default=None, strict=True, description="Vertical span in metres, with width_m"
    )
    nodes: list[SpecNode] = Field(min_length=1, max_length=200)
    edges: list[SpecEdge] = Field(default_factory=list, max_length=600)
    exports: list[SpecExport] = Field(default_factory=list, max_length=100)
    variables: list[SpecVariable] = Field(default_factory=list, max_length=100)


def create_from_spec(
    spec: dict[str, Any],
    save_to: str | None = None,
    detail: bool = False,
    seed: int | None = None,
    action: str = "from_spec",
    used: dict[str, Any] | None = None,
    extra: list[str] | None = None,
) -> str:
    """Build, validate and save a spec; returns the tool result text."""
    cfg = get_config()
    name = clean_name(str(need(spec.get("name"), "spec.name", action)))
    warnings: list[str] = []
    doc = from_spec(spec, get_templates(), cfg, warnings, seed=seed)
    path, notes = save(doc, name, f"create.{action}", None, save_to, warnings, cfg)
    table = nodes(doc)
    ids = dict(zip([n["id"] for n in spec["nodes"]], [int(k) for k in table], strict=True))
    if detail:
        data = {"file": str(path), "ids": ids, "knobs": used or {}, "warnings": notes, "notes": extra or []}
        return to_json(data)
    marks = sum(1 for _, s, ports in exports(doc) if s.get("IsEnabled") and ports)
    resolution = bd.resolution(doc)
    shown = {key: value for key, value in (used or {}).items() if value is not None}
    knobs = [" ".join(f"{key}={to_json(value)}" for key, value in shown.items())] if shown else []
    return reply(
        [
            f"created: {path}",
            f"{len(table)} nodes, {len(edges(doc))} wires, {marks} exports, resolution {resolution}",
            *knobs,
            *(extra or []),
            "ids: " + " ".join(f"{key}={value}" for key, value in ids.items()),
            *notes,
        ]
    )


def create_from_preset(
    preset: str,
    seed: int | None = None,
    knobs: dict[str, Any] | None = None,
    name: str | None = None,
    save_to: str | None = None,
    detail: bool = False,
    answer: Any = None,
) -> str:
    """Build a preset with its knobs and seed; the result names the values used (the seed above all)."""
    picked = getattr(answer_data(answer), "preset", None)
    if picked is None and verdict(answer) == "no" and close_presets(preset):
        return "not chosen: nothing was created"
    found = get_preset(picked if picked in close_presets(preset) else preset, get_config())
    spec, used = build_spec(found, seed, knobs, clean_name(name) if name else None)
    GraphSpec.model_validate(spec)
    return create_from_spec(spec, save_to, detail, seed=used["seed"], action="from_preset", used=used)


def close_presets(words: str | None) -> list[str]:
    """Up to three presets a text could mean; empty when it names a preset or is close to none."""
    presets = load_presets(get_config())
    if not words or words in presets or any(norm(n) == norm(words) for n in presets):
        return []
    return [name for name, hits, alike in rank_presets(words, presets)[:3] if hits or alike >= 0.5]


def confirm_preset(action: str, preset: str | None, ctx: Context) -> Any:
    """Resolver of the ``create`` tool: a preset text that names no preset but is close to some
    (an ambiguous prompt) is settled by the user, who picks one of up to three."""
    if action != "from_preset":
        return None
    try:
        choices = close_presets(preset)
    except Exception:  # noqa: BLE001 - the tool body runs into the same error and reports it
        return None
    if not choices or not can_ask(ctx):
        return None  # nobody to ask: the tool answers unknown_preset, the three closest names first
    model = create_model(
        "ChoosePreset",
        preset=(Literal[tuple(choices)], Field(description="The preset to build")),  # type: ignore[valid-type]
    )
    return Elicit(f"No preset is called {preset!r}. Which one did you mean?", model)


def create_from_image(
    action: str,
    image_path: str,
    kind: str = "heightmap",
    style: str | None = None,
    invert: bool = False,
    seed: int | None = None,
    name: str | None = None,
    save_to: str | None = None,
    detail: bool = False,
    width_m: float | None = None,
    relief_m: float | None = None,
) -> str:
    """Prepare a picture and write the terrain that reads it; a photo gets the checklist instead."""
    cfg = get_config()
    style = style or (FAITHFUL if action == "from_dem" else "natural")
    source = Path(image_path.strip().strip('"'))
    if kind == "photo":
        data, _, _ = im.read_source(str(source), None, cfg)
        lines = photo_checklist(source, (data.shape[1], data.shape[0]), cfg)
        return to_json({"kind": "photo", "file": None, "steps": lines}) if detail else reply(lines)
    physical = scale.dimensions(width_m, relief_m) if width_m is not None or relief_m is not None else None
    if action == "from_dem":
        made = im.prepare_dem(str(source), name, cfg=cfg)
        if physical is None:
            auto_w = made.metadata.get("auto_width_m")
            auto_r = made.metadata.get("relief_m")
            if auto_w is not None and auto_r is not None and auto_r > 0:
                physical = scale.dimensions(auto_w, auto_r)
    elif kind == "heightmap" and not invert and im.is_prepared(source):
        resolved = source.resolve()
        sidecar = im.read_sidecar(resolved) or {}
        made = im.Prepared(
            resolved, 0, 0, "prepared", notes=["the picture is used as it is"], metadata=sidecar
        )
        made.width = made.height = im.image_size(made.path)[0]
    else:
        made = im.prepare(str(source), None, name, invert=invert, kind=kind, cfg=cfg)
    spec = heightmap_spec(made.path, clean_name(name or source.stem), style, max(1024, made.width), cfg.major)
    extra = [f"input: {made.path} ({made.width} px from {made.source})"]
    if style == FAITHFUL:
        extra.append("faithful: the height map is written before the erosion, which only makes masks")
    elif action == "from_dem":
        extra.append(f"warning: style {style} erodes the surveyed relief; style=faithful keeps it")
    if physical:
        spec.update(width_m=physical["Width"], relief_m=physical["Height"])
        extra.append(f"terrain width {physical['Width']} m, vertical span {physical['Height']} m")
    extra += [f"note: {note}" for note in made.notes]
    return create_from_spec(spec, save_to, detail, seed=seed, action=action, extra=extra)


def register(mcp: MCPServer) -> None:
    """Register the ``create`` tool on ``mcp``."""

    @mcp.tool(name="create", structured_output=False)
    def create(
        action: Annotated[
            CreateAction,
            Field(description="from_spec | from_preset | from_heightmap | from_dem | from_reference"),
        ],
        spec: Annotated[GraphSpec | None, Field(description="from_spec: the graph to build")] = None,
        preset: Annotated[
            str | None, Field(max_length=80, description="from_preset: name (catalog list_presets)")
        ] = None,
        seed: Annotated[
            int | None, Field(ge=1, le=65535, description="same seed = same terrain (not from_spec)")
        ] = None,
        knobs: Annotated[
            dict[str, Any] | None,
            Field(description='from_preset: knob -> value; "<node>.<Param>" sets one parameter'),
        ] = None,
        name: Annotated[str | None, Field(max_length=80, description="file name (not from_spec)")] = None,
        image_path: Annotated[
            str | None,
            Field(max_length=260, description="from_heightmap, from_dem (GeoTIFF), from_reference: picture"),
        ] = None,
        kind: Annotated[
            Kind, Field(description="from_reference: heightmap | sketch | aerial | photo (photo: checklist)")
        ] = "heightmap",
        style: Annotated[
            Style | None,
            Field(
                description="picture actions: faithful (from_dem default: heights untouched, erosion only "
                "for masks) | subtle | natural (default of the others) | dramatic"
            ),
        ] = None,
        width_m: Annotated[
            float | None, Field(strict=True, description="Image imports: width in metres, with relief_m")
        ] = None,
        relief_m: Annotated[
            float | None,
            Field(strict=True, description="Image imports: vertical span in metres, with width_m"),
        ] = None,
        invert: Annotated[bool, Field(description="picture actions: dark is high")] = False,
        save_to: Annotated[
            str | None, Field(max_length=200, description="project name or full folder; default: sandbox")
        ] = None,
        detail: Annotated[bool, Field(description="JSON result")] = False,
        chosen: Annotated[ElicitationResult[Any], Resolve(confirm_preset)] = None,  # type: ignore[assignment]
    ) -> str:
        """Create a terrain file from a GraphSpec, a preset (knobs + seed) or a picture; a new version."""

        def work() -> str:
            if (width_m is not None or relief_m is not None) and action in ("from_preset", "from_spec"):
                raise GaeaError(
                    "bad_arguments",
                    "For from_spec use spec.width_m and spec.relief_m. For presets use settings set_scale.",
                )
            if action == "from_preset":
                return create_from_preset(
                    need(preset, "preset", action), seed, knobs, name, save_to, detail, chosen
                )
            if action in ("from_heightmap", "from_dem", "from_reference"):
                source = need(image_path, "image_path", action)
                what = kind if action == "from_reference" else "heightmap"
                return create_from_image(
                    action, source, what, style, invert, seed, name, save_to, detail, width_m, relief_m
                )
            if spec is None:
                raise GaeaError("missing_argument", "from_spec needs spec", "pass spec")
            data = spec.model_dump(by_alias=True, exclude_none=True)
            return create_from_spec(data, save_to, detail)

        return guard("create", action, work)

    make_strict(mcp, "create")
