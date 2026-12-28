"""Baseline benchmark for the Python gaea-mcp server.

Generates deterministic 16-bit grayscale heightmap fixtures (1024x1024 and 2048x2048)
and measures:
1. Cold start latency over MCP stdio (launch -> initialize, launch -> tools/list)
2. Idle RAM (Working Set / RSS and Private Bytes) after initialize + tools/list
3. Terrain parse + inspect (summary, explain) + validate latency (in-process & MCP stdio)
4. Heightmap stats & PNG16 -> RAW16 / TIFF16 conversion latency
"""

from __future__ import annotations

import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import psutil
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures"
PYTHON_EXE = Path(sys.executable)

TERRAIN_FIXTURES = [
    ("empty_terrain_g3", REPO_ROOT / "src" / "gaea_mcp" / "data" / "empty_terrain_g3.json"),
    ("hero_terrain", Path(r"H:\Softwares\Gaea 3\Resources\Examples\Gaea Hero Terrain.terrain")),
    ("glacier_complex", Path(r"H:\Softwares\Gaea 3\Resources\Examples\Legacy\Glacier - Complex Setup.terrain")),
]


def generate_heightmap(size: int, out_path: Path) -> Path:
    """Create a deterministic synthetic 16-bit grayscale heightmap PNG with smooth relief and edges."""
    if out_path.is_file():
        return out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    y = np.linspace(0.0, 1.0, size, dtype=np.float64)[:, None]
    x = np.linspace(0.0, 1.0, size, dtype=np.float64)[None, :]
    # Multi-frequency smooth mountain + valley + plateau relief
    h = (
        0.45 * np.exp(-((x - 0.5) ** 2 + (y - 0.45) ** 2) / 0.08)
        + 0.30 * np.exp(-((x - 0.28) ** 2 + (y - 0.70) ** 2) / 0.04)
        + 0.25 * np.sin(x * math.pi * 3.0) * np.cos(y * math.pi * 2.5) * 0.5
        + 0.12 * np.sin((x + y) * math.pi * 7.0) * 0.5
        + 0.05 * np.cos((x * 13.0 - y * 11.0) * math.pi) * 0.5
        + 0.35
    )
    h = np.clip(h, 0.0, 1.0)
    # Add a small flat zero border and clipped summit so at_zero / at_one / flat_pct are non-trivial
    h[:4, :] = 0.0
    h[-4:, :] = 0.0
    pixels = (h * 65535.0 + 0.5).astype(np.uint16)
    Image.fromarray(pixels).save(out_path, format="PNG", compress_level=1)
    return out_path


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
            raise RuntimeError(f"MCP server closed stdout unexpectedly. stderr:\n{err}")
        text = raw.decode("utf-8").strip()
        if not text:
            continue
        return json.loads(text)


def tree_memory_mb(pid: int) -> tuple[float, float, list[dict]]:
    p = psutil.Process(pid)
    procs = [p, *p.children(recursive=True)]
    total_rss = 0
    total_priv = 0
    details = []
    for pr in procs:
        try:
            m = pr.memory_info()
            rss = m.rss
            priv = getattr(m, "private", m.vms)
            total_rss += rss
            total_priv += priv
            details.append({"pid": pr.pid, "name": pr.name(), "rss_mb": round(rss / 1048576, 2), "private_mb": round(priv / 1048576, 2)})
        except psutil.NoSuchProcess:
            pass
    return total_rss / 1048576, total_priv / 1048576, details


