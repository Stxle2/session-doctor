#!/usr/bin/env bash

set -euo pipefail

SCRIPT_NAME="$(basename "$0")"
VERSION="0.1.0"

MODE="scan"
TASK=""
SESSION_ROOT=""
OUT_DIR=""
TARGET_AGENT=""
DRY_RUN=1
AUTO_YES=0
FUSE_DUPLICATES=0
REMOVE_STALE_LOCKS=0
KILL_ACTIVE_LOCKS=0
KILL_LOCK_AGE_SECONDS=900
LOOKBACK_LINES=60
TIMESTAMP="$(date +"%Y%m%d-%H%M%S")"

usage() {
  cat <<EOF
Usage:
  $SCRIPT_NAME [scan|repair|compact] [options]
  $SCRIPT_NAME --a <agent-id> --t reset [options]

Modes:
  scan                  Inspect sessions, locks, cooldowns, corruption, duplicates.
  repair                Scan plus optional stale lock cleanup / duplicate fusion.
  compact               Emit Sema-Lingua packets only.

Options:
  --root PATH           OpenClaw root (default: auto-detect ~/.openclaw or ~/openclaw)
  --agent NAME          Restrict work to one agent under agents/NAME
  --a NAME              Alias for --agent
  --t TASK              High-level task flow (currently: reset)
  --out DIR             Output directory for reports (default: ./doctor-output/<timestamp>)
  --apply               Allow destructive actions
  --yes                 Skip confirmation prompts
  --kill-active-locks   Kill live lock-holder PIDs when the lock age exceeds --kill-age
  --kill-age SEC        Age threshold for --kill-active-locks (default: 900)
  --remove-locks        Remove stale lock files during repair
  --fuse                Merge duplicate sessions into a fused copy during repair
  --fix-tool-ids        Inject synthetic tool results for orphaned toolCall IDs and strip
                        error-loop turns (requires --apply; repair mode only)
  --strip-error-loops   Companion to --fix-tool-ids (currently auto-applied)
  --lookback N          Tail N lines when compacting context (default: 60)
  --help                Show help

Examples:
  $SCRIPT_NAME scan
  $SCRIPT_NAME repair --apply --remove-locks
  $SCRIPT_NAME repair --root /Users/apple/.openclaw --agent vaen --apply --remove-locks --fuse
  $SCRIPT_NAME repair --root /Users/apple/.openclaw --agent vaen --apply --kill-active-locks --kill-age 120
  $SCRIPT_NAME repair --root /Users/apple/.openclaw --agent vaen --apply --fix-tool-ids
  $SCRIPT_NAME compact --agent vaen
  $SCRIPT_NAME --a vaen --t reset
EOF
}

log() { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
err() { printf 'ERROR: %s\n' "$*" >&2; }

confirm() {
  local prompt="$1"
  if [[ "$AUTO_YES" -eq 1 ]]; then
    return 0
  fi
  printf '%s [y/N] ' "$prompt" >&2
  read -r answer || true
  [[ "${answer:-}" =~ ^[Yy]$ ]]
}

abs_path() {
  local path="$1"
  if [[ -d "$path" ]]; then
    (cd "$path" && pwd)
  else
    (cd "$(dirname "$path")" && printf '%s/%s\n' "$(pwd)" "$(basename "$path")")
  fi
}

detect_root() {
  if [[ -n "$SESSION_ROOT" ]]; then
    return 0
  fi
  if [[ -d "$HOME/.openclaw" ]]; then
    SESSION_ROOT="$HOME/.openclaw"
    return 0
  fi
  if [[ -d "$HOME/openclaw" ]]; then
    SESSION_ROOT="$HOME/openclaw"
    return 0
  fi
  err "Unable to detect OpenClaw root. Use --root PATH."
  exit 1
}

ensure_out_dir() {
  if [[ -z "$OUT_DIR" ]]; then
    OUT_DIR="$(pwd)/doctor-output/$TIMESTAMP"
  fi
  mkdir -p "$OUT_DIR"
  OUT_DIR="$(abs_path "$OUT_DIR")"
}

supports_stat_birth() {
  stat -f "%B" / >/dev/null 2>&1
}

file_age_seconds() {
  local file="$1"
  local now modified
  now="$(date +%s)"
  if modified="$(stat -f "%m" "$file" 2>/dev/null)"; then
    :
  else
    modified="$(stat -c "%Y" "$file")"
  fi
  printf '%s\n' "$((now - modified))"
}

file_day_stamp() {
  local file="$1"
  if stat -f "%Sm" -t "%Y%m%d" "$file" >/dev/null 2>&1; then
    stat -f "%Sm" -t "%Y%m%d" "$file"
  else
    date -r "$(stat -c "%Y" "$file")" +"%Y%m%d"
  fi
}

today_stamp() {
  date +"%Y%m%d"
}

process_alive() {
  local pid="$1"
  [[ -n "$pid" ]] || return 1
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null
}

parse_lock_pid() {
  local file="$1"
  tr -cd '[:print:]\n' <"$file" 2>/dev/null | grep -Eo 'pid[=: ]+[0-9]+' | head -n1 | grep -Eo '[0-9]+' || true
}

session_dir_candidates() {
  if [[ -n "$TARGET_AGENT" ]]; then
    find "$SESSION_ROOT/agents/$TARGET_AGENT" -type d -name sessions 2>/dev/null
  else
    find "$SESSION_ROOT/agents" -type d -name sessions 2>/dev/null
  fi
}

normalize_session_for_hash() {
  local file="$1"
  LC_ALL=C tr -d '\000' <"$file" 2>/dev/null \
    | sed -E 's/[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.+-Z]+/<ts>/g' \
    | sed -E 's/"id":"[^"]+"/"id":"<id>"/g' \
    | sed -E 's/"uuid":"[^"]+"/"uuid":"<uuid>"/g' \
    | sed -E 's/"session(_id)?":"[^"]+"/"session\1":"<session>"/g'
}

session_hash() {
  local file="$1"
  normalize_session_for_hash "$file" | shasum -a 256 | awk '{print $1}'
}

session_basename() {
  basename "$1" .jsonl
}

session_agent_name() {
  local file="$1"
  local path
  path="$(abs_path "$file")"
  printf '%s\n' "$path" | sed -E 's#^.*/agents/([^/]+)/sessions/.*#\1#'
}

session_health_flags() {
  local file="$1"
  LC_ALL=C tr -d '\000' <"$file" 2>/dev/null | grep -Ein 'cooldown|rate.?limit|429|timeout|locked|lock timeout|all models failed|context length|corrupt|invalid json|failed before reply' || true
}

session_corruption_notes() {
  local file="$1"
  local notes=()
  if [[ ! -s "$file" ]]; then
    notes+=("empty-file")
  fi
  if ! tail -n 1 "$file" | grep -Eq '^[[:space:]]*[{[]'; then
    notes+=("tail-not-jsonish")
  fi
  if LC_ALL=C grep -n '[^[:print:][:space:]]' "$file" 2>/dev/null | head -n1 >/dev/null; then
    notes+=("binary-char")
  fi
  if [[ "${#notes[@]}" -eq 0 ]]; then
    return 1
  fi
  printf '%s\n' "${notes[*]}"
}

infer_intent_atom() {
  local blob="$1"
  case "$blob" in
    *cooldown*|*429*|*rate\ limit*) printf 'stabilize-rate-limit' ;;
    *locked*|*lock\ timeout*) printf 'clear-session-lock' ;;
    *timeout*) printf 'recover-timeout-path' ;;
    *corrupt*|*invalid\ json*) printf 'salvage-corrupt-session' ;;
    *) printf 'restore-session-health' ;;
  esac
}

infer_posture_atom() {
  local blob="$1"
  case "$blob" in
    *corrupt*|*invalid\ json*) printf 'integrity↑ confidence:medium severity:high' ;;
    *locked*|*timeout*) printf 'availability↑ confidence:medium severity:high' ;;
    *cooldown*|*429*) printf 'throughput↑ confidence:medium severity:medium' ;;
    *) printf 'stability↑ confidence:low severity:medium' ;;
  esac
}

