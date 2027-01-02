"""Tools ``build`` and ``jobs``: headless builds with Gaea.Swarm.exe as background jobs.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

``build`` checks the terrain (``validate(for_build=True)``), queues one or more jobs and returns at
once with their ids. Outputs go to ``SANDBOX_DIR\\<today>\\builds\\<terrain>[_rNN]\\``.
``jobs`` reads the queue, a job's state and progress (from Swarm's log), its files and its report.

Decisions: ``build region`` passes ``--region`` and asks the user first (a region
needs a 4096 terrain); ``profile`` passes ``--profile``; ``jobs estimate`` reads the records of finished
builds. There is no ``build node`` (``--node`` changes nothing) and no ``jobs clear_cache`` (every build
runs with ``--ignorecache`` and Gaea's cache folder is empty and read-only for the MCP).
"""

from __future__ import annotations

import copy
import random
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.elicitation import ElicitationResult
from mcp.server.mcpserver import Context, Elicit, MCPServer, Resolve
from pydantic import BaseModel, Field

from ..config import get_config
from ..core import builddef as bd
from ..core import features as ft
from ..core import graph as g
from ..core import manifest as build_manifest
from ..core import views
from ..core.errors import GaeaError, fix_for
from ..core.sandbox import build_dir, split_version
from ..core.serializer import write_terrain
from ..core.skeleton import asset
from ..core.swarm import (
    ACTIVE,
    Job,
    check_resolution,
    find_log,
    get_manager,
    job_progress,
    job_records,
    new_job_id,
)
from ..core.templates import get_templates
from ..core.validator import check
from ..strict import make_strict
from .common import guard, need, open_terrain, reply, size_lines, to_json, warning_lines
from .confirm import RISKY, ask, must_confirm

BuildAction = Literal["start", "variations", "sweep", "region"]
JobsAction = Literal["status", "cancel", "queue", "outputs", "report", "manifest", "estimate"]
STARTUP_S = 1.5  # Swarm's start and licence check: the part of a build that does not grow with its size
BYTES_PER_PIXEL = {  # upper bounds per exported file; EXR is exact (Gaea writes it uncompressed)
    "EXR": 4, "PNG16": 3, "PNG64": 6, "PNG8": 3, "TIFF8": 3, "TIFF16": 2, "TIFF32": 4, "UshortRaw": 2,
    "UshortRaw16": 2, "FloatRaw": 4, "FloatRaw32": 4, "JPEG": 3,
}  # fmt: skip


class ConfirmBuild(BaseModel):
    confirm: bool = Field(description="Yes, start this build")


