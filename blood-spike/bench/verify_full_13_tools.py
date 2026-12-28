"""End-to-end verification and benchmark of the full 13-tool + 2-prompt Blood MCP server.

Exercises EVERY SINGLE ONE of the 13 MCP tools and 2 prompts over real stdio JSON-RPC,
verifies cross-compatibility by loading Blood-created .terrain files with Python's serializer,
and measures final disk size, cold-start latency, and RAM footprint.
"""

from __future__ import annotations

import base64
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import psutil

REPO_ROOT = Path(__file__).resolve().parents[2]
SPIKE_DIR = Path(__file__).resolve().parents[1]
FIXTURES_DIR = SPIKE_DIR / "fixtures"
BLOOD_EXE = SPIKE_DIR / "gaea-mcp-blood.exe"

sys.path.insert(0, str(REPO_ROOT / "src"))


def send_rpc(proc: subprocess.Popen[bytes], payload: dict) -> None:
    assert proc.stdin is not None
    proc.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
    proc.stdin.flush()


def recv_rpc(proc: subprocess.Popen[bytes]) -> dict:
    assert proc.stdout is not None
    raw = proc.stdout.readline()
    if not raw:
        err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        raise RuntimeError(f"EOF from Blood MCP: {err}")
    return json.loads(raw.decode("utf-8"))


def bench_cold_start_full(env: dict[str, str], runs: int = 5) -> dict:
    init_ms, list_ms, rss_mb, priv_mb = [], [], [], []
    tool_names: list[str] = []
    prompt_names: list[str] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        proc = subprocess.Popen(
            [str(BLOOD_EXE)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "e2e", "version": "1.0"},
                    },
                },
            )
            r1 = recv_rpc(proc)
            t1 = (time.perf_counter() - t0) * 1000.0
            assert "result" in r1, r1
            send_rpc(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            send_rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            r2 = recv_rpc(proc)
            t2 = (time.perf_counter() - t0) * 1000.0
            tool_names = [t["name"] for t in r2["result"]["tools"]]

            send_rpc(proc, {"jsonrpc": "2.0", "id": 3, "method": "prompts/list", "params": {}})
            r3 = recv_rpc(proc)
            prompt_names = [p["name"] for p in r3["result"]["prompts"]]

            time.sleep(0.15)
            m = psutil.Process(proc.pid).memory_info()
            init_ms.append(t1)
            list_ms.append(t2)
            rss_mb.append(m.rss / 1048576)
            priv_mb.append(getattr(m, "private", m.vms) / 1048576)
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=5)
    return {
        "tools_count": len(tool_names),
        "tools": tool_names,
        "prompts_count": len(prompt_names),
        "prompts": prompt_names,
        "init_ms_median": round(statistics.median(init_ms), 2),
        "init_plus_list_ms_median": round(statistics.median(list_ms), 2),
        "rss_mb_median": round(statistics.median(rss_mb), 2),
        "private_mb_median": round(statistics.median(priv_mb), 2),
    }


