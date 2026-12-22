"""Reproducible build manifest written alongside every Swarm build (``build_manifest.json``).

Author: Jérôme Le Gousse (JLG-WOCFR-DEV)

Records source terrain hash, physical scale, base altitude, resolution, units, normalization,
imported inputs (with GeoTIFF/sidecar metadata), and every output mapped to its node and port.
Unknown values are explicitly stored as ``None`` and listed in ``unknown_fields``.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image as PILImage

from .. import __version__
from ..config import Config, gaea_version, get_config
from . import builddef as bd
from . import feedback, geo, images, imaging, scale
from .contracts import reconstruct_altitude_m
from .errors import GaeaError
from .graph import exports as terrain_exports
from .graph import node_kind
from .serializer import read_terrain
from .skeleton import asset, nodes

log = logging.getLogger("gaea_mcp.manifest")

MANIFEST_FILE = scale.MANIFEST_FILE
INPUT_NODE_KINDS = frozenset({"File", "Import"})
EROSION_KINDS = frozenset(
    {
        "Erosion",
        "Erosion2",
        "Thermal",
        "Thermal2",
        "Rivers",
        "Sea",
        "Snow",
        "Glacier",
        "Sediments",
        "Alluvium",
        "Crumble",
        "Scree",
        "Wizard",
        "Wizard2",
    }
)


FRESH_S = 60.0  # a manifest missing for longer than this will not come
DEFORMED_SHARE = 0.002  # of the relief: the default limit of the deformation warning


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def deformation_line(data: dict[str, Any] | None) -> str | None:
    """One line about the distance between a build and the survey it imports; None without a measure."""
    found = (data or {}).get("fidelity")
    if not isinstance(found, dict):
        return None
    text = (
        f"95% within {found['p95_m']:g} m of the imported relief "
        f"(median {found['p50_m']:g}, max {found['max_m']:g} m)"
    )
    if not found["deformed"]:
        return f"fidelity: {text}"
    return (
        f"warning: the relief was moved, {text}, limit {found['threshold_m']:g} m; "
        "to keep a survey: create from_dem style=faithful"
    )


def _image_meta(path: Path) -> dict[str, Any]:
    """Read pixel dimensions, mode, bit depth and normalization without decoding the full array."""
    try:
        with PILImage.open(path) as img:
            mode = img.mode
            w, h = img.size
    except OSError:
        return {}
    if mode.startswith("I;16"):
        bit_depth, channels, norm_kind = 16, 1, "uint16_linear_0_1"
    elif mode in ("F", "I"):
        bit_depth, channels, norm_kind = 32, 1, "float32" if mode == "F" else "int32"
    elif mode == "L":
        bit_depth, channels, norm_kind = 8, 1, "uint8_linear_0_1"
    elif mode in ("RGB", "RGBA"):
        bit_depth, channels, norm_kind = 8, len(mode), "uint8_srgb"
    else:
        bit_depth, channels, norm_kind = None, None, "unknown"
    return {
        "width_px": w,
        "height_px": h,
        "mode": mode,
        "bit_depth": bit_depth,
        "channels": channels,
        "normalization": norm_kind,
    }


def _collect_inputs(doc: dict[str, Any], unknown: list[str]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for idx, node in enumerate(nodes(doc).values()):
        kind = node_kind(node)
        if kind not in INPUT_NODE_KINDS:
            continue
        raw_path = node.get("FileName") or node.get("Filename") or node.get("Path")
        file_str = str(raw_path) if isinstance(raw_path, str) and raw_path else None
        path = Path(file_str) if file_str else None
        exists = bool(path and path.is_file())
        sidecar = images.read_sidecar(path) if path and exists else None
        entry: dict[str, Any] = {
            "node_id": node.get("Id"),
            "node_name": node.get("Name"),
            "node_type": kind,
            "file_path": file_str,
            "exists": exists,
            "bytes": path.stat().st_size if path and exists else None,
            "sha256": geo.sha256_file(path) if path and exists else None,
            "prepared_meta": sidecar,
        }
        if not exists:
            unknown.append(f"inputs[{idx}].sha256")
        if sidecar is None:
            unknown.append(f"inputs[{idx}].prepared_meta")
        else:
            crs = sidecar.get("crs") or {}
            if not crs.get("model_type"):
                unknown.append(f"inputs[{idx}].crs")
        items.append(entry)
    return items


def _has_erosion_or_modifiers(doc: dict[str, Any]) -> bool:
    for node in nodes(doc).values():
        if node.get("StateOverride") == "Bypassed":
            continue
        if node_kind(node) in EROSION_KINDS:
            return True
        mods = node.get("Modifiers", {}).get("$values", [])
        if mods:
            return True
    return False


def height_output(outputs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The height map among the manifest's outputs: one 16 or 32 bit channel, not marked as a mask."""
    grey = [
        out
        for out in outputs
        if out.get("channels") == 1
        and out.get("bit_depth") != 8
        and out.get("render_intent") in (None, "Heightfield")
    ]
    named = [out for out in grey if "height" in out["file"].casefold()]
    return (named or grey or [None])[0]


