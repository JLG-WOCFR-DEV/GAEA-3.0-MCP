# Changelog

**GAEA 3.0 - MCP** — Gaea 3.0 port & v2.x development by **Jérôme Le Gousse** (JLG-WOCFR-DEV).
Original Gaea 2 creator: Thilothaman Viswesvaran — thiloth.studio@gmail.com.

## 2.6.0 — 2026-12-23

- **The PC stays awake during a build.** Windows counts a computing PC with nobody at the keyboard as idle, and
  its sleep stopped long builds. Each build worker now asks for no automatic sleep and releases the request at
  the end. The screen may still turn off, and sleep asked by hand still works. `GAEA_MCP_KEEP_AWAKE=0` turns it off.
- **Sleep is not counted in the build limit.** If the PC sleeps anyway, the limit (`GAEA_MCP_BUILD_TIMEOUT_S`) counts
  only the time it was awake; before, a healthy build could be stopped at wake-up. `jobs status` says how long
  the PC slept.
- **`gaea doctor` reports crashes of the Gaea window** (`core/crashes.py`): the last one of the past 7 days, its
  cause when it is known (the 3D view losing the graphics card at sleep), and the Diagnostics windows still open.
  It closes nothing.

## 2.5.0 — 2026-12-22

- **`create from_dem` keeps the survey (`style=faithful`, now its default).** The height map and the colour
  are written from the untouched relief; the erosion only makes the `Mask_Deposits` and `Mask_Flow` masks, a
  slope node makes `Mask_Cliffs`. **Before, `from_dem` eroded the relief (`natural`): pass `style=natural` for
  the former result.** On a 4096 m LiDAR tile 95% of the terrain is within 0.55 m of the survey at 1024 px
  and within 0.005 m at 4096 px; with the mildest erosion that figure is above 60 m.
- **Deformation in the manifest and in `jobs status`.** Every build with one imported height map gets a
  `fidelity` block (median, 95th percentile and largest distance in metres). Above the limit (0.2% of the
  relief, at least 1 m; `GAEA_MCP_DEFORMATION_WARN_M` to choose another) the status is a warning.
- **`images make_mask mode=river`** (`core/river.py`): the river bed followed from edge to edge, in one piece,
  with a level that only falls. Written with a height map whose bed is opened where the survey covers it.
  `river_from`, `river_to` and `depth_m` correct it by hand. A mask cut at one altitude floods one end of a
  river and dries the other.
- **`exports to_blender`** (`core/blender.py`): a build becomes a `.blend` in true metres with its maps beside
  it, heights and masks declared as data, the river, one sun for the lamp and the sky, and the real-world
  origin (base altitude, EPSG, centre). The saved file is opened again and measured: heights, four corners,
  vertical direction, width, colour spaces, files, sun. Blender 5.x is found in Program Files, or named by
  `GAEA_MCP_BLENDER_PATH`; it runs without a window.
- `build_manifest.json` is written in one step, and `jobs status` waits for it right after a build.
- README: how to start the server when several clients share one clone (no reinstall at each start).

## 2.4.0 — 2026-12-22

- **Real scale in every preview and slope.** Hillshades, `preview stats` and `images make_mask mode=slope`
  assumed 5000 x 2500 m for any terrain. They now read the width and relief of the build (manifest, else
  the terrain copy in the build folder, else the DEM's `.meta.json`; a region counts for its share of the
  width) and say so when the scale is unknown. `width_m` + `relief_m` can be given by hand. **Slope masks
  made by `make_mask` from terrains with another scale come out different from 2.3.**
- **`preview render3d`** (`core/render3d.py`): perspective view with true proportions, cast shadows and a
  draped colour map or masks; orbit camera or a camera standing in the terrain. NumPy only: no window, no
  GPU, repeatable.
- **`preview overlay`, `sheet`, `compare`** (`core/feedback.py`): masks on the relief with coverage and
  overlaps; four views in one picture; before / after with the difference in metres and m3, side-by-side
  sheets of 3 to 8 builds, and `others=["input"]` to measure how far a build moved from its source DEM.
- **`preview stats`**: percentiles, pixels at 0 and at 1, coverage at 0.1 / 0.5 / 0.9, slope percentiles,
  altitudes when known; warnings for constant, empty, faint or clipped outputs; `output=all`.
- `file` also takes a build folder. An output called `Height` now means `Height_Out`, not the first name
  that contains it (`Height_Deposits`).
- `jobs status` and the two prompts point to `preview sheet`.

## 2.3.0 — 2026-12-21