compact_session_to_sl() {
  local file="$1"
  local agent sid tail_blob health_blob risk state_change intent posture
  agent="$(session_agent_name "$file")"
  sid="$(session_basename "$file")"
  tail_blob="$(tail -n "$LOOKBACK_LINES" "$file" 2>/dev/null | LC_ALL=C tr '\n' ' ' | tr -s ' ')"
  health_blob="$(session_health_flags "$file" | LC_ALL=C tr '\n' ';' | sed 's/"/'\''/g')"

  risk="low"
  if [[ "$tail_blob" == *locked* || "$tail_blob" == *timeout* ]]; then
    risk="high"
  elif [[ "$tail_blob" == *cooldown* || "$tail_blob" == *429* ]]; then
    risk="medium"
  fi
  if [[ "$tail_blob" == *corrupt* || "$tail_blob" == *invalid*json* ]]; then
    risk="high"
  fi

  state_change="session:unknown→inspected"
  if [[ "$tail_blob" == *locked* ]]; then
    state_change="session:locked→recoverable"
  elif [[ "$tail_blob" == *cooldown* || "$tail_blob" == *429* ]]; then
    state_change="session:rate-limited→observed"
  elif [[ "$tail_blob" == *corrupt* || "$tail_blob" == *invalid*json* ]]; then
    state_change="session:corrupt→salvaged"
  fi

  intent="$(infer_intent_atom "$tail_blob")"
  posture="$(infer_posture_atom "$tail_blob")"

  printf '#%s area:%s:session ⚠️%s\n' "$sid" "$agent" "$risk"
  printf '+ session-observed\n'
  if [[ -n "$health_blob" ]]; then
    printf '+ issue-signal\n'
  fi
  if corruption="$(session_corruption_notes "$file" 2>/dev/null)"; then
    printf '+ corruption-%s\n' "$corruption"
  fi
  if [[ "$tail_blob" == *locked* ]]; then
    printf '+ session-lock\n'
  fi
  if [[ "$tail_blob" == *cooldown* || "$tail_blob" == *429* ]]; then
    printf '+ cooldown\n'
  fi
  if [[ "$tail_blob" == *timeout* ]]; then
    printf '+ timeout\n'
  fi
  if [[ "$tail_blob" == *duplicate* ]]; then
    printf '+ duplicate-trace\n'
  fi
  cat <<EOF
state: ${state_change}
causal: session-io→health-check; health-check→repair-candidate
intent: ${intent}
posture: ${posture}
conflict: ${agent}:${sid}

EOF
}

list_sessions() {
  session_dir_candidates | while read -r dir; do
    find "$dir" -type f -name '*.jsonl' 2>/dev/null
  done
}

list_locks() {
  session_dir_candidates | while read -r dir; do
    find "$dir" -type f -name '*.lock' 2>/dev/null
  done
}

scan_locks() {
  local report="$OUT_DIR/locks.tsv"
  : >"$report"
  printf 'lock_file\tpid\talive\tage_s\tstatus\tpaired_session\n' >>"$report"

  while read -r lock; do
    [[ -n "$lock" ]] || continue
    local pid alive age paired status
    pid="$(parse_lock_pid "$lock")"
    age="$(file_age_seconds "$lock")"
    alive="no"
    status="stale-no-pid"
    if process_alive "$pid"; then
      alive="yes"
      status="active-lock"
    elif [[ -n "$pid" ]]; then
      status="stale-dead-pid"
    fi
    paired="${lock%.lock}"
    printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$lock" "${pid:--}" "$alive" "$age" "$status" "$paired" >>"$report"
  done < <(list_locks)

  log "Lock report: $report"
}

