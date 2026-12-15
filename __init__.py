# SPDX-License-Identifier: GPL-2.0-or-later
"""Q-Copilot MCP — local MCP server exposing the Q-Copilot QGIS tool suite to external AI agents (QGIS 3.28 - 4.99, Qt5 & Qt6)."""

from __future__ import annotations


def classFactory(iface):
    from .plugin import QCopilotMcpPlugin
    return QCopilotMcpPlugin(iface)