- **Project identity & credits:** renamed repository and documentation to **GAEA 3.0 - MCP**
  ([JLG-WOCFR-DEV/GAEA-3.0-MCP](https://github.com/JLG-WOCFR-DEV/GAEA-3.0-MCP)) with attribution to
  **Jérôme Le Gousse** for the Gaea 3.0 port and v2.x releases alongside original creator
  Thilothaman Viswesvaran.
- **GeoTIFF metadata & DEM imports (`core/geo.py`, `images inspect_dem`, `create from_dem`):**
  reads geotransform (`ModelPixelScaleTag`, `ModelTiepointTag`, `ModelTransformationTag`), CRS
  GeoKeys (projected vs geographic degrees, EPSG, linear/angular units) and `GDAL_NODATA`.
  Distinguishes raster dimensions, sample spacing and physical terrain width in metres; writes
  `<prepared>.meta.json` sidecars describing every crop, pad, resampling filter and NoData fill.
  Auto-applies `width_m` only for unambiguous projected linear rasters (never for degrees or
  stretched rectangular rasters).
- **Reproducible build manifests (`core/manifest.py`, `jobs manifest`):** writes
  `build_manifest.json` alongside every finished build with terrain SHA-256, physical scale,
  `base_altitude_m`, `source_relief_m` (preserved after erosion), 16-bit quantization step,
  inputs, outputs mapped to source node and port, and explicit `unknown_fields`. Added CrossHair
  (Z3) contract `reconstruct_altitude_m`.
- **Bake state inspection & resolution (`core/bake.py`, `inspect bake_state`, `settings set_build bake_resolution`, `graph unbake`):**
  reads `BakeResolution`, `PreviewResolution`, `HDResolution`, runtime cache flags, per-node
  `StateOverride`/`OverrideResolution`/`IsLocked`/`Thumbprint` and cache inventories. Intentionally
  does not expose headless node baking because Swarm 3.0.0.3000 does not generate bake cache files
  and fails on uncached `Baked` nodes without `--IgnoreCache`.
- **Project cache preview & safe cleanup (`core/cache.py`, `files cache_clean`):** previews and
  cleans only verified regenerable cache inside a known project or sandbox day folder while
  protecting terrains, inputs and outputs; refuses shared/unknown directories, escaping
  symlinks/junctions and paths used by active builds; requires user confirmation for deletion.

## 2.2.1 — 2026-12-21

- Added `settings set_scale` for terrain width and relief in metres. `settings list` returns the
  stored ratio and dimensions. Validation warns when the ratio disagrees with the dimensions.
- Added optional `width_m` and `relief_m` to heightmap and DEM imports and graph specs.
  Presets preserve scale. Portable macros retain the receiving terrain's dimensions.
- Added scale round-trip tests and a real MCP scale edit before the alpine Swarm build.
- Added the [roadmap in French](ROADMAP.md) with local acceptance criteria.

## 2.2.0 — 2026-12-17

- **Parameters & aliases:** extracted `[Name]` labels from `Gaea.Nodes.dll` into `g3_node_schema.json`
  (raising mapped/disambiguated settings from 1,274 to 1,369). Parameters sharing the same GUI label
  (e.g. `Erosion2` `Discharge Angle`, `Render` `GI Ray Quality`) now return `ambiguous_param` with
  explicit key choices in `catalog describe_node detail=true`. Added `TriplanarDisplace` alias for
  `TriplanarDisplacement`.
- **Mixer 15 layers:** raised `Mixer` support from 4 to all 15 layers (`Layer1`..`Layer15`), added
  `BlendMode`, `IsVisible`, `IsSimplified` and `Order` validation, prevented duplicate ports when
  growing layers, and added a `mixer_swarm` validator warning for Gaea 3.0.0.3000 Swarm returning
  unchanged base color on Mixer builds.
- **Graph operations:** added `list_tabs`, `add_tab`, `rename_tab`, `move_to_tab`, `rename_group`,
  `ungroup`, `set_position`, `copy_properties`, `lock_preview`, `set_underlay`, and `ignore_underlay`
  to the `graph` tool; `remove_node` now cleans up `LockedNode` as well as `UnderlayNode`.
- **Portable graph macros & native `.macro` inspection:** added `graph save_macro` / `insert_macro`
  for reusable `.graph.json` subgraphs with fresh node IDs and name deduplication, plus
  `files inspect_macro` (validating `.graph.json` and native `.macro` archives including `data.bin`
  and `DependentMacros`).
- **Tests:** added unit tests for 2.2 features (`tests/test_gaea22.py`, 77 tests total) and extended
  `scripts/check_g3_mcp.py` to verify bit-identical 16-bit output between original and expanded
  macro subgraphs on Swarm 3.

## 2.1.0 — 2026-12-17

- Added Flow and Math by their catalog names and enabled TextureBaker with a Mesher input.
  Corrected coverage from 167 to 170 of 176 catalog entries. The old count included off-catalog names.
- Added 879 slider ranges from Gaea 3.0.0.3000, numeric validation and warnings for out-of-range values.
  Setup refreshes the generated node data on first launch.
- Reconciled Swarm reports with files on disk. Reports distinguish node time from export time,
  ignore the terrain progress header and handle ambiguous names without inventing node IDs.
- Added local integration coverage for the MCP transport, ten presets, two focused graphs and
  validation of installed examples. See the development section of the README.

## 2.0.0 — 2026-12-16

Gaea 3 support (tested with Gaea 3.0.0.3000 Pro); Gaea 2 keeps working as before.

### Gaea 3
- Install found in `Resources/Documentation/Help.json` and `Resources/Examples` (subfolders); the
  version is read from `Gaea.Swarm.exe`.
- New terrains in Gaea 3's layout: nested `BuildDefinition`, `Directives`, port `DisplayName`
  (`core/builddef.py`, `data/empty_terrain_g3.json`).
- Swarm 3: builds run on a copy that points `Output.Destination` at the build folder (Swarm 3 ignores
  `--BuildPath`); results from `report.txt` and the console; `--Report` (Enterprise only) not used.
- Node data: the node classes of `Gaea.Nodes.dll` (`data/g3_node_schema.json`, from
  `scripts/dump_g3_schema.ps1` and `scripts/compact_g3_schema.py`) confirm parameter keys, trim the
  Gaea 2 facts to what Gaea 3 still has, and give templates for node types no example uses. Only node
  types a Swarm build accepted are used (`scripts/check_g3_baseline.py`,
  `data/g3_baseline_check.json`): 169 of 176 node types (80 from the examples alone).
- Gaea 2 node types in specs and presets are rewritten (`core/g3compat.py`): SatMap, Tint, CLUTer →
  Colorize (SatMap keeps its gradient via `LegacyIndexGuide.json`), Autolevel → Adjust, File →
  Import, Thermal2 → Thermal, DuneSea → Sand; retired keys (Mountain `ReduceDetails`) dropped. A
  retired node named in a tool gets `retired_node` with its replacement.
- PNG formats: Gaea 3's `PNG64` is written for PNG16 (16-bit) and `PNG16` for PNG8 (8-bit RGB)
  (`core/formats.py`); Gaea 3.0 reads the PNG values by bits per pixel.
- Parameters of type GUID (Colorize `CLUT`) can be set.
- Tests for the Gaea 3 layout, rewrites, node classes, formats and Swarm 3's report (48 tests).

## 1.0.0 — 2026-12-09

First public release.

### Tools
- 13 tools with action enums: `gaea`, `catalog`, `create`, `inspect`, `graph`, `vars`, `exports`,
  `settings`, `build`, `jobs`, `preview`, `images`, `files`. Results are 15 lines at most; full JSON
  with `detail=true`. Two MCP prompts (`terrain-from-text`, `terrain-from-image`) and the resources
  `gaea://node/{name}`, `gaea://example/{name}`.
- 10 terrain presets with knobs and a seed; terrains from a graph spec, a height map, a DEM or a
  reference picture.
- Headless builds with `Gaea.Swarm.exe` as background jobs: single builds, variations, sweeps, regions.
- Every failure is one line: `{ok:false, code, message, fix}`.

### Zero setup
- Runs from a clone or an extracted ZIP in any folder: one MCP entry
  (`uv --directory <folder> run gaea-mcp`), or `uvx --from git+…` without a download.
- Gaea is found automatically: `GAEA_PATH`, the Windows uninstall entries, `%ProgramFiles%\QuadSpinner\Gaea 2`.
  When it is not found every tool says how to fix it.
- The data folder (`<Documents>\gaea-mcp`, or `GAEA_MCP_HOME`) is created on the first start; optional
  `config.toml` there, overridden by environment variables.
- The node data is built in the background at the first start from the user's own Gaea install, and
  again whenever the Gaea version changes. Tools answer "setting up, try again in a few seconds" until
  it is ready; `gaea doctor` reports the status.
- `gaea-mcp --version` and `gaea-mcp doctor` on the command line.

### Files
- Any full path can be read and edited. New files go to the sandbox; an edit of a file outside the
  data folder is saved as a new version next to that file.
- Versioned saves: nothing is overwritten. Terrains are archived, not deleted.
- Writing into a folder outside the data folder needs the user's yes once (`files allow_folder`);
  `files promote` copies into a project or any folder the user names.
- The Gaea install folder and the gaea-mcp folder are never written to.

### Confirmations
- Risky actions ask first: a dialog in clients with MCP elicitation, otherwise `confirm_required` and
  `confirm=true` after the user said yes in the chat.
