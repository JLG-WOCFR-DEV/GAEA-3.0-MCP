"""Paths, limits and defaults for gaea-mcp: found at start, nothing is tied to one machine.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

Where things come from, first match wins:

- **Data folder** (``home``): ``GAEA_MCP_HOME``, else ``<Documents>\\gaea-mcp`` (the Windows known folder,
  so a redirected or OneDrive Documents folder works). It holds ``workspace\\sandbox``,
  ``workspace\\projects``, ``workspace\\macros``, ``logs``, ``data`` and the optional ``config.toml``.
- **Gaea**: ``GAEA_PATH`` (or ``GAEA_MCP_GAEA_PATH``), ``gaea_path`` in ``config.toml``, the Windows
  uninstall entries of Gaea 3 or Gaea 2, ``%ProgramFiles%\\QuadSpinner\\Gaea 3`` (then ``Gaea 2``).
  Gaea 3 is the main target; a Gaea 2 install still works with the Gaea 2 file layout.
- **Every other setting**: ``GAEA_MCP_<NAME>`` (for example ``GAEA_MCP_SANDBOX_DIR``), then the same name
  in lower case in ``config.toml``, then the default.

Nothing is ever written into the Gaea folder or into the folder this code runs from.
"""

from __future__ import annotations

import logging
import os
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

ENV_PREFIX = "GAEA_MCP_"
SUPPORTED_GAEA_VERSION = "3.0.0.3000"  # the version this port was tested with
TESTED_GAEA_VERSIONS = ("3.0.0.3000", "2.3.0.1")  # 2.3.0.1: the upstream gaea-mcp 1.0.0 measurements
SWARM_EXE = "Gaea.Swarm.exe"
CONFIG_FILE = "config.toml"
KNOWN_FOLDERS_FILE = "known_folders.json"
GAEA_NOT_FOUND_FIX = "add GAEA_PATH to the MCP config env, pointing to the folder containing Gaea.Swarm.exe"

log = logging.getLogger("gaea_mcp.config")

# Gaea 2: confirmed from `Gaea.Swarm.exe help` and test builds.
# Long names need a double dash; only -p, -r and -v are real short names.
SWARM_ARGS_G2: dict[str, str] = {
    "filename": "--Filename",
    "silent": "--silent",
    "resolution": "--resolution",  # value is a string
    "buildpath": "--buildpath",
    "ignorecache": "--ignorecache",
    "node": "--node",  # accepted, no effect seen
    "seed": "--seed",
    "var": "-v",  # name:value, repeatable
    "var_all": "--va",
    "vars_file": "--vars",
    "profile": "--profile",
    "region": "--region",
    "safemode": "--safemode",
    "verbose": "--verbose",
}

# Gaea 3 (3.0.0.3000): from `Gaea.Swarm.exe --Help`. `--node` became `--TargetNode`, the log is replaced
# by a JSON build report (`--Report <file>`), and `--verbose` is gone (`--DetailedDiagnostics`).
SWARM_ARGS_G3: dict[str, str] = {
    "filename": "--Filename",
    "silent": "--Silent",
    "resolution": "--Resolution",
    "buildpath": "--BuildPath",
    "ignorecache": "--IgnoreCache",
    "node": "--TargetNode",
    "seed": "--Seed",
    "var": "-V",  # name=value, repeatable
    "var_all": "--Va",
    "vars_file": "--Vars",
    "profile": "--Profile",
    "region": "--Region",
    "safemode": "--SafeMode",
    "verbose": "--DetailedDiagnostics",
    "report": "--Report",
    "operation": "--Operation",
    "version": "--Version",
}
SWARM_ARGS = SWARM_ARGS_G3  # the default; use swarm_args(cfg) for the installed Gaea


