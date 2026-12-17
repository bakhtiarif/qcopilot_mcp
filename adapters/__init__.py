# SPDX-License-Identifier: GPL-2.0-or-later
"""Built-in adapters: Q-Copilot MCP tools for plugins whose authors have not registered any."""
from __future__ import annotations

from . import kugi

BUILTIN_ADAPTERS = {kugi.PLUGIN_ID: kugi}
