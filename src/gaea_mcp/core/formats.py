"""Export file formats: gaea-mcp's names and the ``Format`` value a terrain file stores.

gaea-mcp names formats as Gaea 2 does, by bits per channel: PNG16 is a 16-bit height map, PNG8 an 8-bit
mask or colour map. Gaea 3.0's Swarm (3.0.0.3000, test builds) reads the PNG values by bits per pixel:
``PNG8`` writes an 8-bit palette image, ``PNG16`` 8-bit RGB and ``PNG64`` 16 bits per channel (grey for
a height map, RGB for a colour map). A Gaea 3 file therefore stores ``PNG64`` for gaea-mcp's PNG16 and
``PNG16`` for its PNG8; the TIFF, RAW and EXR values mean the same in both versions.
"""

from __future__ import annotations

from typing import Any

from .skeleton import is_gaea3

G3_PNG = {"PNG16": "PNG64", "PNG8": "PNG16"}  # gaea-mcp name -> Gaea 3 file value
G3_PNG_NAMES = {stored: name for name, stored in G3_PNG.items()}


def g3_node(node: dict[str, Any]) -> bool:
    """A node of a Gaea 3 file (Gaea 3 writes ``Directives`` on every node)."""
    return "Directives" in node


def stored(doc: dict[str, Any] | None, fmt: str, gaea3: bool | None = None) -> str:
    """The ``Format`` value to write for gaea-mcp's format name ``fmt``."""
    if gaea3 is None:
        gaea3 = doc is not None and is_gaea3(doc)
    return G3_PNG.get(fmt, fmt) if gaea3 else fmt


def name(value: Any, gaea3: bool) -> Any:
    """gaea-mcp's name of a stored ``Format`` value (PNG64 in a Gaea 3 file reads as PNG16)."""
    return G3_PNG_NAMES.get(value, value) if gaea3 else value
