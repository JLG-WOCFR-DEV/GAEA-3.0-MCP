"""Lot 1 parity verification: Blood vs Python on GeoTIFF float32, OpenEXR, and Win32/gaea tool."""

from __future__ import annotations

import json
import math
import os
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

import numpy as np
import tifffile

REPO_ROOT = Path(__file__).resolve().parents[2]
SPIKE_DIR = Path(__file__).resolve().parents[1]
BLOOD_EXE = SPIKE_DIR / "gaea-mcp-blood.exe"

sys.path.insert(0, str(REPO_ROOT / "src"))


def write_synthetic_geotiff(
    path: Path,
    grid: np.ndarray,
    *,
    epsg: int = 2154,
    model_type: int = 1,
    linear_unit: int | None = 9001,
    pixel_scale: tuple[float, float, float] = (5.0, 5.0, 0.0),
    tiepoint: tuple[float, ...] = (0.0, 0.0, 0.0, 650000.0, 6860000.0, 0.0),
    nodata: float | None = -9999.0,
    compression: str | None = "deflate",
    predictor: int | None = 3,
    tile: tuple[int, int] | None = None,
) -> None:
    geokeys = [1, 1, 0, 0]
    entries: list[tuple[int, int, int, int]] = [(1024, 0, 1, model_type), (1025, 0, 1, 1)]
    if model_type == 1:
        entries.append((3072, 0, 1, epsg))
        if linear_unit is not None:
            entries.append((3076, 0, 1, linear_unit))
    else:
        entries.append((2048, 0, 1, epsg))
        entries.append((2054, 0, 1, 9102))
    geokeys[3] = len(entries)
    for e in entries:
        geokeys.extend(e)

    extratags: list[tuple] = [
        (33550, "d", len(pixel_scale), pixel_scale, False),
        (33922, "d", len(tiepoint), tiepoint, False),
        (34735, "H", len(geokeys), tuple(geokeys), False),
    ]
    if nodata is not None:
        nd = f"{nodata:g}\0".encode("ascii")
        extratags.append((42113, "s", len(nd), nd, False))

    kwargs: dict = {
        "photometric": "minisblack",
        "extratags": extratags,
    }
    if compression is not None:
        kwargs["compression"] = compression
    if predictor is not None:
        kwargs["predictor"] = predictor
    if tile is not None:
        kwargs["tile"] = tile
    tifffile.imwrite(path, grid, **kwargs)


