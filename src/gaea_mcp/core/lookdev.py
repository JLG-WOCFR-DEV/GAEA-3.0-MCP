"""Solaris + Karma XPU lookdev rig builder, fast USDA overrides, and ``2×2`` contact-sheet renderer.

Reuses a cached ``lookdev_rig.usda`` and ``.camera_analysis.json`` whenever the underlying
terrain ``.usdc`` mtime and lighting/sun settings match, updating ``lookdev_overrides.usda``
in pure Python (``< 5 ms``) so AI lookdev sweeps only pay ``husk.exe`` render time.
"""

from __future__ import annotations

import json
import math
import subprocess
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from ..config import Config, get_config
from . import houdini
from .errors import GaeaError

SCRIPT = Path(__file__).resolve().parents[1] / "data" / "houdini_lookdev.py"
TIMEOUT_S = 300
COLOR_PARMS = ("cliff_tint", "strata_tint", "flow_tint")
FLOAT_PARMS = ("strata_strength", "flow_darkening", "roughness_base", "roughness_flow")


def find_husk(cfg: Config | None = None, version_prefix: str | None = None) -> Path:
    """Resolve ``husk.exe`` next to ``hython.exe``."""
    hython = houdini.find_hython(cfg, version_prefix=version_prefix)
    husk = hython.parent / "husk.exe"
    if husk.is_file():
        return husk
    raise GaeaError("husk_not_found", f"No husk.exe next to {hython}", "install Houdini with Solaris/Karma")


def write_overrides_usda_fast(
    out_path: Path, material_paths: list[str], overrides: dict[str, Any]
) -> Path:
    """Write ``lookdev_overrides.usda`` in pure Python without launching ``hython``.

    Merges all material overrides into a single nested ``over`` hierarchy so every
    ``inputs:value`` opinion composes cleanly in USD.

    Args:
        out_path: Target ``.usda`` file path.
        material_paths: List of USD material paths (e.g. ``/World/Looks/canyon_y0_x1_mtl``).
        overrides: Mapping of shader constant name to float or ``[r, g, b]`` list.

    Returns:
        The written ``out_path``.
    """
    unknown = sorted(set((overrides or {}).keys()) - set(COLOR_PARMS) - set(FLOAT_PARMS))
    if unknown:
        valid = ", ".join((*COLOR_PARMS, *FLOAT_PARMS))
        raise GaeaError(
            "unknown_lookdev_param",
            f"Unknown lookdev param(s): {', '.join(unknown)}",
            f"valid params: {valid}",
        )
    parm_entries = [(k, v) for k, v in (overrides or {}).items() if v is not None]
    for pname, val in parm_entries:
        if pname in COLOR_PARMS:
            valid_rgb = (
                isinstance(val, list | tuple)
                and len(val) == 3
                and all(
                    isinstance(c, int | float) and not isinstance(c, bool) and math.isfinite(float(c))
                    for c in val
                )
            )
            if not valid_rgb:
                raise GaeaError(
                    "bad_lookdev_param",
                    f"lookdev param {pname} needs 3 finite numbers [r, g, b], got {val!r}",
                    "pass [r, g, b] floats",
                )
        elif not (
            isinstance(val, int | float) and not isinstance(val, bool) and math.isfinite(float(val))
        ):
            raise GaeaError(
                "bad_lookdev_param",
                f"lookdev param {pname} needs a finite number, got {val!r}",
                "pass a finite float",
            )
    tree: dict[str, Any] = {}
    if parm_entries:
        for mpath in material_paths:
            node = tree
            for part in (p for p in mpath.strip("/").split("/") if p):
                node = node.setdefault(part, {})
            for pname, val in parm_entries:
                node[pname] = ("color3f" if pname in COLOR_PARMS else "float", val)

    lines = [
        "#usda 1.0",
        "(",
        '    upAxis = "Y"',
        "    metersPerUnit = 1",
        ")",
        "",
    ]

    def _emit(mapping: dict[str, Any], indent: str) -> None:
        for key, value in mapping.items():
            lines.append(f'{indent}over "{key}"')
            lines.append(f"{indent}{{")
            if isinstance(value, dict):
                _emit(value, indent + "    ")
            else:
                vtype, raw = value
                if vtype == "color3f":
                    rgb = [float(c) for c in raw]
                    lines.append(
                        f"{indent}    color3f inputs:value = ({rgb[0]:.5g}, {rgb[1]:.5g}, {rgb[2]:.5g})"
                    )
                else:
                    lines.append(f"{indent}    float inputs:value = {float(raw):.5g}")
            lines.append(f"{indent}}}")

    _emit(tree, "")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