@dataclass(frozen=True)
class Config:
    home: Path  # the data folder
    gaea_path: Path  # the folder with Gaea.Swarm.exe (a path that does not exist when not found)
    workspace: Path
    sandbox_dir: Path
    promote_dirs: tuple[Path, ...]
    log_dir: Path
    data_dir: Path
    gaea_source: str = "not found"  # env | config | registry | default | not found
    sandbox_retention_days: int = 14
    sandbox_max_gb: float = 10.0  # warning only
    max_concurrent_builds: int = 1
    build_timeout_s: int = 1200  # the PC's sleep is not counted
    keep_awake: bool = True  # no automatic sleep while a build runs
    draft_resolution: int = 1024
    preview_size: int = 512
    swarm_help_timeout_s: float = 4.0
    setup_wait_s: float = 3.0  # how long a tool waits for the node data to be built
    log_level: str = "INFO"
    deformation_warn_m: float = (
        0.0  # 95% of a build must stay this close to its survey; 0: 0.2% of the relief
    )
    blender_path: str = ""  # blender.exe; empty: the newest one in Program Files
    use_swarmhost: bool = False  # opt-in: reuse Gaea.SwarmHost.exe warm daemon for non-tiled builds

    @property
    def swarm_exe(self) -> Path:
        return self.gaea_path / SWARM_EXE

    @property
    def swarmhost_exe(self) -> Path:
        return self.gaea_path / "Gaea.SwarmHost.exe"

    @property
    def gaea_exe(self) -> Path:
        return self.gaea_path / "Gaea.exe"

    @property
    def gaea_found(self) -> bool:
        return self.swarm_exe.is_file()

    @property
    def major(self) -> int:
        """Major Gaea version of the install: 3, or 2 (Gaea 2 layout: no ``Resources/Documentation``)."""
        return gaea_major(self)

    @property
    def nodes_json(self) -> Path:
        """Node list with GUI names: ``Resources/Documentation/Help.json`` (Gaea 3), else ``Nodes.json``."""
        help_json = self.gaea_path / "Resources" / "Documentation" / "Help.json"
        return help_json if help_json.is_file() else self.gaea_path / "Resources" / "Nodes.json"

    @property
    def examples_dir(self) -> Path:
        """Gaea's example terrains: ``Resources/Examples`` (Gaea 3, sub folders) or ``Examples`` (Gaea 2)."""
        g3 = self.gaea_path / "Resources" / "Examples"
        return g3 if g3.is_dir() else self.gaea_path / "Examples"

    @property
    def whatsnew(self) -> Path:
        return self.gaea_path / "whatsnew.md"

    @property
    def log_file(self) -> Path:
        return self.log_dir / "gaea-mcp.log"

    @property
    def templates_file(self) -> Path:
        return self.data_dir / "node_templates.json"

    @property
    def captures_dir(self) -> Path:
        """Optional: Gaea-saved ``.terrain`` files of your own that the node data also learns from."""
        return self.data_dir / "captures"

    @property
    def code_dir(self) -> Path:
        return code_dir()

    def in_home(self, path: Path) -> bool:
        """True when ``path`` is inside the data folder or one of the project folders."""
        resolved = _resolve(path)
        roots = (self.home, self.workspace, self.sandbox_dir, self.log_dir, self.data_dir, *self.promote_dirs)
        return any(resolved.is_relative_to(_resolve(root)) for root in roots)

    def is_protected(self, path: Path) -> bool:
        """True for a place that is never written: the Gaea install and the folder of this code."""
        resolved = _resolve(path)
        return resolved.is_relative_to(_resolve(self.gaea_path)) or resolved.is_relative_to(self.code_dir)

    def is_allowed(self, path: Path) -> bool:
        """True when ``path`` may be written to (reading is allowed everywhere)."""
        return Path(path).is_absolute() and not self.is_protected(path)

    def as_lines(self) -> list[str]:
        def show(value: object) -> str:
            return ";".join(str(v) for v in value) if isinstance(value, tuple) else str(value)

        items = [(f.name.upper(), getattr(self, f.name)) for f in fields(self)]
        paths = [f"{name} = {show(value)}" for name, value in items if isinstance(value, Path | tuple)]
        other = [f"{name} = {show(value)}" for name, value in items if not isinstance(value, Path | tuple)]
        return paths + [" | ".join(other[i : i + 4]) for i in range(0, len(other), 4)]