repair_locks() {
  local report="$OUT_DIR/locks.tsv"
  [[ -f "$report" ]] || return 0

  awk -F '\t' 'NR>1 && ($5=="stale-dead-pid" || $5=="stale-no-pid") {print $1 "\t" $2 "\t" $4 "\t" $5}' "$report" \
    | while IFS=$'\t' read -r lock pid age status; do
        [[ -n "$lock" ]] || continue
        if [[ "$REMOVE_STALE_LOCKS" -eq 1 ]]; then
          if [[ "$DRY_RUN" -eq 0 ]] && confirm "Remove stale lock $lock (age ${age}s)?"; then
            rm -f "$lock"
            log "Removed stale lock: $lock"
          else
            log "DRY-RUN remove stale lock: $lock"
          fi
        fi
      done

  awk -F '\t' -v min_age="$KILL_LOCK_AGE_SECONDS" 'NR>1 && $5=="active-lock" && $4 >= min_age {print $1 "\t" $2 "\t" $4}' "$report" \
    | while IFS=$'\t' read -r lock pid age; do
        [[ "$KILL_ACTIVE_LOCKS" -eq 1 ]] || continue
        [[ -n "$pid" && "$pid" != "-" ]] || continue
        if process_alive "$pid"; then
          if [[ "$DRY_RUN" -eq 0 ]] && confirm "Kill active lock-holder PID $pid for $lock (age ${age}s)?"; then
            kill -9 "$pid"
            log "Killed PID $pid for active lock: $lock"
          else
            log "DRY-RUN kill active lock-holder PID $pid for $lock (age ${age}s)"
          fi
        fi
      done
}

scan_sessions() {
  local report="$OUT_DIR/sessions.tsv"
  : >"$report"
  printf 'session_file\tagent\tbytes\tmtime_epoch\thash\tcorruption\thealth_hits\n' >>"$report"

  while read -r session; do
    [[ -n "$session" ]] || continue
    local agent size mtime hash corruption hits
    agent="$(session_agent_name "$session")"
    size="$(wc -c <"$session" | tr -d ' ')"
    if mtime="$(stat -f "%m" "$session" 2>/dev/null)"; then
      :
    else
      mtime="$(stat -c "%Y" "$session")"
    fi
    hash="$(session_hash "$session")"
    corruption="$(session_corruption_notes "$session" 2>/dev/null || true)"
    hits="$(session_health_flags "$session" | wc -l | tr -d ' ')"
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$session" "$agent" "$size" "$mtime" "$hash" "${corruption:--}" "$hits" >>"$report"
  done < <(list_sessions)

  log "Session report: $report"
}

scan_duplicates() {
  local report="$OUT_DIR/duplicates.tsv"
  local sessions_report="$OUT_DIR/sessions.tsv"
  : >"$report"
  printf 'hash\tcount\tsession_files\n' >>"$report"
  awk -F '\t' 'NR>1 {bucket[$5]=bucket[$5] "|" $1; count[$5]++} END {for (h in count) if (count[h] > 1) print h "\t" count[h] "\t" substr(bucket[h],2)}' "$sessions_report" >>"$report"
  log "Duplicate report: $report"
}

# ── Tool-use / tool-result ID mismatch detection & repair ────────────────
#
# What we detect:
#   OpenClaw stores tool calls as {"type":"toolCall","id":"call_XXXXXXXX",...}
#   When serialised to the Anthropic API the underscore is stripped:
#     call_87778790  →  call87778790
#   If the session contains an assistant turn with stopReason "toolUse" that
#   was interrupted before the matching toolResult was written, every
#   subsequent API request fails with:
#     messages.N: tool_use ids were found without tool_result blocks
#   memory-doctor.js skips these because the turn has stopReason "error" or
#   "aborted", so the mismatch stays in the file forever.
#
# What we fix (--apply):
#   We inject a synthetic toolResult line immediately after the orphaned
#   assistant turn, then remove all later error-loop turns that reference
#   the same tool id (they are pure noise generated by the retry loop).
#
# New flag:  --fix-tool-ids  (only active in repair mode + --apply)
# New flag:  --strip-error-loops N   strip error-loop turns older than N s
#            (default: 0 = all)
# ─────────────────────────────────────────────────────────────────────────

FIX_TOOL_IDS=0
STRIP_ERROR_LOOPS=0