def write_synthetic_exr(path: Path, grid_f32: np.ndarray, compression: int = 3) -> None:
    """Write a minimal Gaea-style single-channel 'Y' FLOAT scanline OpenEXR (comp 0 or 3=ZIP16)."""
    h, w = grid_f32.shape
    hdr = bytearray()
    hdr += struct.pack("<ii", 20000630, 2)  # magic, version 2 (scanline)

    def add_attr(name: bytes, typ: bytes, payload: bytes) -> None:
        hdr.extend(name + b"\0" + typ + b"\0" + struct.pack("<i", len(payload)) + payload)

    ch = b"Y\0" + struct.pack("<iB3xii", 2, 0, 1, 1) + b"\0"
    add_attr(b"channels", b"chlist", ch)
    add_attr(b"compression", b"compression", bytes([compression]))
    add_attr(b"dataWindow", b"box2i", struct.pack("<4i", 0, 0, w - 1, h - 1))
    add_attr(b"displayWindow", b"box2i", struct.pack("<4i", 0, 0, w - 1, h - 1))
    add_attr(b"lineOrder", b"lineOrder", b"\x00")
    add_attr(b"pixelAspectRatio", b"float", struct.pack("<f", 1.0))
    add_attr(b"screenWindowCenter", b"v2f", struct.pack("<2f", 0.0, 0.0))
    add_attr(b"screenWindowWidth", b"float", struct.pack("<f", 1.0))
    hdr.append(0)  # end of header

    lines_per_block = 16 if compression == 3 else 1
    blocks = math.ceil(h / lines_per_block)
    offset_table_pos = len(hdr)
    hdr.extend(b"\0" * (blocks * 8))

    offsets: list[int] = []
    for bi in range(blocks):
        y = bi * lines_per_block
        rows = min(lines_per_block, h - y)
        raw = np.ascontiguousarray(grid_f32[y : y + rows, :], dtype="<f4").tobytes()
        if compression == 3:
            # Interleave + delta predictor matching OpenEXR ZIP
            arr = np.frombuffer(raw, dtype=np.uint8)
            half = (arr.size + 1) // 2
            reordered = np.empty(arr.size, dtype=np.uint8)
            reordered[:half] = arr[0::2]
            reordered[half:] = arr[1::2]
            pred = np.empty(arr.size, dtype=np.uint8)
            pred[0] = reordered[0]
            pred[1:] = ((reordered[1:].astype(np.int32) - reordered[:-1].astype(np.int32) + 128) & 0xFF).astype(
                np.uint8
            )
            payload = zlib.compress(pred.tobytes(), level=1)
            if len(payload) >= len(raw):
                payload = raw
        else:
            payload = raw
        offsets.append(len(hdr))
        hdr.extend(struct.pack("<ii", y, len(payload)))
        hdr.extend(payload)

    struct.pack_into(f"<{blocks}Q", hdr, offset_table_pos, *offsets)
    path.write_bytes(hdr)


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
                    "clientInfo": {"name": "lot1", "version": "1.0"},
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
    from gaea_mcp.config import gaea_version, load_config
    from gaea_mcp.core import images, imaging, scale

    cfg = load_config()

    with tempfile.TemporaryDirectory(prefix="lot1-parity-") as td:
        td_path = Path(td)
        # 1. Synthetic Lambert-93 Deflate+Predictor3 float32 DEM (128x96)
        y = np.linspace(0.0, 1.0, 96, dtype=np.float32)[:, None]
        x = np.linspace(0.0, 1.0, 128, dtype=np.float32)[None, :]
        dem_f32 = (420.0 + 1850.0 * np.exp(-((x - 0.5) ** 2 + (y - 0.5) ** 2) / 0.15)).astype(np.float32)
        dem_f32[0, :10] = -9999.0  # 10 NoData cells
        dem_deflate = td_path / "dem_l93_deflate.tif"
        write_synthetic_geotiff(dem_deflate, dem_f32, compression="deflate", predictor=None)

        # 2. Tiled Deflate float32 DEM (64x64, tiles 32x32)
        dem_tiled = td_path / "dem_deflate_tiled.tif"
        write_synthetic_geotiff(
            dem_tiled, dem_f32[:64, :64], compression="deflate", predictor=None, tile=(32, 32)
        )

        # 3. Geographic EPSG:4326 DEM (uncompressed)
        dem_geo = td_path / "dem_wgs84.tif"
        write_synthetic_geotiff(
            dem_geo,
            dem_f32[:64, :64],
            epsg=4326,
            model_type=2,
            linear_unit=None,
            pixel_scale=(0.0002777778, 0.0002777778, 0.0),
            compression=None,
            predictor=None,
        )

        # 4. Synthetic OpenEXR ZIP16 heightmap (128x128)
        exr_grid = np.clip((dem_f32[:96, :96] - 420.0) / 1850.0, 0.0, 1.0).astype(np.float32)
        exr_zip = td_path / "height_zip16.exr"
        write_synthetic_exr(exr_zip, exr_grid, compression=3)

        # Python reference results
        py_dem1 = images.inspect_dem(str(dem_deflate), fit="crop", cfg=cfg)
        py_dem2 = images.inspect_dem(str(dem_tiled), fit="crop", cfg=cfg)
        py_dem3 = images.inspect_dem(str(dem_geo), fit="crop", cfg=cfg)
        py_exr_loaded = imaging.load_image(exr_zip)
        py_exr_stats = imaging.stats(py_exr_loaded.data, scale.DEFAULT)

        # Blood MCP calls
        outs = mcp_call_batch(
            [
                ("gaea", {"action": "config"}),
                ("gaea", {"action": "doctor"}),
                ("images", {"action": "inspect_dem", "image_path": str(dem_deflate), "fit": "crop"}),
                ("images", {"action": "inspect_dem", "image_path": str(dem_tiled), "fit": "crop"}),
                ("images", {"action": "inspect_dem", "image_path": str(dem_geo), "fit": "crop"}),
                ("preview", {"action": "stats", "image_path": str(exr_zip)}),
            ]
        )

        b_cfg = json.loads(outs[0])
        b_doc = outs[1]
        b_dem1 = json.loads(outs[2])
        b_dem2 = json.loads(outs[3])
        b_dem3 = json.loads(outs[4])
        b_exr_stats = json.loads(outs[5])

        def cmp_dem(py_d: dict, b_d: dict) -> dict:
            return {
                "raster_px": py_d["raster_px"] == b_d["raster_px"],
                "dtype": py_d["dtype"] == b_d["dtype"],
                "crs_epsg": py_d["crs"]["epsg"] == b_d["crs"]["epsg"],
                "crs_model": py_d["crs"]["model_type"] == b_d["crs"]["model_type"],
                "sha256": py_d["sha256"] == b_d["sha256"],
                "nodata_count": py_d["nodata_count"] == b_d["nodata_count"],
                "base_alt_diff": round(abs(py_d["base_altitude_m"] - b_d["base_altitude_m"]), 6),
                "max_alt_diff": round(abs(py_d["max_altitude_m"] - b_d["max_altitude_m"]), 6),
                "auto_width_match": py_d["auto_width_m"] == b_d["auto_width_m"],
            }

        exr_max_diff = max(
            abs(float(b_exr_stats[k]) - float(v))
            for k, v in py_exr_stats.items()
            if not isinstance(v, bool)
        )

        report = {
            "win32_gaea": {
                "gaea_found": b_cfg["gaea_found"],
                "gaea_version_match": b_cfg["gaea_version"] == gaea_version(cfg),
                "gaea_version": b_cfg["gaea_version"],
                "home_match": Path(b_cfg["home"]).resolve() == cfg.home.resolve(),
                "doctor_pass": b_doc.startswith("doctor: PASS"),
                "doctor_head": b_doc.splitlines()[0],
            },
            "geotiff_deflate_p3": cmp_dem(py_dem1, b_dem1),
            "geotiff_lzw_tiled": cmp_dem(py_dem2, b_dem2),
            "geotiff_wgs84": cmp_dem(py_dem3, b_dem3),
            "exr_zip16": {
                "max_abs_diff": round(exr_max_diff, 5),
                "py_mean_slope": py_exr_stats["mean_slope_deg"],
                "blood_mean_slope": b_exr_stats["mean_slope_deg"],
            },
        }
        print(json.dumps(report, indent=2))
        assert report["win32_gaea"]["gaea_version_match"]
        assert report["win32_gaea"]["home_match"]
        assert report["win32_gaea"]["doctor_pass"]
        for key in ("geotiff_deflate_p3", "geotiff_lzw_tiled", "geotiff_wgs84"):
            r = report[key]
            assert r["raster_px"] and r["dtype"] and r["crs_epsg"] and r["crs_model"]
            assert r["sha256"] and r["nodata_count"] and r["auto_width_match"]
            assert r["base_alt_diff"] < 1e-3 and r["max_alt_diff"] < 1e-3
        assert exr_max_diff <= 0.11


if __name__ == "__main__":
    main()
