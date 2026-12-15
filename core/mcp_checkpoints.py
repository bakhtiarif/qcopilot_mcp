# SPDX-License-Identifier: GPL-2.0-or-later
"""
Project checkpoints for MCP tool calls (`core/mcp_checkpoints.py`).

Wraps `CheckpointManager` so that a snapshot is captured before an external agent changes the
project, and the user can roll back from Plugins > Q-Copilot MCP > Undo last agent change.
"""

from __future__ import annotations

import logging
from typing import Any

from .checkpoints import CheckpointManager

_LOG = logging.getLogger("q_copilot_mcp")


class McpCheckpoints:
    def __init__(self, iface: Any = None) -> None:
        self._iface = iface
        self._mgr = CheckpointManager()

    @property
    def count(self) -> int:
        try:
            return len(self._mgr.list_checkpoints())
        except Exception:
            return 0

    def capture(self, label: str) -> None:
        """Captures a snapshot without letting capture side effects change the project's file name."""
        proj = None
        orig_file = None
        try:
            from qgis.core import QgsProject

            proj = QgsProject.instance()
            orig_file = str(proj.fileName() or "") if proj is not None else None
        except Exception:
            proj = None
        try:
            self._mgr.capture(label)
        except Exception as exc:
            _LOG.debug("Auto-checkpoint skipped: %s", exc)
        finally:
            if proj is not None and orig_file is not None:
                try:
                    if str(proj.fileName() or "") != orig_file:
                        proj.setFileName(orig_file)
                except Exception:
                    _LOG.debug("Could not restore project file name after checkpoint")

    def restore_latest(self) -> tuple[bool, str]:
        ok, msg = self._mgr.restore()
        if ok:
            self._refresh_views()
        return ok, msg

    def cleanup(self) -> None:
        try:
            self._mgr.cleanup()
        except Exception:
            _LOG.debug("Checkpoint cleanup skipped")

    def _refresh_views(self) -> None:
        iface = self._iface
        if iface is None:
            return
        try:
            mc = iface.mapCanvas()
            if mc is not None:
                mc.refreshAllLayers()
            ltv = iface.layerTreeView()
            if ltv is not None:
                from qgis.core import QgsProject

                for lid in list(QgsProject.instance().mapLayers().keys()):
                    try:
                        ltv.refreshLayerSymbology(lid)
                    except Exception:
                        _LOG.debug("Symbology refresh skipped for %s", lid)
                ltv.viewport().update()
        except Exception as exc:
            _LOG.debug("Canvas/layer tree refresh after undo failed: %s", exc)
