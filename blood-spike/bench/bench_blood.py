"""Benchmark and conformance verification for the Blood MCP prototype (gaea-mcp-blood.exe).

Compares against blood-spike/fixtures/python_baseline.json on the exact same fixtures:
1. Binary size on disk
2. Cold start latency over MCP stdio (launch -> initialize, launch -> tools/list)
3. Idle RAM (Working Set / RSS and Private Bytes) after initialize + tools/list
4. Exact conformance checks vs Python:
   - inspect (summary, explain, validate) on all 3 .terrain fixtures
   - heightmap_stats on heightmap_1024.png and heightmap_2048.png
   - heightmap_convert RAW16 (byte-for-byte vs Python) and TIFF16 (pixel-for-pixel via tifffile)
5. In-process (--bench) and live MCP stdio (tools/call) latencies
"""

from __future__ import annotations

import json
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np
import psutil
import tifffile
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
SPIKE_DIR = Path(__file__).resolve().parents[1]
FIXTURES_DIR = SPIKE_DIR / "fixtures"
BLOOD_EXE = SPIKE_DIR / "gaea-mcp-blood.exe"

TERRAIN_FIXTURES = [
    ("empty_terrain_g3", REPO_ROOT / "src" / "gaea_mcp" / "data" / "empty_terrain_g3.json"),
    ("hero_terrain", Path(r"H:\Softwares\Gaea 3\Resources\Examples\Gaea Hero Terrain.terrain")),
    ("glacier_complex", Path(r"H:\Softwares\Gaea 3\Resources\Examples\Legacy\Glacier - Complex Setup.terrain")),
]


def send_rpc(proc: subprocess.Popen[bytes], payload: dict) -> None:
    line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    assert proc.stdin is not None
    proc.stdin.write(line)
    proc.stdin.flush()


def recv_rpc(proc: subprocess.Popen[bytes]) -> dict:
    assert proc.stdout is not None
    while True:
        raw = proc.stdout.readline()
        if not raw:
            err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            raise RuntimeError(f"Blood MCP closed stdout unexpectedly. stderr:\n{err}")
        text = raw.decode("utf-8").strip()
        if not text:
            continue
        return json.loads(text)


