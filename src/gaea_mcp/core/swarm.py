"""Run ``Gaea.Swarm.exe`` builds as background jobs.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Launch method: Swarm dies with ``System.IO.IOException: The handle is
invalid`` when its stdout is redirected, and builds fine when it owns a console. So it is started with
its own hidden console and NO redirected handles (passing any of stdin/stdout/stderr would hand it this
process's handles). Nothing of Swarm's output can reach this process's stdout. Progress and errors are
read from the log file Swarm writes to ``<Gaea>\\Data\\Logs\\<time>-SWARM.txt``.

Facts from test builds:
- ``--resolution`` below 512 is ignored without a message; only powers of two from 512 up are passed.
- ``-v name=value`` sets a variable. The help text's ``-v name:value`` makes Swarm exit 0 at once with
  no output and no log, so **exit 0 without output files is a failed build**.
- ``--vars <file.json>`` takes one JSON object ``{"name": value}`` (a list is refused); a ``.txt`` file
  takes ``name=value`` lines. ``--seed <n>`` changes the result (mutation seed).
- No ``report.json`` is written; the log has the per-node steps and the export times.

Gaea 3 (3.0.0.3000, Professional), from test builds:
- ``--BuildPath`` is accepted but ignored: files go to the terrain's own
  ``BuildDefinition.Output.Destination`` (default ``<Builds>\\[Filename]\\[+++]``). So a Gaea 3
  build runs on a copy of the terrain (``.build.terrain`` in the build folder) whose ``Destination``
  is the build folder.
- ``--Report`` exits 3 with "Advanced Swarm operations require Gaea Enterprise"; it is not used. Every
  build writes ``report.txt`` into the build folder (``Result: Success``, per-node times,
  ``Node failure events: <n>``), which is read instead.
- Swarm no longer dies with a redirected stdout; its console output (``Building <node>...``,
  ``Exporting <node> - <file>...``) is written to ``swarm.txt`` in the build folder.
- Exit 3: a licence-restricted operation.

Jobs run on worker threads (``MAX_CONCURRENT_BUILDS`` at a time), so a tool call returns at once. A
finished job leaves ``.job.json`` in its build folder, so it can still be read after a restart.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import psutil

from ..config import Config, get_config, swarm_args
from . import builddef as bd
from .errors import GaeaError
from .power import awake_time, keep_awake

log = logging.getLogger("gaea_mcp.swarm")

MIN_RESOLUTION = 512
FAILURE_MARKS = ("failed to load", "build failed", "unhandled exception", " err ", " ftl ")
JOB_FILE = ".job.json"
VARS_FILE = "vars.json"
BUILD_COPY = ".build.terrain"  # Gaea 3: the terrain copy that points Swarm at the build folder
BUILD_ARTIFACTS_DIR = ".buildartifacts"  # Gaea 3: intermediate .graw bucket cache inside build folder
BAKE_RUN_DIR = "_bake_run"  # Gaea 3: temporary stem-preserving staging folder when reusing GUI bakes
CONSOLE_FILE = "swarm.txt"  # Gaea 3: Swarm's console output
REPORT_FILE = "report.txt"  # Gaea 3: written by Swarm itself
MANIFEST_FILE = "build_manifest.json"  # reproducible build metadata
SIDE_FILES = (JOB_FILE, VARS_FILE, CONSOLE_FILE, REPORT_FILE, MANIFEST_FILE)  # not build outputs
G3_BUILDING = re.compile(r"^Building (.+?)\.\.\.$")
G3_EXPORTING = re.compile(r"^Exporting (.+?) - (.+?)\.\.\.$")
ACTIVE = ("queued", "running")
STEP = re.compile(r"^\[(\d\d:\d\d:\d\d)\] (\w+) (?:\[(\d+)\] (.*?) - )?(.*)$")
POLL_S = 0.2


@dataclass
class SwarmResult:
    exit_code: int | None
    seconds: float
    outputs: list[Path] = field(default_factory=list)
    log_file: Path | None = None
    failure_lines: list[str] = field(default_factory=list)
    crash_log: Path | None = None
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return (
            self.exit_code == 0
            and not self.timed_out
            and not self.failure_lines
            and not self.crash_log
            and bool(self.outputs)
        )


@dataclass
class Job:
    id: str
    terrain: str
    buildpath: str
    resolution: int | None = None
    seed: int | None = None
    variables: dict[str, Any] = field(default_factory=dict)
    profile: str | None = None
    region: str | None = None
    use_cache: bool = True
    label: str = ""  # what this build is, e.g. "seed 7" or "Duration=12"
    timeout_s: float = 1200.0
    state: str = "queued"  # queued | running | done | failed | cancelled | timeout
    created: float = 0.0
    started: float | None = None
    finished: float | None = None
    slept_s: float = 0.0  # time the PC slept during the build: not counted in the limit
    exit_code: int | None = None
    pid: int | None = None
    outputs: list[str] = field(default_factory=list)
    log_file: str | None = None
    crash_log: str | None = None
    failure_lines: list[str] = field(default_factory=list)
    message: str = ""
    cancel: bool = field(default=False, repr=False)

    @property
    def seconds(self) -> float:
        if self.started is None:
            return 0.0
        return round((self.finished or time.time()) - self.started, 1)

    @property
    def ok(self) -> bool:
        return self.state == "done"

    def result(self) -> SwarmResult:
        return SwarmResult(
            exit_code=self.exit_code,
            seconds=self.seconds,
            outputs=[Path(p) for p in self.outputs],
            log_file=Path(self.log_file) if self.log_file else None,
            failure_lines=list(self.failure_lines),
            crash_log=Path(self.crash_log) if self.crash_log else None,
            timed_out=self.state == "timeout",
        )

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("cancel")
        data["seconds"] = self.seconds
        return data


def check_resolution(resolution: int | None) -> None:
    if resolution is not None and (resolution < MIN_RESOLUTION or resolution & (resolution - 1)):
        raise GaeaError(
            "bad_resolution",
            f"Swarm ignores --resolution {resolution} and builds at the file's own resolution",
            f"use a power of two from {MIN_RESOLUTION} up",
        )


def swarm_command(
    cfg: Config,
    terrain: Path,
    buildpath: Path,
    resolution: int | None = None,
    seed: int | None = None,
    vars_file: Path | None = None,
    profile: str | None = None,
    region: str | None = None,
    ignore_cache: bool = True,
) -> list[str]:
    """The argument list for one build (long names with a double dash).

    Gaea 3 ignores ``--BuildPath`` (see the module docstring), so it is left out there: ``terrain`` is
    then the build copy whose ``Destination`` is the build folder. ``--Silent`` is left out too, so the
    console output can be kept. ``--IgnoreCache`` is omitted only when verified GUI bakes are staged.
    """
    names = swarm_args(cfg)
    g3 = cfg.major >= 3
    args = [str(cfg.swarm_exe), names["filename"], str(terrain)]
    if not g3:
        args.append(names["silent"])
    if resolution is not None:
        args += [names["resolution"], str(resolution)]
    if not g3:
        args += [names["buildpath"], str(buildpath)]
    if ignore_cache:
        args.append(names["ignorecache"])
    if seed is not None:
        args += [names["seed"], str(int(seed))]
    if vars_file is not None:
        args += [names["vars_file"], str(vars_file)]
    if profile:
        args += [names["profile"], profile]
    if region:
        args += [names["region"], region]
    return args


def stage_baked_copy(
    terrain: Path,
    buildpath: Path,
    bake_dir: Path,
    region: str | None = None,
    resolution: int | None = None,
) -> Path:
    """Stage a stem-preserving terrain copy with hardlinked GUI ``Cache/Bakes/<stem>_<Id>`` files."""
    run_dir = buildpath / BAKE_RUN_DIR
    if run_dir.exists():
        shutil.rmtree(run_dir, ignore_errors=True)
    staged_bakes = run_dir / "Cache" / "Bakes" / bake_dir.name
    staged_bakes.mkdir(parents=True, exist_ok=True)
    for src_file in bake_dir.iterdir():
        if not src_file.is_file() or _is_link(src_file):
            continue
        dst_file = staged_bakes / src_file.name
        try:
            os.link(src_file, dst_file)
        except OSError:
            shutil.copy2(src_file, dst_file)
    temp_copy = build_copy(terrain, buildpath, region=region, resolution=resolution)
    staged_terrain = run_dir / terrain.name
    os.replace(temp_copy, staged_terrain)
    return staged_terrain


def build_copy(
    terrain: Path,
    buildpath: Path,
    region: str | None = None,
    resolution: int | None = None,
) -> Path:
    """Gaea 3: copy ``terrain`` into ``buildpath`` with ``Destination`` (and tiled/region scope) set."""
    from . import features as ft
    from .serializer import dumps, read_terrain

    doc = read_terrain(terrain)
    asset_obj = doc["Assets"]["$values"][0]
    build = asset_obj["BuildDefinition"]
    bd.put(build, Destination=str(buildpath))
    if bd.nested(build) and bd.get(build, "Type") == "Hybrid":
        bd.put(build, Type="Standard")  # Hybrid buckets each hold the whole terrain (features.set_tiled)
    if bd.is_tiled(build):
        if bd.get(build, "PreserveTiledCache") is None:
            bd.put(build, PreserveTiledCache=False)
        if resolution is not None:
            ft.set_resolution(doc, resolution)
    if region and bd.nested(build):
        regions = asset_obj["Terrain"].get("Regions", {}).get("$values", [])
        found = next((r for r in regions if r.get("Name") == region), None)
        if found is not None:
            build.setdefault("Mode", {})["Type"] = "Region"
            scope = build.setdefault("Scope", {})
            scope["Portion"] = found
            if "ProportionatePosition" in found:
                scope["Position"] = copy.deepcopy(found["ProportionatePosition"])
            else:
                scope.pop("Position", None)
            size = int(found["Size"])
            bd.put(build, Resolution=size, BucketResolution=size)
    buildpath.mkdir(parents=True, exist_ok=True)
    target = buildpath / BUILD_COPY
    target.write_text(dumps(doc), encoding="utf-8", newline="")
    return target


def _milliseconds(text: str) -> float | None:
    match = re.fullmatch(r"(\d+):(\d{2}):(\d{2}(?:[.,]\d+)?)", text)
    if not match:
        return None
    h, m, s = match.groups()
    return round((int(h) * 3600 + int(m) * 60 + float(s.replace(",", "."))) * 1000, 3)


def read_report(buildpath: Path) -> dict[str, Any]:
    """Gaea 3's ``report.txt``: ``{"result": "Success", "node_failures": 0, "exports": 6, "nodes": {}}``."""
    text = _read(buildpath / REPORT_FILE)
    out: dict[str, Any] = {"nodes": {}}
    for line in text.splitlines():
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if key == "Result":
            out["result"] = value
        elif key == "Node failure events" and value.isdigit():
            out["node_failures"] = int(value)
        elif key == "Export completion events" and value.isdigit():
            out["exports"] = int(value)
        elif key == "Duration" and (ms := _milliseconds(value)) is not None:
            out["duration_ms"] = ms
        elif key.isdigit() and " - " in value:
            name, _, elapsed = value.rpartition(" - ")
            out["nodes"][key] = name
            if (ms := _milliseconds(elapsed)) is not None:
                out.setdefault("node_ms", {})[key] = ms
    return out


