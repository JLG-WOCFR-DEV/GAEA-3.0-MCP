# Changelog

gaea-mcp — created by Thilothaman Viswesvaran — thiloth.studio@gmail.com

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