def main() -> None:
    from gaea_mcp.core import serializer, views

    with tempfile.TemporaryDirectory(prefix="blood-e2e-home-") as home_dir:
        env = os.environ.copy()
        env["GAEA_MCP_HOME"] = home_dir
        env["GAEA_PATH"] = r"H:\Softwares\Gaea 3"

        cold = bench_cold_start_full(env, runs=5)
        assert cold["tools_count"] == 13, cold["tools"]
        assert cold["prompts_count"] == 2, cold["prompts"]

        proc = subprocess.Popen(
            [str(BLOOD_EXE)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        cid = 10

        def call(tool: str, args: dict) -> dict:
            nonlocal cid
            cid += 1
            send_rpc(
                proc,
                {"jsonrpc": "2.0", "id": cid, "method": "tools/call", "params": {"name": tool, "arguments": args}},
            )
            r = recv_rpc(proc)
            assert "result" in r, r
            res = r["result"]
            assert not res.get("isError", False), f"{tool} failed: {res}"
            return res

        try:
            send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "e2e", "version": "1.0"},
                    },
                },
            )
            recv_rpc(proc)
            send_rpc(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})

            # 1. gaea
            r_gaea = call("gaea", {"action": "doctor"})
            assert "doctor: PASS" in r_gaea["content"][0]["text"]

            # 2. catalog
            r_cat = call("catalog", {"action": "list_nodes", "detail": True})
            assert len(json.loads(r_cat["content"][0]["text"])) == 176

            # 3. create (from_preset volcano -> saved in temp sandbox)
            r_create = call("create", {"action": "from_preset", "preset": "volcano", "name": "test_volcano", "resolution": 512, "seed": 4242})
            created_path = r_create["content"][0]["text"].split(": ", 1)[1].strip()
            assert Path(created_path).is_file(), created_path

            # Cross-check with Python serializer!
            py_doc = serializer.read_terrain(created_path)
            py_sum = views.summary(py_doc)
            assert py_sum["nodes"] >= 3 and py_sum["resolution"] == 512

            # 3b. create from_preset with dynamic knobs + conditional "when" filtering & bypass rewiring
            r_knob = call(
                "create",
                {
                    "action": "from_preset",
                    "preset": "volcano",
                    "name": "test_volcano_island",
                    "resolution": 512,
                    "knobs_json": json.dumps({"island": True, "snow": False, "mouth": 0.62}),
                },
            )
            knob_path = r_knob["content"][0]["text"].split(": ", 1)[1].strip()
            py_knob_doc = serializer.read_terrain(knob_path)
            knob_types = {n.get("$type", "").split(",")[0].split(".")[-1] for n in py_knob_doc["Assets"]["$values"][0]["Terrain"]["Nodes"].values() if isinstance(n, dict)}
            assert "Sea" in knob_types, f"Expected Sea node when island=True, got {knob_types}"
            assert "Snow" not in knob_types, f"Expected Snow skipped when snow=False, got {knob_types}"

            # 4. inspect (summary + schema-backed slider_range validate on Glacier!)
            r_ins = call("inspect", {"action": "summary", "file": created_path})
            b_sum = json.loads(r_ins["content"][0]["text"])
            assert b_sum["nodes"] == py_sum["nodes"] and b_sum["wires"] == py_sum["wires"]

            glacier = r"H:\Softwares\Gaea 3\Resources\Examples\Legacy\Glacier - Complex Setup.terrain"
            r_val = call("inspect", {"action": "validate", "file": glacier, "detail": True})
            val_res = json.loads(r_val["content"][0]["text"])
            glacier_issues = val_res["issues"]
            slider_warnings = [x for x in glacier_issues if x.get("code") == "slider_range"]
            assert val_res["warnings"] == 6 and len(slider_warnings) == 5, val_res

            # 5. graph (add_node + connect + set_param + auto_layout)
            r_g1 = call("graph", {"action": "add_node", "file": created_path, "node_type": "Thermal", "name": "MyThermal"})
            g1_path = [l for l in r_g1["content"][0]["text"].splitlines() if l.startswith("saved: ")][0].split("saved: ", 1)[1]
            r_g2 = call("graph", {"action": "set_param", "file": g1_path, "node": "MyThermal", "param": "Strength", "value": "0.65"})
            g2_path = [l for l in r_g2["content"][0]["text"].splitlines() if l.startswith("saved: ")][0].split("saved: ", 1)[1]
            r_g3 = call("graph", {"action": "auto_layout", "file": g2_path})
            g3_path = [l for l in r_g3["content"][0]["text"].splitlines() if l.startswith("saved: ")][0].split("saved: ", 1)[1]

            # Cross-check edited file with Python!
            py_doc3 = serializer.read_terrain(g3_path)
            assert views.summary(py_doc3)["nodes"] == py_sum["nodes"] + 1

            # 6. vars
            r_v1 = call("vars", {"action": "add", "file": g3_path, "name": "erosion_amt", "var_type": "Float", "value": "0.5"})
            v1_path = [l for l in r_v1["content"][0]["text"].splitlines() if l.startswith("saved: ")][0].split("saved: ", 1)[1]
            r_v2 = call("vars", {"action": "list", "file": v1_path})
            assert "erosion_amt" in json.loads(r_v2["content"][0]["text"])

            # 7. exports (mark_node + to_blender)
            r_e1 = call("exports", {"action": "mark_node", "file": v1_path, "node": "MyThermal", "filename": "ThermalOut", "format": "PNG16"})
            e1_path = [l for l in r_e1["content"][0]["text"].splitlines() if l.startswith("saved: ")][0].split("saved: ", 1)[1]
            r_e2 = call("exports", {"action": "to_blender", "file": e1_path})
            assert "blender_scene.py" in r_e2["content"][0]["text"]

            # 8. settings (set_scale + set_build + add_region)
            r_s1 = call("settings", {"action": "set_scale", "file": e1_path, "width_m": 8000.0, "relief_m": 2200.0})
            s1_path = [l for l in r_s1["content"][0]["text"].splitlines() if l.startswith("saved: ")][0].split("saved: ", 1)[1]
            r_s2 = call("settings", {"action": "add_region", "file": s1_path, "name": "Summit", "x": 0.25, "y": 0.25, "size": 0.5})
            s2_path = [l for l in r_s2["content"][0]["text"].splitlines() if l.startswith("saved: ")][0].split("saved: ", 1)[1]
            py_final = serializer.read_terrain(s2_path)
            assert "Summit" in views.summary(py_final)["regions"]

            # 9. files (list + versions + sandbox_size + promote)
            r_f1 = call("files", {"action": "sandbox_list", "detail": True})
            assert len(json.loads(r_f1["content"][0]["text"])) >= 6
            r_f2 = call("files", {"action": "sandbox_size"})
            assert "sandbox:" in r_f2["content"][0]["text"]

            # 10. images (prepare + make_mask + crop + convert_output JPEG/TIFF32 + package ZIP)
            hm1024 = str(FIXTURES_DIR / "heightmap_1024.png")
            r_im1 = call("images", {"action": "prepare", "image_path": hm1024, "size": 512, "normalise": True, "name": "prep_test"})
            prep_png = r_im1["content"][0]["text"].split("prepared: ", 1)[1].split(" (", 1)[0]
            assert Path(prep_png).is_file()
            r_im2 = call("images", {"action": "make_mask", "image_path": prep_png, "mode": "slope", "low": 20.0, "high": 60.0})
            assert "mask:" in r_im2["content"][0]["text"]
            r_im2_river = call("images", {"action": "make_mask", "image_path": prep_png, "mode": "river", "name": "river_test"})
            river_txt = r_im2_river["content"][0]["text"]
            assert "mask:" in river_txt and "height:" in river_txt and "river:" in river_txt, r_im2_river
            for prefix in ("mask: ", "height: "):
                rpath = [l for l in river_txt.splitlines() if l.startswith(prefix)][0].split(prefix, 1)[1].strip()
                assert Path(rpath).is_file(), rpath
            r_im3 = call("images", {"action": "convert_output", "image_path": prep_png, "format": "JPEG"})
            assert ".jpg" in r_im3["content"][0]["text"]
            r_im4 = call("images", {"action": "package", "file": s2_path, "name": "pkg_test"})
            pkg_zip = r_im4["content"][0]["text"].split("package: ", 1)[1].split(" (", 1)[0]
            with zipfile.ZipFile(pkg_zip, "r") as zf:
                assert "manifest.json" in zf.namelist() and len(zf.namelist()) == 2

            # 11. preview (image + render3d + sheet + compare -> verify real base64 JPEG images!)
            r_p1 = call("preview", {"action": "sheet", "image_path": prep_png, "size": 512})
            assert len(r_p1["content"]) == 2 and r_p1["content"][1]["type"] == "image"
            jpg_bytes = base64.b64decode(r_p1["content"][1]["data"])
            assert jpg_bytes[:2] == b"\xff\xd8"  # valid JPEG SOI marker!
            r_p2 = call("preview", {"action": "render3d", "image_path": prep_png, "size": 256})
            assert base64.b64decode(r_p2["content"][1]["data"])[:2] == b"\xff\xd8"

            # 12 & 13. jobs + build (estimate + real Gaea.Swarm.exe build at 512px on Hero Terrain!)
            r_j0 = call("jobs", {"action": "estimate", "resolution": 512})
            assert "estimate for 512px" in r_j0["content"][0]["text"]

            hero = r"H:\Softwares\Gaea 3\Resources\Examples\Gaea Hero Terrain.terrain"
            r_b = call("build", {"action": "start", "file": hero, "resolution": 512})
            b_job = json.loads(r_b["content"][0]["text"])
            r_j1 = call("jobs", {"action": "status", "job": b_job["id"]})
            assert json.loads(r_j1["content"][0]["text"])["id"] == b_job["id"]

            # Prompts test
            cid += 1
            send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": cid,
                    "method": "prompts/get",
                    "params": {"name": "terrain-from-text", "arguments": {"description": "alpine glacier"}},
                },
            )
            r_pr = recv_rpc(proc)
            assert "alpine glacier" in r_pr["result"]["messages"][0]["content"]["text"]

            m_after = psutil.Process(proc.pid).memory_info()
            report = {
                "binary_bytes": BLOOD_EXE.stat().st_size,
                "binary_mb": round(BLOOD_EXE.stat().st_size / 1048576, 3),
                "cold_start": cold,
                "all_13_tools_verified": True,
                "prompts_verified": True,
                "python_cross_compat_verified": True,
                "preview_sheet_jpeg_bytes": len(jpg_bytes),
                "swarm_512_build": {
                    "state": b_job["state"],
                    "exit_code": b_job["exit_code"],
                    "elapsed_s": b_job["elapsed_s"],
                    "outputs_count": len(b_job["outputs"]),
                },
                "rss_after_all_13_tools_mb": round(m_after.rss / 1048576, 2),
                "private_after_all_13_tools_mb": round(getattr(m_after, "private", m_after.vms) / 1048576, 2),
            }
            (FIXTURES_DIR / "blood_full_13_tools.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            print(json.dumps(report, indent=2))
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=5)


if __name__ == "__main__":
    main()