def kill_tree(pid: int) -> None:
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    procs = parent.children(recursive=True) + [parent]
    for proc in procs:
        try:
            proc.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(procs, timeout=5)


def _new_logs(folder: Path, pattern: str, since: float) -> list[Path]:
    try:
        found = [p for p in folder.glob(pattern) if p.stat().st_mtime >= since - 1]
    except OSError:
        return []
    return sorted(found, key=lambda p: p.stat().st_mtime)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""


def find_log(cfg: Config, job: Job) -> Path | None:
    """The SWARM log of a job: the newest log since its start that names its terrain file."""
    if job.log_file:
        return Path(job.log_file)
    if job.started is None:
        return None
    if cfg.major >= 3:
        console = Path(job.buildpath) / CONSOLE_FILE
        return console if console.is_file() else None
    for path in reversed(_new_logs(cfg.gaea_path / "Data" / "Logs", "*-SWARM.txt", job.started)):
        if f"Opening {job.terrain}" in _read(path):
            return path
    return None


def parse_log(text: str) -> dict[str, Any]:
    """Steps of a build from Swarm's log: nodes built, exports with their time, warnings, errors.

    Reads Gaea 2's log (``[hh:mm:ss] INF [id] Name - Build Finished``) and Gaea 3's console output
    (``Building Name...``, ``Exporting Name - file...``, no node ids).
    """
    if any(
        G3_BUILDING.match(line.strip()) or line.strip().startswith("Gaea Build Swarm 3")
        for line in text.splitlines()
    ):
        return _parse_console(text)
    nodes: dict[str, str] = {}
    exports: list[dict[str, Any]] = []
    warnings: list[str] = []
    errors: list[str] = []
    last = ""
    for line in text.splitlines():
        match = STEP.match(line.strip())
        if not match:
            continue
        _, level, node_id, name, rest = match.groups()
        last = line.strip()[11:]
        if level == "WRN" and "Skipped library" not in rest:
            warnings.append(rest)
        if level in ("ERR", "FTL"):
            errors.append(rest)
        if not node_id:
            continue
        if rest.startswith("Build Finished"):
            nodes[node_id] = name
        elif rest.startswith("Export Started"):
            exports.append({"node": int(node_id), "name": name, "file": Path(rest[15:].strip()).name})
        elif rest.startswith("Export Finished") and exports:
            exports[-1]["ms"] = int(rest.rsplit("-", 1)[-1].strip() or 0)
    return {
        "nodes_built": [f"{k} {v}" for k, v in nodes.items()],
        "exports": exports,
        "warnings": warnings,
        "errors": errors,
        "last": last,
    }