scan_tool_id_mismatches() {
  local report="$OUT_DIR/tool-id-mismatches.tsv"
  : >"$report"
  printf 'session_file\tagent\torphan_tool_id\torphan_line\terror_loop_count\tcan_repair\n' >>"$report"

  while read -r session; do
    [[ -n "$session" ]] || continue
    local agent
    agent="$(session_agent_name "$session")"

    python3 - "$session" "$agent" >>"$report" <<'PYEOF'
import json, sys

path   = sys.argv[1]
agent  = sys.argv[2]

with open(path, errors='replace') as f:
    lines = f.readlines()

# Pass 1: collect all toolCall ids from assistant turns (any stopReason)
# and all toolResult ids already present
tool_calls   = {}  # id -> line_index
tool_results = set()

for i, raw in enumerate(lines):
    try:
        msg = json.loads(raw)
    except Exception:
        continue
    m = msg.get('message', {})
    role = m.get('role', '')
    content = m.get('content', [])
    if not isinstance(content, list):
        continue

    if role == 'assistant':
        for blk in content:
            if isinstance(blk, dict) and blk.get('type') == 'toolCall':
                tid = blk.get('id', '')
                if tid and tid not in tool_calls:
                    tool_calls[tid] = i

    if role == 'toolResult':
        tid = m.get('toolCallId', '')
        if tid:
            tool_results.add(tid)
    # Also pick up inline tool_result blocks (user-role wrapping)
    if role == 'user':
        for blk in content:
            if isinstance(blk, dict) and blk.get('type') == 'tool_result':
                tid = blk.get('tool_use_id', '')
                if tid:
                    tool_results.add(tid)

# Pass 2: find error-loop turns that mention a tool id in their errorMessage
error_loop = {}  # tool_id -> count
for raw in lines:
    try:
        msg = json.loads(raw)
    except Exception:
        continue
    m = msg.get('message', {})
    if m.get('stopReason') not in ('error', 'aborted'):
        continue
    err_msg = m.get('errorMessage', '')
    for tid in tool_calls:
        # strip underscore for comparison (call_87778790 vs call87778790)
        tid_bare = tid.replace('_', '')
        if tid_bare in err_msg or tid in err_msg:
            error_loop[tid] = error_loop.get(tid, 0) + 1

# Report orphans (toolCall with no matching toolResult)
found_any = False
for tid, line_idx in sorted(tool_calls.items(), key=lambda x: x[1]):
    if tid in tool_results:
        continue
    # Not in error_loop list? Still report if the call is there
    loops = error_loop.get(tid, 0)
    can_repair = 'yes' if loops > 0 else 'maybe'
    print(f"{path}\t{agent}\t{tid}\t{line_idx}\t{loops}\t{can_repair}")
    found_any = True

if not found_any:
    # Check if any error loops mention tool ids we missed (e.g. toolCall id stored
    # with underscore but error message uses bare form — call_87778790 vs call87778790)
    for tid, cnt in error_loop.items():
        # Try to find the actual orphan line using bare id match
        orphan_line_idx = -1
        for i, raw in enumerate(lines):
            try:
                msg2 = json.loads(raw)
            except Exception:
                continue
            m2 = msg2.get('message', {})
            content2 = m2.get('content', [])
            if not isinstance(content2, list):
                continue
            for blk in content2:
                if isinstance(blk, dict) and blk.get('type') == 'toolCall':
                    stored_id = blk.get('id', '')
                    # Match with or without underscore
                    if stored_id == tid or stored_id.replace('_','') == tid.replace('_',''):
                        orphan_line_idx = i
                        break
            if orphan_line_idx >= 0:
                break
        can = 'yes' if orphan_line_idx >= 0 else 'check-manually'
        print(f"{path}\t{agent}\t{tid}\t{orphan_line_idx}\t{cnt}\t{can}")
PYEOF
  done < <(list_sessions)

  local mismatch_count
  mismatch_count="$(awk 'NR>1' "$report" | wc -l | tr -d ' ')"
  log "Tool-id mismatch report: $report ($mismatch_count orphan(s) found)"
}