def _resolve(path: Path) -> Path:
    try:
        return Path(path).resolve()
    except OSError:
        return Path(os.path.abspath(path))


def code_dir() -> Path:
    """The folder this code runs from: the repository (clone or ZIP extract), else the installed package."""
    package = Path(__file__).resolve().parent
    repo = package.parents[1]
    if package.parent.name == "src" and (repo / "pyproject.toml").is_file():
        return repo
    return package


# -- the data folder -------------------------------------------------------------------------------


def documents_dir() -> Path:
    """The user's Documents folder from the Windows known-folder API (follows OneDrive and redirection)."""
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [
                ("a", wintypes.DWORD),
                ("b", wintypes.WORD),
                ("c", wintypes.WORD),
                ("d", ctypes.c_ubyte * 8),
            ]

        # FOLDERID_Documents {FDD39AD0-238F-46AF-ADB4-6C85480369C7}
        folder_id = GUID(
            0xFDD39AD0, 0x238F, 0x46AF, (ctypes.c_ubyte * 8)(0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7)
        )
        shell32 = ctypes.WinDLL("shell32")
        ole32 = ctypes.WinDLL("ole32")
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(GUID),
            wintypes.DWORD,
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        found = ctypes.c_void_p()
        result = shell32.SHGetKnownFolderPath(ctypes.byref(folder_id), 0, None, ctypes.byref(found))
        try:
            if result == 0 and found.value:
                return Path(ctypes.wstring_at(found.value))
        finally:
            ole32.CoTaskMemFree(found)
    except Exception as exc:  # noqa: BLE001 - any failure falls back to the profile folder
        log.debug("known-folder lookup failed: %s", exc)
    return Path.home() / "Documents"


def default_home(env: Mapping[str, str], documents: Callable[[], Path] = documents_dir) -> Path:
    raw = (env.get(ENV_PREFIX + "HOME") or "").strip().strip('"')
    return Path(raw) if raw else documents() / "gaea-mcp"


def read_toml(home: Path) -> dict[str, Any]:
    """``config.toml`` of the data folder; a missing or broken file is no settings (broken: logged)."""
    path = home / CONFIG_FILE
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        log.warning("%s ignored: %s", path, exc)
        return {}
    return {str(k).lower(): v for k, v in data.items()}


# -- finding Gaea ----------------------------------------------------------------------------------


def _is_gaea(folder: Path) -> bool:
    try:
        return (folder / SWARM_EXE).is_file()
    except OSError:
        return False


def registry_candidates() -> list[Path]:
    """Install folders named by the Windows uninstall entries of Gaea / QuadSpinner (newest name first)."""
    try:
        import winreg
    except ImportError:
        return []
    uninstall = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
    views = [
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
        (winreg.HKEY_CURRENT_USER, 0),
    ]
    found: list[tuple[str, Path]] = []
    for hive, view in views:
        try:
            root = winreg.OpenKey(hive, uninstall, 0, winreg.KEY_READ | view)
        except OSError:
            continue
        with root:
            for index in range(winreg.QueryInfoKey(root)[0]):
                try:
                    with winreg.OpenKey(root, winreg.EnumKey(root, index)) as key:
                        values = _registry_values(key, winreg)
                except OSError:
                    continue
                found += [(values["name"], folder) for folder in gaea_folders_of(values)]
    found.sort(key=lambda item: item[0], reverse=True)
    return list(dict.fromkeys(folder for _, folder in found))


def _registry_values(key: Any, winreg: Any) -> dict[str, str]:
    out = {}
    for label, name in (
        ("name", "DisplayName"),
        ("publisher", "Publisher"),
        ("location", "InstallLocation"),
        ("icon", "DisplayIcon"),
        ("uninstall", "UninstallString"),
    ):
        try:
            out[label] = str(winreg.QueryValueEx(key, name)[0])
        except OSError:
            out[label] = ""
    return out