def _parse_console(text: str) -> dict[str, Any]:
    built: list[str] = []
    exports: list[dict[str, Any]] = []
    errors: list[str] = []
    last = ""
    warnings: list[str] = []
    header_seen = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        last = line
        if match := G3_BUILDING.match(line):
            if line == "Building terrain..." and not header_seen and not built:
                header_seen = True
                continue
            built.append(match.group(1))
        elif match := G3_EXPORTING.match(line):
            exports.append({"node": None, "name": match.group(1), "file": match.group(2)})
        elif line.lower().startswith("warning:"):
            warnings.append(line)
        elif (
            line.lower().startswith("error:")
            or any(mark in line.lower() for mark in FAILURE_MARKS)
            or re.match(r"^(?:[\w.]+\.)?\w*Exception:", line)
        ):
            errors.append(line)
    return {"nodes_built": built, "exports": exports, "warnings": warnings, "errors": errors, "last": last}


def job_progress(job: Job, path: Path) -> dict[str, Any]:
    """Use the job's own report for completed nodes. Console export lines are only announcements."""
    progress = parse_log(_read(path))
    if path.name != CONSOLE_FILE or job.state in ACTIVE:
        return progress
    report = read_report(Path(job.buildpath))
    progress["swarm"] = report
    nodes = report["nodes"]
    if nodes:
        progress["nodes_built"] = [f"{i} {name}" for i, name in nodes.items()]
    outputs = {Path(p).name.casefold() for p in job.outputs if Path(p).is_file()}
    for entry in progress["exports"]:
        # A custom node label can itself contain " - ". Reconcile against the full report name.
        raw = f"{entry['name']} - {entry['file']}"
        candidates = {name for name in nodes.values() if raw.startswith(name + " - ")}
        if candidates:
            exact = [name for name in candidates if raw[len(name) + 3 :].casefold() in outputs]
            label = exact[0] if len(exact) == 1 else max(candidates, key=len)
            entry.update(name=label, file=raw[len(label) + 3 :])
        ids = [i for i, name in nodes.items() if name == entry["name"]]
        if len(ids) == 1:
            entry["node"] = int(ids[0])
        entry["written"] = Path(entry["file"]).name.casefold() in outputs
        if not entry["written"]:
            progress["warnings"].append(f"Announced export missing on disk: {entry['file']}")
    return progress


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def clean_build_artifacts(buildpath: Path, preserve: bool = False) -> int:
    """Remove Gaea 3's ``.BuildArtifacts`` bucket cache after Swarm exits unless ``preserve`` is True.

    Swarm 3.0.0.3000 prints ``Cleaning tiled cache...`` with ``PreserveTiledCache: false``, yet leaves
    hundreds of GB of ``.graw`` bucket files behind on disk (e.g. 243 GB on a 32K 4x4 build).
    Refuses symlinks, junctions, and any path escaping ``buildpath``. Returns bytes freed.
    """
    if preserve or not buildpath.is_dir() or _is_link(buildpath):
        return 0
    root = buildpath.resolve()
    freed = 0
    try:
        children = list(buildpath.iterdir())
    except OSError:
        return 0
    for child in children:
        if child.name.lower() != BUILD_ARTIFACTS_DIR or not child.is_dir() or _is_link(child):
            continue
        try:
            resolved = child.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(root) or resolved == root:
            continue
        has_link = False
        size = 0
        for sub_root, sub_dirs, sub_files in os.walk(child, followlinks=False):
            for entry in (*sub_dirs, *sub_files):
                if _is_link(Path(sub_root) / entry):
                    has_link = True
                    break
            if has_link:
                break
            for fname in sub_files:
                try:
                    size += (Path(sub_root) / fname).stat().st_size
                except OSError:
                    continue
        if has_link:
            log.warning("refused to clean %s: contains a symlink or junction", child)
            continue
        try:
            shutil.rmtree(child)
            freed += size
            log.info("cleaned %s (%d bytes freed)", child, size)
        except OSError as exc:
            log.warning("failed to clean %s: %s", child, exc)
    return freed


