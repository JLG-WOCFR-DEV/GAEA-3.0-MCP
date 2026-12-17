# ruff: noqa: T201
"""Check which node templates not seen in Gaea 3's examples a Gaea 3 Swarm build accepts.

Gaea 3's own examples use only 80 of its 176 node types. For the others there are two sources:

- ``nodes``: the Gaea 2 facts shipped with gaea-mcp (data/node_baseline.json), with the keys and ports
  of the Gaea 3 node class (data/g3_node_schema.json);
- ``schema_nodes``: the Gaea 3 node class alone, for the types the first source does not cover.

This script builds, for each such node type, a small terrain (Mountain -> node, every other required
input fed by a second Mountain, both exported) with the installed Gaea 3 Swarm at 512 px, and keeps
a node type only when:

- Swarm exits 0, ``report.txt`` says ``Result: Success`` with 0 node failure events, and
- the report lists the node under its own type name (not as ``Dummy``, Gaea 3's stand-in for a node
  it could not restore).

Output: ``src/gaea_mcp/data/g3_baseline_check.json`` (read by the first-run setup).

Usage (Windows, Gaea 3 installed)::

    set GAEA_PATH=C:\\Program Files\\QuadSpinner\\Gaea 3
    uv run python scripts/check_g3_baseline.py [--section nodes|schema_nodes|all] [--only Terraces,Slope]
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from gaea_mcp import setup
from gaea_mcp.config import gaea_version, get_config
from gaea_mcp.core.catalog import load_catalog
from gaea_mcp.core.errors import GaeaError
from gaea_mcp.core.graph import from_spec
from gaea_mcp.core.serializer import dumps
from gaea_mcp.core.swarm import read_report, run_build
from gaea_mcp.core.templates import templates_from_data

OUT = Path(__file__).resolve().parents[1] / "src" / "gaea_mcp" / "data" / "g3_baseline_check.json"


def candidates(section: str) -> tuple[dict, list[str]]:
    cfg = get_config()
    sources = setup.read_sources(cfg)
    catalog = load_catalog(cfg)
    data, unmapped = setup.build(sources, catalog, gaea_version(cfg))
    baseline = setup.load_baseline()
    schema = setup.load_g3_schema()
    if section == "nodes":
        setup.merge_baseline(data, unmapped, baseline, catalog, only=set(baseline["nodes"]), tag="candidate")
        setup.apply_g3_schema(data, unmapped, schema, catalog)
    else:  # the classes of the types the accepted baseline leaves without a template
        setup.merge_baseline(data, unmapped, baseline, catalog, only=setup.g3_accepted(), tag="baseline-g2")
        setup.apply_g3_schema(data, unmapped, schema, catalog, make=set(schema["nodes"]), tag="candidate")
    found = sorted(n for n, item in data["nodes"].items() if item.get("from") == "candidate")
    return templates_from_data(data, unmapped), found


def check(templates, name: str, folder: Path) -> str:
    """Build with the required inputs fed; when that fails, again with every input fed (Gaea 3 no
    longer marks Compare's In2 as required, yet Compare fails without it)."""
    first = check_once(templates, name, folder / "required", every_input=False)
    if first == "ok" or not any(
        "In" in kind and port != "In" and "Required" not in kind for port, kind in templates.nodes[name].ports
    ):
        return first
    return check_once(templates, name, folder / "all", every_input=True)


def check_once(templates, name: str, folder: Path, every_input: bool) -> str:
    template = templates.nodes[name]
    has_in = any(port == "In" and "In" in kind for port, kind in template.ports)
    has_out = any("Out" in kind for _, kind in template.ports)
    # every other required input (Compare In2, Match Reference...) gets a second Mountain
    extra = [
        port
        for port, kind in template.ports
        if port != "In" and "In" in kind and "Out" not in kind and (every_input or "Required" in kind)
    ]
    edges = [{"from": "m", "to": "x"}] if has_in else []
    edges += [{"from": "m2", "to": "x", "to_port": port} for port in extra]
    spec = {
        "name": f"check_{name}",
        "resolution": 512,
        "nodes": [{"id": "m", "type": "Mountain"}, {"id": "x", "type": name}]
        + ([{"id": "m2", "type": "Mountain", "params": {"Seed": 7}}] if extra else []),
        "edges": edges,
        "exports": [{"node": "m", "filename": "Base", "format": "PNG16"}]
        + ([{"node": "x", "filename": "Node", "format": "PNG16"}] if has_out else []),
    }
    if name == "TextureBaker":
        # The primary input is a mesh. Limit the OBJ to a small grid even at draft resolution.
        spec["nodes"].append({"id": "mesh", "type": "Mesher", "params": {"VerticesPerSide": 65}})
        spec["edges"] = [{"from": "m", "to": "mesh"}, {"from": "mesh", "to": "x"}]
    try:
        doc = from_spec(spec, templates)
    except GaeaError as exc:
        return f"spec: {exc.message}"
    folder.mkdir(parents=True, exist_ok=True)
    terrain = folder / f"{name}.terrain"
    terrain.write_text(dumps(doc), encoding="utf-8", newline="")
    result = run_build(terrain, folder / "build", resolution=512, timeout_s=300)
    report = read_report(folder / "build")
    built = set(report.get("nodes", {}).values())
    if result.exit_code != 0:
        return f"exit {result.exit_code}"
    if report.get("result") != "Success" or report.get("node_failures"):
        return f"report: {report.get('result')}, {report.get('node_failures')} node failures"
    if name not in built:
        return "not built as " + name + (f" (built: {', '.join(sorted(built))})" if built else "")
    if name == "TextureBaker" and not any(p.name.endswith("_Normals.png") for p in result.outputs):
        return "missing baked normals"
    if not result.outputs:
        return "no outputs"
    return "ok"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--section", default="all", choices=("nodes", "schema_nodes", "all"))
    parser.add_argument("--only", default="", help="comma-separated node types")
    args = parser.parse_args()
    cfg = get_config()
    if cfg.major < 3:
        print(f"needs Gaea 3; found {gaea_version(cfg)} at {cfg.gaea_path}")
        return 2
    out = json.loads(OUT.read_text(encoding="utf-8")) if OUT.is_file() else {}
    sections = ("nodes", "schema_nodes") if args.section == "all" else (args.section,)
    for section in sections:  # schema_nodes after nodes: it reads the accepted baseline types
        templates, names = candidates(section)
        if args.only:
            names = [n for n in names if n in set(args.only.split(","))]
        results = dict(out.get(section, {})) if args.only else {}
        with tempfile.TemporaryDirectory(prefix="gaea-g3-check-") as tmp:
            for index, name in enumerate(names, 1):
                results[name] = check(templates, name, Path(tmp) / name)
                print(f"[{section} {index}/{len(names)}] {name}: {results[name]}", flush=True)
        out = {
            "about": "node templates not seen in Gaea 3's examples, built by a Gaea 3 Swarm; 'ok' = accepted."
            " nodes: Gaea 2 facts (node_baseline.json); schema_nodes: Gaea 3 node classes alone",
            "gaea_version": gaea_version(cfg),
            **{k: v for k, v in out.items() if k in ("nodes", "schema_nodes")},
            section: dict(sorted(results.items())),
        }
        OUT.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        accepted = sum(1 for v in results.values() if v == "ok")
        print(f"{section}: {accepted} of {len(results)} accepted -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
