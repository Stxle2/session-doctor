"""
Basic tests for SessionDoctor scan + repair logic.
"""
import json
import tempfile
import time
from pathlib import Path

import pytest

# Allow import from parent dir
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))
from session_doctor import Doctor, ToolIdIssue


def make_session(lines: list[dict], tmp_path: Path, agent: str = "test") -> Path:
    """Write a fake .jsonl session file under a mock openclaw agents dir."""
    session_dir = tmp_path / "agents" / agent / "sessions"
    session_dir.mkdir(parents=True)
    session_file = session_dir / "test-session.jsonl"
    session_file.write_text("\n".join(json.dumps(l) for l in lines) + "\n")
    return session_file


def make_msg(role, content=None, stop=None, tool_call_id=None, err=None, msg_id=None):
    m = {"role": role}
    if content is not None:
        m["content"] = content
    if stop:
        m["stopReason"] = stop
    if tool_call_id:
        m["toolCallId"] = tool_call_id
    if err:
        m["errorMessage"] = err
    return {"type": "message", "id": msg_id or "aabbccdd", "parentId": "", "timestamp": "2026-01-01T00:00:00Z", "message": m}


# ── Tests ─────────────────────────────────────────────────────────────────────

def test_clean_session_no_issues(tmp_path):
    """A session with matching toolCall + toolResult should have no issues."""
    lines = [
        make_msg("user", content=[{"type": "text", "text": "hello"}]),
        make_msg("assistant", content=[
            {"type": "toolCall", "id": "call_abc123", "name": "exec", "arguments": {}}
        ], stop="toolUse"),
        make_msg("toolResult", tool_call_id="call_abc123", content=[{"type": "text", "text": "ok"}]),
        make_msg("assistant", content=[{"type": "text", "text": "done"}], stop="stop"),
    ]
    sf = make_session(lines, tmp_path)
    doctor = Doctor(tmp_path)
    doctor.scan_sessions()
    all_issues = [ti for s in doctor.sessions for ti in s.tool_issues]
    assert len(all_issues) == 0


def test_orphan_tool_call_detected(tmp_path):
    """A toolCall with no toolResult should be flagged as an orphan."""
    lines = [
        make_msg("user", content=[{"type": "text", "text": "run something"}]),
        make_msg("assistant", content=[
            {"type": "toolCall", "id": "call_orphan1", "name": "exec", "arguments": {}}
        ], stop="toolUse", msg_id="parent001"),
        # No toolResult follows — session was interrupted
        make_msg("assistant", content=[{"type": "text", "text": "next turn"}], stop="stop"),
    ]
    sf = make_session(lines, tmp_path)
    doctor = Doctor(tmp_path)
    doctor.scan_sessions()
    all_issues = [ti for s in doctor.sessions for ti in s.tool_issues]
    assert len(all_issues) == 1
    assert all_issues[0].tool_id == "call_orphan1"
    assert all_issues[0].can_repair == "yes"


def test_error_loop_counted(tmp_path):
    """Error-loop turns referencing the orphan tool id should be counted."""
    err_msg = json.dumps({"error": {"message": "tool_use ids were found without tool_result blocks immediately after: callorphan2"}})
    lines = [
        make_msg("user", content=[{"type": "text", "text": "go"}]),
        make_msg("assistant", content=[
            {"type": "toolCall", "id": "call_orphan2", "name": "exec", "arguments": {}}
        ], stop="toolUse"),
        make_msg("assistant", content=[], stop="error", err=err_msg),
        make_msg("assistant", content=[], stop="error", err=err_msg),
        make_msg("assistant", content=[], stop="error", err=err_msg),
    ]
    sf = make_session(lines, tmp_path)
    doctor = Doctor(tmp_path)
    doctor.scan_sessions()
    all_issues = [ti for s in doctor.sessions for ti in s.tool_issues]
    assert len(all_issues) == 1
    assert all_issues[0].error_loop_count == 3
    assert all_issues[0].can_repair == "yes"


def test_repair_injects_synthetic_result(tmp_path):
    """Repair should inject a synthetic toolResult and strip error-loop turns."""
    err_msg = json.dumps({"error": {"message": "callorphan3"}})
    lines = [
        make_msg("user", content=[{"type": "text", "text": "go"}]),
        make_msg("assistant", content=[
            {"type": "toolCall", "id": "call_orphan3", "name": "exec", "arguments": {}}
        ], stop="toolUse", msg_id="par001"),
        make_msg("assistant", content=[], stop="error", err=err_msg),
        make_msg("assistant", content=[], stop="error", err=err_msg),
    ]
    sf = make_session(lines, tmp_path)
    doctor = Doctor(tmp_path)
    doctor.scan_sessions()

    issues = [ti for s in doctor.sessions for ti in s.tool_issues if ti.can_repair == "yes"]
    assert len(issues) == 1

    result_msg = Doctor.repair_tool_id(issues[0], dry_run=False)
    assert "Injected" in result_msg
    assert "Stripped 2" in result_msg

    # Re-scan: should be clean now
    doctor.scan_sessions()
    all_issues = [ti for s in doctor.sessions for ti in s.tool_issues]
    assert len(all_issues) == 0

    # Verify synthetic result is in file
    repaired = json.loads(sf.read_text().splitlines()[2])
    assert repaired["message"]["role"] == "toolResult"
    assert repaired["message"]["toolCallId"] == "call_orphan3"


def test_underscore_normalisation(tmp_path):
    """call_XXXX (stored) should match callXXXX (in error message)."""
    err_msg = json.dumps({"error": {"message": "tool_use ids found without result: callnounderscore"}})
    lines = [
        make_msg("user", content=[{"type": "text", "text": "go"}]),
        make_msg("assistant", content=[
            {"type": "toolCall", "id": "call_nounderscore", "name": "exec", "arguments": {}}
        ], stop="toolUse"),
        make_msg("assistant", content=[], stop="error", err=err_msg),
    ]
    sf = make_session(lines, tmp_path)
    doctor = Doctor(tmp_path)
    doctor.scan_sessions()
    all_issues = [ti for s in doctor.sessions for ti in s.tool_issues]
    assert len(all_issues) == 1
    assert all_issues[0].error_loop_count == 1


def test_dry_run_does_not_modify(tmp_path):
    """Dry run should not write to the file."""
    lines = [
        make_msg("user", content=[{"type": "text", "text": "go"}]),
        make_msg("assistant", content=[
            {"type": "toolCall", "id": "call_dry1", "name": "exec", "arguments": {}}
        ], stop="toolUse"),
    ]
    sf = make_session(lines, tmp_path)
    original = sf.read_text()

    doctor = Doctor(tmp_path)
    doctor.scan_sessions()
    issues = [ti for s in doctor.sessions for ti in s.tool_issues]
    Doctor.repair_tool_id(issues[0], dry_run=True)

    assert sf.read_text() == original