def list_outputs(buildpath: Path, since: float = 0.0) -> list[Path]:
    """Files a build wrote into its folder (any depth), without side files or .BuildArtifacts."""
    skip_dirs = {BUILD_ARTIFACTS_DIR, BAKE_RUN_DIR.lower()}
    try:
        found = [
            p
            for p in buildpath.rglob("*")
            if p.is_file()
            and p.name not in SIDE_FILES
            and not any(part.lower() in skip_dirs for part in p.relative_to(buildpath).parts)
        ]
    except OSError:
        return []
    return sorted(p for p in found if p.suffix.lower() != ".terrain" and p.stat().st_mtime >= since - 1)


class JobManager:
    """A queue of Swarm builds worked off by ``max_concurrent_builds`` threads."""

    def __init__(self, cfg: Config | None = None) -> None:
        self.cfg = cfg or get_config()
        self.jobs: dict[str, Job] = {}
        self._queue: queue.Queue[Job] = queue.Queue()
        self._lock = threading.Lock()
        self._workers: list[threading.Thread] = []

    # -- public --------------------------------------------------------------------------------
    def submit(self, job: Job) -> Job:
        cfg = self.cfg
        terrain, buildpath = Path(job.terrain).resolve(), Path(job.buildpath).resolve()
        if not cfg.swarm_exe.is_file():
            raise GaeaError("swarm_missing", f"{cfg.swarm_exe} not found", "run gaea doctor")
        if not terrain.is_file():
            raise GaeaError("terrain_missing", f"{terrain} not found", "check the path")
        if cfg.is_protected(buildpath):
            raise GaeaError("path_read_only", f"{buildpath} is a read-only folder", "build into the sandbox")
        check_resolution(job.resolution)
        job.terrain, job.buildpath = str(terrain), str(buildpath)
        job.created = time.time()
        job.state = "queued"
        with self._lock:
            self.jobs[job.id] = job
            self._queue.put(job)
            self._workers = [w for w in self._workers if w.is_alive()]
            while len(self._workers) < max(1, cfg.max_concurrent_builds):
                worker = threading.Thread(target=self._work, name="gaea-swarm", daemon=True)
                worker.start()
                self._workers.append(worker)
        return job

    def cancel(self, job_id: str) -> Job:
        job = self.get(job_id)
        if job.state not in ACTIVE:
            return job
        job.cancel = True
        if job.state == "queued":
            job.state, job.finished, job.message = "cancelled", time.time(), "cancelled before it started"
        elif job.pid:
            kill_tree(job.pid)
        return job

    def get(self, job_id: str) -> Job:
        job = self.jobs.get(job_id) or load_job(job_id, self.cfg)
        if job is None:
            known = ", ".join(list(self.jobs)[-8:]) or "none in this session"
            raise GaeaError(
                "unknown_job", f"No build job {job_id!r}", f"jobs queue lists them; recent: {known}"
            )
        return job

    def all(self) -> list[Job]:
        return sorted(self.jobs.values(), key=lambda j: j.created)

    def wait(self, job: Job, timeout_s: float | None = None) -> Job:
        """Block until the job has ended (tests and the blocking ``run_build``)."""
        end = awake_time() + (timeout_s or job.timeout_s + 30)
        while job.state in ACTIVE and awake_time() < end:
            time.sleep(POLL_S / 2)
        return job

    def position(self, job: Job) -> int:
        """How many queued jobs are ahead of this one."""
        return sum(1 for j in self.jobs.values() if j.state == "queued" and j.created < job.created)

    # -- worker --------------------------------------------------------------------------------
    def _work(self) -> None:
        while True:
            try:
                job = self._queue.get(timeout=5)
            except queue.Empty:
                with self._lock:
                    if self._queue.empty():
                        self._workers = [w for w in self._workers if w is not threading.current_thread()]
                        return
                continue
            if job.state != "queued":
                continue
            try:
                with keep_awake(self.cfg.keep_awake):
                    self._run(job)
            except Exception as exc:  # noqa: BLE001 - a job must always end in a final state
                log.exception("swarm job %s crashed", job.id)
                job.state, job.message, job.finished = "failed", f"internal error: {exc!r}", time.time()
            _save_job(job)
            _save_manifest(job, self.cfg)

    def _run(self, job: Job) -> None:
        cfg = self.cfg
        buildpath = Path(job.buildpath)
        buildpath.mkdir(parents=True, exist_ok=True)
        vars_file = None
        if job.variables:
            vars_file = buildpath / VARS_FILE
            vars_file.write_text(json.dumps(job.variables), encoding="utf-8")
        g3 = cfg.major >= 3
        cli_resolution = job.resolution
        preserve_tiled_cache = False
        ignore_cache = True
        if g3:
            from . import bake
            from .serializer import read_terrain

            src_path = Path(job.terrain)
            src_doc = read_terrain(src_path)
            src_build = bd.definition(src_doc)
            src_tiled = bd.is_tiled(src_build)
            preserve_tiled_cache = bool(bd.get(src_build, "PreserveTiledCache"))
            # Skip GUI bake cache when seed or variable overrides are set (they change upstream nodes).
            can_reuse = job.use_cache and job.seed is None and not job.variables
            bake_dir = bake.valid_bake_dir(src_doc, src_path) if can_reuse else None
            if bake_dir is not None:
                terrain = stage_baked_copy(
                    src_path,
                    buildpath,
                    bake_dir,
                    region=job.region,
                    resolution=job.resolution if src_tiled else None,
                )
                ignore_cache = False
            else:
                terrain = build_copy(
                    src_path,
                    buildpath,
                    region=job.region,
                    resolution=job.resolution if src_tiled else None,
                )
            if src_tiled:
                # --Resolution overrides the tile sizes; build_copy wrote them into .build.terrain.
                cli_resolution = None
        else:
            terrain = Path(job.terrain)
        args = swarm_command(
            cfg,
            terrain,
            buildpath,
            cli_resolution,
            job.seed,
            vars_file,
            job.profile,
            job.region,
            ignore_cache=ignore_cache,
        )
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        log.info("swarm job %s: %s", job.id, args)
        job.started = time.time()
        awake = awake_time()
        job.state = "running"
        console = None
        if g3:  # Gaea 3 builds fine with redirected output: keep it in the build folder
            console = (buildpath / CONSOLE_FILE).open("wb")
            proc = subprocess.Popen(  # noqa: S603 - list args, no shell
                args,
                cwd=cfg.gaea_path,
                stdin=subprocess.DEVNULL,
                stdout=console,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            # Gaea 2: no stdin/stdout/stderr arguments on purpose (see the module docstring).
            proc = subprocess.Popen(  # noqa: S603 - list args, no shell
                args, cwd=cfg.gaea_path, creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=startup
            )
        job.pid = proc.pid
        timed_out = False
        try:
            while proc.poll() is None:
                if job.cancel:
                    kill_tree(proc.pid)
                    break
                if awake_time() - awake > job.timeout_s:
                    timed_out = True
                    kill_tree(proc.pid)
                    break
                time.sleep(POLL_S)
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                kill_tree(proc.pid)
            if console is not None:
                console.close()
        job.finished = time.time()
        slept = job.finished - job.started - (awake_time() - awake)
        job.slept_s = round(slept, 1) if slept > 2 else 0.0  # below: clock corrections
        job.exit_code = proc.returncode
        job.pid = None
        if g3:
            clean_build_artifacts(buildpath, preserve=preserve_tiled_cache)
            bake_stage = buildpath / BAKE_RUN_DIR
            if bake_stage.is_dir() and not _is_link(bake_stage):
                # Keep a .build.terrain copy at the root so scale.terrain_of_build still finds it.
                staged_terrains = list(bake_stage.glob("*.terrain"))
                if staged_terrains and not (buildpath / BUILD_COPY).exists():
                    try:
                        os.replace(staged_terrains[0], buildpath / BUILD_COPY)
                    except OSError:
                        pass
                shutil.rmtree(bake_stage, ignore_errors=True)
        job.outputs = [str(p) for p in list_outputs(buildpath, job.started)]
        found = find_log(cfg, job)
        if found:
            job.log_file = str(found)
            job.failure_lines = [
                line.strip()
                for line in _read(found).splitlines()
                if any(mark in line.lower() for mark in FAILURE_MARKS)
            ][:10]
        report: dict[str, Any] = {}
        if g3:
            report = read_report(buildpath)
            if found:
                job.failure_lines = list(
                    dict.fromkeys(parse_log(_read(found))["errors"] + job.failure_lines)
                )[:10]
            if report.get("result") not in (None, "Success"):
                job.failure_lines.insert(0, f"report.txt: Result: {report['result']}")
            if report.get("node_failures"):
                job.failure_lines.insert(0, f"report.txt: {report['node_failures']} node failure events")
            if job.exit_code == 3:
                job.failure_lines.insert(0, "Swarm exit 3: this operation needs a higher Gaea edition")
        crashes = _new_logs(cfg.gaea_path / "Data" / "Logs", "CRASH_SWARM_*.txt", job.started)
        # A concurrent Swarm process may crash in the shared log directory.
        if (
            g3
            and job.exit_code == 0
            and report.get("result") == "Success"
            and not report.get("node_failures")
        ):
            crashes = [p for p in crashes if str(terrain).casefold() in _read(p).casefold()]
        job.crash_log = str(crashes[-1]) if crashes else None
        if job.cancel:
            job.state, job.message = "cancelled", "cancelled; Swarm was stopped"
        elif timed_out:
            job.state, job.message = "timeout", f"stopped after {job.timeout_s:g} s"
        elif job.exit_code != 0:
            job.state, job.message = "failed", f"Swarm exit code {job.exit_code}"
        elif job.crash_log or job.failure_lines:
            job.state = "failed"
            job.message = (job.failure_lines or ["Swarm wrote a crash log"])[0][:200]
        elif not job.outputs:
            job.state = "failed"
            job.message = "Swarm exit 0 but no output files" + (
                "" if found else " and no log (it stopped before opening the file)"
            )
        else:
            job.state, job.message = "done", f"{len(job.outputs)} files"
        if job.slept_s:
            job.message += f" (the PC slept {job.slept_s / 60:.0f} min during this build)"
        log.info(
            "swarm job %s: %s exit=%s %.1fs outputs=%d",
            job.id,
            job.state,
            job.exit_code,
            job.seconds,
            len(job.outputs),
        )


def _save_job(job: Job) -> None:
    try:
        folder = Path(job.buildpath)
        if folder.is_dir():
            (folder / JOB_FILE).write_text(json.dumps(job.as_dict(), indent=1), encoding="utf-8")
    except OSError as exc:
        log.warning("job file not written for %s: %s", job.id, exc)


def _save_manifest(job: Job, cfg: Config) -> None:
    from .manifest import write_manifest

    found = find_log(cfg, job)
    progress = job_progress(job, found) if found else None
    write_manifest(job, cfg, progress)


def load_job(job_id: str, cfg: Config | None = None) -> Job | None:
    """A finished job of an earlier session, from the ``.job.json`` in its build folder."""
    cfg = cfg or get_config()
    try:
        files = sorted(cfg.sandbox_dir.glob(f"*/builds/**/{JOB_FILE}"), reverse=True)
    except OSError:
        return None
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("id") == job_id:
            data.pop("seconds", None)
            names = set(Job.__dataclass_fields__) - {"cancel"}
            return Job(**{k: v for k, v in data.items() if k in names})
    return None


def job_records(cfg: Config | None = None) -> list[dict[str, Any]]:
    """Every job record of the sandbox (``.job.json`` of each build folder), as plain dicts."""
    cfg = cfg or get_config()
    out = []
    try:
        files = sorted(cfg.sandbox_dir.glob(f"*/builds/**/{JOB_FILE}"))
    except OSError:
        return out
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def new_job_id() -> str:
    return "j" + uuid.uuid4().hex[:6]


_manager: JobManager | None = None


def get_manager() -> JobManager:
    global _manager
    cfg = get_config()
    if _manager is None or _manager.cfg is not cfg:
        _manager = JobManager(cfg)
    return _manager


def run_build(
    terrain: str | Path,
    buildpath: str | Path,
    resolution: int | None = None,
    timeout_s: float | None = None,
    cfg: Config | None = None,
    seed: int | None = None,
    variables: dict[str, Any] | None = None,
) -> SwarmResult:
    """Build ``terrain`` into ``buildpath`` and wait for Swarm to exit (blocking; tests and scripts)."""
    cfg = cfg or get_config()
    manager = JobManager(cfg)
    job = Job(
        id=new_job_id(),
        terrain=str(terrain),
        buildpath=str(buildpath),
        resolution=resolution,
        seed=seed,
        variables=dict(variables or {}),
        timeout_s=timeout_s or cfg.build_timeout_s,
    )
    manager.submit(job)
    return manager.wait(job).result()
