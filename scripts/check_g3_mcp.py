"""Local opt-in integration test. Runs real Gaea 3 Swarm builds over MCP in a throwaway workspace."""

# ruff: noqa: T201
import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path

import numpy as np
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image

from gaea_mcp import __version__
from gaea_mcp.config import get_config


async def run(session: ClientSession) -> None:
    init = await session.initialize()
    assert init.server_info.version == __version__
    tools = {t.name for t in (await session.list_tools()).tools}
    used = set()

    async def call(tool, action, **args):
        reply = await session.call_tool(tool, {"action": action, **args})
        text = reply.content[0].text
        assert not reply.is_error and not text.startswith('{"ok":false'), (tool, action, text[:400])
        used.add(tool)
        return json.loads(text) if args.get("detail") else text

    assert "PASS" in await call("gaea", "doctor")
    from gaea_mcp import setup
    from gaea_mcp.core.templates import templates_from_data
    from gaea_mcp.core.validator import check as validate_doc

    cfg = get_config()
    data, unmapped = map(json.loads, setup.build_current(cfg))
    templates = templates_from_data(data, unmapped)
    examples = [doc for origin, _, doc in setup.read_sources(cfg) if origin == "example"]
    assert examples
    for doc in examples:
        validate_doc(doc, cfg, templates)
    print(len(examples), "examples validated", flush=True)
    for gui, native in (("Flow", "FlowMap"), ("Math", "MathX"), ("TextureBaker", "TextureBaker")):
        desc = await call("catalog", "describe_node", name=gui, detail=True)
        assert desc["saved_type"] == native
    presets = [p["name"] for p in await call("catalog", "list_presets", detail=True) if p["builtin"]]
    assert len(presets) == 10
    built: dict[str, str] = {}
    for name in ["flow_math", "bake_normals", *presets]:
        if name in presets:
            await call("create", "from_preset", preset=name, seed=321, name=name, detail=True)
        else:
            bake = name == "bake_normals"
            middle = (
                {"type": "Mesher", "params": {"VerticesPerSide": 65}}
                if bake
                else {"type": "Flow", "params": {"Flow Length": 0.2}}
            )
            end = {"type": "TextureBaker"} if bake else {"type": "Math", "params": {"Expression": "1 - a"}}
            spec = {
                "name": name,
                "nodes": [
                    {"id": "m", "type": "Mountain", "params": {"Seed": 123}},
                    {"id": "x", **middle},
                    {"id": "y", **end},
                ],
                "edges": [
                    {"from": "m", "to": "x"},
                    {"from": "x", "to": "y", "to_port": "Mesher" if bake else "a"},
                ],
                "exports": [{"node": "y", "filename": "Node", "format": "PNG16"}],
            }
            await call("create", "from_spec", spec=spec, detail=True)
            await call("graph", "auto_layout", file=name)
            await call("files", "versions", path=name)
            if name == "flow_math":
                await call("graph", "save_macro", file=name, nodes=[102, 103], name="invert_flow")
                rows = await call("files", "list_macros", detail=True)
                macro = next(row for row in rows if row["name"] == "invert_flow")
                info = await call("files", "inspect_macro", path=macro["path"], detail=True)
                assert info["output"] == ["n103", "Out"]
                await call("graph", "insert_macro", file=name, name="invert_flow", node=101)
                await call("graph", "copy_properties", file=name, node=102, to=104)
                await call("graph", "add_tab", file=name, name="Extra")
                await call("graph", "rename_tab", file=name, node="Extra", name="Processed")
                await call("graph", "move_to_tab", file=name, nodes=[104, 105], name="Processed")
                assert "Processed | nodes 104, 105" in await call("graph", "list_tabs", file=name)
                await call("graph", "lock_preview", file=name, node=105)
                await call("graph", "set_underlay", file=name, node=101)
                await call("exports", "mark_node", file=name, node=105, filename="expanded", format="PNG16")
        if name == "alpine_peaks":
            await call("vars", "list", file=name)
            await call("exports", "list", file=name)
            before = await call("settings", "list", file=name, detail=True)
            result = await call("settings", "set_scale", file=name, width_m=4096, relief_m=706, detail=True)
            after = await call("settings", "list", file=result["file"], detail=True)
            assert after["scale"] == {"width_m": 4096, "relief_m": 706, "ratio": 0.17236328}
            assert after["build"] == before["build"]
        check = await call("inspect", "validate", file=name)
        assert re.search(r"\b0 errors\b", check), check
        start = await call("build", "start", file=name, resolution=512)
        job = re.search(r"job (\S+):", start)[1]
        for _ in range(240):
            await asyncio.sleep(1)
            status = await call("jobs", "status", job=job, detail=True)
            if status["state"] not in ("queued", "running"):
                break
        assert status["state"] == "done", status
        report = (await call("jobs", "report", job=job, detail=True))["report"]
        assert report["swarm"]["node_failures"] == 0 and report["swarm"]["result"] == "Success"
        assert report["swarm"]["node_ms"] and "terrain" not in report["nodes_built"]
        assert "Dummy" not in report["swarm"]["nodes"].values()
        assert all(entry["node"] is not None for entry in report["exports"]), report
        if name != "bake_normals":
            assert all(entry["written"] for entry in report["exports"]), report
        files = [Path(p) for p in (await call("jobs", "outputs", job=job, detail=True))["files"]]
        if name == "bake_normals":
            assert any(p.suffix == ".obj" and p.stat().st_size > 100 for p in files)
            normal = next(p for p in files if p.name.endswith("_Normals.png"))
            with Image.open(normal) as im:
                im.load()
                assert im.width >= 512 and len(im.getbands()) >= 3
        else:
            height = next(
                p for p in files if p.suffix.lower() == ".png" and p.read_bytes()[24:26] == bytes([16, 0])
            )
            with Image.open(height) as im:
                assert im.size == (512, 512) and im.getextrema()[0] < im.getextrema()[1]
            if name == "flow_math":
                assert {"FlowMap", "MathX"} <= set(report["swarm"]["nodes"].values())
                manifest_data = await call("jobs", "manifest", job=job, detail=True)
                assert manifest_data["job"]["id"] == job
                assert manifest_data["terrain"]["sha256"]
                assert len(manifest_data["outputs"]) >= 2
                bake_info = await call("inspect", "bake_state", file=name, detail=True)
                assert bake_info["gaea_major"] == 3
                # Compare the original and expanded subgraph at full 16-bit precision.

                original = next(p for p in files if p.name.startswith("Node"))
                expanded = next(p for p in files if p.name.startswith("expanded"))
                with Image.open(original) as a, Image.open(expanded) as b:
                    assert a.mode == b.mode and a.size == b.size
                    assert a.tobytes() == b.tobytes()
                await call("preview", "stats", job=job)
                assert "outputs of" in await call("preview", "stats", job=job, output="all")
                assert "3D" in await call("preview", "render3d", job=job, elevation=20, sun=[90, 30])
                assert "identical" in await call(
                    "preview", "compare", file=str(original), others=[str(expanded)]
                )
                await call("images", "make_mask", image_path=str(height), mode="slope", low=20, high=60)
        if name != "bake_normals":
            assert "scale:" in (looked := await call("preview", "sheet", job=job)), looked
            assert "Gaea's default" not in looked  # the scale came from the build
            built[name] = job
        print(name, "PASS", len(files), "files", status["seconds"], "s", flush=True)
    alpine, volcano, hills = (built[n] for n in ("alpine_peaks", "volcano", "rolling_hills"))
    text = await call("preview", "compare", job=alpine, others=[volcano, hills], output="Height")
    assert text.startswith("3 builds"), text
    text = await call("preview", "compare", job=alpine, others=[volcano], output="Height")
    assert "B - A" in text and "volume" not in text and "different scales" in text, text
    await check_mixer(call)
    await check_tiles(call)
    await check_from_heightmap(call)
    assert used == tools, tools - used
    print(len(used), "MCP tools exercised")


