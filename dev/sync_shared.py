# SPDX-License-Identifier: GPL-2.0-or-later
"""Keeps the code that Q-Copilot MCP and Q-Copilot share identical.

The two plugins are checked out next to each other, as `mcp_q_copilot` and `q_copilot`. The files listed in
`shared_code.json` must be the same in both; what differs between the plugins (name, logger, folder names) comes from
each plugin's own `core/brand.py`. `shared_code.json` also keeps the hash each file had at the last sync, so this
script can tell which plugin was edited and copy the change to the other one.

    python dev/sync_shared.py                      check only; exits with 1 when something is out of sync
    python dev/sync_shared.py --write              copy each edited file to the other plugin, update both manifests
    python dev/sync_shared.py --write --from q_copilot
                                                   files edited in both plugins: keep the version of this plugin
    python dev/sync_shared.py --add core/x.py --from q_copilot
                                                   start sharing a file, taking it from this plugin

Line endings are ignored: Git may check a file out with CRLF in one folder and LF in the other.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path

REPOS = ("mcp_q_copilot", "q_copilot")
MANIFEST = "shared_code.json"
NOTE = ("Files that must stay identical in Q-Copilot MCP and Q-Copilot, with their SHA-256 (LF line endings) at the "
        "last sync. Edit a shared file in either plugin, then run `python dev/sync_shared.py --write`.")


def digest(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def load_manifest(root: Path) -> dict[str, str]:
    path = root / MANIFEST
    if not path.is_file():
        return {}
    files = json.loads(path.read_text(encoding="utf-8")).get("files") or {}
    return {str(k): str(v) for k, v in files.items()}


def save_manifest(root: Path, files: dict[str, str]) -> None:
    body = json.dumps({"note": NOTE, "files": dict(sorted(files.items()))}, indent=2, ensure_ascii=False) + "\n"
    (root / MANIFEST).write_text(body, encoding="utf-8", newline="\n")


@dataclass
class Step:
    path: str
    kind: str  # same | copy | conflict | missing
    source: str = ""  # repo the file is copied from


def plan(roots: dict[str, Path], manifest: dict[str, str], prefer: str = "") -> list[Step]:
    """What a sync would do with each shared file."""
    a_name, b_name = REPOS
    steps = []
    for rel in sorted(manifest):
        a, b, last = digest(roots[a_name] / rel), digest(roots[b_name] / rel), manifest[rel]
        if a is None and b is None:
            steps.append(Step(rel, "missing"))
        elif a == b:
            steps.append(Step(rel, "same"))
        elif b is None or (a is not None and b == last and a != last):
            steps.append(Step(rel, "copy", a_name))
        elif a is None or (a == last and b != last):
            steps.append(Step(rel, "copy", b_name))
        elif prefer in REPOS:
            steps.append(Step(rel, "copy", prefer))
        else:
            steps.append(Step(rel, "conflict"))
    return steps


def copy_file(src: Path, dst: Path) -> None:
    """Copies the text, keeping the line endings the destination already uses."""
    text = src.read_bytes().replace(b"\r\n", b"\n")
    if dst.is_file() and b"\r\n" in dst.read_bytes():
        text = text.replace(b"\n", b"\r\n")
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(text)


def sync(roots: dict[str, Path], prefer: str = "", write: bool = False, add: list[str] | None = None) -> tuple[int, list[str]]:
    """Returns (exit code, report lines). Nothing is written unless `write` is true."""
    manifest = load_manifest(roots[REPOS[0]]) or load_manifest(roots[REPOS[1]])
    other = load_manifest(roots[REPOS[1]])
    report: list[str] = []
    if other and other != manifest:
        report.append(f"{MANIFEST} differs between the plugins; the union is used.")
        for rel, value in other.items():
            manifest.setdefault(rel, value)
    for rel in add or []:
        if prefer not in REPOS:
            return 2, ["--add needs --from <plugin folder> to say which copy to start from."]
        manifest[rel.replace("\\", "/")] = ""
    steps = plan(roots, manifest, prefer)
    bad = [s for s in steps if s.kind in ("conflict", "missing")]
    pending = [s for s in steps if s.kind == "copy"]
    stale = [s for s in steps if s.kind == "same" and digest(roots[REPOS[0]] / s.path) != manifest[s.path]]
    for s in pending:
        target = REPOS[1] if s.source == REPOS[0] else REPOS[0]
        report.append(f"{'copied' if write else 'to copy'}: {s.path} ({s.source} -> {target})")
    for s in stale:
        report.append(f"{'recorded' if write else 'to record'}: {s.path} (edited the same way in both plugins)")
    for s in bad:
        why = "is missing in both plugins" if s.kind == "missing" else "was edited in both plugins; choose one with --from"
        report.append(f"{s.kind.upper()}: {s.path} {why}")
    if write and not bad:
        for s in pending:
            target = REPOS[1] if s.source == REPOS[0] else REPOS[0]
            copy_file(roots[s.source] / s.path, roots[target] / s.path)
        files = {s.path: digest(roots[REPOS[0]] / s.path) or "" for s in steps}
        for root in roots.values():
            save_manifest(root, files)
        return 0, report or ["Shared code is in sync."]
    if bad:
        return 1, report
    if pending or stale:
        return (0, report) if write else (1, report + ["Run `python dev/sync_shared.py --write`."])
    return 0, ["Shared code is in sync."]


def find_roots(here: Path) -> dict[str, Path]:
    parent = here.parent
    roots = {name: parent / name for name in REPOS}
    missing = [n for n, p in roots.items() if not (p / "metadata.txt").is_file()]
    if missing:
        raise SystemExit(f"Put both plugins in one folder: {', '.join(missing)} not found next to {here.name}.")
    return roots


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--write", action="store_true", help="copy edited files and update the manifests")
    ap.add_argument("--from", dest="prefer", choices=REPOS, default="", help="plugin whose copy wins when both were edited")
    ap.add_argument("--add", nargs="*", default=[], help="start sharing these files (relative paths)")
    args = ap.parse_args(argv)
    code, lines = sync(find_roots(Path(__file__).resolve().parents[1]), args.prefer, args.write or bool(args.add), args.add)
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(main())
