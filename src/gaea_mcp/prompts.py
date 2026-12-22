"""MCP prompts: short workflows the user starts by name.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

A prompt is text for the model, read only when the user picks it, so it costs nothing per turn. The
word lists come from the presets themselves (core/recipes) and ``data/preset_words.json``.
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from .core.recipes import load_presets


def terrain_from_text(description: str) -> str:
    """The steps from a description to a built terrain (preset → knobs → build → preview)."""
    presets = [p for p in load_presets().values() if p.builtin]
    table = "\n".join(f"- {p.name}: {p.about}. Words: {', '.join(p.words)}" for p in presets)
    return (
        f"Make a Gaea terrain for: {description}\n\n"
        "1. Pick the preset whose words fit best. If two fit equally, ask the user which one.\n"
        f"{table}\n"
        "2. catalog list_presets name=<preset> shows its knobs. Map the words to knobs: "
        "snowy -> snow=true (volcano, alpine_peaks); island -> island=true (volcano) or preset island; "
        "old / weathered -> higher erosion; young / sharp / jagged -> lower erosion, style Alpine; "
        "tall / dramatic -> higher height; gentle / soft -> rolling_hills or lower height; "
        "deep -> depth or downcutting.\n"
        "3. create from_preset preset=<preset> knobs={…} (omit seed for a new terrain; the result names "
        "the seed, and the same seed gives the same terrain).\n"
        "4. build start file=<name> resolution=512, then jobs status until done.\n"
        "5. preview sheet job=<id> and look at it (3D, relief, colour, masks); its text gives numbers and "
        "warnings. After a change, build again and use preview compare job=<before> others=[<after>].\n"
        "6. Say what you made (preset, knobs, seed) and offer one change. Use graph actions for anything "
        "a knob does not cover (e.g. graph insert_between type=Thermal2)."
    )


def terrain_from_image(image_path: str, kind: str = "heightmap") -> str:
    """The steps from a reference picture to a built terrain (``create from_reference``)."""
    return (
        f"Make a Gaea terrain from the picture {image_path} (kind: {kind}).\n\n"
        f"1. create from_reference image_path={image_path} kind={kind}.\n"
        "   - heightmap, sketch, aerial: the picture is prepared (16-bit, square, power of two) and a "
        "File -> Autolevel -> Erosion2 -> SatMap terrain is written.\n"
        "     style = faithful | subtle | natural | dramatic.\n"
        "   - photo: no terrain is written. The result is a checklist: look at the picture yourself, "
        "pick a preset and knobs, then create from_preset.\n"
        "2. build start file=<name> resolution=512, then jobs status until done.\n"
        "3. preview sheet job=<id>. Dark must be low and bright high: if the terrain looks inside out, "
        "run create from_reference again with invert=true.\n"
        "4. preview compare job=<id> others=[\"input\"] shows how far erosion moved the source relief.\n"
        "5. Say what you made and offer one change (style, blur, erosion)."
    )


def register(mcp: MCPServer) -> None:
    """Register the prompts on ``mcp``."""

    @mcp.prompt(name="terrain-from-text", description="Text description -> preset -> build -> preview.")
    def from_text(description: str) -> str:
        return terrain_from_text(description)

    @mcp.prompt(name="terrain-from-image", description="Reference picture -> terrain -> build -> preview.")
    def from_image(image_path: str, kind: str = "heightmap") -> str:
        return terrain_from_image(image_path, kind)