async def check_mixer(call) -> None:
    """Red base, green layer: Combine must mix them by the mask; Mixer is known to return the base."""
    from gaea_mcp.core.imaging import load_image

    def flat(ident: str, color: list[float]) -> dict:
        return {
            "id": ident,
            "type": "Colorize",
            "name": ident,
            "params": {"Mode": "Flat", "Swatch": color, "Mask": "None"},
        }

    names = ("base", "layer", "mask", "combine", "mixer")
    spec = {
        "name": "mix",
        "nodes": [
            {"id": "m", "type": "Mountain", "params": {"Seed": 123}},
            flat("base", [0.8, 0.05, 0.05]),
            flat("layer", [0.05, 0.8, 0.05]),
            {"id": "mask", "type": "Slope", "params": {"Range": [20.0, 90.0], "Falloff": 6.0}},
            {"id": "combine", "type": "Combine", "params": {"Ratio": 1.0}},
            {"id": "mixer", "type": "Mixer"},
        ],
        "edges": [
            {"from": "m", "to": "base"},
            {"from": "m", "to": "layer"},
            {"from": "m", "to": "mask"},
            {"from": "base", "to": "combine"},
            {"from": "layer", "to": "combine", "to_port": "Input2"},
            {"from": "mask", "to": "combine", "to_port": "Mask"},
            {"from": "base", "to": "mixer"},
            {"from": "m", "to": "mixer", "to_port": "Terrain"},
            {"from": "layer", "to": "mixer", "to_port": "Layer15"},
        ],
        "exports": [{"node": n, "filename": n, "format": "PNG16"} for n in names],
    }
    await call("create", "from_spec", spec=spec, detail=True)
    start = await call("build", "start", file="mix", resolution=512)
    assert "use Combine" in start, start
    job = re.search(r"job (\S+):", start)[1]
    for _ in range(240):
        await asyncio.sleep(0.5)
        status = await call("jobs", "status", job=job, detail=True)
        if status["state"] not in ("queued", "running"):
            break
    assert status["state"] == "done", status
    files = (await call("jobs", "outputs", job=job, detail=True))["files"]
    found = {Path(p).stem.removesuffix("_Out"): load_image(p).data for p in files}
    mask = np.atleast_3d(found["mask"])[..., :1]
    assert mask.min() < 0.1 and mask.max() > 0.9, "the mask selects nothing"
    wanted = found["base"] * (1 - mask) + found["layer"] * mask
    assert np.abs(found["combine"] - wanted).max() < 0.01
    print("Combine PASS: mixes by the mask", flush=True)
    if np.abs(found["mixer"] - found["base"]).max() < 0.01:
        print("Mixer: still returns the base color (known Swarm defect, mixer_swarm)", flush=True)
    else:
        print("Mixer: NOW CHANGES THE COLOR. Check it, then review the mixer_swarm warning", flush=True)


