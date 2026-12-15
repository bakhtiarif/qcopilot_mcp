# Q-Copilot MCP for QGIS

**Q-Copilot MCP** (`q_copilot_mcp`), a fork of Q-Copilot with a built-in local MCP server, is a standalone, cross-platform multi-provider geospatial AI copilot for **QGIS 3.28 – 4.99** (Qt5 & Qt6) on **Windows, macOS, and Linux**, distributed under `GPL-2.0-or-later` with **zero mandatory external `pip` dependencies**.

## Key Capabilities
- **Multi-Provider AI & Image Vision**: Direct OpenAI-compatible SSE streaming to OpenRouter, Google Gemini, OpenAI, and local/LAN Ollama, LM Studio, or vLLM gateways with zero third-party cloud relay or telemetry.
- **Gold-Standard Spatial Intelligence Harness**: Automatic local UTM & multi-zone Equal-Area CRS advisor (with SRGI2013 awareness), Anti-MAUP intensive vs. extensive spatial aggregation, DE-9IM predicate enforcement, ColorBrewer 2.0 perceptual styling, automatic cartographic layer ordering (`Point -> Line -> Polygon -> Raster -> Basemap`), Symbolic Cartographic QA (even on text-only models), and OGC GeoPackage + SLD + ISO 19157-1 lineage export.
- **Direct QGIS `Layers` Panel Drag-and-Drop & Contextual Multi-Quote**: Drag single layers, multi-selections, or Layer Groups from the QGIS `Layers` panel straight into your prompt at the cursor (`@LayerName` / `@[Layer With Spaces]`), and quote any assistant finding in 1 click.
- **Connected Folders & QGIS Browser Connections Bridge**: Explicit `Active` + `Read-Only` / `Read & Write` governance for local GIS folders (with Windows NTFS lock protection) and all 13 saved QGIS Browser connection families (PostGIS, MS SQL, Oracle, SpatiaLite, WMS/WMTS, WFS/OGC API-Features, WCS, STAC, XYZ, Vector Tiles, ArcGIS REST, Cloud VSI, 3D Scenes, and SensorThings) with zero credential exposure via `QgsAuthManager`.

## Installation
1. Build the ZIP with the plugin files inside a top-level folder named `q_copilot_mcp/`, for example `git archive --format=zip --prefix=q_copilot_mcp/ -o q_copilot_mcp.zip HEAD`.
2. In QGIS, open **Plugins -> Manage and Install Plugins... -> Install from ZIP**.
3. Select `q_copilot_mcp.zip` and click **Install Plugin**.
4. Open **Q-Copilot MCP** from the toolbar or **Plugins -> Q-Copilot MCP**, click **API Profiles**, and configure your preferred LLM endpoint and model.

## Use QGIS from external agents (MCP)
Q-Copilot MCP has a built-in local [Model Context Protocol](https://modelcontextprotocol.io) server. With it, agents such as **Claude Code**, **OpenAI Codex CLI**, and **Google Antigravity** can operate your running QGIS session through all of the plugin's tools: project context, Processing, styling, GeoQC, layouts, exports, connected folders, and Browser connections.

1. In QGIS, open **Plugins -> Q-Copilot MCP -> MCP Server (Claude Code / Codex / Antigravity)...**.
2. Tick **Enable MCP server** and click **Apply**. The server listens on `http://127.0.0.1:8765/mcp`, and a random bearer token is generated for you.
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

How it works and what it protects:
- **Local only.** The server binds to `127.0.0.1`. Every request needs the bearer token, and non-loopback `Host`/`Origin` headers are rejected.
- **You stay in control.** Tool calls follow the panel's permission mode. *Ask* blocks every change. In *Careful* mode, an approval dialog (Allow once / Allow for this session / Deny) appears inside QGIS for each change. *Autopilot* runs changes without asking. Before the first change, a project checkpoint is captured automatically, so you can undo it from the panel.
- **Same guard rails as the chat panel.** The spatial pre-flight harness (CRS, geodesic, and MAUP checks) runs on every call, secrets are scrubbed from results, and `render_map` returns a real PNG image to the agent.
- **QGIS-safe threading.** Requests arrive on background threads, but every QGIS operation runs on the main Qt thread, one call at a time.
- `mcp_stdio_bridge.py` uses only the standard library and runs with any Python 3.8+. You don't need QGIS's own Python for it. It never routes through a system proxy. If an HTTP client sits behind a corporate proxy, add `127.0.0.1,localhost` to `NO_PROXY` or use the stdio bridge.
- Activity is logged in QGIS under **View -> Panels -> Log Messages -> Q-Copilot MCP**.

## Authorship & Acknowledgments
- Authored and maintained by **Bakhtiar Arif**, developed with AI-assisted engineering and human geospatial review.
- Spatial quality-control rules and scoring policies in the topology audit tools are adapted from [GeoQC](https://github.com/nandaisnanda/GeoQC) by Ananda Gunawan (MIT License).
