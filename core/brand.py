# SPDX-License-Identifier: GPL-2.0-or-later
"""What makes this plugin itself. The code shared with Q-Copilot (listed in shared_code.json) reads its name, logger and
folder names from here, so the shared files stay identical in both plugins."""

PRODUCT = "Q-Copilot MCP"
LOG_NAME = "q_copilot_mcp"
FILE_SLUG = "qcopilot_mcp"  # temporary and cache folder names
UA_NAME = "QCopilotMCP-QGIS-Plugin"
AI_USER = "agents"  # who works with the connections and folders
FOLDERS_STEP = "open the Q-Copilot MCP panel in QGIS (toolbar icon) and click the Folders button"
DATA_STEP = "open the Q-Copilot MCP panel in QGIS (toolbar icon) and click the Data Connections button"
