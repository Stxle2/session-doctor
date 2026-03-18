#!/usr/bin/env python3
"""
SessionDoctor.py — OpenClaw session health CLI + TUI explorer

Modes:
  scan    — inspect sessions, locks, tool-id mismatches, duplicates, corruption
  repair  — scan + optional fixes (--fix-tool-ids, --remove-locks, --fuse)
  ui      — interactive Textual TUI explorer (default when no mode given)

Usage:
  python3 SessionDoctor.py                          # open TUI
  python3 SessionDoctor.py scan                     # scan all agents
  python3 SessionDoctor.py scan --agent vaen        # scan one agent
  python3 SessionDoctor.py repair --agent vaen --apply --fix-tool-ids
  python3 SessionDoctor.py repair --agent vaen --apply --remove-locks --fuse
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

VERSION = "1.0.0"

# ── Paths ─────────────────────────────────────────────────────────────────────

def detect_root() -> Path:
    for candidate in [Path.home() / ".openclaw", Path.home() / "openclaw"]:
        if candidate.is_dir():
            return candidate
    raise SystemExit("ERROR: Cannot detect OpenClaw root. Use --root PATH.")


# ── Data classes ──────────────────────────────────────────────────────────────

@dataclass
class LockInfo:
    path: Path
    pid: Optional[int]
    alive: bool
    age_s: int
    status: str  # active-lock | stale-dead-pid | stale-no-pid

@dataclass
class ToolIdIssue:
    session_path: Path
    agent: str
    tool_id: str
    orphan_line: int   # -1 if not found
    error_loop_count: int
    can_repair: str    # yes | maybe | check-manually

@dataclass
class SessionInfo:
    path: Path
    agent: str
    size_bytes: int
    mtime: float
    corruption: list[str]
    health_hits: int
    tool_issues: list[ToolIdIssue] = field(default_factory=list)
    duplicate_hash: Optional[str] = None


# ── Core scanner ──────────────────────────────────────────────────────────────

class Doctor:
    def __init__(self, root: Path, agent_filter: Optional[str] = None):
        self.root = root
        self.agent_filter = agent_filter
        self.sessions: list[SessionInfo] = []
        self.locks: list[LockInfo] = []
        self.duplicate_groups: dict[str, list[Path]] = {}

    # ── Discovery ─────────────────────────────────────────────────────────────

    def _session_dirs(self):
        agents_dir = self.root / "agents"
        if self.agent_filter:
            yield agents_dir / self.agent_filter / "sessions"
        else:
            for p in sorted(agents_dir.iterdir()):
                yield p / "sessions"

    def _jsonl_files(self):
        for d in self._session_dirs():
            if d.is_dir():
                yield from sorted(d.glob("*.jsonl"))

    def _lock_files(self):
        for d in self._session_dirs():
            if d.is_dir():
                yield from d.glob("*.lock")

    @staticmethod
    def _agent_of(path: Path) -> str:
        parts = path.parts
        try:
            idx = parts.index("agents")
            return parts[idx + 1]
        except (ValueError, IndexError):
            return "unknown"

    # ── Lock scanning ─────────────────────────────────────────────────────────

    def scan_locks(self):
        self.locks.clear()
        for lf in self._lock_files():
            pid = self._parse_pid(lf)
            age = int(time.time() - lf.stat().st_mtime)
            alive = self._pid_alive(pid)
            if alive:
                status = "active-lock"
            elif pid:
                status = "stale-dead-pid"
            else:
                status = "stale-no-pid"
            self.locks.append(LockInfo(lf, pid, alive, age, status))

    @staticmethod
    def _parse_pid(path: Path) -> Optional[int]:
        try:
            text = path.read_text(errors="replace")
            m = re.search(r"pid[=: ]+(\d+)", text, re.I)
            return int(m.group(1)) if m else None
        except Exception:
            return None

    @staticmethod
    def _pid_alive(pid: Optional[int]) -> bool:
        if not pid:
            return False
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    # ── Session scanning ──────────────────────────────────────────────────────

    HEALTH_RE = re.compile(
        r"cooldown|rate.?limit|429|timeout|locked|lock timeout|"
        r"all models failed|context length|corrupt|invalid json|failed before reply",
        re.I,
    )

    def _corruption_flags(self, path: Path) -> list[str]:
        flags = []
        try:
            stat = path.stat()
            if stat.st_size == 0:
                flags.append("empty-file")
            last = path.read_bytes()[-200:]
            if not re.search(rb"[{}\[\]]", last):
                flags.append("tail-not-jsonish")
        except Exception:
            flags.append("unreadable")
        return flags

    def scan_sessions(self):
        self.sessions.clear()
        seen_hashes: dict[str, list[Path]] = {}

        for jf in self._jsonl_files():
            agent = self._agent_of(jf)
            try:
                stat = jf.stat()
            except Exception:
                continue
            corruption = self._corruption_flags(jf)
            try:
                text = jf.read_text(errors="replace")
                hits = len(self.HEALTH_RE.findall(text))
            except Exception:
                hits = 0

            # Simple content hash (normalised)
            norm = re.sub(r"\d{4}-\d{2}-\d{2}T[\d:.+Z-]+", "<ts>", text)
            norm = re.sub(r'"id":"[^"]+"', '"id":"<id>"', norm)
            h = str(hash(norm))
            seen_hashes.setdefault(h, []).append(jf)

            tool_issues = self._scan_tool_ids(jf, agent)

            info = SessionInfo(
                path=jf,
                agent=agent,
                size_bytes=stat.st_size,
                mtime=stat.st_mtime,
                corruption=corruption,
                health_hits=hits,
                tool_issues=tool_issues,
                duplicate_hash=h,
            )
            self.sessions.append(info)

        # Mark duplicates
        self.duplicate_groups = {h: paths for h, paths in seen_hashes.items() if len(paths) > 1}
        for s in self.sessions:
            if s.duplicate_hash not in self.duplicate_groups:
                s.duplicate_hash = None

    # ── Tool-id mismatch detection ────────────────────────────────────────────

    @staticmethod
    def _scan_tool_ids(path: Path, agent: str) -> list[ToolIdIssue]:
        issues: list[ToolIdIssue] = []
        try:
            lines = path.read_text(errors="replace").splitlines()
        except Exception:
            return issues

        tool_calls: dict[str, int] = {}   # id -> line index
        tool_results: set[str] = set()
        error_loop: dict[str, int] = {}

        for i, raw in enumerate(lines):
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            m = msg.get("message", {})
            role = m.get("role", "")
            content = m.get("content", [])
            if not isinstance(content, list):
                content = []

            # Collect toolCall ids from assistant turns
            if role == "assistant":
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") == "toolCall":
                        tid = blk.get("id", "")
                        if tid and tid not in tool_calls:
                            tool_calls[tid] = i

            # Collect toolResult ids
            if role == "toolResult":
                tid = m.get("toolCallId", "")
                if tid:
                    tool_results.add(tid)
            if role == "user":
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") == "tool_result":
                        tid = blk.get("tool_use_id", "")
                        if tid:
                            tool_results.add(tid)

            # Count error-loop turns
            if m.get("stopReason") in ("error", "aborted"):
                err_msg = m.get("errorMessage", "")
                for tid in tool_calls:
                    bare = tid.replace("_", "")
                    if bare in err_msg or tid in err_msg:
                        error_loop[tid] = error_loop.get(tid, 0) + 1

        # Emit orphans
        reported: set[str] = set()
        for tid, line_idx in sorted(tool_calls.items(), key=lambda x: x[1]):
            if tid in tool_results:
                continue
            loops = error_loop.get(tid, 0)
            # Repairable if: has error loops OR orphan line is known (we can inject safely)
            can = "yes" if (loops > 0 or line_idx >= 0) else "maybe"
            issues.append(ToolIdIssue(path, agent, tid, line_idx, loops, can))
            reported.add(tid)

        # Catch error-loop orphans not in tool_calls dict (id format mismatch)
        for tid, cnt in error_loop.items():
            if tid in reported:
                continue
            # Try to locate with bare-id match
            orphan_line = -1
            for i, raw in enumerate(lines):
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                for blk in (msg.get("message", {}).get("content") or []):
                    if isinstance(blk, dict) and blk.get("type") == "toolCall":
                        stored = blk.get("id", "")
                        if stored == tid or stored.replace("_", "") == tid.replace("_", ""):
                            orphan_line = i
                            break
                if orphan_line >= 0:
                    break
            can = "yes" if orphan_line >= 0 else "check-manually"
            issues.append(ToolIdIssue(path, agent, tid, orphan_line, cnt, can))
            reported.add(tid)

        return issues

    # ── Repair: tool ids ──────────────────────────────────────────────────────

    @staticmethod
    def repair_tool_id(issue: ToolIdIssue, dry_run: bool = True) -> str:
        if dry_run:
            return (
                f"DRY-RUN: would inject synthetic toolResult for {issue.tool_id} "
                f"after line {issue.orphan_line} and strip {issue.error_loop_count} error-loop turns"
            )

        path = issue.session_path  # ToolIdIssue.session_path (not .path)
        target_tid = issue.tool_id
        orphan_line = issue.orphan_line

        lines = path.read_text(errors="replace").splitlines(keepends=True)
        bak = Path(str(path) + f".doctor.{int(time.time())}")
        bak.write_text("".join(lines))

        # Find exact insert point + error loop indices
        insert_after = orphan_line
        error_indices: set[int] = set()
        parent_id = ""

        for i, raw in enumerate(lines):
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            m = msg.get("message", {})
            stop = m.get("stopReason", "")
            err_msg = m.get("errorMessage", "")
            tid_bare = target_tid.replace("_", "")

            content = m.get("content", [])
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") == "toolCall":
                        stored = blk.get("id", "")
                        if stored == target_tid or stored.replace("_", "") == target_tid.replace("_", ""):
                            if stop in ("toolUse", "stop"):
                                insert_after = i
                                parent_id = msg.get("id", "")

            if stop in ("error", "aborted") and (tid_bare in err_msg or target_tid in err_msg):
                error_indices.add(i)

        # Build synthetic result
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        now_ms = int(time.time() * 1000)
        synthetic = {
            "type": "message",
            "id": uuid.uuid4().hex[:8],
            "parentId": parent_id,
            "timestamp": now_iso,
            "message": {
                "role": "toolResult",
                "toolCallId": target_tid,
                "toolName": "exec",
                "content": [{
                    "type": "text",
                    "text": (
                        "[openclaw] session interrupted before tool result was recorded; "
                        "synthetic result injected by SessionDoctor for transcript repair."
                    ),
                }],
                "details": {"status": "synthetic", "exitCode": -1, "durationMs": 0},
                "timestamp": now_ms,
            },
        }

        new_lines: list[str] = []
        for i, raw in enumerate(lines):
            if i in error_indices:
                continue
            new_lines.append(raw)
            if i == insert_after:
                new_lines.append(json.dumps(synthetic) + "\n")

        path.write_text("".join(new_lines))
        return (
            f"✅ Injected synthetic toolResult for {target_tid} after line {insert_after}. "
            f"Stripped {len(error_indices)} error-loop turns. "
            f"Backup: {bak.name}"
        )

    # ── Repair: locks ─────────────────────────────────────────────────────────

    @staticmethod
    def remove_stale_lock(lock: LockInfo, dry_run: bool = True) -> str:
        if lock.status == "active-lock":
            return f"SKIP: {lock.path.name} is an active lock (PID {lock.pid})"
        if dry_run:
            return f"DRY-RUN: would remove stale lock {lock.path.name}"
        lock.path.unlink(missing_ok=True)
        return f"✅ Removed stale lock: {lock.path.name}"

    # ── Summary ───────────────────────────────────────────────────────────────

    def summary(self) -> dict:
        all_tool_issues = [ti for s in self.sessions for ti in s.tool_issues]
        return {
            "sessions_total": len(self.sessions),
            "sessions_corrupt": sum(1 for s in self.sessions if s.corruption),
            "sessions_with_tool_issues": sum(1 for s in self.sessions if s.tool_issues),
            "tool_id_orphans": len(all_tool_issues),
            "tool_id_repairable": sum(1 for ti in all_tool_issues if ti.can_repair in ("yes",)),
            "locks_total": len(self.locks),
            "locks_stale": sum(1 for l in self.locks if "stale" in l.status),
            "locks_active": sum(1 for l in self.locks if l.status == "active-lock"),
            "duplicate_groups": len(self.duplicate_groups),
            "health_hits_total": sum(s.health_hits for s in self.sessions),
        }


# ── Rich CLI output ────────────────────────────────────────────────────────────

def run_scan(doctor: Doctor, verbose: bool = False):
    from rich.console import Console
    from rich.table import Table
    from rich import box

    console = Console()
    doctor.scan_locks()
    doctor.scan_sessions()

    summ = doctor.summary()

    console.rule("[bold cyan]SessionDoctor — Scan Report[/]")

    # Summary panel
    from rich.panel import Panel
    lines = [
        f"[bold]Sessions:[/]  {summ['sessions_total']}  "
        f"[red]corrupt: {summ['sessions_corrupt']}[/]  "
        f"[yellow]dup groups: {summ['duplicate_groups']}[/]",
        f"[bold]Tool-id orphans:[/]  {summ['tool_id_orphans']}  "
        f"([green]repairable: {summ['tool_id_repairable']}[/])",
        f"[bold]Locks:[/]  {summ['locks_total']}  "
        f"stale: {summ['locks_stale']}  active: {summ['locks_active']}",
        f"[bold]Health hits:[/]  {summ['health_hits_total']}",
    ]
    console.print(Panel("\n".join(lines), title="Summary", border_style="cyan"))

    # Tool-id issues table
    all_issues = [ti for s in doctor.sessions for ti in s.tool_issues]
    if all_issues:
        t = Table(title="Tool-ID Orphans", box=box.SIMPLE_HEAVY, show_lines=False)
        t.add_column("Agent", style="cyan")
        t.add_column("Session", style="dim")
        t.add_column("Tool ID", style="yellow")
        t.add_column("Line", justify="right")
        t.add_column("Loop×", justify="right", style="red")
        t.add_column("Repair?", justify="center")
        for ti in all_issues:
            color = {"yes": "green", "maybe": "yellow"}.get(ti.can_repair, "dim")
            t.add_row(
                ti.agent,
                ti.session_path.stem[:20],
                ti.tool_id,
                str(ti.orphan_line) if ti.orphan_line >= 0 else "?",
                str(ti.error_loop_count),
                f"[{color}]{ti.can_repair}[/]",
            )
        console.print(t)

    # Locks table
    if doctor.locks:
        t = Table(title="Locks", box=box.SIMPLE_HEAVY)
        t.add_column("File", style="dim")
        t.add_column("PID", justify="right")
        t.add_column("Alive")
        t.add_column("Age (s)", justify="right")
        t.add_column("Status")
        for lk in doctor.locks:
            color = "red" if lk.status == "active-lock" else "yellow"
            t.add_row(lk.path.name, str(lk.pid or "-"), str(lk.alive), str(lk.age_s),
                      f"[{color}]{lk.status}[/]")
        console.print(t)

    # Session table (verbose or issues only)
    if verbose or summ["sessions_corrupt"] or summ["sessions_with_tool_issues"]:
        t = Table(title="Sessions", box=box.SIMPLE_HEAVY, show_lines=False)
        t.add_column("Agent", style="cyan")
        t.add_column("Session ID", style="dim")
        t.add_column("Size", justify="right")
        t.add_column("Modified")
        t.add_column("Corrupt")
        t.add_column("Health↑", justify="right")
        t.add_column("Tool issues", justify="right")
        for s in doctor.sessions:
            if not verbose and not s.corruption and not s.tool_issues:
                continue
            mod = datetime.fromtimestamp(s.mtime).strftime("%m-%d %H:%M")
            corrupt_str = ",".join(s.corruption) if s.corruption else "[dim]—[/]"
            size_str = f"{s.size_bytes // 1024}K"
            t.add_row(
                s.agent, s.path.stem[:24], size_str, mod,
                f"[red]{corrupt_str}[/]" if s.corruption else corrupt_str,
                str(s.health_hits),
                f"[yellow]{len(s.tool_issues)}[/]" if s.tool_issues else "[dim]0[/]",
            )
        console.print(t)

    console.rule()


def run_repair(doctor: Doctor, fix_tool_ids: bool, remove_locks: bool, apply: bool, yes: bool):
    from rich.console import Console
    from rich.prompt import Confirm
    console = Console()

    doctor.scan_locks()
    doctor.scan_sessions()

    run_scan(doctor)

    if fix_tool_ids:
        console.rule("[bold yellow]Repairing Tool-ID Orphans[/]")
        all_issues = [ti for s in doctor.sessions for ti in s.tool_issues if ti.can_repair == "yes"]
        if not all_issues:
            console.print("[green]No repairable tool-id orphans found.[/]")
        for ti in all_issues:
            console.print(f"\n[yellow]→ {ti.agent}[/] {ti.session_path.stem[:24]} "
                          f"[cyan]{ti.tool_id}[/] (line {ti.orphan_line}, {ti.error_loop_count}× loops)")
            if not apply:
                console.print(f"  [dim]{Doctor.repair_tool_id(ti, dry_run=True)}[/]")
                continue
            if not yes and not Confirm.ask("  Apply?"):
                continue
            result = Doctor.repair_tool_id(ti, dry_run=False)
            console.print(f"  {result}")

    if remove_locks:
        console.rule("[bold yellow]Removing Stale Locks[/]")
        stale = [lk for lk in doctor.locks if "stale" in lk.status]
        if not stale:
            console.print("[green]No stale locks found.[/]")
        for lk in stale:
            console.print(f"\n[yellow]→[/] {lk.path.name} (age {lk.age_s}s)")
            if not apply:
                console.print(f"  [dim]{Doctor.remove_stale_lock(lk, dry_run=True)}[/]")
                continue
            if not yes and not Confirm.ask("  Remove?"):
                continue
            result = Doctor.remove_stale_lock(lk, dry_run=False)
            console.print(f"  {result}")

    console.rule()


# ── Textual TUI ────────────────────────────────────────────────────────────────

def run_tui(doctor: Doctor):
    # Patch event loop conflicts (e.g. Jupyter, some terminal environments)
    try:
        import nest_asyncio
        nest_asyncio.apply()
    except ImportError:
        pass

    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Container, Horizontal, Vertical, ScrollableContainer
    from textual.widgets import (
        Header, Footer, Static, DataTable, Label, Button, Rule, Log
    )
    from textual.screen import Screen
    from rich.text import Text

    doctor.scan_locks()
    doctor.scan_sessions()

    class DetailScreen(Screen):
        BINDINGS = [Binding("escape,q", "app.pop_screen", "Back")]

        def __init__(self, session: SessionInfo, **kwargs):
            super().__init__(**kwargs)
            self.session = session

        def compose(self) -> ComposeResult:
            yield Header()
            s = self.session
            mod = datetime.fromtimestamp(s.mtime).strftime("%Y-%m-%d %H:%M")
            yield Static(
                f"[bold cyan]{s.agent}[/] — [dim]{s.path.name}[/]\n"
                f"Size: {s.size_bytes // 1024}K  Modified: {mod}\n"
                f"Corruption: {', '.join(s.corruption) if s.corruption else 'none'}\n"
                f"Health hits: {s.health_hits}  Tool issues: {len(s.tool_issues)}\n"
                f"[dim]ESC / q to go back[/]",
                classes="detail-header",
            )
            if s.tool_issues:
                yield Rule()
                yield Static("[bold yellow]Tool-ID Orphans[/]")
                tbl = DataTable(zebra_stripes=True)
                tbl.add_columns("Tool ID", "Line", "Loops", "Can repair")
                for ti in s.tool_issues:
                    tbl.add_row(ti.tool_id,
                                str(ti.orphan_line) if ti.orphan_line >= 0 else "?",
                                str(ti.error_loop_count),
                                ti.can_repair)
                yield tbl
                yield Button("🔧 Repair all (--apply)", id="repair_btn", variant="warning")
            yield Rule()
            log = Log(id="repair_log", auto_scroll=True)
            yield log
            yield Footer()

        def on_button_pressed(self, event: Button.Pressed) -> None:
            log = self.query_one("#repair_log", Log)
            for ti in self.session.tool_issues:
                if ti.can_repair == "yes":
                    result = Doctor.repair_tool_id(ti, dry_run=False)
                    log.write_line(result)
                else:
                    log.write_line(f"SKIP {ti.tool_id}: {ti.can_repair}")
            # Refresh session data
            doctor.scan_sessions()

    class SessionDoctorApp(App):
        CSS = """
        Screen { background: #0d1117; }
        Header { background: #161b22; color: cyan; }
        Footer { background: #161b22; }
        .summary { background: #161b22; padding: 1 2; margin-bottom: 1; height: auto; }
        DataTable { height: 1fr; }
        .detail-header { background: #161b22; padding: 1 2; height: auto; }
        Button { margin: 1 0; }
        Log { height: 10; border: solid #333; }
        """
        BINDINGS = [
            Binding("q", "quit", "Quit"),
            Binding("r", "refresh", "Refresh"),
            Binding("enter", "open_detail", "Detail"),
            Binding("x", "repair_selected", "Repair selected"),
            Binding("a", "repair_all", "Repair ALL"),
            Binding("l", "remove_locks", "Remove stale locks"),
        ]
        TITLE = f"SessionDoctor v{VERSION}"

        def compose(self) -> ComposeResult:
            yield Header()
            summ = doctor.summary()
            lock_color = "red" if summ["locks_stale"] > 0 else "dim"
            yield Static(
                f"[bold]Sessions:[/] {summ['sessions_total']}  "
                f"[red]corrupt: {summ['sessions_corrupt']}[/]   "
                f"[yellow]tool orphans: {summ['tool_id_orphans']}[/] "
                f"([green]repairable: {summ['tool_id_repairable']}[/])   "
                f"[{lock_color}]locks stale: {summ['locks_stale']}[/]  "
                f"[dim]health hits: {summ['health_hits_total']}[/]\n"
                f"[dim]Enter=detail  x=repair selected  a=repair ALL  l=remove stale locks  r=refresh  q=quit[/]",
                classes="summary",
            )
            tbl = DataTable(zebra_stripes=True, id="sessions_table", cursor_type="row")
            tbl.add_columns("Agent", "Session ID", "Size", "Modified",
                            "Corrupt", "Hits", "Issues", "Dup")
            for s in doctor.sessions:
                mod = datetime.fromtimestamp(s.mtime).strftime("%m-%d %H:%M")
                size = f"{s.size_bytes // 1024}K"
                corrupt = Text(",".join(s.corruption), style="red") if s.corruption else Text("—", style="dim")
                issues = Text(str(len(s.tool_issues)), style="yellow bold") if s.tool_issues else Text("0", style="dim")
                dup = Text("●", style="magenta") if s.duplicate_hash else Text("", style="dim")
                tbl.add_row(s.agent, s.path.stem[:28], size, mod,
                            corrupt, str(s.health_hits), issues, dup,
                            key=str(s.path))
            yield tbl
            yield Footer()

        def action_refresh(self):
            doctor.scan_locks()
            doctor.scan_sessions()
            self.exit()
            run_tui(doctor)

        def action_open_detail(self):
            tbl = self.query_one("#sessions_table", DataTable)
            if tbl.cursor_row is None:
                return
            row_key = list(tbl.rows.keys())[tbl.cursor_row]
            path_str = row_key.value
            session = next((s for s in doctor.sessions if str(s.path) == path_str), None)
            if session:
                self.push_screen(DetailScreen(session))

        def action_repair_selected(self):
            tbl = self.query_one("#sessions_table", DataTable)
            if tbl.cursor_row is None:
                return
            row_key = list(tbl.rows.keys())[tbl.cursor_row]
            path_str = row_key.value
            session = next((s for s in doctor.sessions if str(s.path) == path_str), None)
            if not session:
                return
            count = 0
            for ti in session.tool_issues:
                if ti.can_repair == "yes":
                    Doctor.repair_tool_id(ti, dry_run=False)
                    count += 1
            self.notify(f"Repaired {count} tool-id issue(s) in {session.agent}/{session.path.stem[:12]}")
            doctor.scan_sessions()
            self.action_refresh()

        def action_repair_all(self):
            all_issues = [ti for s in doctor.sessions for ti in s.tool_issues if ti.can_repair == "yes"]
            count = 0
            for ti in all_issues:
                Doctor.repair_tool_id(ti, dry_run=False)
                count += 1
            self.notify(f"✅ Repaired {count} tool-id orphan(s) across all agents", severity="information")
            doctor.scan_sessions()
            self.action_refresh()

        def action_remove_locks(self):
            stale = [lk for lk in doctor.locks if "stale" in lk.status]
            count = 0
            for lk in stale:
                Doctor.remove_stale_lock(lk, dry_run=False)
                count += 1
            self.notify(f"🔓 Removed {count} stale lock(s)", severity="information")
            doctor.scan_locks()
            self.action_refresh()

    SessionDoctorApp().run()


# ── CLI entry point ────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        prog="SessionDoctor",
        description="OpenClaw session health CLI + TUI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("mode", nargs="?", default="ui",
                        choices=["scan", "repair", "ui"],
                        help="Mode (default: ui)")
    parser.add_argument("--root", type=Path, help="OpenClaw root path")
    parser.add_argument("--agent", "-a", help="Restrict to one agent")
    parser.add_argument("--apply", action="store_true", help="Allow destructive writes")
    parser.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompts")
    parser.add_argument("--fix-tool-ids", action="store_true",
                        help="Inject synthetic tool results for orphaned toolCall IDs")
    parser.add_argument("--remove-locks", action="store_true",
                        help="Remove stale lock files")
    parser.add_argument("--fuse", action="store_true",
                        help="Merge duplicate sessions (not yet ported, use SessionDoctor.sh)")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="Show all sessions in scan output")
    parser.add_argument("--version", action="version", version=f"SessionDoctor {VERSION}")
    args = parser.parse_args()

    root = args.root or detect_root()
    doctor = Doctor(root, agent_filter=args.agent)

    if args.mode == "ui":
        try:
            run_tui(doctor)
        except (ImportError, RuntimeError) as e:
            print(f"TUI unavailable ({e}). Falling back to scan mode.")
            run_scan(doctor, verbose=True)

    elif args.mode == "scan":
        run_scan(doctor, verbose=args.verbose)

    elif args.mode == "repair":
        if not args.fix_tool_ids and not args.remove_locks and not args.fuse:
            print("WARN: repair mode without --fix-tool-ids, --remove-locks, or --fuse only performs scan.")
        run_repair(
            doctor,
            fix_tool_ids=args.fix_tool_ids,
            remove_locks=args.remove_locks,
            apply=args.apply,
            yes=args.yes,
        )


if __name__ == "__main__":
    main()
