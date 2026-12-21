"""Node catalog from Gaea's node list plus an index of the shipped examples.

The node list is ``Resources/Documentation/Help.json`` in Gaea 3 and ``Resources/Nodes.json`` in Gaea 2
(same layout); the examples are ``Resources/Examples/**`` (Gaea 3) or ``Examples`` (Gaea 2).

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Sources (EULA-safe): Nodes.json, Examples/*.terrain, GUI names. Nothing else.

Nodes.json is a list of nodes ``{Name, Description, Flubs}``. A node's Flubs are a flat list:
a Flub with ``IsGroup`` (and no ``Type``) is a GUI section header for the parameters after it;
``Command`` Flubs are GUI buttons and are skipped; ``Enum`` Flubs carry ``EnumValue`` children.

Nodes.json holds GUI names only. Ports and JSON keys are NOT here: they come from
node_templates.json (gaea_mcp.setup).
"""

from __future__ import annotations

import difflib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import Config, get_config
from .errors import GaeaError

log = logging.getLogger("gaea_mcp.catalog")

EXPECTED_NODE_COUNTS = {2: 182, 3: 176}  # node list size of the tested versions (2.3.0.1, 3.0.0.3000)
NODE_TYPE_PREFIX = "QuadSpinner.Gaea.Nodes."

# Nodes.json type name -> short name shown to the model.
PARAM_TYPES: dict[str, str] = {
    "Single": "float",
    "Int32": "int",
    "Boolean": "bool",
    "Enum": "enum",
    "Float2": "float2",
    "String": "str",
    "Byte": "byte",
    "Color": "color",
    "List`1": "list",
    "Guid": "guid",  # Gaea 3
    "Dictionary`2": "dict",  # Gaea 3
}
SKIPPED_TYPES = {"Command"}

# GUI name -> JSON type name, each one seen in capture 04_modifiers.
MODIFIER_TYPES: dict[str, str] = {
    "Clamp": "Clamp",
    "Mask by Slope": "Slope",
    "Warp": "Warp",
    "Strong": "Strong",
}

# Modifier GUI names (node > M menu). ``json_type`` is set only where a capture
# shows it; never guess it from the GUI name.
MODIFIERS: list[dict[str, str | None]] = [
    {"gui": name, "json_type": MODIFIER_TYPES.get(name)}
    for name in (
        "Influence",
        "Difference",
        "Mask by Slope",
        "Mask by Height",
        "Clamp",
        "Clip",
        "Equalize",
        "Strong",
        "Blur",
        "Warp",
        "Threshold",
        "Match Height",
    )
]

_TRAILING_COMMA = re.compile(r",(\s*[}\]])")