repair_tool_id_mismatches() {
  [[ "$FIX_TOOL_IDS" -eq 1 ]] || return 0
  local report="$OUT_DIR/tool-id-mismatches.tsv"
  [[ -f "$report" ]] || return 0

  awk -F '\t' 'NR>1 && $6=="yes" {print $1 "\t" $3 "\t" $4 "\t" $5}' "$report" \
    | while IFS=$'\t' read -r session tool_id orphan_line loop_count; do
        [[ -n "$session" ]] || continue
        local agent
        agent="$(session_agent_name "$session")"
        log "Repairing $agent: orphan toolCall $tool_id (line $orphan_line, $loop_count error-loop turns)"

        if [[ "$DRY_RUN" -eq 1 ]]; then
          log "DRY-RUN: would inject synthetic toolResult after line $orphan_line and strip $loop_count error-loop turns"
          continue
        fi

        confirm "Inject synthetic toolResult for $tool_id in $session and strip error loops?" || continue

        python3 - "$session" "$tool_id" "$orphan_line" <<'PYEOF'
import json, sys, time, uuid, os

path        = sys.argv[1]
target_tid  = sys.argv[2]
orphan_line = int(sys.argv[3]) if sys.argv[3] != '-1' else -1

with open(path, errors='replace') as f:
    lines = f.readlines()

# Backup
bak = f"{path}.doctor.{int(time.time())}"
with open(bak, 'w') as f:
    f.writelines(lines)
print(f"Backup: {bak}")

# Parse to find insertion point and error-loop line indices
insert_after  = orphan_line  # default: after the orphan assistant turn
error_indices = set()
parent_id     = None

for i, raw in enumerate(lines):
    try:
        msg = json.loads(raw)
    except Exception:
        continue
    m = msg.get('message', {})
    stop = m.get('stopReason', '')
    err_msg = m.get('errorMessage', '')
    tid_bare = target_tid.replace('_', '')

    # Identify the assistant turn that owns the toolCall (stopReason=toolUse)
    content = m.get('content', [])
    if isinstance(content, list):
        for blk in content:
            if isinstance(blk, dict) and blk.get('type') == 'toolCall' and blk.get('id') == target_tid:
                if stop == 'toolUse' or stop == 'stop':
                    insert_after = i
                    parent_id    = msg.get('id', '')

    # Identify error-loop turns
    if stop in ('error', 'aborted') and (tid_bare in err_msg or target_tid in err_msg):
        error_indices.add(i)

# Build synthetic toolResult line
now_iso = __import__('datetime').datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%S.000Z')
now_ms  = int(time.time() * 1000)
synthetic_id = uuid.uuid4().hex[:8]
synthetic = {
    "type": "message",
    "id": synthetic_id,
    "parentId": parent_id or "",
    "timestamp": now_iso,
    "message": {
        "role": "toolResult",
        "toolCallId": target_tid,
        "toolName": "exec",
        "content": [{"type": "text", "text": "[openclaw] session interrupted before tool result was recorded; synthetic result injected by SessionDoctor for transcript repair."}],
        "details": {"status": "synthetic", "exitCode": -1, "durationMs": 0},
        "timestamp": now_ms
    }
}

# Rebuild lines: keep everything up to and including insert_after,
# inject synthetic, then keep remaining lines that are NOT error-loop turns
new_lines = []
for i, raw in enumerate(lines):
    if i in error_indices:
        continue  # strip error-loop noise
    new_lines.append(raw)
    if i == insert_after:
        new_lines.append(json.dumps(synthetic) + '\n')

with open(path, 'w') as f:
    f.writelines(new_lines)

stripped = len(error_indices)
print(f"Injected synthetic toolResult for {target_tid} after line {insert_after}")
print(f"Stripped {stripped} error-loop turns")
print(f"New file: {len(new_lines)} lines (was {len(lines)})")
PYEOF
      done
}

fuse_duplicate_group() {
  local hash="$1"
  local files="$2"
  local fuse_dir="$OUT_DIR/fused"
  mkdir -p "$fuse_dir"

  local primary
  primary="$(printf '%s\n' "$files" | tr '|' '\n' | sort | head -n1)"
  local target="$fuse_dir/$(session_basename "$primary").fused.jsonl"
  : >"$target"

  printf '%s\n' "$files" | tr '|' '\n' | while read -r file; do
    [[ -n "$file" ]] || continue
    awk '!seen[$0]++' "$file" >>"$target"
  done

  log "Fused duplicate set $hash -> $target"

  if [[ "$DRY_RUN" -eq 0 ]]; then
    printf '%s\n' "$files" | tr '|' '\n' | while read -r file; do
      [[ "$file" == "$primary" ]] && continue
      if confirm "Quarantine duplicate session $file after fused copy was created?"; then
        mv "$file" "$file.duplicate.$TIMESTAMP"
        log "Quarantined duplicate: $file"
      fi
    done
  fi
}

