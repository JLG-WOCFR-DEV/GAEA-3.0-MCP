# GAEA-3.0-MCP (Blood version)

Native Windows port of `GAEA-3.0-MCP` written in [Blood](https://github.com/anomalyco/blood) (`v0.0.25`).
Compiles to a single standalone executable (`gaea-mcp-blood.exe`, ~3.38 MB) with zero Python runtime or external library dependencies.

## Features

- All 13 MCP tools (`gaea`, `catalog`, `create`, `inspect`, `graph`, `build`, `jobs`, `preview`, `files`, `images`, `vars`, `exports`, `settings`) and 2 MCP prompts (`terrain-from-text`, `terrain-from-image`).
- Embedded Gaea 3 catalog (176 nodes), all 10 presets (including dynamic `knobs_json` and conditional `when` bypass rewiring), empty templates, and `blender_scene.py`.
- Exact Newtonsoft CRLF `$id`/`$ref` `.terrain` roundtrip (verified byte-for-byte on 37/37 Gaea 3 example terrains).
- Pure-Blood PNG16, GeoTIFF float32/uint16/int16 (None/LZW/Deflate/PackBits, strips + tiles, Predictor 2 & 3, CRS/EPSG, GDAL_NODATA), OpenEXR (None/ZIPS/ZIP16), RAW16, JPEG previews, ZIP packaging, and priority-flood river hydrology (`images make_mask mode="river"`).
- Native Windows FFI shim (`win32/gaea_win32.c`) for Gaea discovery, file version info, `SetThreadExecutionState` keep-awake, process tree inspection/kill, window titles, and shell open.

## Quick start (precompiled binary)

Download `gaea-mcp-blood.exe` from GitHub Releases and configure your MCP client:

```json
{
  "mcpServers": {
    "gaea-mcp": {
      "command": "C:\\path\\to\\gaea-mcp-blood.exe",
      "args": [],
      "env": {
        "GAEA_PATH": "H:\\Softwares\\Gaea 3",
        "GAEA_MCP_HOME": "C:\\path\\to\\gaea-mcp-home"
      }
    }
  }
}
```

## Build from source (Windows x64)

Prerequisites: Blood `0.0.25`, Clang/LLVM 16+ (`clang.exe` + `lld-link.exe`), MSVC Build Tools / Visual Studio 2022, and Windows SDK.

```powershell
cd blood-spike\gaea_mcp_blood
blood check --all-errors
blood lint
blood test
blood build gaea_mcp_blood.main -o ..\gaea-mcp-blood.exe
```

## Benchmarks (Windows 11 x64, i9-12900K)

| Metric | Python (runtime `.venv` + CPython) | Blood (`gaea-mcp-blood.exe`) | Speedup / Reduction |
|---|---:|---:|---:|
| Disk footprint | 159.09 MB | **3.378 MB** | 47x smaller |
| Cold start (`initialize` + `tools/list`, median) | 1037.01 ms | **14.27 ms** | 73x faster |
| Idle RAM (RSS) | 85.75 MB | **7.51 MB** | 11.4x less RAM |
| RAM after all 13 tools (RSS) | 90.79 MB | **9.95 MB** | 9.1x less RAM |
| `.terrain` parse + summary + validate (`Glacier`, 57 nodes) | 17.262 ms | **0.905 ms** | 19x faster |
| Heightmap PNG16 `2048x2048` (load + stats) | 193.298 ms | **140.847 ms** | 1.37x faster |
| Heightmap PNG16 `2048x2048` (load + RAW16) | 86.041 ms | **48.141 ms** | 1.79x faster |

## Credits and License

- **GAEA-3.0-MCP (Gaea 3.0 port, v2.x evolution, and native Blood port)**: Jérôme Le Gousse ([JLG-WOCFR-DEV/GAEA-3.0-MCP](https://github.com/JLG-WOCFR-DEV/GAEA-3.0-MCP)).
- **Original Gaea 2 MCP server (`v1.0.0`)**: Thilothaman Viswesvaran ([thiloth.studio@gmail.com](mailto:thiloth.studio@gmail.com)).
- Licensed under the **MIT License** (see root [LICENSE](../LICENSE)).

