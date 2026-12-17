"""Write the output of dump_g3_schema.ps1 as src/gaea_mcp/data/g3_node_schema.json (one line per node).

pwsh scripts/dump_g3_schema.ps1 "<Gaea 3 folder>" > schema.json
uv run python scripts/compact_g3_schema.py schema.json
"""

import json
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "src" / "gaea_mcp" / "data" / "g3_node_schema.json"


def main(source: str) -> None:
    raw = json.loads(Path(source).read_text(encoding="utf-8-sig"))
    head = {
        "about": "Gaea 3 node classes from Gaea.Nodes.dll (scripts/dump_g3_schema.ps1):"
        " saved keys, defaults, ports",
        "format": 2,
        "gaea_version": raw["gaea_version"],
        "source": raw["source"],
    }
    # Constructors randomize seed defaults. Never publish an arbitrary seed as a fixed default.
    for node in raw["nodes"].values():
        for key, prop in node["params"].items():
            if prop.get("seed") or key.endswith("Seed"):
                prop.pop("default", None)
    lines = ["{"] + [f" {json.dumps(k)}: {json.dumps(v)}," for k, v in head.items()] + [' "nodes": {']
    items = list(raw["nodes"].items())
    for index, (name, entry) in enumerate(items):
        entry = {**entry, "version": entry.get("version") or None}
        comma = "," if index < len(items) - 1 else ""
        lines.append(f"  {json.dumps(name)}: {json.dumps(entry, ensure_ascii=False)}{comma}")
    lines += [" }", "}"]
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(items)} node classes -> {OUT}")  # noqa: T201


if __name__ == "__main__":
    main(sys.argv[1])
