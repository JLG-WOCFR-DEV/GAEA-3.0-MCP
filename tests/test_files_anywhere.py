"""Files anywhere: read from any folder, new versions next to the user's file, never into Gaea or the code."""

from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path

import pytest
from test_server import call, error

from gaea_mcp.core import sandbox as sb
from gaea_mcp.core.recipes import load_presets
from gaea_mcp.core.serializer import dumps, read_terrain


def created(text: str) -> Path:
    """The .terrain path a tool result names."""
    for line in text.splitlines():
        for part in line.replace(" -> ", ": ").split(": "):
            if part.strip().lower().endswith(".terrain") and Path(part.strip()).is_absolute():
                return Path(part.strip())
    raise AssertionError(f"no terrain path in: {text}")


@pytest.fixture
def mine(outside: Path) -> Path:
    """A terrain of the user's own, in a folder outside the data folder."""
    made = created(call("create", action="from_preset", preset="volcano", seed=42, name="vol"))
    target = outside / "my volcano.terrain"
    shutil.copyfile(made, target)
    return target


def test_every_preset_is_created_in_todays_sandbox(cfg):
    for name in [n for n, p in load_presets().items() if p.builtin]:
        path = created(call("create", action="from_preset", preset=name, seed=42, name=f"t_{name}"))
        assert path.parent == cfg.sandbox_dir / date.today().isoformat()
        assert path.name == f"t_{name}_v001.terrain"
        assert dumps(read_terrain(path)).encode("utf-8") == path.read_bytes()  # reads back byte for byte


def test_same_seed_same_file_and_versions_never_overwrite():
    first = created(call("create", action="from_preset", preset="island", seed=5, name="twice"))
    second = created(call("create", action="from_preset", preset="island", seed=5, name="twice"))
    assert first != second and second.name == "twice_v002.terrain"

    def strip(p):
        return [
            line for line in p.read_text("utf-8").splitlines() if '"Id"' not in line and "Date" not in line
        ]  # noqa: E731

    assert strip(first) == strip(second)


def test_a_file_anywhere_can_be_read(mine: Path):
    summary = call("inspect", action="summary", file=str(mine))
    assert "Volcano" in summary and not summary.startswith("{")
    assert "0 errors" in call("inspect", action="validate", file=f'"{mine}"')


def test_an_edit_elsewhere_needs_a_yes_once_then_saves_next_to_the_file(mine: Path, cfg):
    before = mine.read_bytes()
    refused = error(call("graph", action="add_note", file=str(mine), text="hello"))
    assert refused["code"] == "confirm_required" and "allow_folder" in refused["fix"]
    assert sorted(p.name for p in mine.parent.iterdir()) == [mine.name]  # nothing was written

    assert error(call("files", action="allow_folder", path=str(mine.parent)))["code"] == "confirm_required"
    assert call("files", action="allow_folder", path=str(mine.parent), confirm=True).startswith("allowed")
    assert sb.is_known(mine.parent, cfg) and sb.is_known(mine.parent / "sub", cfg)

    new = created(call("graph", action="add_note", file=str(mine), text="hello"))
    assert new == mine.parent / "my volcano_v001.terrain"
    again = created(call("graph", action="add_note", file=str(new), text="again"))
    assert again == mine.parent / "my volcano_v002.terrain"
    assert mine.read_bytes() == before  # the user's file is never overwritten
    assert call("files", action="allow_folder", path=str(mine.parent)).startswith("already allowed")


def test_a_sandbox_file_keeps_going_to_the_sandbox(cfg):
    made = created(call("create", action="from_preset", preset="volcano", seed=1, name="stay"))
    new = created(call("graph", action="add_note", file="stay", text="x"))
    assert new.parent == made.parent and new.name == "stay_v002.terrain"


def test_save_to_any_folder_after_the_yes(outside: Path):
    target = outside / "new place"
    refused = error(call("create", action="from_preset", preset="volcano", name="far", save_to=str(target)))
    assert refused["code"] == "confirm_required" and not target.exists()
    call("files", action="allow_folder", path=str(target), confirm=True)
    made = created(call("create", action="from_preset", preset="volcano", name="far", save_to=str(target)))
    assert made == target / "far_v001.terrain"


def test_never_into_the_gaea_install_or_the_code_folder(cfg, mine: Path):
    for folder in (cfg.gaea_path / "Examples", cfg.code_dir / "out", cfg.code_dir):
        refused = error(
            call("create", action="from_preset", preset="volcano", name="no", save_to=str(folder))
        )
        assert refused["code"] == "path_read_only", refused
        assert (
            error(call("files", action="allow_folder", path=str(folder), confirm=True))["code"]
            == "path_read_only"
        )
        answer = error(call("files", action="promote", path="vol", project=str(folder), confirm=True))
        assert answer["code"] == "path_read_only"
    assert not (cfg.code_dir / "out").exists()
    assert [p.name for p in (cfg.gaea_path / "Examples").iterdir()] == ["Empty.terrain"]


def test_an_edit_of_a_gaea_example_goes_to_the_sandbox(cfg):
    example = cfg.gaea_path / "Examples" / "Empty.terrain"
    new = created(call("graph", action="add_note", file=str(example), text="from an example"))
    assert new.is_relative_to(cfg.sandbox_dir)


def test_promote_into_a_project_and_into_any_folder(cfg, outside: Path):
    call("create", action="from_preset", preset="mesa_plateau", seed=3, name="keepme")
    inside = created(call("files", action="promote", path="keepme", project="alps"))
    assert inside == cfg.promote_dirs[0] / "alps" / "keepme_v001.terrain"

    target = outside / "client delivery"
    refused = error(call("files", action="promote", path="keepme", project=str(target)))
    assert refused["code"] == "confirm_required" and str(target) in refused["message"]
    assert not target.exists()
    done = created(call("files", action="promote", path="keepme", project=str(target), confirm=True))
    assert done == target / "keepme_v001.terrain"
    more = created(call("files", action="promote", path="keepme", project=str(target), confirm=True))
    assert more.name == "keepme_v002.terrain"  # never over the first


def test_relative_paths_are_refused_not_resolved_against_the_current_folder():
    assert error(call("inspect", action="summary", file="some\\folder\\x.terrain"))["code"] == "bad_path"
    assert (
        error(call("files", action="allow_folder", path="relative\\folder", confirm=True))["code"]
        == "bad_path"
    )


def test_known_folders_file_lives_in_the_data_folder(cfg, outside: Path):
    call("files", action="allow_folder", path=str(outside), confirm=True)
    data = json.loads((cfg.data_dir / "known_folders.json").read_text(encoding="utf-8"))
    assert str(outside.resolve()) in data["folders"]