repair_duplicates() {
  local report="$OUT_DIR/duplicates.tsv"
  [[ -f "$report" ]] || return 0

  awk -F '\t' 'NR>1 {print $1 "\t" $3}' "$report" | while IFS=$'\t' read -r hash files; do
    [[ -n "$hash" ]] || continue
    if [[ "$FUSE_DUPLICATES" -eq 1 ]]; then
      if [[ "$DRY_RUN" -eq 0 ]]; then
        fuse_duplicate_group "$hash" "$files"
      else
        log "DRY-RUN fuse duplicate set $hash"
      fi
    fi
  done
}

compact_all_sessions() {
  local out="$OUT_DIR/sema-lingua-packets.sl"
  : >"$out"
  while read -r session; do
    [[ -n "$session" ]] || continue
    compact_session_to_sl "$session" >>"$out"
  done < <(list_sessions)
  log "Sema-Lingua packets: $out"
}

recent_sessions_for_agent() {
  local session
  [[ -n "$TARGET_AGENT" ]] || return 0
  while read -r session; do
    [[ -n "$session" ]] || continue
    [[ "$(session_agent_name "$session")" == "$TARGET_AGENT" ]] || continue
    local age day
    age="$(file_age_seconds "$session")"
    day="$(file_day_stamp "$session")"
    if [[ "$age" -le 28800 || "$day" == "$(today_stamp)" ]]; then
      printf '%s\n' "$session"
    fi
  done < <(list_sessions)
}

build_reset_handover() {
  [[ -n "$TARGET_AGENT" ]] || {
    err "--t reset requires --a/--agent"
    exit 1
  }

  local reset_dir recent_file handover_file inject_file summary_file count
  reset_dir="$OUT_DIR/reset-$TARGET_AGENT"
  mkdir -p "$reset_dir"
  recent_file="$reset_dir/recent-sessions.txt"
  handover_file="$reset_dir/handover.sl"
  inject_file="$reset_dir/new-session.seed.jsonl"
  summary_file="$reset_dir/reset-summary.txt"

  : >"$recent_file"
  : >"$handover_file"

  recent_sessions_for_agent >"$recent_file"
  count="$(wc -l <"$recent_file" | tr -d ' ')"

  if [[ "$count" -eq 0 ]]; then
    warn "No recent sessions found for agent $TARGET_AGENT in the last 8h or same day"
    cat >"$summary_file" <<EOF
task=reset
agent=$TARGET_AGENT
recent_sessions=0
handover_file=$handover_file
seed_file=$inject_file
EOF
    return 0
  fi

  while read -r session; do
    [[ -n "$session" ]] || continue
    compact_session_to_sl "$session" >>"$handover_file"
  done <"$recent_file"

  cat >"$inject_file" <<EOF
{"type":"system","subtype":"handover","agent":"$TARGET_AGENT","format":"sema_lingua","source":"SessionDoctor.sh","path":"$handover_file"}
EOF

  cat >"$summary_file" <<EOF
task=reset
agent=$TARGET_AGENT
recent_sessions=$count
handover_file=$handover_file
seed_file=$inject_file
EOF

  log "Reset handover: $handover_file"
  log "New session seed: $inject_file"
  log "Reset summary: $summary_file"
}