def measure_fidelity(
    outputs: list[dict[str, Any]], inputs: list[dict[str, Any]], relief_m: float | None, cfg: Config
) -> dict[str, Any] | None:
    """How far the height output lies from the imported height map, in metres, or None without a pair.

    Both are read as 0..1 of the same relief: an import followed by Autolevel, or a prepared DEM."""
    out = height_output(outputs)
    source = [Path(i["file_path"]) for i in inputs if i["exists"]]
    if out is None or relief_m is None or len(source) != 1:
        return None
    if source[0].suffix.lower() not in imaging.IMAGE_SUFFIXES:
        return None
    built, survey = (imaging.load_image(p).data for p in (Path(out["path"]), source[0]))
    if built.ndim != 2:
        built = built.mean(axis=2)
    if survey.ndim != 2:
        survey = survey.mean(axis=2)
    size = (min(built.shape[1], survey.shape[1]), min(built.shape[0], survey.shape[0]))
    low, high = float(survey.min()), float(survey.max())
    if high <= low:
        return None
    delta = np.abs(feedback.fit(built, size) - feedback.fit((survey - low) / (high - low), size)) * relief_m
    p95 = float(np.percentile(delta, 95))
    limit = cfg.deformation_warn_m or max(1.0, DEFORMED_SHARE * relief_m)
    return {
        "reference": str(source[0]),
        "output": out["file"],
        "compared_px": list(size),
        "p50_m": round(float(np.percentile(delta, 50)), 3),
        "p95_m": round(p95, 3),
        "max_m": round(float(delta.max()), 3),
        "threshold_m": round(limit, 3),
        "deformed": p95 > limit,
    }


