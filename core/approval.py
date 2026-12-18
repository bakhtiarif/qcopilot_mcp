# SPDX-License-Identifier: GPL-2.0-or-later
"""
When the user is asked before a tool runs, and what one answer covers.

The same rules apply to the MCP server and to the chat. Pure Python: it also runs on threads that must not touch QGIS.
"""

from __future__ import annotations

from typing import Any, Iterable, NamedTuple


class Notice(NamedTuple):
    """Something the user must know before this call runs, e.g. unsaved work that it would throw away."""

    text: str
    always_ask: bool = True  # also in Autopilot and after "Allow for this session"


class Approval(NamedTuple):
    """The question to the user about one call."""

    danger: str
    session_key: str | None  # remembered after "Allow for this session"; None: the user is asked every time
    notices: tuple[str, ...] = ()
    outside_paths: tuple[str, ...] = ()

    @property
    def session_scope(self) -> str:
        """What "Allow for this session" covers, e.g. "workspace_manage_files (rename)"."""
        tool, _, action = (self.session_key or "").rpartition(":")[0].partition(":")
        return f"{tool} ({action})" if action else tool


def approval_for(spec: Any, args: dict[str, Any], mode: str, approved: Iterable[str], *,
                 notices: Iterable[Notice] = (), outside_paths: Iterable[str] = ()) -> Approval | None:
    """The question to ask before this call of `spec` runs, or None when it may run right away."""
    notices, outside = tuple(notices), tuple(outside_paths)
    danger, key = spec.effective_danger(args), spec.approval_name(args)
    always = bool(outside) or spec.always_confirm or any(n.always_ask for n in notices)
    # Only a change that destroys nothing can be allowed for the whole session
    lasting = danger == "write" and key is not None and not always
    if not always and (danger == "read" or mode == "autopilot" or (lasting and key in approved)):
        return None
    texts = tuple(n.text for n in notices)
    if args.get("overwrite") or args.get("replace"):
        texts += ("This may replace something that already exists.",)
    return Approval(danger, key if lasting else None, texts, outside)