def _run_hython_rig(hython: Path, spec_path: Path, out_path: Path) -> dict[str, Any]:
    proc = subprocess.run(  # noqa: S603 - explicit args list, no shell
        [str(hython), str(SCRIPT), str(spec_path), str(out_path)],
        capture_output=True,
        text=True,
        timeout=TIMEOUT_S,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0 or not out_path.is_file():
        tail = "\n".join((proc.stderr or proc.stdout).strip().splitlines()[-12:])
        raise GaeaError(
            "lookdev_rig_failed",
            f"hython lookdev rig failed (exit {proc.returncode}): {tail[:300]}",
            "check USD file validity and Houdini licensing",
        )
    return json.loads(out_path.read_text(encoding="utf-8"))


def _run_husk_render(
    husk: Path,
    rig_usda: Path,
    camera: str,
    start_frame: int,
    frame_count: int,
    samples: int,
    panel_w: int,
    panel_h: int,
    output_pattern: str,
    renderers: tuple[str, ...] = ("BRAY_HdKarmaXPU", "BRAY_HdKarma"),
    extra_args: list[str] | None = None,
) -> tuple[str, float]:
    last_err = ""
    for renderer in renderers:
        cmd = [
            str(husk),
            str(rig_usda),
            "-R",
            renderer,
            "--gpu",
            "-c",
            camera,
            "-f",
            str(start_frame),
            "-n",
            str(frame_count),
            "-p",
            str(samples),
            "-r",
            str(panel_w),
            str(panel_h),
            "--headlight",
            "none",
            "--make-output-path",
            "-o",
            output_pattern,
        ]
        if extra_args:
            cmd.extend(extra_args)
        t0 = time.monotonic()
        proc = subprocess.run(  # noqa: S603 - explicit args list, no shell
            cmd,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        elapsed = time.monotonic() - t0
        if proc.returncode == 0:
            return renderer, round(elapsed, 2)
        last_err = "\n".join((proc.stderr or proc.stdout).strip().splitlines()[-10:])
    raise GaeaError(
        "husk_render_failed",
        f"husk failed with renderers {renderers}: {last_err[:300]}",
        "check Karma XPU / Houdini licensing and GPU drivers",
    )


def stitch_contact_sheet(
    panel_paths: list[Path],
    labels: list[str],
    out_path: Path,
    footer: str,
    panel_size: tuple[int, int] = (960, 540),
) -> Path:
    """Stitch up to 4 rendered panel images into a labelled ``2×2`` JPEG contact sheet.

    Args:
        panel_paths: Ordered list of 2 to 4 image files.
        labels: Top-left badge text matching each panel.
        out_path: Destination JPEG path.
        footer: Single-line metadata footer text.
        panel_size: ``(width, height)`` of each tile in the final grid.

    Returns:
        The written ``out_path``.
    """
    pw, ph = panel_size
    footer_h = 34
    canvas = Image.new("RGB", (pw * 2, ph * 2 + footer_h), (18, 18, 22))
    draw = ImageDraw.Draw(canvas, "RGBA")

    for idx, ppath in enumerate(panel_paths[:4]):
        col = idx % 2
        row = idx // 2
        ox, oy = col * pw, row * ph
        with Image.open(ppath) as im:
            rgb = im.convert("RGB")
            if rgb.size != (pw, ph):
                rgb = rgb.resize((pw, ph), Image.Resampling.LANCZOS)
            canvas.paste(rgb, (ox, oy))
        if idx < len(labels) and labels[idx]:
            text = labels[idx]
            bbox = draw.textbbox((0, 0), text)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            draw.rectangle((ox + 10, oy + 10, ox + tw + 24, oy + th + 20), fill=(12, 12, 16, 195))
            draw.text((ox + 17, oy + 14), text, fill=(242, 242, 245, 255))

    draw.rectangle((0, ph * 2, pw * 2, ph * 2 + footer_h), fill=(12, 12, 16, 255))
    draw.text((14, ph * 2 + 10), footer[:220], fill=(215, 215, 222, 255))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="JPEG", quality=92)
    return out_path


def _format_overrides(overrides: dict[str, Any] | None) -> str:
    if not overrides:
        return "overrides=none"
    parts = []
    for k, v in overrides.items():
        if isinstance(v, list | tuple):
            parts.append(f"{k}=({','.join(f'{float(c):.2f}' for c in v)})")
        elif isinstance(v, float | int):
            parts.append(f"{k}={float(v):.2f}")
    return " ".join(parts) if parts else "overrides=none"


def render_lookdev(
    source: Path,
    output_dir: Path | None = None,
    name: str | None = None,
    lighting: str = "golden_grazing",
    samples: int = 16,
    lookdev_params: dict[str, Any] | None = None,
    panel_size: tuple[int, int] = (960, 540),
    sun_azimuth_deg: float = 115.0,
    sun_elevation_deg: float = 42.0,
    exposure_mult: float = 1.0,
    houdini_version: str | None = None,
    cfg: Config | None = None,
    extra_husk_args: list[str] | None = None,
) -> dict[str, Any]:
    """Ensure a Solaris lookdev rig exists for ``source`` and render a ``2×2`` Karma XPU contact sheet."""
    cfg = cfg or get_config()
    if source.is_file() and source.suffix.lower() in (".usd", ".usda", ".usdc"):
        usd_file = source.resolve()
        out_dir = (output_dir or usd_file.parent).resolve()
        label = name or usd_file.stem
    elif source.is_dir():
        label = name or source.name
        candidate = source / f"{label}.usdc"
        if not candidate.is_file():
            existing_usds = sorted(source.glob("*.usdc"))
            candidate = existing_usds[0] if existing_usds else candidate
        if candidate.is_file():
            usd_file = candidate.resolve()
            out_dir = (output_dir or source).resolve()
        else:
            out_dir = (output_dir or (source.parent / f"{label}_houdini")).resolve()
            made = houdini.make_scene(
                source, out_dir, label, usd=True, houdini_version=houdini_version, cfg=cfg
            )
            usd_file = Path(made["usd_file"]).resolve()
    else:
        raise GaeaError(
            "file_not_found",
            f"Lookdev source not found: {source}",
            "pass a .usdc/.usd file or a Gaea build folder",
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    rig_usda = out_dir / "lookdev_rig.usda"
    overrides_usda = out_dir / "lookdev_overrides.usda"
    analysis_path = out_dir / ".camera_analysis.json"
    rig_meta_path = out_dir / ".rig_settings.json"

    desired_rig = {
        "usd_file": str(usd_file),
        "usd_mtime_ns": usd_file.stat().st_mtime_ns,
        "lighting": lighting,
        "sun_azimuth_deg": sun_azimuth_deg,
        "sun_elevation_deg": sun_elevation_deg,
        "exposure_mult": exposure_mult,
    }
    rig_cached = False
    if rig_usda.is_file() and analysis_path.is_file() and rig_meta_path.is_file():
        try:
            prev = json.loads(rig_meta_path.read_text(encoding="utf-8"))
            if prev == desired_rig:
                rig_cached = True
        except (OSError, ValueError):
            rig_cached = False

    if rig_cached:
        analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
        write_overrides_usda_fast(
            overrides_usda, analysis.get("material_paths") or [], lookdev_params or {}
        )
    else:
        hython = houdini.find_hython(cfg, version_prefix=houdini_version)
        spec_file = out_dir / ".lookdev_spec.json"
        out_file = out_dir / ".lookdev_result.json"
        spec = {
            "usd_file": str(usd_file),
            "output_dir": str(out_dir),
            "lighting": lighting,
            "lookdev_params": lookdev_params or {},
            "sun_azimuth_deg": sun_azimuth_deg,
            "sun_elevation_deg": sun_elevation_deg,
            "exposure_mult": exposure_mult,
        }
        try:
            spec_file.write_text(json.dumps(spec, indent=2), encoding="utf-8")
            analysis = _run_hython_rig(hython, spec_file, out_file)
            rig_meta_path.write_text(json.dumps(desired_rig, indent=2), encoding="utf-8")
        finally:
            spec_file.unlink(missing_ok=True)
            out_file.unlink(missing_ok=True)

    frames_dir = out_dir / "_lookdev_frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    for old_png in frames_dir.glob("cam_*.png"):
        old_png.unlink(missing_ok=True)

    husk = find_husk(cfg, version_prefix=houdini_version)
    renderer, render_s = _run_husk_render(
        husk,
        rig_usda,
        camera="/World/Cameras/cam_contact_sheet",
        start_frame=1,
        frame_count=4,
        samples=samples,
        panel_w=panel_size[0],
        panel_h=panel_size[1],
        output_pattern=str(frames_dir / "cam_$F4.png"),
        extra_args=extra_husk_args,
    )
    panel_paths = [frames_dir / f"cam_{i:04d}.png" for i in range(1, 5)]
    missing = [str(p) for p in panel_paths if not p.is_file()]
    if missing:
        raise GaeaError(
            "husk_missing_frames",
            f"husk exited 0 but did not write: {', '.join(missing)}",
            "check output folder permissions and Karma logs",
        )

    cam_labels = [c["label"] for c in analysis["cameras"]]
    sheet_path = out_dir / f"{label}__lookdev_{lighting}.jpg"
    footer = (
        f"{label}  |  lighting={lighting}  |  {renderer}  {samples} spp  |  "
        f"{render_s:.2f}s ({'cached rig' if rig_cached else 'rebuilt rig'})  |  "
        f"{_format_overrides(lookdev_params)}"
    )
    stitch_contact_sheet(panel_paths, cam_labels, sheet_path, footer, panel_size=panel_size)
    return {
        "sheet": str(sheet_path),
        "rig_usda": str(rig_usda),
        "overrides_usda": str(overrides_usda),
        "usd_file": str(usd_file),
        "renderer": renderer,
        "lighting": lighting,
        "samples": samples,
        "render_s": render_s,
        "rig_cached": rig_cached,
        "panels": [str(p) for p in panel_paths],
    }