def _declared_exports(doc: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for node, save_def, ports in terrain_exports(doc):
        if not save_def.get("IsEnabled", True):
            continue
        base = str(save_def.get("Filename") or node.get("Name") or "")
        fmt = save_def.get("Format")
        intent = node.get("RenderIntentOverride")
        for port in ports:
            rows.append(
                {
                    "node_id": node.get("Id"),
                    "node_name": node.get("Name"),
                    "node_type": node_kind(node),
                    "filename": base,
                    "port": port,
                    "format": str(fmt) if fmt is not None else None,
                    "render_intent": str(intent) if intent is not None else None,
                }
            )
    return rows


def _match_output(
    out_path: Path,
    declared: list[dict[str, Any]],
    progress_exports: list[dict[str, Any]],
    node_table: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    name_cf = out_path.name.casefold()
    stem_cf = out_path.stem.casefold()

    # 1. Exact filename + port match against declared exports (e.g. Height_Out.png -> Height + Out)
    exact: list[dict[str, Any]] = []
    for row in declared:
        base_cf = row["filename"].casefold()
        port_cf = str(row["port"]).casefold()
        if stem_cf in (f"{base_cf}_{port_cf}", base_cf):
            exact.append(row)
    if len(exact) == 1:
        return exact[0]

    # 2. Match Swarm console export entry (which reconciles node IDs from report.txt)
    prog_matches = [e for e in progress_exports if Path(str(e.get("file", ""))).name.casefold() == name_cf]
    if len(prog_matches) == 1:
        entry = prog_matches[0]
        nid = entry.get("node")
        node = node_table.get(str(nid)) if nid is not None else None
        if exact:
            by_node = [r for r in exact if r["node_id"] == nid]
            if len(by_node) == 1:
                return by_node[0]
        # Infer port suffix if stem ends with "_<port>" matching one of the node's output ports
        matched_port: str | None = None
        if node is not None:
            out_ports = [
                str(p["Name"])
                for p in node.get("Ports", {}).get("$values", [])
                if "Out" in str(p.get("Type", ""))
            ]
            for port_name in out_ports:
                if stem_cf.endswith("_" + port_name.casefold()):
                    matched_port = port_name
                    break
            if matched_port is None and len(out_ports) == 1:
                matched_port = out_ports[0]
        return {
            "node_id": nid,
            "node_name": entry.get("name") or (node.get("Name") if node else None),
            "node_type": node_kind(node) if node else None,
            "port": matched_port,
            "format": out_path.suffix.lstrip(".").upper() or None,
            "render_intent": str(node.get("RenderIntentOverride"))
            if node and node.get("RenderIntentOverride") is not None
            else None,
        }

    # 3. Prefix fallback if only one declared export shares the filename prefix
    prefix = [
        row for row in declared if row["filename"] and stem_cf.startswith(row["filename"].casefold() + "_")
    ]
    if len(prefix) == 1:
        return prefix[0]

    return {
        "node_id": None,
        "node_name": None,
        "node_type": None,
        "port": None,
        "format": out_path.suffix.lstrip(".").upper() or None,
        "render_intent": None,
    }


def build_manifest(
    job: Any,
    cfg: Config | None = None,
    progress: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a structured, reproducible manifest dictionary for a completed Swarm job."""
    cfg = cfg or get_config()
    unknown: list[str] = []
    terrain_path = Path(job.terrain)
    doc: dict[str, Any] | None = None
    if terrain_path.is_file():
        try:
            doc = read_terrain(terrain_path)
        except GaeaError:
            doc = None

    terrain_info: dict[str, Any] = {
        "path": str(terrain_path),
        "exists": terrain_path.is_file(),
        "bytes": terrain_path.stat().st_size if terrain_path.is_file() else None,
        "sha256": geo.sha256_file(terrain_path) if terrain_path.is_file() else None,
    }
    if not terrain_info["sha256"]:
        unknown.append("terrain.sha256")

    if doc is not None:
        raw_scale = scale.read(doc)
        eff_res = job.resolution or bd.resolution(doc)
        gaea_ver = str(doc.get("Metadata", {}).get("Version") or gaea_version(cfg) or "")
        inputs = _collect_inputs(doc, unknown)
        declared = _declared_exports(doc)
        node_table = nodes(doc)
        has_erosion = _has_erosion_or_modifiers(doc)
        bake_res = asset(doc).get("BuildDefinition", {}).get("Sizing", {}).get("BakeResolution")
    else:
        raw_scale = {"width_m": None, "relief_m": None, "ratio": None}
        eff_res = job.resolution
        gaea_ver = gaea_version(cfg) or ""
        inputs = []
        declared = []
        node_table = {}
        has_erosion = False
        bake_res = None
        unknown.append("terrain.document")

    scale_info: dict[str, Any] = {
        "width_m": raw_scale["width_m"],
        "relief_m": raw_scale["relief_m"],
        "ratio": raw_scale["ratio"],
        "units": "metre"
        if (raw_scale["width_m"] is not None and raw_scale["relief_m"] is not None)
        else "unknown",
    }
    if scale_info["width_m"] is None:
        unknown.append("scale.width_m")
    if scale_info["relief_m"] is None:
        unknown.append("scale.relief_m")

    # Derive base altitude and original source relief from prepared DEM/heightmap sidecar if present
    dem_meta = next(
        (
            item["prepared_meta"]
            for item in inputs
            if isinstance(item.get("prepared_meta"), dict)
            and item["prepared_meta"].get("base_altitude_m") is not None
            and item["prepared_meta"].get("relief_m") is not None
        ),
        None,
    )
    if dem_meta is not None:
        base_alt: float | None = float(dem_meta["base_altitude_m"])
        max_alt: float | None = float(dem_meta["max_altitude_m"])
        source_relief: float | None = float(dem_meta["relief_m"])
        step_m: float | None = source_relief / 65535.0
        elev_units = "metre"
        norm_block: dict[str, Any] = {
            "mode": "linear_0_1",
            "dtype": "uint16",
            "min_norm": 0.0,
            "max_norm": 1.0,
            "step_m": step_m,
            "formula": "altitude_m = base_altitude_m + norm * source_relief_m",
        }
    else:
        base_alt = None
        max_alt = None
        source_relief = float(scale_info["relief_m"]) if scale_info["relief_m"] is not None else None
        elev_units = "metre" if source_relief is not None else "unknown"
        norm_block = {
            "mode": "linear_0_1",
            "dtype": "unknown",
            "min_norm": 0.0,
            "max_norm": 1.0,
            "step_m": (source_relief / 65535.0) if source_relief is not None else None,
            "formula": None,
        }
        unknown.append("elevation.base_altitude_m")
        if source_relief is None:
            unknown.append("elevation.source_relief_m")

    elevation_info: dict[str, Any] = {
        "base_altitude_m": base_alt,
        "max_altitude_m": max_alt,
        "source_relief_m": source_relief,
        "units": elev_units,
        "normalization": norm_block,
        "has_erosion_or_modifiers": has_erosion,
    }

    prog_exports = list((progress or {}).get("exports", []))
    outputs: list[dict[str, Any]] = []
    for idx, raw_out in enumerate(job.outputs):
        out_path = Path(raw_out)
        if not out_path.is_file():
            continue
        matched = _match_output(out_path, declared, prog_exports, node_table)
        img_info = _image_meta(out_path)
        entry = {
            "file": out_path.name,
            "path": str(out_path),
            "bytes": out_path.stat().st_size,
            "sha256": geo.sha256_file(out_path),
            "node_id": matched["node_id"],
            "node_name": matched["node_name"],
            "node_type": matched["node_type"],
            "port": matched["port"],
            "format": matched["format"],
            "render_intent": matched["render_intent"],
            **img_info,
        }
        if entry["node_id"] is None:
            unknown.append(f"outputs[{idx}].node_id")
        if entry["port"] is None:
            unknown.append(f"outputs[{idx}].port")
        outputs.append(entry)

    try:
        fidelity = (
            None if job.region else measure_fidelity(outputs, inputs, _number(scale_info["relief_m"]), cfg)
        )
    except (GaeaError, OSError, ValueError) as exc:
        log.warning("fidelity not measured for %s: %s", job.id, exc)
        fidelity = None

    return {
        "schema_version": 1,
        "made_by": f"GAEA 3.0 - MCP {__version__}",
        "created": datetime.now().isoformat(timespec="seconds"),
        "job": {
            "id": job.id,
            "state": job.state,
            "resolution_px": eff_res,
            "bake_resolution_px": bake_res,
            "seed": job.seed,
            "profile": job.profile,
            "region": job.region,
            "variables": dict(job.variables),
            "seconds": job.seconds,
            "gaea_version": gaea_ver or None,
        },
        "terrain": terrain_info,
        "scale": scale_info,
        "elevation": elevation_info,
        "fidelity": fidelity,
        "inputs": inputs,
        "outputs": outputs,
        "unknown_fields": sorted(set(unknown)),
    }


def write_manifest(
    job: Any,
    cfg: Config | None = None,
    progress: dict[str, Any] | None = None,
) -> Path | None:
    """Write ``build_manifest.json`` into ``job.buildpath``; returns its path or None on I/O error."""
    folder = Path(job.buildpath)
    if not folder.is_dir():
        return None
    try:
        data = build_manifest(job, cfg, progress)
        target = folder / MANIFEST_FILE
        part = target.with_suffix(".part")  # a reader never sees half a manifest
        part.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        part.replace(target)
        return target
    except Exception as exc:  # noqa: BLE001 - manifest must never crash a finished build
        log.warning("build manifest not written for %s: %s", job.id, exc)
        return None


def read_manifest(buildpath: Path) -> dict[str, Any] | None:
    target = buildpath / MANIFEST_FILE
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def wait_manifest(buildpath: Path, finished: float | None, timeout_s: float = 8.0) -> dict[str, Any] | None:
    """The manifest of a build; right after its end, waits for the measures that are still being written."""
    end = time.time() + timeout_s
    while True:
        data = read_manifest(buildpath)
        if data is not None or not finished or time.time() - finished > FRESH_S or time.time() > end:
            return data
        time.sleep(0.1)


def reconstruct_altitude(norm_value: float, manifest: dict[str, Any]) -> float:
    """Reconstruct elevation in metres from a normalized 0..1 pixel value using the build manifest."""
    elev = manifest.get("elevation") or {}
    base_alt = elev.get("base_altitude_m")
    relief = elev.get("source_relief_m")
    if base_alt is None or relief is None:
        raise GaeaError(
            "missing_elevation",
            "Manifest lacks base_altitude_m or source_relief_m",
            "import from a GeoTIFF DEM or supply elevation metadata",
        )
    return reconstruct_altitude_m(float(norm_value), float(base_alt), float(relief))