def bench_cold_start_and_ram(env: dict[str, str], runs: int = 5) -> dict:
    init_times_ms: list[float] = []
    list_times_ms: list[float] = []
    rss_mb: list[float] = []
    private_mb: list[float] = []
    last_tree: list[dict] = []
    tool_count = 0

    for _ in range(runs):
        t0 = time.perf_counter()
        proc = subprocess.Popen(
            [str(PYTHON_EXE), "-m", "gaea_mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=str(REPO_ROOT),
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
            resp_init = recv_rpc(proc)
            t_init = (time.perf_counter() - t0) * 1000.0
            assert "result" in resp_init, resp_init

            send_rpc(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            send_rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            resp_list = recv_rpc(proc)
            t_list = (time.perf_counter() - t0) * 1000.0
            assert "result" in resp_list, resp_list
            tool_count = len(resp_list["result"]["tools"])

            # Give 150ms for any immediate post-init allocations to settle, then read memory
            time.sleep(0.15)
            r_mb, p_mb, last_tree = tree_memory_mb(proc.pid)
            init_times_ms.append(t_init)
            list_times_ms.append(t_list)
            rss_mb.append(r_mb)
            private_mb.append(p_mb)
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
        "tools_count": tool_count,
        "init_ms_median": round(statistics.median(init_times_ms), 2),
        "init_ms_all": [round(x, 2) for x in init_times_ms],
        "init_plus_list_ms_median": round(statistics.median(list_times_ms), 2),
        "init_plus_list_ms_all": [round(x, 2) for x in list_times_ms],
        "rss_mb_median": round(statistics.median(rss_mb), 2),
        "rss_mb_all": [round(x, 2) for x in rss_mb],
        "private_mb_median": round(statistics.median(private_mb), 2),
        "process_tree_sample": last_tree,
    }


def bench_in_process_and_stdio(env: dict[str, str], hm1024: Path, hm2048: Path) -> dict:
    # Configure environment for in-process measurements
    for k, v in env.items():
        os.environ[k] = v

    from gaea_mcp import config as cfg_mod
    from gaea_mcp import setup
    from gaea_mcp.core import images, imaging, scale, serializer, validator, views

    cfg_mod.reset_config()
    cfg = cfg_mod.get_config()
    setup.wait_ready(cfg, timeout=60)

    terrain_results = {}
    for label, path in TERRAIN_FIXTURES:
        if not path.is_file():
            continue
        size_bytes = path.stat().st_size
        # Warmup
        doc = serializer.read_terrain(path)
        summ = views.summary(doc)
        issues = validator.validate(doc, cfg=cfg)
        n_iters = 30

        t_parse = []
        t_summary = []
        t_validate = []
        t_full = []
        for _ in range(n_iters):
            t0 = time.perf_counter()
            d = serializer.read_terrain(path)
            t1 = time.perf_counter()
            _ = views.summary(d)
            t2 = time.perf_counter()
            _ = validator.validate(d, cfg=cfg)
            t3 = time.perf_counter()
            t_parse.append((t1 - t0) * 1000.0)
            t_summary.append((t2 - t1) * 1000.0)
            t_validate.append((t3 - t2) * 1000.0)
            t_full.append((t3 - t0) * 1000.0)

        err_count = sum(1 for i in issues if i.level == "error")
        warn_count = len(issues) - err_count
        terrain_results[label] = {
            "path": str(path),
            "bytes": size_bytes,
            "nodes": summ["nodes"],
            "wires": summ["wires"],
            "resolution": summ["resolution"],
            "gaea_version": summ["gaea_version"],
            "exports_count": len(summ["exports"]),
            "errors": err_count,
            "warnings": warn_count,
            "parse_ms_median": round(statistics.median(t_parse), 3),
            "summary_ms_median": round(statistics.median(t_summary), 3),
            "validate_ms_median": round(statistics.median(t_validate), 3),
            "total_ms_median": round(statistics.median(t_full), 3),
            "summary_sample": summ,
        }

    # Image / Heightmap benchmarks
    image_results = {}
    for label, img_path in [("heightmap_1024", hm1024), ("heightmap_2048", hm2048)]:
        t_load = []
        t_stats = []
        t_raw16 = []
        t_tiff16 = []
        st_out = None
        iters = 10
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            for idx in range(iters):
                t0 = time.perf_counter()
                loaded = imaging.load_image(img_path)
                t1 = time.perf_counter()
                st_out = imaging.stats(loaded.data, scale.DEFAULT)
                t2 = time.perf_counter()
                # Convert to RAW16 (matching core/images.py convert)
                raw_target = td_path / f"out_{idx}.r16"
                unit = np.clip(loaded.data, 0.0, 1.0)
                raw_target.write_bytes((unit * 65535.0 + 0.5).astype("<u2").tobytes())
                t3 = time.perf_counter()
                # Convert to TIFF16
                import tifffile

                tif_target = td_path / f"out_{idx}.tif"
                tifffile.imwrite(
                    tif_target, (unit * 65535.0 + 0.5).astype(np.uint16), photometric="minisblack"
                )
                t4 = time.perf_counter()
                t_load.append((t1 - t0) * 1000.0)
                t_stats.append((t2 - t1) * 1000.0)
                t_raw16.append((t3 - t2) * 1000.0)
                t_tiff16.append((t4 - t3) * 1000.0)

        image_results[label] = {
            "path": str(img_path),
            "bytes": img_path.stat().st_size,
            "load_png16_ms_median": round(statistics.median(t_load), 3),
            "stats_ms_median": round(statistics.median(t_stats), 3),
            "load_plus_stats_ms_median": round(
                statistics.median([a + b for a, b in zip(t_load, t_stats, strict=True)]), 3
            ),
            "write_raw16_ms_median": round(statistics.median(t_raw16), 3),
            "load_plus_raw16_ms_median": round(
                statistics.median([a + b for a, b in zip(t_load, t_raw16, strict=True)]), 3
            ),
            "write_tiff16_ms_median": round(statistics.median(t_tiff16), 3),
            "stats": st_out,
        }

    # Live MCP stdio tool call round-trip latency
    stdio_calls = {}
    proc = subprocess.Popen(
        [str(PYTHON_EXE), "-m", "gaea_mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=str(REPO_ROOT),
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
        recv_rpc(proc)
        send_rpc(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})

        glacier = TERRAIN_FIXTURES[2][1]
        if glacier.is_file():
            # warmup call
            send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "inspect",
                        "arguments": {"action": "summary", "file": str(glacier), "detail": True},
                    },
                },
            )
            _ = recv_rpc(proc)
            times_sum = []
            times_val = []
            for i in range(15):
                t0 = time.perf_counter()
                send_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 100 + i,
                        "method": "tools/call",
                        "params": {
                            "name": "inspect",
                            "arguments": {"action": "summary", "file": str(glacier), "detail": True},
                        },
                    },
                )
                r = recv_rpc(proc)
                t1 = time.perf_counter()
                assert "result" in r, r
                times_sum.append((t1 - t0) * 1000.0)

                t0 = time.perf_counter()
                send_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 200 + i,
                        "method": "tools/call",
                        "params": {
                            "name": "inspect",
                            "arguments": {"action": "validate", "file": str(glacier), "detail": True},
                        },
                    },
                )
                r = recv_rpc(proc)
                t1 = time.perf_counter()
                assert "result" in r, r
                times_val.append((t1 - t0) * 1000.0)
            stdio_calls["inspect_summary_glacier_ms_median"] = round(statistics.median(times_sum), 3)
            stdio_calls["inspect_validate_glacier_ms_median"] = round(statistics.median(times_val), 3)

        # Memory after tool calls
        r_after, p_after, tree_after = tree_memory_mb(proc.pid)
        stdio_calls["rss_after_calls_mb"] = round(r_after, 2)
        stdio_calls["private_after_calls_mb"] = round(p_after, 2)
        stdio_calls["tree_after_calls"] = tree_after
    finally:
        if proc.stdin:
            proc.stdin.close()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    return {
        "terrain": terrain_results,
        "images": image_results,
        "stdio_calls": stdio_calls,
    }


