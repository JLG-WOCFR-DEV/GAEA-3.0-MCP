# GAEA 3.0 - MCP

An MCP server that lets Claude and Codex create, edit and build **QuadSpinner Gaea 3** (and Gaea 2) terrains for you.

Claude plans a terrain as a small graph, the server writes a `.terrain` file Gaea accepts, builds it
headless with `Gaea.Swarm.exe`, and returns pictures and measurements so Claude can check the result and iterate.

**What it can do**

- Create terrains from a text description (10 presets with knobs), from a graph spec, or from a height
  map, DEM, sketch or aerial picture.
- Read, explain, edit and validate `.terrain` files: nodes, wires, parameters, modifiers, groups,
  notes, portals, variables, bindings, export marks, build settings, regions.
- Build with Swarm as background jobs (single builds, variations, parameter sweeps, regions) and show
  what came out: 3D views, masks on the relief, before / after in metres, and statistics.
- Prepare images and convert build outputs (RAW16 for Unreal, packages for Unity, Blender, Houdini).
- Turn a build into a Blender scene in true metres, reopened and measured.
- Keep everything versioned in a sandbox; nothing is overwritten.

13 tools, short results (15 lines at most), MCP over stdio. No Gaea files are included: the server
uses your own Gaea install at runtime.

**Version 2.6.0** ([changelog](CHANGELOG.md) · [Feuille de route](ROADMAP.md)) · MIT

