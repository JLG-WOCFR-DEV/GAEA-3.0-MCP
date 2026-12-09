"""Zero-setup configuration: the data folder, config.toml, and finding Gaea (all with mocks)."""

from __future__ import annotations

from pathlib import Path

import pytest

from gaea_mcp import config as c
from gaea_mcp.config import ensure_dirs, find_gaea, gaea_folders_of, load_config


def fake_gaea(folder: Path) -> Path:
    folder.mkdir(parents=True)
    (folder / "Gaea.Swarm.exe").write_bytes(b"")
    return folder


def load(env: dict[str, str], registry=lambda: [], documents=None):
    return load_config(env, registry=registry, documents=documents or (lambda: Path("Z:/nowhere/Documents")))


# -- data folder -------------------------------------------------------------------------------------


def test_home_is_documents_gaea_mcp_by_default(tmp_path: Path):
    docs = tmp_path / "OneDrive - Studio" / "Documents"
    cfg = load({}, documents=lambda: docs)
    assert cfg.home == docs / "gaea-mcp"
    assert cfg.sandbox_dir == docs / "gaea-mcp" / "workspace" / "sandbox"
    assert cfg.promote_dirs == (docs / "gaea-mcp" / "workspace" / "projects",)
    assert cfg.log_dir == docs / "gaea-mcp" / "logs"
    assert cfg.templates_file == docs / "gaea-mcp" / "data" / "node_templates.json"


def test_home_env_wins_and_dirs_are_created(tmp_path: Path):
    home = tmp_path / "data & more"
    cfg = load({"GAEA_MCP_HOME": str(home)})
    assert cfg.home == home
    assert ensure_dirs(cfg) == []
    for sub in ("workspace/sandbox", "workspace/projects", "workspace/macros", "logs", "data"):
        assert (home / sub).is_dir()


def test_documents_dir_returns_a_folder_path():
    assert c.documents_dir().is_absolute()


def test_config_toml_and_env_override(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(
        'gaea_path = "D:\\\\Apps\\\\Gaea 2"\nbuild_timeout_s = 99\npreview_size = 256\n'
        'promote_dirs = ["D:\\\\Projects\\\\a", "D:\\\\Projects\\\\b"]\n',
        encoding="utf-8",
    )
    cfg = load({"GAEA_MCP_HOME": str(home), "GAEA_MCP_PREVIEW_SIZE": "1024"})
    assert cfg.gaea_path == Path("D:/Apps/Gaea 2") and cfg.gaea_source == "config"
    assert cfg.build_timeout_s == 99  # from the file
    assert cfg.preview_size == 1024  # the environment overrides the file
    assert cfg.promote_dirs == (Path("D:/Projects/a"), Path("D:/Projects/b"))


def test_broken_config_toml_is_ignored(tmp_path: Path):
    (tmp_path / "config.toml").write_text("this is = not [toml", encoding="utf-8")
    assert load({"GAEA_MCP_HOME": str(tmp_path)}).build_timeout_s == 1200


def test_bad_value_names_its_source(tmp_path: Path):
    with pytest.raises(ValueError, match="GAEA_MCP_BUILD_TIMEOUT_S"):
        load({"GAEA_MCP_HOME": str(tmp_path), "GAEA_MCP_BUILD_TIMEOUT_S": "soon"})


def test_promote_dirs_env_is_split_on_semicolons(tmp_path: Path):
    cfg = load({"GAEA_MCP_HOME": str(tmp_path), "GAEA_MCP_PROMOTE_DIRS": "D:\\a b; E:\\c & d"})
    assert cfg.promote_dirs == (Path("D:/a b"), Path("E:/c & d"))


# -- finding Gaea -------------------------------------------------------------------------------------


def test_gaea_path_env_is_first(tmp_path: Path):
    reg = fake_gaea(tmp_path / "reg")
    found = find_gaea({"GAEA_PATH": "X:\\My Gaea"}, {"gaea_path": "Y:\\other"}, registry=lambda: [reg])
    assert found == (Path("X:/My Gaea"), "env")


def test_registry_then_program_files(tmp_path: Path):
    reg = fake_gaea(tmp_path / "from registry" / "Gaea 2")
    default = fake_gaea(tmp_path / "Program Files" / "QuadSpinner" / "Gaea 2")
    env = {"ProgramFiles": str(tmp_path / "Program Files")}
    stale = tmp_path / "uninstalled"  # an entry whose folder is gone does not count
    assert find_gaea(env, registry=lambda: [stale, reg]) == (reg, "registry")
    assert find_gaea(env, registry=lambda: [stale]) == (default, "default")
    assert find_gaea({}, registry=lambda: []) == (None, "not found")


def test_registry_failure_is_not_found(tmp_path: Path):
    def broken():
        raise OSError("access denied")

    assert find_gaea({}, registry=broken) == (None, "not found")


def test_uninstall_entries_that_count():
    entry = {
        "name": "Gaea 2",
        "publisher": "QuadSpinner",
        "location": "C:\\Program Files\\QuadSpinner\\Gaea 2\\",
    }
    assert gaea_folders_of(entry)[0] == Path("C:/Program Files/QuadSpinner/Gaea 2")
    by_icon = {"name": "Gaea 2.3", "publisher": "", "icon": '"D:\\Tools\\Gaea 2\\Gaea.exe",0'}
    assert gaea_folders_of(by_icon) == [Path("D:/Tools/Gaea 2")]
    by_uninstall = {
        "name": "QuadSpinner Gaea",
        "publisher": "QuadSpinner",
        "uninstall": "D:\\G\\unins000.exe /S",
    }
    assert gaea_folders_of(by_uninstall) == []  # "…exe /S" is no plain exe path; location and icon are used
    assert gaea_folders_of({"name": "Some Game", "publisher": "QuadSpinner"}) == []
    assert gaea_folders_of({"name": "Gaea Mission Planner", "publisher": "Other Co"}) == []


def test_not_found_config_still_loads(tmp_path: Path):
    cfg = load({"GAEA_MCP_HOME": str(tmp_path)})
    assert cfg.gaea_source == "not found" and not cfg.gaea_found


# -- what is never written ----------------------------------------------------------------------------


def test_protected_places(cfg):
    assert cfg.is_protected(cfg.gaea_path / "Examples" / "x.terrain")
    assert cfg.is_protected(cfg.code_dir / "src" / "x.terrain")
    assert not cfg.is_protected(cfg.sandbox_dir / "x.terrain")
    assert cfg.in_home(cfg.sandbox_dir / "2026-01-01") and not cfg.in_home(cfg.gaea_path)


def test_code_dir_is_the_repository(cfg):
    assert (cfg.code_dir / "pyproject.toml").is_file()
