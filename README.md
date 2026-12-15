# Q-Copilot MCP for QGIS

**Q-Copilot MCP** (`q_copilot_mcp`) is a QGIS plugin that runs a local [Model Context Protocol](https://modelcontextprotocol.io) server inside QGIS. With it, external AI agents such as **Claude Code**, **OpenAI Codex CLI**, and **Google Antigravity** can operate your live QGIS session using the Q-Copilot spatial tool suite. It supports **QGIS 3.28 – 4.99** (Qt5 & Qt6) on Windows, macOS, and Linux, is licensed `GPL-2.0-or-later`, and needs **no `pip` dependencies**.

It is the MCP companion of the **Q-Copilot** chat plugin. It has no chat panel and no LLM of its own, because the agent you connect *is* the AI. Both plugins can be installed side by side.

## What agents can do
- **Project and layers**: read project context, layer info, features, and field statistics; add data; manage the layer tree; zoom; select; evaluate expressions.
- **Processing**: run any QGIS Processing algorithm, plus smart macros (`prepare_clean_layer`, `spatial_aggregate_smart`, `plan_spatial_workflow`).
- **Quality control**: GeoQC topology audits and safe geometry repair (overlaps, gaps, slivers, dangles, self-intersections, datum checks).
- **Cartography and output**: ColorBrewer themes, labels, `render_map` (returns a PNG to the agent), print layouts, PDF/image export, and GeoPackage + SLD + ISO 19157-1 lineage bundles.
- **Data access**: Connected Folders (Read-Only or Read & Write) and QGIS Browser connections you mark Active (PostGIS, MS SQL, Oracle, SpatiaLite, WMS/WMTS, WFS/OAPIF, WCS, STAC, XYZ, Vector Tiles, ArcGIS REST, Cloud VSI, 3D Scenes, SensorThings), plus OSM Overpass, STAC search, and geocoding.

## Quick start (no technical setup)
1. **Install the plugin.** In QGIS, open **Plugins -> Manage and Install Plugins... -> Install from ZIP**, select `q_copilot_mcp.zip`, and click **Install Plugin**. The MCP server starts automatically.
2. **Install your AI agent**, for example Google Antigravity, Claude Code, or Codex CLI.
3. **Connect.** In QGIS, click **Connect AI agents…** in the yellow bar, or open **Plugins -> Q-Copilot MCP -> Connect AI Agents...**. Then click **Connect** next to your agent. No token, JSON editing, or Python install is needed.
4. **Reload the agent.** In Antigravity, open **Additional Options (...) -> MCP Servers** and refresh, or restart Antigravity. For Claude Code or Codex, start a new session. Then ask, for example: *"list the layers in my QGIS project"*.

If you install the agent after the plugin, open **Connect AI Agents...** again and click **Connect**. If you change the port, click **Reconnect**.

### What "Connect" writes
| Agent | Config file | Entry |
|---|---|---|
| Antigravity | `~/.gemini/config/mcp_config.json` | `"qgis": { "url": "http://127.0.0.1:8765/mcp" }` |
| Claude Code | user scope, via `claude mcp add --transport http --scope user qgis http://127.0.0.1:8765/mcp` | |
| Codex CLI | `~/.codex/config.toml` | `[mcp_servers.qgis]` with `url = "http://127.0.0.1:8765/mcp"` |

Other servers and settings in those files are kept, a `.bak` copy is written first, and a file that cannot be parsed is never overwritten. **Show manual setup** in the dialog shows the same snippets for copying by hand. For clients that only support stdio, use `mcp_stdio_bridge.py` (any Python 3.8+, standard library only).

### Building the ZIP / development
- Build: `git archive --format=zip --prefix=q_copilot_mcp/ -o ../q_copilot_mcp.zip HEAD`. Keep the ZIP **outside** the source folder.
- Never link the source folder into a QGIS profile's `python/plugins` folder (junction or symlink). Installing a ZIP or uninstalling there deletes the linked folder's contents.

## How it works and what it protects
- **Local only, no token.** The server binds to `127.0.0.1`, so other computers cannot reach it. Requests with a non-loopback `Host` or `Origin` header are rejected, so web pages in your browser cannot drive QGIS. Programs running on your own computer can connect, so stop the server (toolbar button) when you don't need it.
- **You stay in control.** *Ask* mode blocks every change. In *Careful* mode (the default), an approval dialog (Allow once / Allow for this session / Deny) appears inside QGIS for each change. *Autopilot* runs changes without asking. A project checkpoint is captured automatically before changes, and **Plugins -> Q-Copilot MCP -> Undo last agent change** rolls it back.
- **Same guard rails as Q-Copilot.** The spatial pre-flight harness (CRS, geodesic, and MAUP checks) runs on every call, secrets are scrubbed from results, and `render_map` returns a real PNG image to the agent.
- **QGIS-safe threading.** Requests arrive on background threads, but every QGIS operation runs on the main Qt thread, one call at a time.
- **Proxies.** If an agent sits behind a corporate proxy, add `127.0.0.1,localhost` to `NO_PROXY`.
- Activity is logged in QGIS under **View -> Panels -> Log Messages -> Q-Copilot MCP**.

## Authorship & Acknowledgments
- Authored and maintained by **Bakhtiar Arif**, developed with AI-assisted engineering and human geospatial review.
- Spatial quality-control rules and scoring policies in the topology audit tools are adapted from [GeoQC](https://github.com/nandaisnanda/GeoQC) by Ananda Gunawan (MIT License).
