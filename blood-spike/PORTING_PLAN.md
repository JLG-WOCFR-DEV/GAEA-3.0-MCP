# Plan détaillé du portage complet de GAEA-3.0-MCP en Blood

Objectif : porter les **13 outils MCP** et les **2 prompts** de `gaea-mcp` (`16 276` lignes Python) en un binaire natif Windows autonome (`gaea-mcp-blood.exe`) dans `blood-spike/gaea_mcp_blood/`, sans casser le serveur Python existant, avec parité fonctionnelle vérifiée face à Python sur chaque lot.

## Architecture cible (`blood-spike/gaea_mcp_blood/`)

- **Dépendances Blood (`package.blood`)** : `mcp`, `mcp.stdio`, `image`, `toml`, `zip` (tous dans l'écosystème officiel Blood, aucune DLL tierce).
- **FFI Windows uniquement vers les DLL système** (`kernel32`, `user32`, `shell32`, `advapi32`, `version`) déclarées explicitement dans `package.blood` (`Ffi.windows.libs`).

---

## Lot 1 : Bibliothèques socles natives + outil `gaea` (En cours)

1. **`win32.blood` (FFI Windows système, 0 DLL tierce)** :
   - `documents_dir()` (`shell32!SHGetKnownFolderPath` + `ole32!CoTaskMemFree`).
   - `exe_version(path)` (`version!GetFileVersionInfoSizeW` / `GetFileVersionInfoW` / `VerQueryValueW`).
   - `registry_gaea_folders()` (`advapi32!RegOpenKeyExW` / `RegEnumKeyExW` / `RegQueryValueExW` sur HKLM64, HKLM32, HKCU).
   - `set_keep_awake(enabled)` (`kernel32!SetThreadExecutionState`) et `awake_time_s()` (`kernel32!QueryUnbiasedInterruptTime`).
   - `list_processes()` + `kill_process_tree(pid)` (`kernel32!CreateToolhelp32Snapshot`, `Process32FirstW`/`NextW`, `OpenProcess`, `TerminateProcess`).
   - `open_gaea_window_titles()` (`user32!EnumWindows`, `GetWindowThreadProcessId`, `IsWindowVisible`, `GetWindowTextW`).
   - `shell_open(path)` (`shell32!ShellExecuteW`).
2. **`geotiff.blood` (TIFF 6.0 / GeoTIFF float32 & uint16 + écriture TIFF16/TIFF32)** :
   - Décodeur TIFF `II`/`MM`, strips et tiles, compressions None (1), LZW (5), Deflate (8/32946), PackBits (32773), prédicteurs horizontal (2) et flottant (3).
   - Types raster : `uint8`, `int16`, `uint16`, `int32`, `uint32`, `float32`, `float64`.
   - Tags GeoTIFF : 33550 (`ModelPixelScale`), 33922 (`ModelTiepoint`), 34264 (`ModelTransformation`), 34735 (`GeoKeyDirectory`), 34736 (`GeoDoubleParams`), 34737 (`GeoAsciiParams`), 42113 (`GDAL_NODATA`).
   - Résolution CRS (`projected` / `geographic`), EPSG métriques (2154, 3857, 3035, UTM, CC42..CC50), `inspect_geotiff`, `auto_width_for_fit`, `encode_tiff32`.
3. **`exr.blood` (OpenEXR scanline)** :
   - Lecture en-tête attributs (`channels`, `compression`, `dataWindow`), compressions 0 (None), 2 (ZIPS), 3 (ZIP16) via `std.compress.deflate.inflate_zlib`, reconstruction delta + réentrelacement, décodage `HALF` (f16 -> f32), `FLOAT` (f32), `UINT` (u32), ordre RGB.
4. **`font8x8.blood` (rendu texte bitmap)** :
   - Police ASCII 8x8 intégrée + helpers de dessin texte/barres/grilles sur buffer RGBA8 pour `feedback.py` (`sheet`, `compare`).
5. **`config.blood` + `crashes.blood` + outil `gaea` (`info`, `doctor`, `logs`, `config`)** :
   - Lecture `config.toml` via `pkg/toml`, résolution `GAEA_PATH` / `GAEA_MCP_HOME` / registre / Program Files, protection des dossiers Gaea et code, `Swarm --Help`, `crash_lines`, logs.
- **Vérification Lot 1** : tests unitaires Blood (`blood test`) + script de parité Python vs Blood sur GeoTIFF float32 synthétique (CRS Lambert-93 + NoData + Deflate + LZW + tiles), OpenEXR ZIP/None, Win32 (`documents_dir`, `exe_version` sur `Gaea.Swarm.exe`, `registry_gaea_folders`, `awake_time`, `gaea info/doctor/config`).

---

## Lot 2 : Modèle `.terrain` mutable, sérialiseur exact, `setup`, `catalog`, `inspect`

1. **`terrain_dom.blood` & `serializer.blood`** :
   - Représentation graphe indexée en arène (`NodeId` -> objet, préservation de l'ordre des clés, `RawFloat` exact, liens `Parent` explicites).
   - Sérialisation `dumps` au format Newtonsoft exact (UTF-8 sans BOM, CRLF, indentation 2 espaces, `$id` séquentiel, `$type` en 2e clé, `$ref` vers objets déjà émis, échappements `\u0085`/`\u2028`/`\u2029`), `check_text`, écriture atomique (`write_terrain`, `write_version`).
2. **`setup.blood` & `templates.blood`** :
   - Données embarquées (`empty_terrain.json`, `empty_terrain_g3.json`, `node_baseline.json`, `g3_node_schema.json`, `preset_words.json`).
   - Construction et cache de `node_templates.json` depuis `Help.json`/`Nodes.json` et `Resources/Examples/**.terrain`.
3. **Outils MCP complets** :
   - `inspect` (8 actions : `summary`, `explain`, `find_nodes`, `trace_up`, `trace_down`, `diff`, `validate` avec vérification des schémas paramètres, `bake_state`).
   - `catalog` (5 actions : `list_nodes`, `describe_node`, `search_examples`, `list_presets`, `list_modifiers`).
- **Vérification Lot 2** : round-trip byte-exact sur les 37 exemples `.terrain` de Gaea 3 + parité `inspect` et `catalog` face à Python.

---

## Lot 3 : Édition de graphes, presets, variables, exports, paramètres

1. **`graph_ops.blood`, `features.blood`, `params.blood`, `scale.blood`, `sandbox.blood`** :
   - Toutes les mutations de graphe (nœuds, ports, connexions, Mixer 15 couches, modifiers, portails, notes, groupes, onglets, macros, chokepoints, undo/redo, auto-layout).
2. **`recipes.blood`** :
   - Portage des presets intégrés (`volcano`, `alpine_peaks`, `canyon`, `island`, `rolling_hills`, etc.) + presets utilisateur.
3. **Outils MCP complets** :
   - `graph` (36 actions), `create` (5 actions), `vars` (7 actions), `exports` (6 actions dont `to_blender`), `settings` (9 actions).
- **Vérification Lot 3** : tests de parité création/édition/validation de graphes et écriture `.terrain` face à Python.

---

## Lot 4 : Fichiers, maintenance, builds Swarm et jobs

1. **`housekeeping.blood`, `cache.blood`, `manifest.blood`, `swarm.blood`** :
   - Gestion sandbox, versions, archivage, pinning, promotion, détection taille, nettoyage cache.
   - Orchestrateur `Gaea.Swarm.exe` multi-thread (`std.tasks` / `std.sys.Process`), `keep_awake`, suivi progression temps réel, annulation récursive via `win32.kill_process_tree`, rapport JSON Gaea 3, `build_manifest.json`.
2. **Outils MCP complets** :
   - `files` (20 actions), `build` (4 actions : `start`, `variations`, `sweep`, `region`), `jobs` (7 actions).
- **Vérification Lot 4** : tests de gestion fichiers/sandbox + dry-run / build réel Swarm à 512 px si Gaea 3 répond.

---

## Lot 5 : Imagerie complète, DEM, rivières, rendu 3D, feedback visuel et prompts

1. **`imaging.blood` & `images.blood`** :
   - Chargement unifié PNG (8/16), TIFF/GeoTIFF (8/16/32), JPEG, OpenEXR.
   - `prepare`, `prepare_dem` (+ sidecar `.meta.json` + SHA-256), `inspect_dem`, `make_mask` (`height`, `slope`, `river`), `crop`, `convert_output` (`PNG16`, `PNG8`, `TIFF16`, `TIFF32`, `JPEG`, `RAW16`), `package` (`pkg/zip`).
2. **`river.blood`** :
   - Tracé hydrologique / creusement de lit (portage de `core/river.py`).
3. **`render3d.blood` & `feedback.blood`** :
   - Rendu 3D CPU (projection + hillshade + palettes), `overlay`, planches `sheet` et `compare` avec annotations via `font8x8.blood`, encodage JPEG/PNG (`pkg/image`).
4. **Outils MCP & prompts complets** :
   - `images` (6 actions), `preview` (6 actions), prompts `terrain-from-text` et `terrain-from-image`.
- **Vérification Lot 5** : parité pixel/métriques sur DEM GeoTIFF, EXR, masques, rivières, planches et previews face à Python.

---

## Lot 6 : Parité globale, benchmarks et mesure finale

- Suite de conformité bout-en-bout MCP stdio sur les **13 outils + 2 prompts**.
- Mesures finales : taille `.exe`, RAM au repos / en charge, démarrage à froid, latences `.terrain` et imagerie, `blood check` + `blood lint` + `blood test`.