**GAEA 3.0 - MCP** — Gaea 3.0 port, v2.x evolution & maintenance by **Jérôme Le Gousse** ([JLG-WOCFR-DEV/GAEA-3.0-MCP](https://github.com/JLG-WOCFR-DEV/GAEA-3.0-MCP)).
Originally created for Gaea 2 by Thilothaman Viswesvaran — thiloth.studio@gmail.com. See [Gaea 3](#gaea-3) below.

## Requirements

- Windows 10 or 11
- A licensed **Gaea 3** install (tested with 3.0.0.3000 Pro) or **Gaea 2** (tested with 2.3.0.1)
- **Claude Desktop** and/or **Claude Code**
- Internet on the first start (uv downloads Python and the dependencies once)

Not affiliated with or endorsed by QuadSpinner.

## Install

### 1. Install uv

uv is the small tool that runs the server. Open **PowerShell** and run:

```powershell
winget install astral-sh.uv
```

If `winget` is not available, use this instead:

```powershell
powershell -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Close PowerShell, open it again, and check that it works:

```powershell
uv --version
```

It should print a version number.

### 2. Get the MCP

Pick one:

- **Download:** on the GitHub page click **Code → Download ZIP**, then extract the ZIP anywhere,
  for example `D:\Tools\gaea-mcp`.
- **Or clone:**
  ```powershell
  git clone https://github.com/JLG-WOCFR-DEV/GAEA-3.0-MCP D:\Tools\gaea-mcp
  ```

Any drive works, and spaces in the path are fine. Remember the folder: you need it in step 4.

### 3. Open the Claude Desktop config

In Claude Desktop: **Settings → Developer → Edit Config**. This opens `claude_desktop_config.json`.

If you need to find the file by hand, it is in one of these folders:

- `%APPDATA%\Claude`
- Microsoft Store app: `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude`

### 4. Paste the gaea-mcp entry

Put this in the file (also in [`examples/claude_desktop_config.json`](examples/claude_desktop_config.json)):

```json
{
  "mcpServers": {
    "gaea-mcp": {
      "command": "uv",
      "args": ["--directory", "D:\\Tools\\gaea-mcp", "run", "gaea-mcp"],
      "env": {
        "GAEA_PATH": "C:\\Program Files\\QuadSpinner\\Gaea 3",
        "GAEA_MCP_HOME": "D:\\GaeaMCP"
      }
    }
  }
}
```

If the file already has an `"mcpServers"` block, add only the `"gaea-mcp": { … }` part inside it.

| Line | Meaning |
|---|---|
| `"command": "uv"` | The program that starts the server. |
| `"D:\\Tools\\gaea-mcp"` | **Change this** to the folder from step 2. |
| `GAEA_PATH` | Optional. The folder that contains `Gaea.Swarm.exe`. Only needed if Gaea is not found automatically. |
| `GAEA_MCP_HOME` | Optional. Where the server keeps its files. Default: `<Documents>\gaea-mcp`. |

You can delete the whole `"env"` block if you do not need it (also remove the comma before it).

**Backslashes must be doubled in JSON:** write `D:\\Tools\\gaea-mcp`, not `D:\Tools\gaea-mcp`.

**If uv is not found** (the server does not appear, or "spawn uv ENOENT"): run `where.exe uv` in
PowerShell and use the full path it prints as `command`, for example
`"command": "C:\\Users\\<you>\\.local\\bin\\uv.exe"`.

**If several clients share this folder** (Claude Desktop, Claude Code, Codex), or if you update it with git:
`uv run` may reinstall the server at each start, and Windows refuses while another client has it open
(`failed to remove file … gaea-mcp.exe`, `os error 32`). Run `uv sync --locked` once in the folder, then start
Python itself, which installs nothing:

```json
{ "command": "D:\\Tools\\gaea-mcp\\.venv\\Scripts\\python.exe", "args": ["-m", "gaea_mcp"] }
```

After an update, quit the clients and run `uv sync --locked` again.

### 5. Restart Claude Desktop

Closing the window is not enough. Right-click the Claude icon in the **system tray** (next to the
clock), choose **Quit**, then open Claude Desktop again.

The first start takes 1–3 minutes: uv downloads Python and the dependencies, and the server finds
Gaea, creates its data folder and builds its node data from your Gaea install (in the background).

### 6. Check

Ask Claude:

> Run gaea doctor

It should say **PASS**. If it says "setting up", wait a moment and ask again.

## Claude Code

- **Claude Code inside Claude Desktop** reads the same entry. Nothing else to do.
- **Claude Code CLI:** run this once (change the folder):
  ```powershell
  claude mcp add gaea-mcp -- uv --directory "D:\Tools\gaea-mcp" run gaea-mcp
  ```
  Add `--env GAEA_PATH="C:\Program Files\QuadSpinner\Gaea 3"` before the `--` if Gaea is not found.
- **Per project:** save [`examples/claude_code.mcp.json`](examples/claude_code.mcp.json) as `.mcp.json`
  in your project folder.

**Without downloading anything** (needs git; for a private repository also git credentials), use this
as the entry instead:

```json
{ "command": "uvx", "args": ["--from", "git+https://github.com/JLG-WOCFR-DEV/GAEA-3.0-MCP", "gaea-mcp"] }
```

## First prompts to try

1. "Run gaea doctor and tell me if anything is missing."
2. "Make a snowy volcanic island, seed 42."
3. "Build it at 1024 and show me the preview."
4. "Insert a Thermal node between Mountain and Erosion2, then build again."
5. "Convert the height map of the last build to RAW16 for Unreal."

## Where files go

The data folder is created on the first start. By default it is `<Documents>\gaea-mcp` (your real
Documents folder, OneDrive included):

```
<Documents>\gaea-mcp\
├─ workspace\sandbox\<YYYY-MM-DD>\   terrains, builds\, previews\, inputs\, packages\
├─ workspace\projects\<project>\     promoted results
├─ workspace\macros\                 installed .macro files
├─ data\                             node data built from your Gaea (rebuilt when Gaea changes)
├─ logs\
└─ config.toml                       optional
```

The repository folder and the Gaea folder are never written to.

### Sandbox and promote

1. **New files go to the sandbox**: every `create` writes `<name>_v001.terrain` into today's sandbox
   folder, every edit the next version (`_v002`, …). `graph undo` gives you the file before.
2. **Your own files, anywhere**: give any full path (any drive, any folder) to read or edit a
   `.terrain`. An edit saves the new version **next to your file** (`canyon.terrain` →
   `canyon_v001.terrain`); your file itself is never changed.
3. **Build and look**: `build start` → `jobs status` → `preview sheet`. Build outputs always go to the
   sandbox.
4. **Keep what you like**: `files promote path=alpine project=alps` copies the terrain and the outputs
   of its newest build into `projects\alps` as the next version. `project` can also be any full folder
   path. The sandbox original stays.
5. **Pin and clean**: `files pin` protects an item; `files sandbox_clean` lists what is older than the
   retention (a dry run) and removes it only with `dry_run=false`, after asking you. Today's folder and
   pinned items are never removed.

Safety rules that always hold: no existing file is overwritten (except a project version with
`promote overwrite=true`, after your yes), terrains are archived instead of deleted (`files archive` /
`unarchive`; only the sandbox clean-up removes files, after your yes), and nothing is ever written
into the Gaea install folder or into the repository folder. A folder that receives terrains also gets a
small `.history.json` (what `graph undo` reads).

## Configuration

Nothing needs to be configured. What the server uses, and how to change it:

| What | Default | Change it with |
|---|---|---|
| Gaea folder | `GAEA_PATH`, else the Windows uninstall entry of Gaea 3 or Gaea 2, else `%ProgramFiles%\QuadSpinner\Gaea 3` (then `Gaea 2`) | `GAEA_PATH` |
| Data folder | `<Documents>\gaea-mcp` (your real Documents folder, OneDrive included) | `GAEA_MCP_HOME` |
| Sandbox | `<data folder>\workspace\sandbox` | `GAEA_MCP_SANDBOX_DIR` |
| Projects | `<data folder>\workspace\projects` | `GAEA_MCP_PROMOTE_DIRS` (several, separated by `;`) |
| Logs | `<data folder>\logs\gaea-mcp.log` | `GAEA_MCP_LOG_DIR` |
| Sandbox upkeep | 14 days retention, warning above 10 GB | `GAEA_MCP_SANDBOX_RETENTION_DAYS`, `GAEA_MCP_SANDBOX_MAX_GB` |
| Builds | 1200 s timeout, 1024 px drafts, 512 px previews | `GAEA_MCP_BUILD_TIMEOUT_S`, `GAEA_MCP_DRAFT_RESOLUTION`, `GAEA_MCP_PREVIEW_SIZE` |
| Sleep | the PC does not fall asleep during a build; the screen may turn off | `GAEA_MCP_KEEP_AWAKE` (`0` to allow sleep) |

Set environment variables in the `env` block of the MCP entry. Or write the same names in lower case,
without the `GAEA_MCP_` prefix, into an optional `config.toml` in the data folder; environment variables
override the file:

```toml
gaea_path = "H:\\Softwares\\Gaea 3"
promote_dirs = ["D:\\Terrains\\projects"]
build_timeout_s = 1800
```

`gaea config` shows the values in use.

## Confirmations

These actions never run without your yes:

| Action | What you are asked |
|---|---|
| Writing into a folder outside the data folder for the first time (`files allow_folder`) | the folder; asked once per folder |
| `files promote` into a folder outside the data folder | the folder |
| `files promote overwrite=true` over an existing project version | which version and output files are replaced |
| `files sandbox_clean dry_run=false` | the items that would be removed for good, and their size |
| `files archive` | the terrains, the number of paths and their size |
| `settings delete_region` | the region, its size and the file |
| `build` at 8192 px or more, `build region` | the file, the size, the most it can write |

How you are asked depends on the client:

- **With MCP elicitation**: a dialog. Decline, cancel or an unticked box means nothing happens.
- **Without it** (no dialog appears): the tool refuses with `confirm_required` and one line that says
  exactly what would happen. Claude asks you in the chat and, only after your yes, calls the tool again
  with `confirm=true`. Nothing proceeds silently.

Errors are one line of JSON with a `fix` that says what to do next:

```json
{"ok":false,"code":"unknown_node","message":"No node named 'Mountan'","fix":"did you mean Mountain, MountainSide, MountainRange?"}
```

## The 13 tools

Each tool takes an `action`. You do not call them yourself; the prompts show what to ask for.

| Tool | Actions | Example prompt |
|---|---|---|
| `gaea` | `info`, `doctor`, `logs`, `config` | "Run gaea doctor and tell me if anything is missing." |
| `catalog` | `list_nodes`, `describe_node`, `search_examples`, `list_presets`, `list_modifiers` | "Which parameters does the Erosion2 node have?" |
| `create` | `from_spec`, `from_preset`, `from_heightmap`, `from_dem`, `from_reference` | "Make a snowy volcanic island, seed 42." |
| `inspect` | `summary`, `explain`, `find_nodes`, `trace_up`, `trace_down`, `diff`, `validate`, `bake_state` | "Explain what `D:\Work\canyon.terrain` does, node by node." |
| `graph` | `add_node`, `remove_node`, `duplicate_node`, `replace_node`, `connect`, `disconnect`, `insert_between`, `insert_chokepoint`, `set_param`, `bypass`, `unbake`, `rename`, `set_shape`, `bookmark`, `add_portal`, `group`, `rename_group`, `ungroup`, `add_note`, `add_modifier`, `reorder_modifiers`, `set_expression`, `auto_layout`, `list_tabs`, `add_tab`, `rename_tab`, `move_to_tab`, `set_position`, `lock_preview`, `set_underlay`, `ignore_underlay`, `copy_properties`, `save_macro`, `insert_macro`, `undo`, `redo` | "Insert a Thermal node between Mountain and Erosion2 in `alpine`." |
| `vars` | `list`, `add`, `set`, `bind`, `unbind`, `add_var_node`, `expose_knobs` | "Expose the Erosion2 duration of `alpine` as a variable called `age`." |
| `exports` | `list`, `mark_node`, `mark_port`, `add_export_node`, `apply_preset`, `to_blender` | "Make a Blender scene from the last build of `alpine`." |
| `settings` | `list`, `set_build`, `set_scale`, `save_profile`, `apply_profile`, `add_region`, `rename_region`, `color_region`, `delete_region` | "Set `alpine` to 4096 and add a region at the top-left quarter." |
| `build` | `start`, `variations`, `sweep`, `region` | "Build `alpine` at 1024." |
| `jobs` | `status`, `cancel`, `queue`, `outputs`, `report`, `manifest`, `estimate` | "How long would `alpine` take at 4096?" |
| `preview` | `image`, `stats`, `render3d`, `overlay`, `sheet`, `compare` | "Compare the last build with the DEM it was made from." |
| `images` | `prepare`, `inspect_dem`, `make_mask`, `crop`, `convert_output`, `package` | "Convert the height map of the last build to RAW16 for Unreal." |
| `files` | `list`, `versions`, `restore`, `rename`, `archive`, `unarchive`, `open_in_gaea`, `open_folder`, `save_as_preset`, `list_macros`, `inspect_macro`, `install_macro`, `sandbox_list`, `pin`, `unpin`, `promote`, `sandbox_clean`, `sandbox_size`, `cache_clean`, `allow_folder` | "Promote `alpine` with its height map into `D:\Terrains\alps`." |

There are also two MCP prompts, `terrain-from-text` and `terrain-from-image`, and the resources
`gaea://node/{name}` and `gaea://example/{name}`.

## Physical scale for LiDAR and DEMs

Use `settings` with the following arguments to save a new terrain version at the measured scale.

```json
{"action":"set_scale","file":"canyon","width_m":4096,"relief_m":705.86,"detail":true}
```

Read back the values using `settings list detail=true` and check `scale`. Width is the horizontal
extent of the square terrain in metres. Relief is the vertical span represented by normalized
heights 0 through 1. Keep the elevation at 0 separately. Changing scale preserves pixel resolution,
regions and profiles. Rebuild to update slope-dependent results.

Use the same pair on `create from_heightmap`, `from_dem` or a non-photo `from_reference` import.
For `create from_spec`, include both fields inside `spec`. Omit both to keep the default scale.
Supply the extent after any crop. Saved presets keep a valid scale and inserted graph macros
inherit their destination's scale.

## From a survey to Blender (2.5)

| Step | Call | Result |
|---|---|---|
| 1 | `create from_dem image_path=…tif` | a graph that writes the survey untouched, plus cliff, deposit and flow masks |
| 2 | `build start`, `jobs status` | the files, and how far the relief moved from the survey, in metres |
| 3 | `exports to_blender file=<job or terrain> save_to=<project>` | `<name>_blender\<name>.blend`, its `maps` folder and a picture |

- **Scene.** x is east, y is north, z = 0 is height 0 of the map; the base altitude, the EPSG code and the
  coordinates of the centre are custom properties of the `Terrain` object. The relief is a modifier that reads
  the height map: change *Vertices* for a lighter or a finer grid. `sun=[azimuth, elevation]` in degrees.
- **River.** Found from edge to edge and opened where the survey covers it; `river=false` leaves it out. A
  survey records the surface of the water, so the depth of the bed is invented (0.8 m). To correct the
  course: `images make_mask mode=river image_path=…Height_Out.png river_from=[x,y] river_to=[x,y]`.
- **Not in the scene:** trees, sculpted cliffs, and the land around the tile.
- An existing scene is never overwritten. A folder outside the data folder needs your yes once.

## Visual feedback (2.4)

All pictures are drawn from the files Swarm wrote, at the width and relief of the terrain. Gaea's window
is not used, and every picture comes with its numbers.

| Call | What it shows |
|---|---|
| `preview sheet job=…` | 3D view, hillshade, colour (or slopes) and masks in one picture |
| `preview render3d job=… azimuth=200 elevation=30 zoom=2 target=[0.4,0.6]` | the terrain in perspective; `drape`: `auto`, `none`, `masks` or an output |
| `preview render3d job=… eye=[0.58,0.31] target=[0.31,0.93] eye_height_m=60` | the view from inside the terrain |
| `preview overlay job=… masks=["Cliffs","Water"]` | masks on the relief, coverage, overlaps; faint masks are brightened in the picture only |
| `preview compare job=<before> others=["<after>"]` | both, their difference in metres, moved volume |
| `preview compare job=… others=["input"]` | how far the build moved from the DEM it imports |
| `preview compare job=… others=["…","…"]` | 3 to 8 builds side by side, for a sweep or variations |
| `preview stats job=… output=all` | one line per output, with warnings |

Positions are fractions of the picture from its top-left corner, bearings are degrees from its top edge.
`stats` and `compare` take `detail=true` for JSON. If the scale of a picture is unknown, the result says
so: pass `width_m` and `relief_m`.

Erosion moves a surveyed relief a lot: on a 4096 m LiDAR tile, `Erosion2` at its lowest duration still
moved 5% of the ground by more than 22 m. `create from_dem` therefore writes the height before the erosion,
which only makes its flow and deposit masks.

## Reproducible DEM imports, build manifests, Bake & project cache (2.3)

- **GeoTIFF metadata (`images inspect_dem`, `create from_dem`).** Distinguishes raster pixel
  dimensions, sample spacing (native units and metres), and physical terrain width. Reads
  `ModelPixelScaleTag`, `ModelTiepointTag`, `ModelTransformationTag`, GeoKeys (projected vs
  geographic CRS, EPSG, linear/angular units) and `GDAL_NODATA`, and records every crop, pad,
  resampling filter and NoData fill into a `<prepared>.meta.json` sidecar. `width_m` is
  auto-applied **only** when the CRS is projected with metric/linear units and isotropic square
  or cropped/padded extent; geographic (degree) and stretched rasters require explicit `width_m`.
- **Reproducible build manifests (`build_manifest.json`, `jobs manifest`).** Every completed build
  writes `build_manifest.json` next to its outputs with terrain SHA-256, physical scale,
  `base_altitude_m`, `max_altitude_m`, original `source_relief_m` (preserved even after erosion),
  16-bit quantization step, inputs + sidecar metadata, every output mapped to its node and port,
  and an explicit `unknown_fields` list for any unavailable metadata.
- **Bake state & resolution (`inspect bake_state`, `settings set_build bake_resolution=…`, `graph unbake`).**
  Reads build/bake/preview/HD resolutions, runtime cache flags, baked/overridden nodes and cache
  inventories. Because Swarm 3.0.0.3000 does not populate Gaea's bake cache headlessly (and fails
  without `--IgnoreCache` on uncached `Baked` nodes), headless node baking is intentionally not
  exposed; `graph unbake` clears `StateOverride="Baked"` cleanly.
- **Project cache preview & confirmed cleanup (`files cache_clean`).** Classifies a project or
  sandbox day folder into `terrains`, `inputs`, `outputs` (all protected) and `regenerable_cache`
  (previews, `.build.terrain` copies, `.tmp`/`.cache`/`.bak`, local cache directories). Refuses
  shared/protected/unknown directories, symlinks/junctions escaping the project, and paths in use
  by active builds. Defaults to `dry_run=true` and requires explicit user confirmation for
  `dry_run=false`.

## Gaea 3

The server works with the Gaea it finds: a Gaea 3 install gets Gaea 3 files, a Gaea 2 install Gaea 2 files.
What changes with Gaea 3 (3.0.0.3000 Pro, every point below checked with test builds):

- **File format.** New terrains use Gaea 3's layout: the nested `BuildDefinition` (`Sizing`, `Tiles`,
  `Output`…), `Directives` on every node, `DisplayName` on ports. Build settings keep their Gaea 2 names
  in the tools (`Resolution`, `NumberOfTiles`…) and are written where Gaea 3 keeps them.
- **Node data.** On 3.0.0.3000 Pro with 37 examples and no local captures, **170 of 176 catalog
  entries** resolve to templates. This counts catalog names once and excludes the extra class `Edge`.
  The server combines saved examples with baseline templates and class metadata checked using
  `scripts/check_g3_baseline.py`. Coverage measures available templates. Each node may need a
  specific input graph, asset or license.
- **Names and ports.** Use `Flow` or `FlowMap`, `Math` or `MathX`, and `TriplanarDisplace` or
  `TriplanarDisplacement`. A wire to the Math input
  `a` is saved as `In`. For baked normals, connect Mountain → Mesher → TextureBaker. Set
  `Mesher.VerticesPerSide` to 65 for a small test mesh. Check `jobs outputs` for the OBJ and normals.
- **Parameters.** `catalog describe_node name=Mountain detail=true` exposes saved keys, slider
  ranges, and `choose_key` options when multiple saved keys share the same GUI label (such as
  `Erosion2` `Discharge Angle`). Setup reads 917 numeric ranges and `[Name]` labels from the shipped
  metadata. The validator warns outside
  a slider range and keeps the value, including large seeds found in Gaea examples. It rejects
  non-finite numbers, integers outside Int32, fractional integers and invalid RGB components.
- **Portable graph macros & native `.macro` inspection.** `graph save_macro` / `insert_macro` save
  and expand reusable subgraphs as `.graph.json` files in `<workspace>\macros` with fresh node IDs.
  `files inspect_macro` inspects both `.graph.json` fragments and native `.macro` zip archives
  (checking `metadata.json`, `data.bin`, and missing `DependentMacros`).
- **Reports.** `jobs report detail=true` includes the Swarm result, node IDs, compute times in
  milliseconds and a `written` flag for each announced file. A missing file triggers a warning.
  Swarm may announce a generic output for TextureBaker and write only the normals and mesh.
- **Gaea 2 nodes in specs and presets** are rewritten (`core/g3compat.py`, reported as warnings):
  SatMap → Colorize (SatMaps, the same gradient through Gaea's `LegacyIndexGuide.json`), Tint / CLUTer
  → Colorize, Autolevel → Adjust, File → Import, Thermal2 → Thermal, DuneSea → Sand. Gaea 2 keys a
  Gaea 3 node lost (Mountain `ReduceDetails`) are dropped. All 10 presets build on Gaea 3.
- **PNG formats.** Gaea 3.0's Swarm names PNG formats by bits per pixel: `PNG8` writes an 8-bit palette,
  `PNG16` 8-bit RGB, `PNG64` 16 bits per channel. The tools keep the usual names (PNG16 = 16-bit height
  map, PNG8 = 8-bit mask or colour) and write the Gaea 3 value into the file.
- **Swarm 3** ignores `--BuildPath` and writes to the file's `Output.Destination`: each build runs on a
  copy of the terrain (`.build.terrain` in the build folder) that points there. `--Report` needs Gaea
  Enterprise and is not used; the `report.txt` every build writes, and Swarm's console (`swarm.txt`),
  give the result, the nodes built and the failures.

## Compatibility

Tested on Gaea 3.0.0.3000 (Pro) and Gaea 2.3.0.1 (Enterprise). Other versions untested — node data is rebuilt
automatically when the Gaea version changes; check with the gaea tool's doctor action. Gaea 1.x not
supported. Community edition untested (may limit command-line builds). Tested with Claude Code and
Claude Desktop over stdio; other MCP clients untested.

Python 3.11 or newer (uv installs it for you).

## Known limits

- **Gaea 3 has six catalog entries without a verified template.** Swarm 3.0.0.3000 rejected the
  test graphs for CutNoise, FileSequence, Pond and SpectralEmbedder during preparation. For one
  frame of a sequence, use Import with the exact image path. Macro needs an installed definition.
  MacroName has no matching standalone class. Saved captures can teach the server a file layout,
  but Swarm must still support the node. Use `catalog list_nodes detail=true` to check availability.
  **Gaea 2: Object, TileInput and MacroPort are not supported**: no Gaea-saved sample exists to learn them from.
  To teach the server another node type, save a terrain that contains it from Gaea into
  `<data folder>\data\captures` and restart.
- **Some nodes are non-repeatable**: Crumble, Dusting, Erosion, FlowMap, Halftone, Outcrops, Scree,
  Shrubs, SuperColor, TextureBase, Texturizer, Trees, Unity, Unreal and Wizard give slightly different
  pixels on every build, even with a fixed seed.
- **Reseed and Equalize can fail in certain setups**: Reseed right after a node without a Seed
  parameter, Equalize on a constant input. The validator warns (`reseed_no_seed`,
  `equalize_flat_input`).
- **No live control of the open Gaea window**: the server works on files and headless builds. Open a
  result with `files open_in_gaea`.
- **Mixer** supports up to 15 layers (`Layer1`..`Layer15`) with blend modes, visibility, order, and
  duplicate-port validation. On Gaea 3.0.0.3000, Swarm can return the base `In` color unchanged for
  Mixer builds (even on Gaea's own Mixer example); the validator warns (`mixer_swarm`). Parameter
  ranges are available for a subset of Gaea 3 settings. Parameters never seen in a saved file are
  accepted with an "unverified key" warning.
- Swarm builds powers of two from 512 px up.
- A photo is not turned into a height map: `create from_reference kind=photo` answers with a checklist.

## Troubleshooting

| Problem | What to do |
|---|---|
| **Gaea not found** (`gaea_not_found` from every tool) | Add `"env": { "GAEA_PATH": "…" }` to the MCP entry, pointing to the folder containing `Gaea.Swarm.exe`. Restart Claude. |
| **uv not found** (the server does not appear, or "spawn uv ENOENT") | Use the full path of `uv.exe` as `command`, for example `C:\\Users\\<you>\\.local\\bin\\uv.exe` (`where.exe uv` prints it). Restart Claude. |
| **"Setting up, try again in a few seconds"** (`setting_up`) | Wait. The first start builds the node data from your Gaea install. Ask again a moment later; `gaea doctor` shows the setup status. |
| **Swarm errors** (`build_failed`, `swarm_crashed`, `build_timeout`) | Ask for `gaea doctor` and `gaea logs`. `jobs report` names the failing node and the log lines. Build once more; lower the resolution; check that the terrain opens in Gaea (`files open_in_gaea`). A licence problem shows in the report too: Swarm needs the same licence as Gaea. |
| **Many "Gaea Diagnostics" windows** | The Gaea window crashed, not a build. It happens when the PC goes to sleep with Gaea open: the 3D view loses the graphics card and Gaea opens one window per failed attempt. Close them, and close Gaea before leaving the PC. `gaea doctor` shows the last crash and how many windows remain. |
| **The server does not start** | Run `uv --directory "D:\Tools\gaea-mcp" run gaea-mcp doctor` in a terminal: it prints every check. The log is `<data folder>\logs\gaea-mcp.log` (`gaea logs`). |
| **`confirm_required`** | Not an error: Claude must ask you first. Say yes or no in the chat. |

`gaea-mcp --version` prints the version; `gaea-mcp doctor` runs the checks from a terminal.

## Updating

1. Download the new ZIP and extract it over the old folder, or run `git pull` in the folder.
2. Quit Claude Desktop from the tray and open it again.

Your data folder and settings are kept.

## Uninstall

1. Remove the `"gaea-mcp"` entry from `claude_desktop_config.json` (CLI: `claude mcp remove gaea-mcp`).
2. Restart Claude.
3. Delete the gaea-mcp folder.
4. Delete the data folder (`<Documents>\gaea-mcp`, or your `GAEA_MCP_HOME`). Copy out any terrains you
   want to keep first.

## Development

```powershell
uv run pytest        # needs neither Gaea nor any Gaea file
uv run ruff check .
# Optional, Windows with licensed Gaea 3. Uses a temporary workspace and 12 real 512 px builds.
uv run python scripts/check_g3_mcp.py
```

## License

[MIT](LICENSE).

GAEA 3.0 - MCP — Gaea 3.0 port & v2.x development by **Jérôme Le Gousse** (JLG-WOCFR-DEV).
Original Gaea 2 creator: Thilothaman Viswesvaran — thiloth.studio@gmail.com.

Gaea is a product of QuadSpinner. This project is not affiliated with or endorsed by QuadSpinner.