async def check_tiles(call) -> None:
    """The tiles put back together are the picture of a normal build (names and sizes are not enough)."""
    from gaea_mcp.core.imaging import load_image

    async def build(name: str) -> dict[str, np.ndarray]:
        start = await call("build", "start", file=name, resolution=1024)
        job = re.search(r"job (\S+):", start)[1]
        for _ in range(240):
            await asyncio.sleep(0.5)
            status = await call("jobs", "status", job=job, detail=True)
            if status["state"] not in ("queued", "running"):
                break
        assert status["state"] == "done", status
        files = (await call("jobs", "outputs", job=job, detail=True))["files"]
        return {Path(p).stem: load_image(p).data for p in files}

    spec = {
        "name": "tiled",
        "nodes": [{"id": "m", "type": "Mountain", "params": {"Seed": 123}}],
        "edges": [],
        "exports": [{"node": "m", "filename": "H", "format": "PNG16"}],
    }
    await call("create", "from_spec", spec=spec, detail=True)
    (whole,) = (await build("tiled")).values()
    await call("settings", "set_build", file="tiled", tiles=2, tiled=True)
    tiles = await build("tiled")
    assert len(tiles) == 4, list(tiles)
    joined = np.block([[tiles[f"H_Out_y{y}_x{x}"] for x in range(2)] for y in range(2)])
    assert joined.shape == whole.shape and np.abs(joined - whole).max() < 0.001
    print("tiles PASS: identical to the normal build", flush=True)


async def check_from_heightmap(call) -> None:
    """``create from_heightmap`` with default options must build cleanly at 512 px."""
    with tempfile.TemporaryDirectory(prefix="gaea-mcp-hm-") as hm_tmp:
        hm_path = Path(hm_tmp) / "input_height.png"
        ramp = np.tile(np.linspace(0, 60000, 128, dtype=np.uint16), (128, 1))
        Image.fromarray(ramp).save(hm_path)
        created = await call(
            "create", "from_heightmap", image_path=str(hm_path), name="from_hm_check", detail=True
        )
        start = await call("build", "start", file=created["file"], resolution=512)
        job = re.search(r"job (\S+):", start)[1]
        for _ in range(240):
            await asyncio.sleep(0.5)
            status = await call("jobs", "status", job=job, detail=True)
            if status["state"] not in ("queued", "running"):
                break
        assert status["state"] == "done", status
        print("from_heightmap PASS: built cleanly at 512 px", flush=True)


async def main():
    if get_config().major != 3:
        raise SystemExit("Set GAEA_PATH to a licensed Gaea 3 installation.")
    with tempfile.TemporaryDirectory(prefix="gaea-mcp-integration-") as tmp:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "gaea_mcp.cli"],
            env={**os.environ, "GAEA_MCP_HOME": tmp, "GAEA_PATH": str(get_config().gaea_path)},
        )
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as session:
                await run(session)


if __name__ == "__main__":
    asyncio.run(main())
