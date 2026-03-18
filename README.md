# 🩺 SessionDoctor

**OpenClaw session health inspector & repair tool.**

A CLI + interactive TUI for diagnosing and fixing broken [OpenClaw](https://github.com/openclaw/openclaw) agent sessions — orphaned tool calls, stale locks, duplicate sessions, corruption detection, and more.

![SessionDoctor TUI](docs/screenshot-tui.png)

---

## Why

OpenClaw stores agent conversations as `.jsonl` session files. When a session is interrupted mid-tool-call, the file can contain a `toolCall` block with no matching `toolResult` — causing every subsequent Anthropic API request to fail with:

```
messages.N: tool_use ids were found without tool_result blocks immediately after: call_XXXXXXXX
```

The built-in `memory-doctor.js` skips these because they appear in `stopReason: error` turns. SessionDoctor detects them, shows you exactly which sessions are broken, and repairs them with one keypress.

---

## Features

- **Tool-ID orphan detection** — finds `toolCall` blocks with no matching `toolResult`, including underscore/bare ID normalisation (`call_87778790` ↔ `call87778790`)
- **Error-loop stripping** — removes the hundreds of retry turns that pile up around a broken tool call
- **Synthetic result injection** — inserts a safe placeholder `toolResult` so the session becomes API-valid again
- **Stale lock removal** — detects and removes `.lock` files left by crashed processes
- **Duplicate session detection** — normalised content hash to find near-identical session files
- **Corruption flagging** — empty files, non-JSON tail, binary chars
- **Rich CLI tables** — clean scan output without the TUI
- **Textual TUI** — interactive explorer with session detail, inline repair, keyboard shortcuts

---

## Install

```bash
# Clone
git clone https://github.com/neoclawlabs/session-doctor.git
cd session-doctor

# Install dependencies
pip install rich textual nest_asyncio

# Run
python session_doctor.py
```

No config needed — auto-detects `~/.openclaw` or `~/openclaw`.

---

## Usage

```bash
# Interactive TUI (default)
python session_doctor.py

# Scan all agents
python session_doctor.py scan

# Scan one agent (verbose)
python session_doctor.py scan --agent vaen --verbose

# Repair tool-id orphans (dry run first)
python session_doctor.py repair --agent vaen --fix-tool-ids

# Repair with apply
python session_doctor.py repair --agent vaen --apply --yes --fix-tool-ids

# Remove stale locks
python session_doctor.py repair --agent vaen --apply --remove-locks

# Custom OpenClaw root
python session_doctor.py scan --root /path/to/.openclaw
```

---

## TUI Keybindings

| Key | Action |
|-----|--------|
| `Enter` | Open session detail + repair screen |
| `x` | Repair selected session (tool-id orphans) |
| `a` | Repair **all** repairable orphans across all agents |
| `l` | Remove all stale lock files |
| `r` | Refresh scan |
| `q` | Quit |

---

## How repair works

When SessionDoctor finds an orphaned `toolCall`:

1. **Locates** the assistant turn containing the orphaned `toolCall` block (handles `call_XXXX` vs `callXXXX` ID format mismatch)
2. **Backs up** the session file (`.doctor.<timestamp>` suffix)
3. **Injects** a synthetic `toolResult` immediately after the orphaned turn
4. **Strips** all error-loop turns that were retrying the same broken request
5. Session is now API-valid — agent can resume

Backup is always created before any write. No data is permanently deleted.

---

## Compatibility

- OpenClaw 2025.x / 2026.x
- Python 3.9+
- macOS, Linux
- Works on both MBP (local) and Oracle VM / remote OpenClaw installs

---

## Legacy bash version

`session_doctor_legacy.sh` is the original bash implementation (still maintained). The Python version is the recommended path for new installs.

---

## Contributing

PRs welcome. Especially interested in:
- VM/remote session support (SSH scan mode)
- Web UI variant
- `memory-doctor.js` integration bridge
- Support for other LLM providers (tool_use format varies)

---

## License

MIT

---

## Credits

Built by [NeoClaw Labs](https://neoclawlabs.com) — OpenClaw infrastructure tooling.  
Diagnosed on a live 7-agent mesh. Battle-tested.
