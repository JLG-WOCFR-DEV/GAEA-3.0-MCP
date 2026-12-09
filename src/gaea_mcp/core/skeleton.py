"""An empty terrain document, built from ``data/empty_terrain.json`` (a Gaea-saved file, nodes removed).

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Nothing here is hand-written JSON: every key and default was written by Gaea. Only the nodes are
removed and the identity fields (ids, dates, version) are refreshed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config import SUPPORTED_GAEA_VERSION, Config, gaea_version, get_config
from .errors import GaeaError
from .serializer import read_terrain

EMPTY_TERRAIN = Path(__file__).resolve().parents[1] / "data" / "empty_terrain.json"
DATE_FORMAT = "%Y-%m-%d %H:%M:%SZ"  # Gaea's "yyyy-MM-dd HH:mm:ssZ"


def asset(doc: dict[str, Any]) -> dict[str, Any]:
    """The single asset of a terrain document (every Gaea-saved file has exactly one)."""
    try:
        return doc["Assets"]["$values"][0]
    except (KeyError, IndexError, TypeError) as exc:
        raise GaeaError("bad_terrain", "The file has no Assets.$values[0]", "not a Gaea 2 terrain") from exc


def nodes(doc: dict[str, Any]) -> dict[str, Any]:
    """The ``Nodes`` object: node Id (as a string) → node."""
    return asset(doc)["Terrain"]["Nodes"]


def new_terrain(cfg: Config | None = None, now: datetime | None = None) -> dict[str, Any]:
    """A terrain with no nodes, stamped with the installed Gaea version and the current UTC time."""
    cfg = cfg or get_config()
    source = EMPTY_TERRAIN
    if not source.is_file():
        raise GaeaError("skeleton_missing", f"{source.name} is missing from the package")
    doc = read_terrain(source)
    nodes(doc).clear()
    state = asset(doc)["State"]
    state["SelectedNode"] = -1
    state["NodeBookmarks"]["$values"].clear()
    asset(doc)["Terrain"]["Id"] = str(uuid.uuid4())
    doc["Id"] = uuid.uuid4().hex[:8]

    version = gaea_version(cfg)
    if version == "unknown":
        version = SUPPORTED_GAEA_VERSION
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime(DATE_FORMAT)
    meta = doc["Metadata"]
    meta["Version"] = meta["ModifiedVersion"] = version
    meta["DateCreated"] = meta["DateLastBuilt"] = meta["DateLastSaved"] = stamp
    return doc
