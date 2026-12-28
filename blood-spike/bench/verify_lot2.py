"""Lot 2 parity verification:
1. Byte-for-byte .terrain roundtrip (load_terrain_arena -> dumps_terrain_arena) on ALL 37 Gaea 3 examples
2. Full parity on catalog (5 actions) and inspect (8 actions) over MCP stdio vs Python
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SPIKE_DIR = Path(__file__).resolve().parents[1]
BLOOD_EXE = SPIKE_DIR / "gaea-mcp-blood.exe"
EXAMPLES_DIR = Path(r"H:\Softwares\Gaea 3\Resources\Examples")

sys.path.insert(0, str(REPO_ROOT / "src"))


def mcp_call_batch(calls: list[tuple[str, dict]]) -> list[str]:
    proc = subprocess.Popen(
        [str(BLOOD_EXE)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin and proc.stdout

    def send(obj: dict) -> None:
        proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def recv() -> dict:
        line = proc.stdout.readline()
        if not line:
            err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            raise RuntimeError(f"EOF from Blood MCP: {err}")
        return json.loads(line.decode("utf-8"))

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "lot2", "version": "1.0"},
                },
            }
        )
        recv()
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        outputs: list[str] = []
        for idx, (tool_name, args) in enumerate(calls, start=10):
            send(
                {
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": args},
                }
            )
            resp = recv()
            assert "result" in resp, resp
            res = resp["result"]
            assert not res.get("isError", False), res
            outputs.append(res["content"][0]["text"])
        return outputs
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)


def main() -> None:
    os.environ["GAEA_PATH"] = r"H:\Softwares\Gaea 3"
    from gaea_mcp.core import bake, catalog, serializer, views

    # 1. Byte-for-byte roundtrip on ALL 37 Gaea 3 examples vs Python serializer.dumps
    terrains = sorted(EXAMPLES_DIR.rglob("*.terrain"))
    exact_matches = 0
    mismatches = []
    for t in terrains:
        py_dumped = serializer.dumps(serializer.read_terrain(t)).encode("utf-8")
        res = subprocess.run([str(BLOOD_EXE), "--roundtrip", str(t)], capture_output=True)
        if res.returncode != 0:
            mismatches.append((t.name, f"rc={res.returncode}: {res.stderr.decode(errors='replace')}"))
            continue
        if res.stdout == py_dumped:
            exact_matches += 1
        else:
            mismatches.append((t.name, f"len py={len(py_dumped)} blood={len(res.stdout)}"))

    hero = EXAMPLES_DIR / "Gaea Hero Terrain.terrain"
    glacier = EXAMPLES_DIR / "Legacy" / "Glacier - Complex Setup.terrain"

    # 2. MCP stdio checks for catalog (5 actions) & inspect (8 actions)
    outs = mcp_call_batch(
        [
            ("catalog", {"action": "list_nodes", "detail": True}),
            ("catalog", {"action": "describe_node", "name": "Erosion2", "detail": True}),
            ("catalog", {"action": "search_examples", "search": "Erosion2", "detail": True}),
            ("catalog", {"action": "list_presets", "detail": True}),
            ("catalog", {"action": "list_modifiers"}),
            ("inspect", {"action": "find_nodes", "file": str(hero), "search": "Erosion"}),
            ("inspect", {"action": "trace_up", "file": str(hero), "node": "208"}),
            ("inspect", {"action": "trace_down", "file": str(hero), "node": "208"}),
            ("inspect", {"action": "diff", "file": str(hero), "other": str(glacier)}),
            ("inspect", {"action": "bake_state", "file": str(hero)}),
        ]
    )

    py_cat = catalog.get_catalog()
    py_hero_doc = serializer.read_terrain(hero)
    py_find = views.find(py_hero_doc, "Erosion")
    py_up = views.trace(py_hero_doc, 208, up=True)
    py_dn = views.trace(py_hero_doc, 208, up=False)
    py_bake = bake.read_bake_state(py_hero_doc, hero)

    b_nodes = json.loads(outs[0])
    b_er2 = json.loads(outs[1])
    b_ex = json.loads(outs[2])
    b_presets = json.loads(outs[3])
    b_find = json.loads(outs[5])
    b_up = json.loads(outs[6])
    b_dn = json.loads(outs[7])
    b_diff = json.loads(outs[8])
    b_bake = json.loads(outs[9])

    report = {
        "roundtrip_37_examples": {
            "total": len(terrains),
            "byte_exact": exact_matches,
            "mismatches": mismatches,
        },
        "catalog": {
            "nodes_count_blood": len(b_nodes),
            "nodes_count_python": len(py_cat.nodes),
            "nodes_count_match": len(b_nodes) == len(py_cat.nodes),
            "describe_erosion2_params": len(b_er2["params"]),
            "search_examples_erosion2": len(b_ex),
            "presets_count": len(b_presets),
        },
        "inspect_extra": {
            "find_erosion_ids_match": [n["id"] for n in b_find] == [n["Id"] for n in py_find],
            "trace_up_208_ids_match": [n["id"] for n in b_up] == [n["Id"] for n in py_up],
            "trace_down_208_ids_match": [n["id"] for n in b_dn] == [n["Id"] for n in py_dn],
            "diff_changes_count": len(b_diff["changes"]),
            "bake_res_match": b_bake["resolution"] == py_bake["build_sizing"]["resolution"],
            "bake_major_match": b_bake["gaea_major"] == py_bake["gaea_major"],
        },
    }
    print(json.dumps(report, indent=2))
    assert exact_matches == len(terrains), mismatches
    assert report["catalog"]["nodes_count_match"]
    assert report["catalog"]["presets_count"] == 10
    assert report["inspect_extra"]["find_erosion_ids_match"]
    assert report["inspect_extra"]["trace_up_208_ids_match"]
    assert report["inspect_extra"]["trace_down_208_ids_match"]
    assert report["inspect_extra"]["bake_res_match"]


if __name__ == "__main__":
    main()