def bench_cold_start_and_ram(runs: int = 5) -> dict:
    init_ms: list[float] = []
    list_ms: list[float] = []
    rss_mb: list[float] = []
    priv_mb: list[float] = []
    tools_count = 0

    for _ in range(runs):
        t0 = time.perf_counter()
        proc = subprocess.Popen(
            [str(BLOOD_EXE)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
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
                        "clientInfo": {"name": "bench", "version": "1.0"},
                    },
                },
            )
            r_init = recv_rpc(proc)
            t_init = (time.perf_counter() - t0) * 1000.0
            assert "result" in r_init, r_init

            send_rpc(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            send_rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            r_list = recv_rpc(proc)
            t_list = (time.perf_counter() - t0) * 1000.0
            assert "result" in r_list, r_list
            tools_count = len(r_list["result"]["tools"])

            time.sleep(0.15)
            p = psutil.Process(proc.pid)
            m = p.memory_info()
            init_ms.append(t_init)
            list_ms.append(t_list)
            rss_mb.append(m.rss / 1048576)
            priv_mb.append(getattr(m, "private", m.vms) / 1048576)
        finally:
            if proc.stdin:
                proc.stdin.close()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    return {
        "runs": runs,
        "tools_count": tools_count,
        "init_ms_median": round(statistics.median(init_ms), 2),
        "init_ms_all": [round(x, 2) for x in init_ms],
        "init_plus_list_ms_median": round(statistics.median(list_ms), 2),
        "init_plus_list_ms_all": [round(x, 2) for x in list_ms],
        "rss_mb_median": round(statistics.median(rss_mb), 2),
        "rss_mb_all": [round(x, 2) for x in rss_mb],
        "private_mb_median": round(statistics.median(priv_mb), 2),
    }


def verify_and_bench_stdio(py_base: dict, hm1024: Path, hm2048: Path) -> tuple[dict, dict]:
    checks: dict[str, object] = {}
    stdio_perf: dict[str, object] = {}

    proc = subprocess.Popen(
        [str(BLOOD_EXE)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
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
                    "clientInfo": {"name": "verify", "version": "1.0"},
                },
            },
        )
        recv_rpc(proc)
        send_rpc(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})

        call_id = 10

        def call_tool_raw(name: str, arguments: dict) -> tuple[str, float]:
            nonlocal call_id
            call_id += 1
            t0 = time.perf_counter()
            send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": call_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            resp = recv_rpc(proc)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            assert "result" in resp, resp
            res = resp["result"]
            assert not res.get("isError", False), res
            return res["content"][0]["text"], dt_ms

        def call_tool(name: str, arguments: dict) -> tuple[dict, float]:
            text, dt_ms = call_tool_raw(name, arguments)
            return json.loads(text), dt_ms

        # 1. Terrain conformance
        terrain_checks = {}
        for label, path in TERRAIN_FIXTURES:
            py_t = py_base["terrain"][label]
            b_sum, _ = call_tool("inspect", {"action": "summary", "file": str(path), "detail": True})
            b_val, _ = call_tool("inspect", {"action": "validate", "file": str(path), "detail": True})
            b_exp, _ = call_tool("inspect", {"action": "explain", "file": str(path), "detail": True})

            b_types = {row["kind"]: row["count"] for row in b_sum["types"]}
            py_types = py_t["summary_sample"]["types"]

            terrain_checks[label] = {
                "nodes_match": b_sum["nodes"] == py_t["nodes"],
                "wires_match": b_sum["wires"] == py_t["wires"],
                "resolution_match": b_sum["resolution"] == py_t["resolution"],
                "version_match": b_sum["gaea_version"] == py_t["gaea_version"],
                "types_exact_match": b_types == py_types,
                "exports_exact_match": b_sum["exports"] == py_t["summary_sample"]["exports"],
                "explain_len_match": len(b_exp) == py_t["nodes"],
                "errors_match": b_val["errors"] == py_t["errors"],
                "blood_warnings": b_val["warnings"],
                "python_warnings": py_t["warnings"],
            }
        checks["terrain"] = terrain_checks

        # 2. Heightmap stats conformance
        hm_checks = {}
        for label, img_path in [("heightmap_1024", hm1024), ("heightmap_2048", hm2048)]:
            py_st = py_base["images"][label]["stats"]
            b_st, _ = call_tool("preview", {"action": "stats", "image_path": str(img_path)})
            diffs = {}
            for k, py_v in py_st.items():
                b_v = b_st[k]
                if isinstance(py_v, bool):
                    if b_v != py_v:
                        diffs[k] = {"py": py_v, "blood": b_v}
                else:
                    if abs(float(b_v) - float(py_v)) > 0.11:
                        diffs[k] = {"py": py_v, "blood": b_v}
            max_abs_diff = max(
                abs(float(b_st[k]) - float(py_v))
                for k, py_v in py_st.items()
                if not isinstance(py_v, bool)
            )
            hm_checks[label] = {
                "all_within_tolerance": len(diffs) == 0,
                "max_abs_diff": round(max_abs_diff, 5),
                "diffs": diffs,
                "blood_stats": b_st,
            }
        checks["heightmap_stats"] = hm_checks

        # 3. Heightmap conversion conformance (RAW16 byte-exact + TIFF16 pixel-exact)
        with tempfile.TemporaryDirectory() as td:
            raw_out = Path(td) / "blood_1024.r16"
            tif_out = Path(td) / "blood_1024.tif"
            call_tool_raw(
                "images",
                {"action": "convert_output", "image_path": str(hm1024), "output_path": str(raw_out), "format": "RAW16"},
            )
            call_tool_raw(
                "images",
                {"action": "convert_output", "image_path": str(hm1024), "output_path": str(tif_out), "format": "TIFF16"},
            )
            # Python reference uint16 pixels
            with Image.open(hm1024) as im:
                py_u16 = np.asarray(im, dtype=np.uint16)
            py_raw_bytes = py_u16.astype("<u2").tobytes()
            blood_raw_bytes = raw_out.read_bytes()
            blood_tif_u16 = tifffile.imread(tif_out)
            checks["heightmap_convert"] = {
                "raw16_byte_exact": blood_raw_bytes == py_raw_bytes,
                "raw16_bytes": len(blood_raw_bytes),
                "tiff16_pixel_exact": bool(np.array_equal(blood_tif_u16, py_u16)),
                "tiff16_dtype": str(blood_tif_u16.dtype),
                "tiff16_shape": list(blood_tif_u16.shape),
                "tiff16_bytes": tif_out.stat().st_size,
            }

        # 4. Live MCP stdio round-trip timing (glacier summary & validate, heightmap_1024 stats)
        glacier = TERRAIN_FIXTURES[2][1]
        sum_times = []
        val_times = []
        for _ in range(15):
            _, dt = call_tool("inspect", {"action": "summary", "file": str(glacier), "detail": True})
            sum_times.append(dt)
            _, dt = call_tool("inspect", {"action": "validate", "file": str(glacier), "detail": True})
            val_times.append(dt)

        hm_times = []
        for _ in range(10):
            _, dt = call_tool("preview", {"action": "stats", "image_path": str(hm1024)})
            hm_times.append(dt)

        p = psutil.Process(proc.pid)
        m = p.memory_info()
        stdio_perf = {
            "inspect_summary_glacier_ms_median": round(statistics.median(sum_times), 3),
            "inspect_validate_glacier_ms_median": round(statistics.median(val_times), 3),
            "heightmap_stats_1024_ms_median": round(statistics.median(hm_times), 3),
            "rss_after_calls_mb": round(m.rss / 1048576, 2),
            "private_after_calls_mb": round(getattr(m, "private", m.vms) / 1048576, 2),
        }
    finally:
        if proc.stdin:
            proc.stdin.close()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    return checks, stdio_perf


def run_in_process_bench(hm1024: Path, hm2048: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="blood-bench-") as td:
        cmd = [
            str(BLOOD_EXE),
            "--bench",
            td,
            str(TERRAIN_FIXTURES[0][1]),
            str(TERRAIN_FIXTURES[1][1]),
            str(TERRAIN_FIXTURES[2][1]),
            str(hm1024),
            str(hm2048),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return json.loads(res.stdout)


def main() -> None:
    py_base = json.loads((FIXTURES_DIR / "python_baseline.json").read_text(encoding="utf-8"))
    hm1024 = FIXTURES_DIR / "heightmap_1024.png"
    hm2048 = FIXTURES_DIR / "heightmap_2048.png"

    exe_bytes = BLOOD_EXE.stat().st_size
    cold = bench_cold_start_and_ram(runs=5)
    checks, stdio_perf = verify_and_bench_stdio(py_base, hm1024, hm2048)
    in_proc = run_in_process_bench(hm1024, hm2048)

    out = {
        "binary": {
            "path": str(BLOOD_EXE),
            "bytes": exe_bytes,
            "mb": round(exe_bytes / 1048576, 3),
        },
        "cold_start": cold,
        "conformance": checks,
        "stdio_calls": stdio_perf,
        "in_process": in_proc,
    }
    (FIXTURES_DIR / "blood_results.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
