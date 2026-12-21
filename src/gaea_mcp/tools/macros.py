"""Portable subgraphs. No binary macro execution or Gaea installation writes."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from ..config import get_config
from ..core import graph as g
from ..core.catalog import norm
from ..core.errors import GaeaError
from ..core.sandbox import clean_name
from ..core.skeleton import asset, nodes
from ..core.templates import get_templates
from .create import GraphSpec

SUFFIX = ".graph.json"
LIMIT = 2_000_000


class Fragment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    graph: GraphSpec
    inputs: list[tuple[str, str]]
    output: tuple[str, str]


def location(name: str) -> Path:
    cfg = get_config()
    folder = cfg.workspace / "macros"
    path = folder / (clean_name(name) + SUFFIX)
    if not cfg.is_allowed(path) or path.resolve().parent != cfg.workspace.resolve() / "macros":
        raise GaeaError("bad_path", "Use a local workspace macro name")
    return path


def validate_fragment(fragment: Fragment) -> None:
    spec = fragment.graph
    ids = {item.id for item in spec.nodes}
    if spec.exports or spec.variables or len(ids) != len(spec.nodes) or len(fragment.inputs) > 600:
        raise GaeaError("bad_macro", "Expected unique nodes without variables or exports")
    for item in spec.nodes:
        kind = g.lookup_template(get_templates(), item.type).name
        if kind in {"Macro", "MacroPort", "File", "Import", "FileSequence", "Export"}:
            raise GaeaError("bad_macro", f"{kind} is not a portable processing node")
    refs = {fragment.output[0], *(key for key, _ in fragment.inputs)}
    for wire in spec.edges:
        refs.update((wire.source, wire.to))
    if not refs <= ids:
        raise GaeaError("bad_macro", "Unknown node in macro wiring")


def load(path: Path) -> Fragment:
    if not path.is_file() or path.stat().st_size > LIMIT:
        raise GaeaError("bad_macro", f"Missing or oversized macro {path.name}")
    try:
        fragment = Fragment.model_validate_json(path.read_bytes())
    except ValidationError as exc:
        raise GaeaError("bad_macro", f"Invalid graph macro {path.name}") from exc
    validate_fragment(fragment)
    return fragment


def capture(doc: dict[str, Any], name: str, refs: list[int | str], port: str | None) -> Path:
    path = location(name)
    ids = {g.find_node(doc, ref)["Id"] for ref in refs}
    if not ids or len(ids) != len(refs):
        raise GaeaError("bad_macro", "Select distinct nodes")
    wires = g.edges(doc)
    incoming = [w for w in wires if w[2] in ids and w[0] not in ids]
    sinks = ids - {a for a, _, b, _ in wires if a in ids and b in ids}
    if len(sinks) != 1 or len({(a, p) for a, p, _, _ in incoming}) > 1:
        raise GaeaError("bad_macro", "Select one output node and at most one external source port")
    end = sinks.pop()
    if not ids <= {end, *g.reach(doc, end, True)}:
        raise GaeaError("bad_macro", "All selected nodes must feed the output")
    target = g.get_node(doc, end)
    out = g.find_port(target, port or g.primary_port(target, "Out"), "Out")["Name"]
    auto = asset(doc)["Automation"]
    if any(b["Node"] in ids for b in auto["Bindings"]["$values"]) or any(
        key.split("_", 1)[0] in {str(n) for n in ids} for key in auto["Expressions"]
    ):
        raise GaeaError("bad_macro", "Remove variable bindings and expressions before capture")
    sub = deepcopy(doc)
    table = nodes(sub)
    for key in list(table):
        if int(key) not in ids:
            del table[key]
        else:
            table[key].pop("SaveDefinition", None)
            if table[key].get("Directives"):
                raise GaeaError("bad_macro", "Directives cannot be serialized as macro parameters")
    for _, _, b, p in incoming:
        g.disconnect(sub, b, p)
    for field in ("Groups", "Notes", "Regions"):
        asset(sub)["Terrain"].pop(field, None)
    asset(sub)["Automation"] = {}
    warnings: list[str] = []
    # A reusable fragment inherits the destination scale.
    for field in ("Width", "Height", "Ratio"):
        asset(sub)["Terrain"].pop(field, None)
    data = g.to_spec(sub, get_templates(), clean_name(name), warnings)
    if warnings:
        raise GaeaError("bad_macro", "Cannot capture without data loss: " + " / ".join(warnings))
    fragment = Fragment(
        graph=GraphSpec.model_validate(data),
        inputs=[(f"n{b}", p) for _, _, b, p in incoming],
        output=(f"n{end}", out),
    )
    validate_fragment(fragment)
    content = fragment.model_dump_json(by_alias=True, exclude_none=True, indent=2).encode()
    if len(content) > LIMIT:
        raise GaeaError("bad_macro", "Macro exceeds 2 MB")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as stream:
            stream.write(content)
    except FileExistsError as exc:
        raise GaeaError("macro_exists", f"{path.name} already exists", "choose another name") from exc
    return path


def insert(
    doc: dict[str, Any],
    name: str,
    node: int | str | None,
    to: int | str | None,
    from_port: str | None,
    to_port: str | None,
    warnings: list[str],
) -> str:
    fragment = load(location(name))
    if bool(fragment.inputs) != (node is not None):
        raise GaeaError("bad_macro", "Pass node only for macros with an external input")
    source = g.find_node(doc, node) if node is not None else None
    consumer = g.find_node(doc, to) if to is not None else None
    fresh = {}
    used = {norm(n["Name"]) for n in nodes(doc).values()}
    for item in fragment.graph.nodes:
        template = g.lookup_template(get_templates(), item.type)
        label = item.name or template.name
        base = label[:70]
        suffix = 2
        while norm(label) in used:
            label = f"{base} {suffix}"
            suffix += 1
        used.add(norm(label))
        new, notes = g.create_node(doc, template, item.params, name=label)
        warnings.extend(notes)
        fresh[item.id] = new["Id"]
    for wire in fragment.graph.edges:
        g.connect(doc, fresh[wire.source], fresh[wire.to], wire.from_port, wire.to_port)
    if source:
        for key, port in fragment.inputs:
            g.connect(doc, source["Id"], fresh[key], from_port or g.primary_port(source, "Out"), port)
    end, out = fragment.output
    g.find_port(g.get_node(doc, fresh[end]), out, "Out")
    if consumer:
        g.connect(doc, fresh[end], consumer["Id"], out, to_port or g.primary_port(consumer, "In"))
    return f"inserted {name!r} {json.dumps(fresh)} | output {fresh[end]}.{out}"
