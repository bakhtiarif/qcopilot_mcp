# Q-Copilot MCP for QGIS

**Q-Copilot MCP** (`q_copilot_mcp`) is a QGIS plugin that runs a local [Model Context Protocol](https://modelcontextprotocol.io) server inside QGIS. With it, external AI agents such as **Claude Code** and **Google Antigravity** can operate your live QGIS session using the Q-Copilot spatial tool suite. It supports **QGIS 3.28 – 4.99** (Qt5 & Qt6) on Windows, macOS, and Linux, is licensed `GPL-2.0-or-later`, and needs **no `pip` dependencies**.

It is the MCP companion of the **Q-Copilot** chat plugin. It has no chat panel and no LLM of its own, because the agent you connect *is* the AI. Both plugins can be installed side by side.

## What agents can do
- **Project and layers**: read project context, layer info, features, and field statistics; add data; manage the layer tree; zoom; select; evaluate expressions; spatial bookmarks (list, add, zoom to, remove) and map themes.
- **Work like a QGIS user**: see what you see (`get_user_context`: active layer, selected features, Map Canvas view, pending edits); navigate the Map Canvas (pan, scale, rotation, Zoom Full / Last / Next / to Selection); edit features (add / update / delete, Toggle Editing, Save Layer Edits, Rollback Edits); Field Calculator; add / delete / rename fields; Layer Properties (rename, Set Layer CRS, opacity, Provider Feature Filter, scale-dependent visibility, joins); and New / Open / Save / Save As project and Project CRS; Identify Features and Measure Line / Area; raster symbology (pseudocolor, gray, RGB, hillshade); Load / Save / Copy Style (QML, SLD); Set Active Layer and Duplicate Layer. For anything else, `run_pyqgis` opens the agent's PyQGIS code in the QGIS Python Console editor, where you review it and click Run Script. Edits stay in the edit buffer, visible in the Attribute Table and undoable with Ctrl+Z, until they are saved.
- **Processing**: run any QGIS Processing algorithm, plus smart macros (`prepare_clean_layer`, `spatial_aggregate_smart`, `plan_spatial_workflow`).
- **Quality control**: GeoQC topology audits and safe geometry repair (overlaps, gaps, slivers, dangles, self-intersections, datum checks), with Indonesian presets (administrative boundaries, land parcels, forest areas, roads, concessions vs forest areas). Judge a layer by its verdict, not the score alone: PASS, FAIL, or PARTIAL when no error was found but not everything could be checked. The preset thresholds are GeoQC defaults, not an official BIG/SNI compliance check. Repairs always go to a new layer, and any change that moves a boundary more than 5 m or changes an area more than 5% is rolled back and pinned in `QC_Review_<layer>` for you to check. Road repair also splits roads where they cross. It cannot tell a flyover from a junction, so every split crossing is pinned there too.
- **Cartography and output**: ColorBrewer themes (every feature is drawn: empty values as *No data*, values past the colour limit as *Other values*; diverging palettes are centred on 0; your layer order is kept), labels, `render_map` (returns a PNG to the agent), print layouts with a north arrow and a line naming the data source, date and CRS, PDF/image export, vector export (GeoPackage, GeoJSON, Shapefile, FlatGeobuf, CSV, KML, XLSX), and GeoPackage bundles with SLD styles and ISO 19157-1 lineage. Exporting to an existing GeoPackage adds a table and leaves the other tables alone.
- **Data access**: Connected Folders (Read-Only or Read & Write) and QGIS Browser connections you mark Active (PostGIS, MS SQL, Oracle, SpatiaLite, WMS/WMTS, WFS/OAPIF, WCS, STAC, XYZ, Vector Tiles, ArcGIS REST, Cloud VSI, 3D Scenes, SensorThings), plus OSM Overpass (points, lines and polygons as separate layers, boundary and multipolygon relations as polygons with their holes, the ODbL license in the layer metadata, and an `output_folder` to keep the files), STAC search, and geocoding. A File Geodatabase (`.gdb` folder) loads with all its layers.
- **Open data**: `open_data_catalog` lists ready-made open datasets and `load_open_dataset` downloads one, clipped to a layer, the map view, or a bounding box, and adds it with its license and attribution in the layer metadata (see below).

## Open data sources
| Source | What you get | License |
|---|---|---|
| geoBoundaries | Administrative boundaries, any country (Indonesia: ADM0–ADM2) | per level, e.g. ODbL / CC BY 3.0 IGO |
| Copernicus DEM GLO-30 | 30 m elevation, clipped GeoTIFF | Copernicus DEM licence (free, attribution) |
| ESA WorldCover 2020 / 2021 | 10 m land cover with the official class colours | CC BY 4.0 |
| GHSL population (JRC) | Population grid 2020 etc., 1 km or 100 m | CC BY 4.0 |
| USGS earthquakes | Events by date, magnitude and area | Public domain |
| BMKG gempa | Latest Indonesian earthquakes (M5+, felt, latest) | BMKG open data, attribution |
| Open-Meteo | Daily weather/climate for points or a grid over the area | CC BY 4.0 |
| BIG / Ina-Geoportal (RBI) | Basemap and village/district/regency boundaries, as a map service or vector features | Indonesian government data, attribution |

Basemaps from `add_basemap_xyz` (OSM, OSM Humanitarian, CyclOSM, …) also carry their license. Esri World Imagery is marked as **not open data**.

Notes:
- Big areas are refused with `AREA_TOO_LARGE`; zoom in or clip to a smaller layer.
- Files go to an `output_folder` in a Connected Folder (Read & Write), or to the temp folder if none is given. The temp folder may be emptied by the system, so give an `output_folder` for data you want to keep with a project.
- A tile that cannot be downloaded stops the download with an error; it is never filled in as sea or elevation 0. DEM cells without a tile (open sea) are no-data. Clips follow the source grid, so population sums count each cell once.
- USGS earthquakes include the whole `end_date` (UTC). USGS returns at most 5,000 events; when that limit is reached the result says so.
- Raster tiles are read directly from the cloud (Cloud-Optimized GeoTIFF). GHSL tiles are downloaded once and cached in the temp folder. The 100 m tile is 15–50 MB, so the first download can take a few minutes.
- The QGIS proxy settings (**Settings -> Options -> Network**) are used for every download.
- WorldPop is not included because it is not reachable on every network. GHSL covers the same use.

## Quick start (no technical setup)
1. **Install the plugin.** In QGIS, open **Plugins -> Manage and Install Plugins...** and search for *Q-Copilot MCP*. If it is not listed, download the ZIP from its [page in the QGIS plugin repository](https://plugins.qgis.org/plugins/q_copilot_mcp/), then use **Install from ZIP** in the same dialog. Do not install the **Code -> Download ZIP** file from GitHub: its folder name is not a valid plugin name. The MCP server starts automatically.
2. **Install your AI agent**, for example Google Antigravity or Claude Code.
3. **Connect.** Click the **Q-Copilot MCP** toolbar icon. The panel opens under the **Layers** panel. Make sure the switch is **ON**, then click **Connect** next to your agent. No token, JSON editing, or Python install is needed.
4. **Reload the agent.** In Antigravity, open **Additional Options (...) -> MCP Servers** and refresh, or restart Antigravity. For Claude Code, start a new session. Then ask, for example: *"list the layers in my QGIS project"*.

### The Q-Copilot MCP panel
- **MCP server switch** (top right). ON means agents can reach QGIS; the line below shows the address, the number of tool calls since QGIS started, and a button to copy the URL. OFF stops the server immediately: connected agents are disconnected, and a call that is still waiting for QGIS does not run. The choice is remembered for the next QGIS start.
- **AI agents.** A line names the agents connected right now. Pick an agent in the dropdown to see its status and, when needed, a **Connect** or **Reconnect** button. Each agent shows one status:
  - green *Active now* or *Connected*: the agent is talking to QGIS;
  - amber *Set up, waiting for the agent*: configured, so reload the agent;
  - grey *Not set up yet* or *Not installed*.

  Other MCP clients, such as MCP Inspector, are added to the dropdown by name.
- **Permission.** *Ask* (read only), *Careful* (the default: an approval dialog in QGIS for each change), or *Autopilot* (asks only before something risky, see [How it works and what it protects](#how-it-works-and-what-it-protects)).
- **Tools.** *All tools*, or *Core tools* (30): a shorter list for agents that load every tool when they start, which saves their context. Other tools still run when an agent names them. Agents read the list when they connect, so reconnect the agent after changing it.
- **Activity.** A live log of agents connecting and every tool that runs.
- **Buttons.** Connected Folders, Data Connections, Server Settings (port and manual setup for other agents), and About. About lists every tool agents can use, grouped like the QGIS menus. Your home folder, its parent folders, and settings folders such as AppData cannot be connected; connect a project folder instead.

If the Q-Copilot chat plugin was used on this computer, the first start asks whether to copy its Connected Folders and data connections. Nothing is copied without your answer, and the permission mode always starts at *Careful*.

If you install the agent after the plugin, open the panel and click **Connect**. If you change the port in Settings, click **Reconnect**.

### What "Connect" writes
| Agent | Config file | Entry |
|---|---|---|
| Antigravity | `~/.gemini/config/mcp_config.json` | `"qgis": { "url": "http://127.0.0.1:8765/mcp" }` |
| Claude Code | user scope, via `claude mcp add --transport http --scope user qgis http://127.0.0.1:8765/mcp` | |

Other servers and settings in those files are kept, a `.bak` copy is written first, and a file that cannot be parsed is never overwritten. **Settings -> Show manual setup** shows the same snippets for copying by hand. For clients that only support stdio, use `mcp_stdio_bridge.py` (any Python 3.8+, standard library only).

### Manual setup
Use this when **Connect** is not possible, for example when the agent runs on a locked-down machine. The examples use the default port `8765`; if you changed the port in **Server Settings**, use yours.

**Antigravity**: edit `~/.gemini/config/mcp_config.json` (Windows: `C:\Users\<you>\.gemini\config\mcp_config.json`). A complete file with only the QGIS server:

```json
{
  "mcpServers": {
    "qgis": {
      "url": "http://127.0.0.1:8765/mcp"
    }
  }
}
```

If the file already lists other servers, add only the `"qgis"` entry inside the existing `"mcpServers"` object and keep the others:

```json
{
  "mcpServers": {
    "some-other-server": {
      "command": "npx",
      "args": ["-y", "some-other-server"]
    },
    "qgis": {
      "url": "http://127.0.0.1:8765/mcp"
    }
  }
}
```

Then open **Additional Options (...) -> MCP Servers** in Antigravity and refresh, or restart Antigravity. `qgis` should appear in the list.

**Claude Code**: run once in a terminal:

```bash
claude mcp add --transport http --scope user qgis http://127.0.0.1:8765/mcp
claude mcp list        # qgis should be listed as connected while QGIS runs
```

To use it in one project only, put a `.mcp.json` file in the project folder instead:

```json
{
  "mcpServers": {
    "qgis": {
      "type": "http",
      "url": "http://127.0.0.1:8765/mcp"
    }
  }
}
```

To remove it again: `claude mcp remove qgis --scope user`.

**Other MCP clients**: point them to `http://127.0.0.1:8765/mcp` (Streamable HTTP, no authentication header). Requests must be sent as `Content-Type: application/json` with a `Content-Length`; chunked bodies are refused with 411. For stdio-only clients, run `python mcp_stdio_bridge.py --port 8765` as the server command.

## Where your data is processed
**GIS processing runs on your computer.** Overlays, buffers, GeoQC, styling, layouts and exports are done by your own QGIS. The MCP server is a small local program inside QGIS, not a cloud service. Layers that come from a database or web service are still read from that server.

**The AI model runs wherever your agent runs it.** For Claude Code and Antigravity, that is normally the provider's cloud.

```
AI model (usually cloud)      decides which tool to use
      | internet
Agent, e.g. Claude Code       on your computer
      | MCP, 127.0.0.1 only
Q-Copilot MCP inside QGIS     runs the overlay, buffer, ...
```

For an overlay, the agent receives a summary: status, output layer name and ID, CRS and feature count. The geometry of the result is not sent. Other tools do return data, and the agent normally passes it to its AI model: layer and field names, attribute rows (up to 500 per call), statistics, coordinates, the contents of files it reads, and map images from `render_map`.

- **Ask mode is not a privacy setting.** It prevents changes, but what the agent reads can still be sent to its AI model.
- **For confidential data**, check your AI provider's data policy, or use an MCP client with a local model. Basemaps, geocoding, OSM, STAC and open datasets also contact their own online services.
- Agents can read every layer already loaded in the project. To load a file from a folder you have not connected, or to run a Processing tool that reads or writes one there, they need your approval every time, also in *Autopilot*. The dialog shows the path.

## Troubleshooting
| Symptom | Cause and fix |
|---|---|
| The agent shows no `qgis` tools, or says it cannot reach port 8765 | Agents connect to MCP servers when they start and do not retry. Start QGIS, check that the panel switch is **ON**, then start (or restart) the agent. Check with `claude mcp list` or Antigravity's **MCP Servers** page. |
| The agent's own shell test (for example `curl` run by the agent) says the port is closed, but the panel shows the server running | Some agents run shell commands in a sandbox without network access, so their test fails even though the server works. Trust the agent's MCP server list and the panel's **Activity** log instead. |
| Panel: "Port 8765 is already in use" | Another QGIS window with Q-Copilot MCP, or another program, uses that port. Close it, or pick another port in **Server Settings**, then click **Reconnect** for each agent so its config gets the new port. |
| Agent status stays amber: *Set up, waiting for the agent* | The config is written but the agent has not loaded it yet. Reload the agent (see Quick start step 4). |
| Agent status: *Config file could not be read* | The agent's config file is not valid JSON, so **Connect** refuses to overwrite it. Fix the file (or restore its `.bak` copy) and click **Connect** again, or use [Manual setup](#manual-setup). |
| A tool call hangs, then fails with `APPROVAL_TIMEOUT` or `QGIS_TIMEOUT` | An approval dialog was waiting in QGIS, possibly behind another window. It closes by itself after about 10 minutes and nothing is run. Ask the agent to try again and answer the dialog. |
| Tools fail with `AMBIGUOUS_LAYER` | Several layers in the project have the name the agent used. The message lists them with their IDs; the agent should use the layer ID. |
| Tools fail with `READ_ONLY_MODE` | **Permission** is set to *Ask* (read only). Choose *Careful* or *Autopilot* in the panel. |
| Tools fail with `USER_DENIED` | You clicked **Deny** in the approval dialog. Tell the agent what to do instead. |
| Tools fail with `BAD_ARGUMENT` | The agent used an argument name or value that the tool does not have. Nothing was run, and the message tells the agent what to correct. |
| File or project tools fail with `PATH_NOT_ALLOWED` | These tools only reach folders you connect. Add the folder with **Connected Folders** in the panel (Read-Only or Read & Write). |
| `run_pyqgis` "worked" but nothing changed | It only opens the code in the QGIS Python Console editor. Review it and click **Run Script**. |
| The agent sits behind a corporate proxy | Add `127.0.0.1,localhost` to `NO_PROXY`. |

For details, open **View -> Panels -> Log Messages -> Q-Copilot MCP** in QGIS.

## For plugin authors
Other QGIS plugins can offer tools to AI agents through Q-Copilot MCP (API v1, `API_VERSION = "1.0"`). Your plugin does not import Q-Copilot and keeps working when it is not installed. A built-in adapter for KUGI 1.1.1 ships with Q-Copilot MCP and uses the same API.

### Register tools with a hook (recommended)
Add one method to your plugin class. Q-Copilot MCP calls it lazily, the first time a plugin tool is needed, and again whenever the set of loaded plugins changes (loaded, unloaded, reloaded), so plugin load order does not matter. The `api` object is already bound to your plugin, so you do not pass `plugin`.

```python
class MyPlugin:
    def qcopilot_mcp_tools(self, api):
        if not api.API_VERSION.startswith("1."):
            return
        api.register_tool(
            name="validate_layer",
            description="Validate a layer against the schema.",
            parameters={
                "type": "object",
                "properties": {"layer": {"type": "string"}},
                "required": ["layer"],
            },
            handler=self._mcp_validate_layer,   # dict -> dict, runs on the main thread
            danger="read",                      # read | write | destructive
        )
```

### Register tools by pushing (optional)
A plugin can also register itself in `initGui` and clean up in `unload`. A push is lost when Q-Copilot MCP loads after your plugin, or when Q-Copilot MCP is reloaded or updated, and your plugin is not told about it. Prefer the hook above, which is called again whenever plugins change.

```python
import qgis.utils


class MyPlugin:
    def initGui(self):
        mcp = qgis.utils.plugins.get("q_copilot_mcp")
        if mcp is not None and hasattr(mcp, "api"):
            mcp.api.register_tool(
                plugin="my_plugin",
                name="validate_layer",
                description="Validate a layer against the schema.",
                parameters={"type": "object", "properties": {"layer": {"type": "string"}}},
                handler=self._mcp_validate_layer,
            )

    def unload(self):
        mcp = qgis.utils.plugins.get("q_copilot_mcp")
        if mcp is not None and hasattr(mcp, "api"):
            mcp.api.unregister_plugin("my_plugin")

    def _mcp_validate_layer(self, args):
        return {"layer": args.get("layer"), "valid": True}
```

If your plugin provides tools itself (hook or push), the built-in adapter for that plugin is not used. A plugin that has the hook never falls back to the adapter.

### `register_tool` rules
| Argument | Rule |
|---|---|
| `plugin` | Push mode only: your plugin's key in `qgis.utils.plugins` (its folder name), and the plugin must be loaded. Filled in for you in the hook. |
| `name` | Must match `^[a-z][a-z0-9_]{1,47}$`. Agents see `<plugin>.<name>`, for example `kugi.validate_layer`. |
| `description` | Required, 1-1024 characters. Control characters are removed. |
| `parameters` | JSON Schema of type `object`. It is filtered to a safe subset of keys. Arguments from the agent are validated against it (`required`, `type`, `enum`, `minimum`/`maximum`, `items`) before your handler runs; a mismatch returns `BAD_ARGUMENT` with the field path. Only this subset of JSON Schema is checked (no `pattern`, `minLength`, `additionalProperties`, `oneOf` and so on), so your handler must still validate its input. |
| `handler` | Callable `(dict) -> dict`, always run on the QGIS main thread. A non-dict result is wrapped as `{"result": ...}`. An exception becomes `PLUGIN_TOOL_ERROR`; Q-Copilot MCP keeps running. |
| `danger` | `read`, `write` or `destructive`. Default `read`. |
| `dynamic_danger` | Optional callable `(dict) -> str` that picks the danger level from the call arguments (for example `destructive` when `overwrite=true`). If it raises or returns anything else, `danger` is used. |

- Registering the same name again replaces the old tool, which is what a plugin reload does.
- Invalid arguments to `register_tool` raise `ValueError`. In a hook, a failing hook only drops that plugin's tools; other plugins are not affected.
- `api.unregister_plugin(plugin)` removes the tools that plugin pushed. Tools from its hook or a built-in adapter stay.

### Per-plugin access (the Plugins dialog)
The user decides, per plugin, in the **Plugins** dialog of the Q-Copilot MCP panel. New plugins always start as **Off**. Q-Copilot MCP itself, `q_copilot`, `plugin_reloader` and the plugins bundled with QGIS are never listed.

| Level | Stored as | What agents can do |
|---|---|---|
| Off | `off` | Nothing. The plugin is invisible: its tools and actions look exactly like names that do not exist, and agents only see a count of hidden plugins. |
| Open UI only | `ui` | `list_plugin_actions` and `trigger_plugin_action`: open the plugin's menu entries so you continue in its own dialog. |
| Tools + Open UI | `tools` | The above, plus `list_plugin_tools` and `call_plugin_tool` for the tools the plugin registered. |

The level is checked on every call, so a change in the dialog applies immediately. Agents reach plugin tools through four fixed MCP tools (`list_plugin_tools`, `call_plugin_tool`, `list_plugin_actions`, `trigger_plugin_action`), so the tool list does not change when plugins load.

Registered tools still obey the **Permission** mode and approval dialogs like built-in tools: *Ask* blocks `write` and `destructive` plugin tools, and *Careful* asks before each one. "Allow for this session" covers the `write` calls of one plugin tool, not those of other tools. A `destructive` call (for example `kugi.export` with `overwrite=true`) is asked every time. `trigger_plugin_action` is different: it works in *Ask* mode too (opening a dialog changes nothing by itself), but it **always** asks for your approval, in every mode including *Autopilot*.

## Building the ZIP / development
- Tests: run them from the plugin folder with QGIS's Python, for example `python-qgis-ltr.bat -m unittest discover -s tests -t .`. The `tests` folder is left out of the ZIP.
- Build: `git archive --format=zip --prefix=q_copilot_mcp/ -o ../q_copilot_mcp.zip HEAD`. Keep the ZIP **outside** the source folder.
- Shared code: the files listed in `shared_code.json` must be identical in Q-Copilot MCP and Q-Copilot. Keep both repositories in one folder (`mcp_q_copilot` and `q_copilot`), edit a shared file in either one, then run `python dev/sync_shared.py --write` to copy it to the other. Without `--write` the script only checks. If the same file was edited in both, it stops; choose a side with `--from <folder>`. What differs between the plugins (name, logger, folder names) belongs in `core/brand.py`. `tests/test_shared_code.py` fails when a shared file was changed without a sync.
- Never link the source folder into a QGIS profile's `python/plugins` folder (junction or symlink). Installing a ZIP or uninstalling there deletes the linked folder's contents.

## How it works and what it protects
- **Local only, no token.** The server binds to `127.0.0.1`, so other computers cannot reach it. Requests with a non-loopback `Host` or `Origin` header, or with `Origin: null`, are rejected. Every request must be JSON, which a browser sends to another site only after a permission check (CORS preflight) that this server never grants, and a refused request closes its connection, so nothing hidden behind it is read. Web pages in your browser therefore cannot drive QGIS. Programs running on your own computer can connect, so switch the server OFF in the panel when you don't need it.
- **You stay in control.** *Ask* mode blocks every change. In *Careful* mode (the default), an approval dialog (Allow once / Allow for this session / Deny) appears inside QGIS for each change. The dialog names the agent that asks, and closes by itself, as a Deny, when nobody answers it within about 10 minutes. "Allow for this session" covers one tool and one action, for example renaming files but not deleting them. Calls that delete, overwrite, or save edits for good are asked every time. *Autopilot* runs changes without asking, with the exceptions below. `run_pyqgis` never runs code by itself: it opens the code in the QGIS Python Console editor, and nothing happens until you click Run Script. Feature edits are kept unsaved in the layer's edit buffer, where Ctrl+Z works, unless you or the agent saves them; saved edits cannot be undone. Project files are opened and saved only inside Connected Folders, and opening or creating a project never discards unsaved work unless you agree.
- **Some calls are asked every time, in every mode.** The dialog appears, also in *Autopilot*, before a call would:
  - throw away unsaved work, such as your edits, a temporary layer, or an unsaved project. The dialog lists what would be lost;
  - open or write a file outside your Connected Folders;
  - run Python code, start another program, or send a file to a web address through a Processing tool. Normal raster calculator formulas and SQL texts are not asked about.
- **Your files, layouts, and styles are kept.** Exports, saved styles, text files, Processing outputs, and copied or moved files never replace an existing file or GeoPackage table unless the agent explicitly asks to overwrite it. A new print layout gets a number behind its name when that name is taken. Styling and labelling change only the settings the agent names, so your classes and other settings stay. Files that the agent deletes go to the Recycle Bin (Trash); if that is not possible, they are not deleted.
- **SQL reads only, unless you allow writing.** A query on a data connection runs read-only unless the agent asks to change data on a connection you marked Read & Write: GeoPackage and SpatiaLite files are opened read-only, and PostgreSQL queries run inside a read-only subquery. Functions that write files or read files on the database server are refused. Processing tools cannot write into a Read-Only Connected Folder or connection.
- **Same guard rails as Q-Copilot.** The spatial pre-flight harness (CRS, geodesic, and MAUP checks) runs on every call, secrets are scrubbed from results, and `render_map` returns a real PNG image to the agent.
- **QGIS-safe threading.** Requests arrive on background threads, but every QGIS operation runs on the main Qt thread, one call at a time.
- **Proxies.** If an agent sits behind a corporate proxy, add `127.0.0.1,localhost` to `NO_PROXY`.
- Activity is logged in QGIS under **View -> Panels -> Log Messages -> Q-Copilot MCP**.

## Authorship & Acknowledgments
- Authored and maintained by **Bakhtiar Arif**, developed with AI-assisted engineering and human geospatial review.
- Spatial quality-control rules and scoring policies in the topology audit tools are adapted from [GeoQC](https://github.com/nandaisnanda/GeoQC) by Ananda Gunawan (MIT License).