render_summary() {
  local summary="$OUT_DIR/summary.txt"
  local lock_count stale_count active_count session_count corrupt_count duplicate_sets cooldown_hits
  lock_count="$(awk 'END {print NR-1}' "$OUT_DIR/locks.tsv" 2>/dev/null || printf '0')"
  stale_count="$(awk -F '\t' 'NR>1 && $5 ~ /^stale-/ {c++} END {print c+0}' "$OUT_DIR/locks.tsv" 2>/dev/null)"
  active_count="$(awk -F '\t' 'NR>1 && $5=="active-lock" {c++} END {print c+0}' "$OUT_DIR/locks.tsv" 2>/dev/null)"
  session_count="$(awk 'END {print NR-1}' "$OUT_DIR/sessions.tsv" 2>/dev/null || printf '0')"
  corrupt_count="$(awk -F '\t' 'NR>1 && $6 != "-" {c++} END {print c+0}' "$OUT_DIR/sessions.tsv" 2>/dev/null)"
  duplicate_sets="$(awk 'END {print NR-1}' "$OUT_DIR/duplicates.tsv" 2>/dev/null || printf '0')"
  cooldown_hits="$(awk -F '\t' 'NR>1 {sum+=$7} END {print sum+0}' "$OUT_DIR/sessions.tsv" 2>/dev/null)"
  tool_id_orphans="$(awk 'NR>1' "$OUT_DIR/tool-id-mismatches.tsv" 2>/dev/null | wc -l | tr -d ' ')"

  cat >"$summary" <<EOF
SessionDoctor summary
root=$SESSION_ROOT
agent=${TARGET_AGENT:-all}
mode=$MODE
apply=$((1 - DRY_RUN))
locks_total=$lock_count
locks_stale=$stale_count
locks_active=$active_count
sessions_total=$session_count
sessions_corruptish=$corrupt_count
duplicate_sets=$duplicate_sets
health_signal_hits=$cooldown_hits
tool_id_orphans=$tool_id_orphans
outputs=$OUT_DIR
EOF
  log "Summary: $summary"
  cat "$summary"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    scan|repair|compact)
      MODE="$1"
      shift
      ;;
    --root)
      SESSION_ROOT="$2"
      shift 2
      ;;
    --agent)
      TARGET_AGENT="$2"
      shift 2
      ;;
    --a)
      TARGET_AGENT="$2"
      shift 2
      ;;
    --t)
      TASK="$2"
      shift 2
      ;;
    --out)
      OUT_DIR="$2"
      shift 2
      ;;
    --apply)
      DRY_RUN=0
      shift
      ;;
    --yes)
      AUTO_YES=1
      shift
      ;;
    --kill-active-locks)
      KILL_ACTIVE_LOCKS=1
      shift
      ;;
    --kill-age)
      KILL_LOCK_AGE_SECONDS="$2"
      shift
      shift
      ;;
    --remove-locks)
      REMOVE_STALE_LOCKS=1
      shift
      ;;
    --fuse)
      FUSE_DUPLICATES=1
      shift
      ;;
    --fix-tool-ids)
      FIX_TOOL_IDS=1
      shift
      ;;
    --strip-error-loops)
      STRIP_ERROR_LOOPS="$2"
      shift 2
      ;;
    --lookback)
      LOOKBACK_LINES="$2"
      shift 2
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      err "Unknown argument: $1"
      usage
      exit 1
      ;;
  esac
done

detect_root
ensure_out_dir

if [[ ! -d "$SESSION_ROOT/agents" ]]; then
  err "No agents directory found under $SESSION_ROOT"
  exit 1
fi

if [[ -n "$TASK" ]]; then
  case "$TASK" in
    reset)
      scan_locks
      scan_sessions
      scan_duplicates
      scan_tool_id_mismatches
      compact_all_sessions
      build_reset_handover
      render_summary
      exit 0
      ;;
    *)
      err "Unknown task: $TASK"
      exit 1
      ;;
  esac
fi

if [[ "$MODE" == "repair" && "$REMOVE_STALE_LOCKS" -eq 0 && "$FUSE_DUPLICATES" -eq 0 && "$KILL_ACTIVE_LOCKS" -eq 0 ]]; then
  warn "repair mode without --remove-locks, --fuse, or --kill-active-locks only performs scan/compact"
fi

scan_locks
scan_sessions
scan_duplicates
scan_tool_id_mismatches
compact_all_sessions

if [[ "$MODE" == "repair" ]]; then
  repair_locks
  repair_duplicates
  repair_tool_id_mismatches
fi

render_summary