def main() -> None:
    hm1024 = generate_heightmap(1024, FIXTURES_DIR / "heightmap_1024.png")
    hm2048 = generate_heightmap(2048, FIXTURES_DIR / "heightmap_2048.png")

    with tempfile.TemporaryDirectory(prefix="gaea-mcp-bench-home-") as home_dir:
        env = os.environ.copy()
        env["GAEA_MCP_HOME"] = home_dir
        env["GAEA_PATH"] = r"H:\Softwares\Gaea 3"
        env["PYTHONPATH"] = str(REPO_ROOT / "src")

        # Warm setup once so cold-start measures normal post-setup startup
        os.environ["GAEA_MCP_HOME"] = home_dir
        os.environ["GAEA_PATH"] = r"H:\Softwares\Gaea 3"
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from gaea_mcp import config as cfg_mod
        from gaea_mcp import setup

        cfg_mod.reset_config()
        setup.wait_ready(cfg_mod.get_config(), timeout=60)

        cold = bench_cold_start_and_ram(env, runs=5)
        work = bench_in_process_and_stdio(env, hm1024, hm2048)

        out = {"cold_start": cold, **work}
        out_file = FIXTURES_DIR / "python_baseline.json"
        out_file.write_text(json.dumps(out, indent=2), encoding="utf-8")
        print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