def gaea_folders_of(entry: Mapping[str, str]) -> list[Path]:
    """The folders one uninstall entry points at, when the entry is Gaea 2 or 3 (``[]`` for anything else)."""
    name, publisher = entry.get("name", "").lower(), entry.get("publisher", "").lower()
    if "gaea" not in name or not ("quadspinner" in publisher or "gaea 2" in name or "gaea 3" in name):
        return []
    out: list[Path] = []
    if entry.get("location", "").strip():
        out.append(Path(entry["location"].strip().strip('"')))
    for raw in (entry.get("icon", ""), entry.get("uninstall", "")):
        text = raw.strip()
        text = text[1:].split('"')[0] if text.startswith('"') else text.split(",")[0]
        if text.lower().endswith(".exe"):
            out.append(Path(text).parent)
    return out


def default_candidates(env: Mapping[str, str]) -> list[Path]:
    roots = [env.get(name, "") for name in ("ProgramFiles", "ProgramW6432")]
    return list(
        dict.fromkeys(
            Path(root) / "QuadSpinner" / name
            for name in ("Gaea 3", "Gaea 2")
            for root in roots
            if root.strip()
        )
    )


def find_gaea(
    env: Mapping[str, str],
    toml: Mapping[str, Any] | None = None,
    registry: Callable[[], Iterable[Path]] = registry_candidates,
) -> tuple[Path | None, str]:
    """``(folder, source)``: env, ``config.toml``, registry, Program Files; ``(None, "not found")``.

    A folder named by the user (env or config) is taken as it is, so ``gaea doctor`` can say what is
    wrong with it. A folder found by looking counts only when ``Gaea.Swarm.exe`` is in it.
    """
    for name in ("GAEA_PATH", ENV_PREFIX + "GAEA_PATH"):
        raw = (env.get(name) or "").strip().strip('"')
        if raw:
            return Path(raw), "env"
    raw = str((toml or {}).get("gaea_path") or "").strip()
    if raw:
        return Path(raw), "config"
    try:
        for folder in registry():
            if _is_gaea(folder):
                return folder, "registry"
    except Exception as exc:  # noqa: BLE001 - a registry that cannot be read is "not found there"
        log.debug("registry lookup failed: %s", exc)
    for folder in default_candidates(env):
        if _is_gaea(folder):
            return folder, "default"
    return None, "not found"


# -- loading ---------------------------------------------------------------------------------------

_PATHS = ("workspace", "sandbox_dir", "promote_dirs", "log_dir", "data_dir")
_DERIVED = ("home", "gaea_path", "gaea_source", *_PATHS)


def _convert(name: str, kind: type, raw: Any) -> Any:
    if kind is tuple:  # a list of folders: a TOML array, or text separated by ";"
        parts = raw if isinstance(raw, list | tuple) else str(raw).split(";")
        return tuple(Path(str(p).strip().strip('"')) for p in parts if str(p).strip())
    if kind is Path:
        return Path(str(raw).strip().strip('"'))
    if kind is bool:
        found = {"1": True, "true": True, "yes": True, "0": False, "false": False, "no": False}
        if (text := str(raw).strip().lower()) not in found:
            raise ValueError(name)
        return found[text]
    if kind in (int, float) and isinstance(raw, bool):
        raise ValueError(name)
    return kind(raw.strip() if isinstance(raw, str) else raw)


