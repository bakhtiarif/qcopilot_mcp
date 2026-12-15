# Q-Copilot MCP for QGIS

**Q-Copilot MCP** (`q_copilot_mcp`) is a QGIS plugin that runs a local [Model Context Protocol](https://modelcontextprotocol.io) server inside QGIS. With it, external AI agents such as **Claude Code**, **OpenAI Codex CLI**, and **Google Antigravity** can operate your live QGIS session using the Q-Copilot spatial tool suite. It supports **QGIS 3.28 – 4.99** (Qt5 & Qt6) on Windows, macOS, and Linux, is licensed `GPL-2.0-or-later`, and needs **no `pip` dependencies**.

It is the MCP companion of the **Q-Copilot** chat plugin. It has no chat panel and no LLM of its own, because the agent you connect *is* the AI. Both plugins can be installed side by side.

## What agents can do
- **Project and layers**: read project context, layer info, features, and field statistics; add data; manage the layer tree; zoom; select; evaluate expressions.
- **Processing**: run any QGIS Processing algorithm, plus smart macros (`prepare_clean_layer`, `spatial_aggregate_smart`, `plan_spatial_workflow`).
- **Quality control**: GeoQC topology audits and safe geometry repair (overlaps, gaps, slivers, dangles, self-intersections, datum checks).
- **Cartography and output**: ColorBrewer themes, labels, `render_map` (returns a PNG to the agent), print layouts, PDF/image export, and GeoPackage + SLD + ISO 19157-1 lineage bundles.
- **Data access**: Connected Folders (Read-Only or Read & Write) and QGIS Browser connections you mark Active (PostGIS, MS SQL, Oracle, SpatiaLite, WMS/WMTS, WFS/OAPIF, WCS, STAC, XYZ, Vector Tiles, ArcGIS REST, Cloud VSI, 3D Scenes, SensorThings), plus OSM Overpass, STAC search, and geocoding.

## Installation
1. Build the ZIP with the plugin files inside a top-level folder named `q_copilot_mcp/`, for example `git archive --format=zip --prefix=q_copilot_mcp/ -o q_copilot_mcp.zip HEAD`.
2. In QGIS, open **Plugins -> Manage and Install Plugins... -> Install from ZIP**.
3. Select `q_copilot_mcp.zip` and click **Install Plugin**.
4. Open **Plugins -> Q-Copilot MCP -> MCP Server...** and follow the next section.

For development, you can link the repository folder into your QGIS profile's `python/plugins` folder instead of installing the ZIP (on Windows: `mklink /J`). Do **not** use *Uninstall* in the Plugin Manager on a linked folder, because QGIS deletes the folder's contents, which is your source code.

## Connect an agent
1. In QGIS, open **Plugins -> Q-Copilot MCP -> MCP Server (Claude Code / Codex / Antigravity)...**.
2. Tick **Enable MCP server**, choose a **Permission mode**, and click **Apply**. You can also start and stop the server with the toolbar button. The server listens on `http://127.0.0.1:8765/mcp`, and a random bearer token is generated for you.
3. Copy the snippet for your client from the dialog. The snippets already contain your port and token.

**Claude Code** (direct HTTP):
```bash
claude mcp add --transport http --scope user qgis http://127.0.0.1:8765/mcp --header "Authorization: Bearer <TOKEN>"
```

**Codex CLI** (`~/.codex/config.toml`, using the bundled stdio bridge):
```toml
[mcp_servers.qgis]
command = "python"
args = ["<plugin folder>/mcp_stdio_bridge.py", "--port", "8765"]
env = { QCOPILOT_MCP_TOKEN = "<TOKEN>" }
tool_timeout_sec = 900
```

**Antigravity** (`mcp_config.json`):
```json
{ "mcpServers": { "qgis": { "serverUrl": "http://127.0.0.1:8765/mcp", "headers": { "Authorization": "Bearer <TOKEN>" } } } }
```
If your Antigravity build cannot send headers, use the `command` / `args` / `env` form with `mcp_stdio_bridge.py` instead.

## How it works and what it protects
- **Local only.** The server binds to `127.0.0.1`. Every request needs the bearer token, and non-loopback `Host`/`Origin` headers are rejected.
- **You stay in control.** *Ask* mode blocks every change. In *Careful* mode, an approval dialog (Allow once / Allow for this session / Deny) appears inside QGIS for each change. *Autopilot* runs changes without asking. A project checkpoint is captured automatically before changes, and **Plugins -> Q-Copilot MCP -> Undo last agent change** rolls it back.
- **Same guard rails as Q-Copilot.** The spatial pre-flight harness (CRS, geodesic, and MAUP checks) runs on every call, secrets are scrubbed from results, and `render_map` returns a real PNG image to the agent.
- **QGIS-safe threading.** Requests arrive on background threads, but every QGIS operation runs on the main Qt thread, one call at a time.
- `mcp_stdio_bridge.py` uses only the standard library and runs with any Python 3.8+. You don't need QGIS's own Python for it. It never routes through a system proxy. If an HTTP client sits behind a corporate proxy, add `127.0.0.1,localhost` to `NO_PROXY` or use the stdio bridge.
- Activity is logged in QGIS under **View -> Panels -> Log Messages -> Q-Copilot MCP**.

## Authorship & Acknowledgments
- Authored and maintained by **Bakhtiar Arif**, developed with AI-assisted engineering and human geospatial review.
- Spatial quality-control rules and scoring policies in the topology audit tools are adapted from [GeoQC](https://github.com/nandaisnanda/GeoQC) by Ananda Gunawan (MIT License).