def norm(text: str) -> str:
    """Lookup key: lower case, letters and digits only ("Mask by Slope" == "maskbyslope")."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


@dataclass(frozen=True)
class Param:
    name: str  # GUI name, e.g. "Reduce Details"
    type: str  # short type, see PARAM_TYPES
    description: str = ""
    group: str = ""  # GUI section, "" when the node has none
    enum: tuple[str, ...] = ()
    enum_descriptions: tuple[str, ...] = ()

    def short(self) -> str:
        return f"{self.name} ({'|'.join(self.enum)})" if self.type == "enum" else f"{self.name} ({self.type})"

    def as_dict(self, detail: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "type": self.type}
        if self.group:
            out["group"] = self.group
        if self.type == "enum":
            out["enum"] = list(self.enum)
        if detail:
            if self.description:
                out["description"] = self.description
            if self.type == "enum" and any(self.enum_descriptions):
                out["enum_descriptions"] = dict(zip(self.enum, self.enum_descriptions, strict=True))
        return out


@dataclass(frozen=True)
class Node:
    name: str
    description: str
    params: tuple[Param, ...]
    commands: tuple[str, ...] = ()  # GUI buttons, listed for information only

    def param(self, name: str) -> Param | None:
        key = norm(name)
        return next((p for p in self.params if norm(p.name) == key), None)

    def groups(self) -> list[tuple[str, list[Param]]]:
        out: list[tuple[str, list[Param]]] = []
        for p in self.params:
            if not out or out[-1][0] != p.group:
                out.append((p.group, []))
            out[-1][1].append(p)
        return out

    def as_dict(self, detail: bool = True) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "params": [p.as_dict(detail) for p in self.params],
            "ports": None,
            "note": "GUI names only: no Gaea-saved sample of this node yet, so no ports or JSON keys.",
        }


@dataclass(frozen=True)
class Example:
    name: str  # file stem, e.g. "Canyon River with Sea"
    path: Path
    resolution: int | None
    nodes: tuple[tuple[int, str, str], ...]  # (id, type, display name)
    variables: int = 0
    groups: int = 0

    def type_counts(self) -> list[tuple[str, int]]:
        counts: dict[str, int] = {}
        for _, kind, _ in self.nodes:
            counts[kind] = counts.get(kind, 0) + 1
        return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))

    def as_dict(self, detail: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "file": str(self.path),
            "resolution": self.resolution,
            "node_count": len(self.nodes),
            "types": dict(self.type_counts()),
            "variables": self.variables,
            "groups": self.groups,
        }
        if detail:
            out["nodes"] = [{"id": i, "type": t, "name": n} for i, t, n in self.nodes]
        return out


def _parse_param(flub: dict[str, Any], group: str) -> Param:
    kind = flub["Type"]
    values = [f for f in flub.get("Flubs") or [] if f.get("Type") == "EnumValue"]
    return Param(
        name=flub["Name"],
        type=PARAM_TYPES.get(kind, kind) or "str",
        description=(flub.get("Description") or "").strip(),
        group=group,
        enum=tuple(v["Name"] for v in values),
        enum_descriptions=tuple((v.get("Description") or "").strip() for v in values),
    )


def parse_nodes(raw: list[dict[str, Any]]) -> dict[str, Node]:
    nodes: dict[str, Node] = {}
    for entry in raw:
        group = ""
        params: list[Param] = []
        commands: list[str] = []
        for flub in entry.get("Flubs") or []:
            kind = flub.get("Type")
            if kind is None:
                if flub.get("IsGroup"):
                    group = flub.get("Name", "")
                continue
            if kind in SKIPPED_TYPES:
                commands.append(flub.get("Name", ""))
                continue
            if kind not in PARAM_TYPES:
                log.warning(
                    "Nodes.json: unknown parameter type %r on %s.%s", kind, entry["Name"], flub.get("Name")
                )
            params.append(_parse_param(flub, group))
        nodes[entry["Name"]] = Node(
            name=entry["Name"],
            description=(entry.get("Description") or "").strip(),
            params=tuple(params),
            commands=tuple(commands),
        )
    return nodes


def load_terrain_lenient(path: Path) -> dict[str, Any]:
    """Read a .terrain for summaries. Gaea writes trailing commas in places; tolerate them."""
    text = path.read_text(encoding="utf-8-sig")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return json.loads(_TRAILING_COMMA.sub(r"\1", text))


def short_type(json_type: str) -> str:
    """``QuadSpinner.Gaea.Nodes.Mountain, Gaea.Nodes`` -> ``Mountain`` (also Gaea 3's ``…V3.Fracture``)."""
    return json_type.split(",")[0].rsplit(".", 1)[-1]


def example_paths(folder: Path) -> list[Path]:
    """Every ``.terrain`` under ``folder``, sub folders included (Gaea 3 sorts its examples into folders)."""
    try:
        return sorted(folder.rglob("*.terrain"))
    except OSError:
        return []


def build_resolution(asset: dict[str, Any]) -> int | None:
    """Build resolution: ``BuildDefinition.Sizing.Resolution`` (Gaea 3) or ``BuildDefinition.Resolution``."""
    build = asset.get("BuildDefinition") or {}
    sizing = build.get("Sizing")
    return (sizing if isinstance(sizing, dict) else build).get("Resolution")


def summarize_terrain(path: Path) -> Example:
    doc = load_terrain_lenient(path)
    asset = doc["Assets"]["$values"][0]
    terrain = asset["Terrain"]
    nodes: list[tuple[int, str, str]] = []
    for key, node in terrain.get("Nodes", {}).items():
        if not isinstance(node, dict):
            continue  # "$id"
        kind = short_type(str(node.get("$type", "?")))
        nodes.append((int(node.get("Id", key)), kind, str(node.get("Name", kind))))

    def count(obj: Any) -> int:
        if isinstance(obj, dict):
            values = obj.get("$values")
            return len(values) if isinstance(values, list) else len([k for k in obj if not k.startswith("$")])
        return len(obj) if isinstance(obj, list) else 0

    return Example(
        name=path.stem,
        path=path,
        resolution=build_resolution(asset),
        nodes=tuple(nodes),
        variables=count((asset.get("Automation") or {}).get("Variables")),
        groups=count(terrain.get("Groups")),
    )


@dataclass
class Catalog:
    nodes: dict[str, Node]
    examples_dir: Path
    _by_key: dict[str, str] = field(default_factory=dict, repr=False)
    _examples: dict[str, Example] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self._by_key = {norm(name): name for name in self.nodes}

    # -- nodes ---------------------------------------------------------------------------------
    def node(self, name: str) -> Node:
        found = self._by_key.get(norm(name))
        if found is None:
            close = difflib.get_close_matches(norm(name), list(self._by_key), n=3, cutoff=0.6)
            hint = ", ".join(self._by_key[c] for c in close)
            raise GaeaError(
                "unknown_node",
                f"No node named {name!r}",
                f"did you mean {hint}?" if hint else "use catalog list_nodes with search",
            )
        return self.nodes[found]

    def search_nodes(self, search: str | None) -> list[Node]:
        """All nodes, or matches ranked: name, then parameter/enum names, then description."""
        if not search or not search.strip():
            return list(self.nodes.values())
        key, words = norm(search), search.lower().split()
        ranked: list[tuple[int, str, Node]] = []
        for node in self.nodes.values():
            name = norm(node.name)
            if name == key:
                rank = 0
            elif name.startswith(key):
                rank = 1
            elif key in name:
                rank = 2
            elif any(key in norm(p.name) or any(key == norm(e) for e in p.enum) for p in node.params):
                rank = 3
            elif all(w in node.description.lower() for w in words):
                rank = 4
            else:
                continue
            ranked.append((rank, node.name.lower(), node))
        return [node for _, _, node in sorted(ranked, key=lambda r: r[:2])]

    # -- modifiers -----------------------------------------------------------------------------
    def modifier(self, name: str) -> dict[str, str | None]:
        key = norm(name)
        for mod in MODIFIERS:
            if key in (norm(str(mod["gui"])), norm(str(mod["json_type"] or "\0"))):
                return mod
        raise GaeaError("unknown_modifier", f"No modifier named {name!r}", "use catalog list_modifiers")

    # -- examples ------------------------------------------------------------------------------
    def examples(self) -> dict[str, Example]:
        if self._examples is None:
            found: dict[str, Example] = {}
            for path in example_paths(self.examples_dir):
                try:
                    found.setdefault(path.stem, summarize_terrain(path))
                except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
                    log.warning("Example skipped: %s (%r)", path.name, exc)
            self._examples = found
        return self._examples

    def example(self, name: str) -> Example:
        examples = self.examples()
        keys = {norm(n): n for n in examples}
        found = keys.get(norm(name.removesuffix(".terrain")))
        if found is None:
            close = difflib.get_close_matches(norm(name), list(keys), n=3, cutoff=0.5)
            hint = "; ".join(keys[c] for c in close)
            raise GaeaError(
                "unknown_example",
                f"No example named {name!r}",
                f"did you mean {hint}?" if hint else "use catalog search_examples",
            )
        return examples[found]

    def search_examples(self, search: str | None) -> list[Example]:
        """Examples whose file name contains the text or that use a node of that type."""
        examples = list(self.examples().values())
        if not search or not search.strip():
            return examples
        key = norm(search)
        by_name = [e for e in examples if key in norm(e.name)]
        by_type = [e for e in examples if e not in by_name and any(norm(t) == key for _, t, _ in e.nodes)]
        by_type.sort(key=lambda e: len(e.nodes))  # smallest graphs first: easiest to learn from
        return by_name + by_type


def load_catalog(cfg: Config | None = None) -> Catalog:
    cfg = cfg or get_config()
    try:
        with cfg.nodes_json.open("r", encoding="utf-8-sig") as fh:
            raw = json.load(fh)
    except OSError as exc:
        raise GaeaError("nodes_json_missing", f"Cannot read {cfg.nodes_json}", "run gaea doctor") from exc
    catalog = Catalog(nodes=parse_nodes(raw), examples_dir=cfg.examples_dir)
    if cfg.major >= 3:
        from .g3compat import ALIASES

        for gui, native in ALIASES.items():
            if gui in catalog.nodes:
                catalog._by_key.setdefault(norm(native), gui)
            elif native in catalog.nodes:
                catalog._by_key.setdefault(norm(gui), native)
    expected = EXPECTED_NODE_COUNTS.get(cfg.major)
    if expected and len(catalog.nodes) != expected:
        log.warning("%s has %d nodes, expected %d", cfg.nodes_json.name, len(catalog.nodes), expected)
    return catalog


_catalog: Catalog | None = None


def get_catalog() -> Catalog:
    global _catalog
    if _catalog is None:
        _catalog = load_catalog()
    return _catalog


def reset_catalog() -> None:
    """Drop the cached catalog (tests)."""
    global _catalog
    _catalog = None