def _regions(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return asset(doc)["Terrain"].get("Regions", {}).get("$values", [])


def _region(doc: dict[str, Any], name: str | None) -> dict[str, Any]:
    regions = _regions(doc)
    found = next((r for r in regions if r["Name"] == name), None)
    if found is None:
        raise GaeaError(
            "unknown_region",
            f"No region {name!r}" if name else "region needs the region's name",
            "known: " + (", ".join(r["Name"] for r in regions) or "none (settings add_region)"),
        )
    return found


def _region_question(file: str, region: str | None) -> str:
    path, doc = open_terrain(file, get_config())
    found = _region(doc, region)
    own = bd.resolution(doc)
    return (
        f"Build region {found['Name']!r} of {path.name}?\n"
        f"{found['Size']} px output from a {own} px terrain: a heavy build."
    )


def _big_question(
    action: str, file: str, resolution: int | None, profile: str | None, count: int, values: Any
) -> str | None:
    """The question before a build at ``CONFIRM_FROM`` px or more; None for a smaller one."""
    cfg = get_config()
    path, doc = open_terrain(file, cfg)
    own = bd.resolution(doc)
    if profile:
        wanted = asset(doc).get("BuildProfiles", {}).get(profile, {}).get("Resolution", 0)
    elif resolution is None:
        wanted = min(own, cfg.draft_resolution) if own >= 512 else cfg.draft_resolution
    else:
        wanted = resolution or own
    if not isinstance(wanted, int) or wanted < CONFIRM_FROM:
        return None
    builds = {"variations": count, "sweep": len(values or [])}.get(action, 1)
    files = sum(len(ports) for _, mark, ports in g.exports(doc) if mark.get("IsEnabled")) or 1
    size = _size(builds * files * wanted * wanted * 4)
    many = f"{builds} builds of " if builds > 1 else ""
    return (
        f"Build {many}{path.name} at {wanted} px?\n"
        f"A heavy build: it can take many minutes and write up to {size}."
    )


def confirm_build(
    action: str,
    file: str,
    region: str | None,
    resolution: int | None,
    profile: str | None,
    count: int,
    values: list[Any] | None,
    ctx: Context,
) -> Elicit[ConfirmBuild] | str | None:
    """Resolver of the ``build`` tool: a region build, or one at 8192 px or more, needs the user's yes.

    The same mechanism as ``files sandbox_clean``: the SDK asks the user, the model cannot answer.
    """
    try:
        if action == "region":
            question: str | None = _region_question(file, region)
        else:
            question = _big_question(action, file, resolution, profile, count, values)
    except Exception:  # noqa: BLE001 - the tool body runs into the same error and reports it
        return None
    return ask(question, ctx, ConfirmBuild) if question else None


MAX_BATCH = 8
NOT_CONFIRMED = "not confirmed: nothing was built"
CONFIRM_FROM = 8192  # a build at 8K or above needs the user's confirmation


def _size(count: int) -> str:
    return f"{count / 1048576:.1f} MB" if count >= 1048576 else f"{max(1, count // 1024)} KB"


def start_builds(
    action: str,
    file: str,
    resolution: int | None = None,
    seed: int | None = None,
    variables: dict[str, Any] | None = None,
    count: int = 4,
    node: int | str | None = None,
    param: str | None = None,
    variable: str | None = None,
    values: list[Any] | None = None,
    profile: str | None = None,
    region: str | None = None,
    answer: Any = None,
    confirm: bool = False,
    use_cache: bool = True,
) -> str:
    cfg = get_config()
    path, doc = open_terrain(file, cfg)
    notes = [
        i.message
        for i in check(doc, cfg, for_build=True)
        if i.code in ("unverified_param", "slider_range", "mixer_swarm")
    ]
    own = bd.resolution(doc)
    swarm_resolution: int | None  # what goes to --resolution; None = Swarm takes it from the file
    what = ""
    if action == "region":
        found = _region(doc, region)
        if resolution or profile:
            raise GaeaError(
                "bad_argument", "A region build takes no resolution or profile", "the region's size decides"
            )
        if not must_confirm(answer, _region_question(file, region), confirm):
            return NOT_CONFIRMED
        resolution, swarm_resolution = found["Size"], None
        what = f" (region {found['Name']})"
        if cfg.major >= 3:
            notes.append(
                "Gaea 3 Swarm (3.0.0.3000): headless --Region builds have an upstream Swarm bug that "
                "ignores region offsets and may skip non-terminal exports: check the picture, or build the "
                "region in Gaea"
            )
    elif profile:
        profiles = asset(doc).get("BuildProfiles", {})
        if profile not in profiles:
            raise GaeaError(
                "unknown_profile",
                f"No build profile {profile!r}",
                "known: " + (", ".join(profiles) or "none"),
            )
        if resolution:
            raise GaeaError("bad_argument", "Pass profile or resolution, not both", "the profile has one")
        resolution, swarm_resolution = profiles[profile]["Resolution"], None
        what = f" (profile {profile})"
    else:
        region = None
        if resolution is None:
            resolution = min(own, cfg.draft_resolution) if own >= 512 else cfg.draft_resolution
        elif resolution == 0:  # the file's own resolution
            resolution = own
        swarm_resolution = resolution
    check_resolution(resolution)
    assert resolution is not None
    if resolution > ft.MAX_RESOLUTION:
        raise GaeaError(
            "resolution_too_high",
            f"{resolution} px is above the {ft.MAX_RESOLUTION} px Swarm builds correctly",
            f"pass resolution={ft.MAX_RESOLUTION} or lower (more needs Hybrid, which repeats the terrain)",
        )
    definition = asset(doc)["BuildDefinition"]
    if action != "region" and not profile and bd.is_tiled(definition):
        tiles = bd.get(definition, "NumberOfTiles") or 2
        if resolution // tiles < ft.MIN_TILE:
            notes.append(
                f"tiles: {resolution // ft.MIN_TILE} per side in this build, not {tiles}: a tile has at "
                f"least {ft.MIN_TILE} px"
            )
    if resolution >= CONFIRM_FROM and action != "region":
        question = _big_question(action, file, resolution, profile, count, values)
        if not must_confirm(answer, question or f"Build {path.name} at {resolution} px", confirm):
            return NOT_CONFIRMED
    known = asset(doc)["Automation"]["Variables"]

    def check_vars(names: Any) -> None:
        missing = [n for n in names if n not in known]
        if missing:
            raise GaeaError(
                "unknown_variable",
                f"The terrain has no variable {missing[0]!r} (names are case sensitive)",
                "known: " + (", ".join(known) or "none"),
            )

    check_vars(variables or {})
    plans: list[dict[str, Any]] = []  # label, seed, variables, doc (an edited copy to build instead)
    if action in ("start", "region"):
        plans.append({"label": "", "seed": seed, "variables": dict(variables or {})})
    elif action == "variations":
        if not 2 <= count <= MAX_BATCH:
            raise GaeaError("bad_count", f"count must be 2..{MAX_BATCH}", "pass a smaller count")
        rng = random.Random(seed)
        for number in rng.sample(range(1, 65536), count):
            plans.append({"label": f"seed {number}", "seed": number, "variables": dict(variables or {})})
    else:  # sweep
        values = need(values, "values", action)
        if not 2 <= len(values) <= MAX_BATCH:
            raise GaeaError("bad_count", f"values must hold 2..{MAX_BATCH} items", "pass fewer values")
        if variable:
            check_vars([variable])
            for value in values:
                merged = {**(variables or {}), variable: value}
                plans.append({"label": f"{variable}={value}", "seed": seed, "variables": merged})
        else:
            target = g.find_node(doc, need(node, "node (or variable)", action))
            template = g.lookup_template(get_templates(), g.node_kind(target))
            name = need(param, "param", action)
            for value in values:
                edited = copy.deepcopy(doc)
                more = g.set_params(g.get_node(edited, target["Id"]), template, {name: value})
                notes += more
                for issue in check(edited, cfg, for_build=True):
                    if issue.code == "slider_range" and issue.message not in notes:
                        notes.append(issue.message)
                label = f"{target['Name']}.{name}={views.show(value)}"
                plans.append(
                    {"label": label, "seed": seed, "variables": dict(variables or {}), "doc": edited}
                )

    manager = get_manager()
    jobs: list[Job] = []
    for plan in plans:
        folder = build_dir(path, cfg)
        terrain = path
        if "doc" in plan:  # the swept copy lives in its build folder; the source file is not changed
            terrain = write_terrain(plan["doc"], folder / path.name, cfg=cfg)
        job = Job(
            id=new_job_id(),
            terrain=str(terrain),
            buildpath=str(folder),
            resolution=swarm_resolution,
            seed=plan["seed"],
            variables=plan["variables"],
            profile=profile,
            region=region if action == "region" else None,
            use_cache=use_cache,
            label=plan["label"] or what.strip(" ()"),
            timeout_s=cfg.build_timeout_s,
        )
        jobs.append(manager.submit(job))
    if len(jobs) == 1:
        job = jobs[0]
        lines = [
            f"job {job.id}: {job.state}, {path.name} at {resolution} px{what}",
            f"outputs: {job.buildpath}",
            f"next: jobs status job={job.id}",
        ]
    else:
        lines = [f"{len(jobs)} jobs queued, {path.name} at {resolution} px{what} (one runs at a time):"]
        lines += [f"{job.id}: {job.label} -> {Path(job.buildpath).name}" for job in jobs]
        lines.append("next: jobs queue")
    return reply([*lines, *warning_lines(notes), *size_lines(cfg)])


def _progress(job: Job) -> dict[str, Any]:
    found = find_log(get_config(), job)
    if not found:
        return {}
    try:
        return job_progress(job, found)
    except OSError:
        return {}


def failure_code(job: Job) -> str | None:
    """The error code of a build that did not end well (D1, D5, D6, D9 of the error table), else None."""
    if job.state == "timeout":
        return "build_timeout"
    if job.state != "failed":
        return None
    if job.crash_log or job.exit_code not in (0, None):
        return "swarm_crashed"
    return "build_failed" if job.failure_lines else "no_outputs"


KNOWN_FAILURES = (  # Swarm 2.3.0.1 log text -> what makes it fail
    ("Reseed failed", "the node in front of the Reseed has no Seed: put Reseed after a node with one"),
    ("Index was outside the bounds", "Equalize got a flat input: feed it a height field that varies"),
)


def _failure(job: Job) -> list[str]:
    code = failure_code(job)
    if not code:
        return []
    text = " ".join(job.failure_lines)
    known = next((fix for mark, fix in KNOWN_FAILURES if mark in text), None)
    return [f"code: {code} | fix: {known or fix_for(code)}"]


def _job_line(job: Job) -> str:
    what = f"{Path(job.terrain).name}" + (f" @{job.resolution}" if job.resolution else "")
    label = f" [{job.label}]" if job.label else ""
    tail = job.message if job.state not in ACTIVE else ""
    return f"{job.id} {job.state} {job.seconds:g}s | {what}{label}" + (f" | {tail}" if tail else "")


def estimate(file: str | None, resolution: int | None, detail: bool) -> str:
    """Time and disk space of a build, from the records of finished builds (``.job.json``).

    Swarm has no estimate of its own. The time of a finished build is taken as a fixed start-up part
    plus a part that grows with the pixel count; builds of the same terrain count first.
    """
    cfg = get_config()
    path, doc = open_terrain(need(file, "file", "estimate"), cfg)
    own = bd.resolution(doc)
    resolution = resolution or own
    check_resolution(resolution)
    base = split_version(path.stem)[0]
    rates: dict[bool, list[float]] = {True: [], False: []}  # seconds per pixel beyond the start-up part
    for record in job_records(cfg):
        size, begun, ended = record.get("resolution"), record.get("started"), record.get("finished")
        if record.get("state") != "done" or not size or not begun or not ended or record.get("region"):
            continue
        same = split_version(Path(str(record.get("terrain"))).stem)[0] == base
        rates[same].append(max(ended - begun - STARTUP_S, 0.05) / (size * size))
    used = rates[True] or rates[False]
    seconds = None
    if used:
        used.sort()
        seconds = STARTUP_S + used[len(used) // 2] * resolution * resolution
    marks = g.exports(doc)
    files = sum(len(ports) for _, _, ports in marks)
    size_bytes = sum(
        len(ports) * resolution * resolution * BYTES_PER_PIXEL.get(str(save.get("Format")), 4)
        for _, save, ports in marks
    )
    source = f"{len(used)} builds of " + ("this terrain" if rates[True] else "other terrains")
    if detail:
        return to_json(
            {"file": str(path), "resolution": resolution, "seconds": seconds, "from_builds": len(used),
             "same_terrain": bool(rates[True]), "files": files, "max_bytes": size_bytes}
        )  # fmt: skip
    lines = [
        f"{path.name} at {resolution} px: "
        + (f"about {seconds:.0f} s (from {source}; rough)" if seconds else "no finished build to go by")
    ]
    if not rates[True]:
        lines.append("better: build it once at 512 (build start resolution=512), then ask again")
    lines.append(f"{files} files, at most {_size(size_bytes)}")
    if resolution >= CONFIRM_FROM:
        lines.append(f"a {resolution} px build needs the user's confirmation")
    return reply(lines)


def read_jobs(
    action: str,
    job: str | None = None,
    detail: bool = False,
    file: str | None = None,
    resolution: int | None = None,
) -> str:
    if action == "estimate":
        return estimate(file, resolution, detail)
    manager = get_manager()
    if action == "queue":
        jobs = manager.all()
        if detail:
            return to_json([j.as_dict() for j in jobs])
        if not jobs:
            return "0 jobs in this session. Finished jobs of earlier sessions: jobs status job=<id>."
        active = sum(1 for j in jobs if j.state in ACTIVE)
        rows = [_job_line(j) for j in jobs[-13:]]
        return reply([f"{len(jobs)} jobs, {active} queued or running (newest last):", *rows])
    if job is None:
        jobs = manager.all()
        if not jobs:
            raise GaeaError("missing_argument", f"{action} needs job", "pass job (the id build returned)")
        found = jobs[-1]
    else:
        found = manager.get(job)
    if action == "cancel":
        before = found.state
        manager.cancel(found.id)
        if before not in ACTIVE:
            return f"{found.id} had already ended: {before}"
        manager.wait(found, 4)
        return f"{found.id} cancelled (was {before}); files written so far stay in {found.buildpath}"
    if action == "status":
        if detail:
            return to_json({**found.as_dict(), "progress": _progress(found)})
        lines = [_job_line(found)]
        if found.state == "queued":
            lines.append(f"{manager.position(found)} jobs ahead of it")
        elif found.state == "running":
            progress = _progress(found)
            if progress:
                built, exported = len(progress["nodes_built"]), len(progress["exports"])
                lines.append(
                    f"{built} nodes built, {exported} files exported | last: {progress['last'][:120]}"
                )
        else:
            names = [Path(p).name for p in found.outputs]
            if names:
                lines.append(f"{len(names)} files: " + ", ".join(names)[:300])
            lines.append(f"folder: {found.buildpath}")
            lines += [f"log: {line[:200]}" for line in found.failure_lines[:3]]
            if found.crash_log:
                lines.append(f"crash log: {found.crash_log}")
            lines += _failure(found)
            if found.ok:
                measured = build_manifest.deformation_line(
                    build_manifest.wait_manifest(Path(found.buildpath), found.finished)
                )
                lines += [measured] if measured else []
                lines.append(f"next: preview sheet job={found.id}")
        return reply(lines)
    if action == "outputs":
        files = [Path(p) for p in found.outputs]
        manifest_path = Path(found.buildpath) / build_manifest.MANIFEST_FILE
        if detail:
            return to_json(
                {
                    "job": found.id,
                    "folder": found.buildpath,
                    "files": [str(p) for p in files if p.is_file()],
                    "manifest": str(manifest_path) if manifest_path.is_file() else None,
                }
            )
        if found.state in ACTIVE:
            return f"{found.id} is {found.state}: no outputs yet"
        rows = [f"{p.name} ({_size(p.stat().st_size)})" for p in files if p.is_file()]
        extra = [f"manifest: {manifest_path}"] if manifest_path.is_file() else []
        return reply([f"{len(rows)} files in {found.buildpath}:", *rows, *extra])
    if action == "manifest":
        if found.state in ACTIVE:
            return f"{found.id} is {found.state}: manifest is written when the build ends"
        folder = Path(found.buildpath)
        data = build_manifest.read_manifest(folder)
        if data is None:
            data = build_manifest.build_manifest(found, get_config(), _progress(found))
        if detail:
            return to_json(data)
        sc = data["scale"]
        el = data["elevation"]
        t_hash = (data["terrain"]["sha256"] or "unknown")[:12]
        lines = [
            f"manifest {found.id} ({data['job']['state']}, {data['job']['resolution_px']} px): "
            f"{folder / build_manifest.MANIFEST_FILE}",
            f"terrain: {Path(data['terrain']['path']).name} sha256={t_hash}",
            f"scale: width={sc['width_m']} m, relief={sc['relief_m']} m, ratio={sc['ratio']} ({sc['units']})",
            f"elevation: base={el['base_altitude_m']} m, max={el['max_altitude_m']} m, "
            f"source_relief={el['source_relief_m']} m, erosion={el['has_erosion_or_modifiers']}",
            f"inputs: {len(data['inputs'])}, outputs: {len(data['outputs'])}",
        ]
        measured = build_manifest.deformation_line(data)
        lines += [measured] if measured else []
        for out in data["outputs"][:6]:
            src = f"{out['node_id']} {out['node_name']}.{out['port']}" if out["node_id"] else "unmapped"
            dims = f"{out.get('width_px')}x{out.get('height_px')}" if out.get("width_px") else "?"
            lines.append(f"output: {out['file']} ({dims} {out.get('mode', '?')}) <- {src}")
        if data["unknown_fields"]:
            lines.append("unknown: " + ", ".join(data["unknown_fields"][:6]))
        return reply(lines)
    progress = _progress(found)  # report
    if detail:
        return to_json({**found.as_dict(), "report": progress})
    lines = [_job_line(found)]
    if not progress:
        lines.append("no Swarm log was found for this job")
    else:
        lines.append(
            f"{len(progress['nodes_built'])} nodes built: " + ", ".join(progress["nodes_built"])[:300]
        )
        slow = sorted(progress["exports"], key=lambda e: -e.get("ms", 0))[:6]
        report = progress.get("swarm", {})
        if "duration_ms" in report:
            lines.append(f"Swarm duration: {report['duration_ms']:g} ms")
        for entry in slow:
            node_id = entry["node"]
            source = f"{node_id} " if node_id is not None else ""
            timing = f", export {entry['ms']} ms" if "ms" in entry else ""
            if (ms := report.get("node_ms", {}).get(str(node_id))) is not None:
                timing += f", node build {ms:g} ms"
            status = "missing" if entry.get("written") is False else "export"
            lines.append(f"{status} {entry['file']} (node {source}{entry['name']}{timing})")
        lines += [f"warning: {w[:200]}" for w in progress["warnings"][:3]]
        lines += [f"error: {e[:200]}" for e in progress["errors"][:3]]
    if found.crash_log:
        try:
            tail = Path(found.crash_log).read_text(encoding="utf-8-sig", errors="replace").splitlines()[-3:]
        except OSError:
            tail = []
        lines += [f"crash log {Path(found.crash_log).name}:", *(t[:200] for t in tail)]
    if found.log_file:
        lines.append(f"log: {found.log_file}")
    return reply(lines)


def register(mcp: MCPServer) -> None:
    """Register the ``build`` and ``jobs`` tools on ``mcp``."""

    @mcp.tool(name="build", structured_output=False)
    def build(
        action: Annotated[BuildAction, Field(description="start | variations | sweep | region")],
        file: Annotated[
            str, Field(max_length=260, description="terrain name (alpine or alpine_v003) or path")
        ],
        resolution: Annotated[
            int | None,
            Field(
                ge=0,
                le=16384,
                description="512, 1024, 2048 …; default: draft (1024); 0 = the file's own",
            ),
        ] = None,
        seed: Annotated[int | None, Field(ge=0, le=2147483647, description="mutation seed")] = None,
        variables: Annotated[
            dict[str, Any] | None, Field(description="variable name -> value for this build")
        ] = None,
        count: Annotated[int, Field(ge=2, le=8, description="variations: number of seeds")] = 4,
        node: Annotated[int | str | None, Field(description="sweep: node id or name")] = None,
        param: Annotated[str | None, Field(max_length=80, description="sweep: parameter of node")] = None,
        variable: Annotated[
            str | None, Field(max_length=80, description="sweep: a variable instead of node+param")
        ] = None,
        values: Annotated[
            list[Any] | None, Field(max_length=8, description="sweep: 2-8 values to build")
        ] = None,
        profile: Annotated[
            str | None, Field(max_length=60, description="build profile to use (not with resolution)")
        ] = None,
        region: Annotated[
            str | None, Field(max_length=60, description="region: its name (the user is asked first)")
        ] = None,
        use_cache: Annotated[
            bool,
            Field(description="reuse verified GUI Cache/Bakes when available (false forces --IgnoreCache)"),
        ] = True,
        confirm: Annotated[bool, Field(description="8192 px or more, region. " + RISKY)] = False,
        confirmed: Annotated[ElicitationResult[Any], Resolve(confirm_build)] = None,  # type: ignore[assignment]
    ) -> str:
        """Build with Swarm as a background job: start, variations, sweep, region. Risky: ask the user before passing confirm=true."""  # noqa: E501
        # 8192 px and more, and every region build: the user is asked first (confirm_build).
        return guard(
            "build",
            action,
            lambda: start_builds(
                action,
                file,
                resolution,
                seed,
                variables,
                count,
                node,
                param,
                variable,
                values,
                profile,
                region,
                confirmed,
                confirm,
                use_cache,
            ),  # fmt: skip
        )

    make_strict(mcp, "build")

    @mcp.tool(name="jobs", structured_output=False)
    def jobs(
        action: Annotated[
            JobsAction, Field(description="status | cancel | queue | outputs | report | manifest | estimate")
        ],
        job: Annotated[
            str | None, Field(max_length=20, description="job id; default: the newest job")
        ] = None,
        detail: Annotated[bool, Field(description="JSON result")] = False,
        file: Annotated[
            str | None, Field(max_length=260, description="estimate: terrain name or path")
        ] = None,
        resolution: Annotated[
            int | None,
            Field(ge=512, le=16384, description="estimate: default the file's own"),
        ] = None,
    ) -> str:
        """Build jobs: status, cancel, queue, outputs (files), report (node log), estimate (time, size)."""
        return guard("jobs", action, lambda: read_jobs(action, job, detail, file, resolution))

    make_strict(mcp, "jobs")