def load_config(
    env: Mapping[str, str] | None = None,
    registry: Callable[[], Iterable[Path]] = registry_candidates,
    documents: Callable[[], Path] = documents_dir,
) -> Config:
    """Build a Config: defaults, then ``config.toml`` of the data folder, then the environment."""
    env = os.environ if env is None else env
    home = default_home(env, documents)
    toml = read_toml(home)

    def setting(name: str, kind: type) -> Any:
        raw: Any = env.get(ENV_PREFIX + name.upper())
        source = ENV_PREFIX + name.upper()
        if raw is None or str(raw).strip() == "":
            raw, source = toml.get(name), f"{CONFIG_FILE} {name}"
        if raw is None or str(raw).strip() == "":
            return None
        try:
            return _convert(name, kind, raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Bad value for {source}: {raw!r}") from exc

    workspace = setting("workspace", Path) or home / "workspace"
    gaea, source = find_gaea(env, toml, registry)
    values: dict[str, Any] = {
        "home": home,
        "gaea_path": gaea if gaea is not None else home / "gaea-not-found",
        "gaea_source": source,
        "workspace": workspace,
        "sandbox_dir": setting("sandbox_dir", Path) or workspace / "sandbox",
        "promote_dirs": setting("promote_dirs", tuple) or (workspace / "projects",),
        "log_dir": setting("log_dir", Path) or home / "logs",
        "data_dir": setting("data_dir", Path) or home / "data",
    }
    for f in fields(Config):
        if f.name in _DERIVED:
            continue
        found = setting(f.name, type(f.default))
        if found is not None:
            values[f.name] = found
    return Config(**values)


def ensure_dirs(cfg: Config) -> list[str]:
    """Create the data folders; returns the ones that could not be made (never raises)."""
    failed = []
    folders = (cfg.sandbox_dir, *cfg.promote_dirs[:1], cfg.workspace / "macros", cfg.log_dir, cfg.data_dir)
    for folder in folders:
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            failed.append(f"{folder}: {exc.strerror or exc}")
    return failed


def exe_version(path: Path) -> str:
    """The Windows file version of an executable (``3.0.0.3000``); ``""`` when it has none or off Windows."""
    try:
        import ctypes
        from ctypes import wintypes

        version = ctypes.WinDLL("version")
        size = version.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return ""
        buffer = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(str(path), 0, size, buffer):
            return ""
        block, length = ctypes.c_void_p(), wintypes.UINT()
        if not version.VerQueryValueW(buffer, "\\", ctypes.byref(block), ctypes.byref(length)) or not length:
            return ""
        info = ctypes.cast(block, ctypes.POINTER(wintypes.DWORD * 13)).contents
        if info[0] != 0xFEEF04BD:  # VS_FIXEDFILEINFO signature
            return ""
        ms, ls = info[4], info[5]  # dwFileVersionMS, dwFileVersionLS
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except (OSError, AttributeError, ValueError) as exc:
        log.debug("file version of %s not read: %s", path, exc)
        return ""


def _whatsnew_version(cfg: Config) -> str:
    """Gaea 2 writes its version on the first line of whatsnew.md (``# Gaea 2.3.0.1``)."""
    try:
        with cfg.whatsnew.open("r", encoding="utf-8-sig", errors="replace") as fh:
            first = fh.readline().strip()
    except OSError:
        return ""
    text = first.lstrip("#").strip().removeprefix("Gaea").strip()
    parts = text.split(".")
    return text if len(parts) >= 2 and all(p.isdigit() for p in parts) else ""


def gaea_version(cfg: Config) -> str:
    """Installed Gaea version: file version of Gaea.Swarm.exe, else whatsnew.md (Gaea 2), else ``unknown``."""
    found = exe_version(cfg.swarm_exe) if cfg.swarm_exe.is_file() else ""
    return found or _whatsnew_version(cfg) or "unknown"


def gaea_major(cfg: Config) -> int:
    """3 for Gaea 3, 2 for Gaea 2: from the version, else from the folder layout."""
    version = gaea_version(cfg)
    head = version.split(".")[0]
    if head.isdigit() and int(head) >= 2:
        return int(head)
    return 3 if (cfg.gaea_path / "Resources" / "Documentation" / "Help.json").is_file() else 2


def swarm_args(cfg: Config) -> dict[str, str]:
    """The Swarm command-line names of the installed Gaea."""
    return SWARM_ARGS_G2 if gaea_major(cfg) == 2 else SWARM_ARGS_G3


_config: Config | None = None


def get_config() -> Config:
    global _config
    if _config is None:
        _config = load_config()
    return _config


def reset_config() -> None:
    """Drop the cached config (tests)."""
    global _config
    _config = None
