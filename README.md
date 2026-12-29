<p align="center">
  <img src="assets/logo.png" alt="agy2codex logo" width="280" />
</p>

<h1 align="center">agy2codex</h1>

<p align="center">
  <strong>One Brain. Many Hands. Zero Lock-In.</strong><br />
  Keep <strong>Google Antigravity (<code>agy</code> + Neon)</strong> as your single conversational architect &amp; long-horizon orchestrator,<br />
  and run <strong>OpenAI Codex (<code>gpt-6.3-astra</code>)</strong> behind the scenes as a concurrent, race-safe, context-engineered execution team.
</p>

<p align="center">
  把 <strong>Google Antigravity（<code>agy</code> + Neon）</strong> 当作你唯一需要交互的主 Agent 与长程编排中枢，<br />
  把 <strong>OpenAI Codex（默认 <code>gpt-6.3-astra</code>）</strong> 收编为幕后并发、可纠偏、可接管、懂上下文交接的工程执行团队。
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.9%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.9+" />
  <img src="https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-2ea44f?style=flat-square" alt="Zero Dependencies" />
  <img src="https://img.shields.io/badge/protocol-Codex%20app--server%20v2-111111?style=flat-square" alt="Codex app-server v2" />
  <img src="https://img.shields.io/badge/tests-358%20passing-brightgreen?style=flat-square" alt="358 Tests Passing" />
  <img src="https://img.shields.io/badge/license-Apache--2.0-blue?style=flat-square" alt="Apache-2.0" />
</p>

<p align="center">
  <a href="#why-agy2codex">Why agy2codex</a> ·
  <a href="#the-4-engineering-pillars">The 4 Pillars</a> ·
  <a href="#cross-model-context-engineering">Context Primitives</a> ·
  <a href="#how-agy2codex-compares">Comparison</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#60-second-command-tour">Command Tour</a> ·
  <a href="DESIGN.md">Architecture</a>
</p>

---

```text
                       You (1 conversation, zero window-switching)
                                           │
                                           ▼
                   ┌──────────────────────────────────────────────┐
                   │   Google Antigravity (agy + Gemini Neon)     │
                   │   1M context · Intent · Swarm · Verification │
                   └──────────────────────┬───────────────────────┘
                                          │  agy2codex (zero-dep stdlib control plane)
             ┌────────────────────────────┼────────────────────────────┐
             │ --worktree (isolated)      │ --mode readonly (lock-free)│ handoff / fork / steer
             ▼                            ▼                            ▼
    ┌─────────────────┐          ┌─────────────────┐          ┌─────────────────┐
    │ Codex Worker A  │          │ Codex Reviewer  │          │ Codex Worker B  │
    │ gpt-6.3-astra   │          │ gpt-6.3-astra   │          │ gpt-6.3-astra   │
    │ (high effort)   │          │ (high effort)   │          │ (cache-forked)  │
    └────────┬────────┘          └────────┬────────┘          └────────┬────────┘
             └────────────────────────────┼────────────────────────────┘
                                          ▼
         Unified Checkout State · SHA-256 Round Records · Idempotent Receipts
                                          │
                                          ▼
                   Open Delegation Manifest v1 ──► AGYMonitor (live tree)
```

---

<a id="why-agy2codex"></a>

## Why agy2codex? / 为什么做 agy2codex？

1. **`gpt-6.3-astra` shines at aesthetics & rigorous coding, but drifts on long-horizon tasks / `gpt-6.3-astra` 审美和写代码都很稳，但意图把控与长程任务容易走偏**
   `gpt-6.3-astra` delivers crisp UI taste, tight production code, and disciplined edge-case handling—but in long multi-round sessions its intent alignment tends to drift after the first couple of turns. It is much better as a **scoped execution subagent** than as the primary conversational driver.
   `gpt-6.3-astra` 的界面审美、代码严谨度和边界处理都非常扎实，但在长程任务里经常前两轮聊得很好、做着做着就开始走偏——它更适合作为专注执行的**幕后 subagent**，而不是由人直接长期对话的主 Agent。
2. **Neon + `agy` nails intent understanding & long-horizon orchestration / Neon 懂意图，`agy` 有成熟的长程编排底座**
   With a 1M-token context window, strong intent alignment, and native orchestration primitives (**peer-to-peer shared-board Swarms**, **code-defined Dynamic Workflows**, and cross-model review gates), `agy` + Neon is built to talk to the user, hold the big picture, and coordinate complex workstreams.
   Neon 对用户意图的拿捏非常到位，而 `agy` 原生具备 **Swarm**、**Dynamic Workflow** 等专门服务长程任务的编排能力，天然适合由它统一对接人、管规划、盯验收。
3. **Single-thread `gpt-6.3-astra` is slow (~35 tok/s) — safe concurrency is the only lossless way to speed up / 单路输出偏慢（实测约 ~35 tok/s），只有并发 subagent 才能不降质量地提速**
   Running Codex serially on large projects feels sluggish, yet downgrading reasoning effort destroys code quality (empirical traces show `--effort medium` drops reasoning depth by >20×). Fanning out **multiple concurrent Codex subagents** under `agy` (with isolated Git worktrees and lock-free `--mode readonly` reviews) is how you unlock speed without trading away quality.
   `gpt-6.3-astra` 单路输出速度只有约 35 tok/s，串行干大活非常慢；想提速又不能靠降思考深度（实测 `--effort medium` 思考量暴跌 20 倍以上，直接拖垮质量）。让 `agy` 并发拉起多路隔离的 Codex subagent，是不掉质量提速的唯一正解。

**Together:** You talk **only** to `agy` (Neon). `agy2codex` acts as the zero-dependency, agent-to-agent glue layer that turns Codex (`gpt-6.3-astra`) into a controllable, concurrent, context-engineered execution team behind `agy`—no window-switching, no Electron/DB daemon bloat, and no hand-holding Codex directly.

---

## The 4 Engineering Pillars

Wiring a 10-line shell wrapper around `codex exec` takes five minutes. Running **concurrent Codex subagents under an autonomous Swarm on multi-hour repos without data loss, deadlocks, context rot, or silent corruption** is a systems problem. Here is what `agy2codex` solves under the hood:

### 1. Cross-Model Context Engineering (Beyond Raw Specs & Lossy `/compact`)
Most wrappers either infinitely resume bloated 200k-token threads until the model degrades, or spawn blank threads that repeat the exact same dead ends. `agy2codex` turns cross-model context transfer into **first-class CLI primitives**:
- **`agy2codex handoff`**: Replaces lossy `/compact` with a **dual-budgeted fresh-thread handoff** (separate token cap + serialized UTF-8 byte cap, tail-2,000-char command truncation, zero reasoning/raw-tool noise) injected natively into Codex via `app-server` **`thread/inject_items`** (with safe confirmed-unknown-method inline fallback) and `--dry-run` preview.
- **`agy2codex read`**: **Lock-free pointer-based pull** (`r2:cmd:cmd-1`, `--view summary|items|commands|diff|result`) so the parent never ingests multi-MB raw logs into its own context window.
- **`agy2codex fork`**: Explicit prefix-cache forking over Codex **`thread/fork`** (never conflated with `resume`) — run one shared read-only recon pass, then fork 2–3 parallel implementations sharing the warm Prompt Cache prefix.
- **Tacit Knowledge Schema v2 (`src/result.schema.json`)**: Every round returns not only `summary`, `files_changed`, and `verification`, but also **`discovered_invariants`** and **`tried_and_rejected`** (plus opt-in `--include-pitfalls` with cross-branch isolation) so downstream models never repeat dead ends.

### 2. Production-Grade Concurrency & Crash Safety (`unverifiable ≠ dead`)
- **Unified Checkout State Machine**: One authoritative lock file per canonical Git checkout tracks `writer`, concurrent `--mode readonly` `readers`, `manual`/`exec` `takeover` reservations, `abandon` quarantine, and `deleteReservation` — with global lock ordering and **fail-closed corrupt-lock protection** (unreadable/corrupt JSON is never misclassified as stale).
- **Four Distinct Definitions of "Done"**:
  1. *Model finished* (`phase: "finalizing"`) ≠ *result committed* (immutable `round-<N>-record.json` + `committedResultSha256` verified in a single zero-TOCTOU byte read; `wait` exits `1` on any missing/corrupt/tampered committed result).
  2. *Process crash* ≠ *schema-valid `status: "failed"`* (never leaks stale or uncommitted `done` payloads).
  3. *Stop intent* (`cancelled`/`human_takeover`) ≠ *proven `childStopped`* (3-state UTC `ps` PID + process-group identity; never signals an unrelated leaderless PGID).
  4. *Local exit* ≠ *remote `unix://` daemon stop* (`probe_unix_turn_status` with verified `preSubmitTurnIds`).
- **Hard-Stop Human Takeover**: `agy2codex takeover <jobId> --exec` fences parent retries, proves worker stop, atomically converts checkout occupancy into an interactive reservation until explicit `handback`, and drops you straight into `codex resume`.

### 3. Reliable, Idempotent Control Plane (`app-server` v2)
- **Idempotent `--request-id` Receipts**: Safe retries across `start`, `resume`, `steer`, `handoff`, and `fork` with frozen payload hashing and `{exitCode, response}` replay — never double-spawns on tool timeouts.
- **Verified Mid-Flight `steer` Delivery**: Tags every `turn/steer` with `clientUserMessageId` and tracks Codex's `UserMessageThreadItem.clientId` echo across out-of-order notifications — distinguishing `delivered`, `not_observed`, and `unverifiable` so silently dropped steers never vanish unnoticed.
- **Non-Starving Control IPC**: Per-round `0600` AF_UNIX control socket (`control-<runId>.sock`, verified by `runId` + `expectedTurnId`) reserves dedicated admission for `ping` and `turn/interrupt` so a slow `steer` never delays cancellation.

### 4. Built-In Production Discipline & Zero-Config Observability
- **Safe Defaults**: Quality-first `high` effort baseline; **Fast mode OFF by default** (`service_tier="default"`, even if `~/.codex/config.toml` enables `priority`); automatic `ANTIGRAVITY_*` secret scrubbing; never mutates `~/.codex/config.toml`.
- **Loop Detection**: Cross-job, cross-worktree `repeatedFileEdits` telemetry (`wait` JSON + single-line `stderr` notice) paired with the battle-tested [`codex-worker` Skill](skills/codex-worker/SKILL.md) (parallel DAGs, 2-round circuit breaker, P0-only gate remediation, counterexample + invariant fix specs).
- **Open Delegation Manifest v1**: Atomic manifests under `~/.gemini/antigravity-cli/delegations/` link child Codex runs (`CDX`) directly beneath parent Antigravity conversations (`AGY`) in [AGYMonitor](https://github.com/kuen54/AGYMonitor).

---

## Cross-Model Context Engineering

```text
  [Long Codex Run hits 75% window or compaction]
                       │
      ┌────────────────┼────────────────────────────┐
      ▼                ▼                            ▼
  agy2codex read   agy2codex handoff            agy2codex fork
  (lock-free pull) (budgeted fresh thread)      (prefix-cache fan-out)
      │                │                            │
  < 2 KB summary   16k tok / 64 KB UTF-8 cap    Frozen completed lastTurnId
  + scoped ptrs    Tail-2000-char cmd outputs   Verified preSubmitTurnIds
  (r2:cmd:cmd-1)   thread/inject_items native   Parallel --worktree tracks
```

Every `wait` response automatically reports accurate `contextWindowFillPct` (no cached-token double counting), `compactionCount`, `handoffRecommended`, and structured `discovered_invariants` / `tried_and_rejected` — giving the orchestrating agent exact telemetry to decide when to **`resume`**, **`steer`**, **`handoff`**, or **`fork`**.

---

## How `agy2codex` Compares

We studied leading 2025–2026 harnesses (including `pingdotgg/t3code`, `stablyai/orca`, `BloopAI/vibe-kanban`, `acpx`, `OpenCode`, `Amp`, and ACP v2 — see our full [architecture research report](docs/RESEARCH-hybrid-agent-orchestration.md)) to sharpen exactly where `agy2codex` fits:

| Dimension | Raw `codex cli` / `app-server` | Heavy Desktop ADEs (e.g. T3 Code, Orca) | **`agy2codex`** |
| --- | --- | --- | --- |
| **Primary Interface** | Direct CLI / raw JSON-RPC | Full Electron / Web / Mobile GUI + DB daemon | **Zero-dep headless CLI + Antigravity Skill** |
| **Multi-Agent Topology** | Single-ecosystem `spawn_agent` | Human-driven multi-tab control center | **Agent-to-agent bridge under `agy` / Swarm** |
| **Concurrency & Locks** | Manual; easy to collide or delete live trees | Full app-managed worktree UI | **Unified checkout state machine** (writer, multi-reader `readonly`, `takeover`, `quarantine`, `--worktree`) |
| **Cross-Model Context** | Raw thread or manual copy-paste | Rich UI handoffs / mailboxes | **Native `handoff` (`thread/inject_items`), lock-free `read`, explicit `fork`, v2 `invariants`/`tried_and_rejected`** |
| **Reliability & Receipts** | Caller builds retry/stop/integrity logic | SQLite event store / outbox | **Single-read SHA-256 commit records, `--request-id` receipts, `steer` delivery echo, 3-state PID/PGID stop proof** |
| **Runtime Footprint** | Single CLI binary | Node/Rust/SQLite/Electron runtime stack | **Pure Python 3.9+ stdlib · 0 deps · 358 automated tests** |

---

## Quick Start

### Prerequisites
- macOS or Linux with **Python 3.9+** and **Git**
- **OpenAI Codex CLI** (`codex` on `PATH`, `$CODEX_BIN`, or macOS ChatGPT.app bundled Codex CLI)
- **Google Antigravity (`agy`)**

### Install in 10 Seconds

```bash
git clone https://github.com/kuen54/agy2codex.git
cd agy2codex
bash install.sh
agy2codex models --json
```

`install.sh` is idempotent and symlinks:
- `~/.local/bin/agy2codex` → `<repo>/bin/agy2codex` (plus legacy alias `delegate-codex`)
- `~/.gemini/config/skills/codex-worker` → `<repo>/skills/codex-worker`
- `~/.local/bin/codex` → macOS ChatGPT.app bundled Codex CLI (only if `codex` is not already on `PATH`)

---

## 60-Second Command Tour

### 1. Delegate & Wait (with Idempotency)
```bash
# Default: gpt-6.3-astra + high effort + Fast mode OFF + app-server v2 backend
agy2codex start \
  --repo /path/to/repo \
  --spec /path/to/spec.md \
  --title "Implement auth middleware" \
  --request-id auth-mid-1

# Blocks until terminal state; stdout is always strict single JSON (heartbeat goes to stderr)
agy2codex wait <jobId> --timeout 1800 --heartbeat 60
```

### 2. True Lossless Parallelism (`--worktree` Writes + `--mode readonly` Sharded Reviews)
```bash
# Parallel mutating tracks in isolated detached Git worktrees (pinned to exact baseCommit)
agy2codex start --repo /path/to/repo --worktree --spec /tmp/track-a.md --title "Core engine"
agy2codex start --repo /path/to/repo --worktree --spec /tmp/track-b.md --title "UI layer"

# Concurrent lock-free read-only reviews directly on main checkout (zero worktree overhead)
agy2codex start --repo /path/to/repo --mode readonly --spec /tmp/audit-sec.md --title "Security audit"
agy2codex start --repo /path/to/repo --mode readonly --spec /tmp/audit-perf.md --title "Perf audit"

# After auditing, merging, and verifying worktree edits, clean only the managed worktrees:
agy2codex cleanup --job <jobA> --job <jobB> --worktree-only --force-worktree
```

### 3. Live Observability & Mid-Flight Steering
```bash
# Stream real-time deltas, tool calls, diffs, token usage, and steer receipts
agy2codex watch <jobId> --timeout 1800

# Inject a correction mid-turn without killing the worker or losing context
agy2codex steer <jobId> --message "Keep the public function signature intact and add a regression test."
```

### 4. Inspect, Handoff & Prefix-Cache Fork
```bash
# Lock-free pointer-based read (< 2 KB summary or targeted command tail)
agy2codex read <jobId> --view summary --json
agy2codex read <jobId> --round 2 --view commands --cmd-tail 2000

# Preview & execute a budgeted fresh-thread handoff (native thread/inject_items + safe fallback)
agy2codex handoff <jobId> --from-round 2 --message "Finish Phase 2" --dry-run
agy2codex handoff <jobId> --from-round 2 --message "Finish Phase 2" --request-id handoff-p2

# Fork a completed recon turn into parallel worktrees sharing Prompt Cache
agy2codex fork <jobId> --at-turn <turnId> --worktree --message "Implement approach A"
agy2codex fork <jobId> --at-turn <turnId> --worktree --message "Implement approach B"
```

### 5. Chain-of-Command Resume & Hard-Stop Human Takeover
```bash
# Answer need_parent_input and continue seamlessly
agy2codex resume <jobId> --message "Use the existing theme tokens in tokens.css."

# Preview or take over interactively (fences parent retries & reserves checkout until handback)
agy2codex takeover <jobId> --print-only
agy2codex takeover <jobId> --exec
agy2codex handback <jobId>

# Emergency escape hatches when a remote/orphan process cannot be verified dead
agy2codex abandon <jobId> --reason "Remote daemon unreachable"
agy2codex cleanup --clear-quarantine <repo-or-jobId>
agy2codex cleanup --repair-corrupt-lock <repo> --dry-run
```

---

## Reference & Details

<details>
<summary><strong>Configuration, Environment Variables & Policy Matrix</strong></summary>

| Setting | Default | CLI Override | Environment Override (Legacy Fallback) |
| --- | --- | --- | --- |
| **Backend** | `app-server` | `--backend <app-server\|exec>`; `app-server`-only: `--app-server-url <stdio://\|unix:///abs/path>`, `--disable-plugin <id>`, `--clear-disabled-plugins` | `AGY2CODEX_BACKEND` |
| **Permission Mode** | `yolo` | `--mode <yolo\|workspace\|readonly>` (preserved on `resume`; `handoff`/`fork` never silently escalate `readonly`) | — |
| **Model** | `gpt-6.3-astra` | `--model <slug\|alias\|config\|inherit>` | `AGY2CODEX_DEFAULT_MODEL` (`DELEGATE_CODEX_DEFAULT_MODEL`) |
| **Reasoning Effort** | Inherit `~/.codex/config.toml` | `--effort <low\|medium\|high\|xhigh\|max\|ultra\|config\|inherit>` | `AGY2CODEX_DEFAULT_EFFORT` (`DELEGATE_CODEX_DEFAULT_EFFORT`) |
| **Service Tier (Fast)** | `default` (**Fast OFF**) | `--fast`, `--no-fast`, `--service-tier <fast\|priority\|flex\|standard\|default\|off\|none\|config\|inherit>` | `AGY2CODEX_DEFAULT_SERVICE_TIER` (`DELEGATE_CODEX_DEFAULT_SERVICE_TIER`) |
| **Delegations Store** | `~/.gemini/antigravity-cli/delegations/` | — | `AGY2CODEX_DIR` (`DELEGATE_CODEX_DIR`) |
| **Repeated File Edits** | Threshold `3` recent modifying jobs (`<= 0` disables) | — | `AGY2CODEX_REPEATED_FILE_EDITS_THRESHOLD` |
| **Pitfalls Injection** | `off` (opt-in only; suppressed for `readonly`) | `--include-pitfalls <off\|job:<id>\|same-lineage>` | — |

- **Exit codes on `wait`**: `0` (`done`, `need_parent_input`, `human_takeover`), `1` (`failed` or committed result integrity violation), `2` (`blocked`), `3` (`cancelled`), `124` (wait window expired — job is still running; simply re-run `wait`).
- **Context telemetry**: `wait` recommends a fresh `handoff` at `>= 75%` `contextWindowFillPct` or after `contextCompaction`.

</details>

<details>
<summary><strong>AGYMonitor Integration (Open Delegation Manifest v1) & Swarm Discipline</strong></summary>

- **100% Manifest v1 compatible**: Writes atomic JSON manifests (`schemaVersion: 1`, `harness: "agy2codex"`) under `~/.gemini/antigravity-cli/delegations/<jobId>.json` linking `CDX` runs under parent `AGY` sessions in [AGYMonitor](https://github.com/kuen54/AGYMonitor). All v2 fields (`resultSchemaVersion: 2`, `committedResultSha256`, `committedRounds`, `contextWindowFillPct`, `compactionCount`, `handoffRecommended`, `steerReceipts`, `handoffFromJobId`, `forkedFromJobId`) are strictly additive.
- **Swarm rules** (enforced via [`skills/codex-worker/SKILL.md`](skills/codex-worker/SKILL.md)):
  - Isolate concurrent mutating jobs with `--worktree` (or Swarm `workspace: "share"`), and run concurrent reviews directly on main checkout with `--mode readonly`.
  - Pass `repeatedFileEdits` verbatim to the Coordinator; respect the 2-round circuit breaker and P0-only gate remediation.
  - Maximum delegation depth = 2 (`Coordinator -> Codex` or `Coordinator -> Swarm Worker -> Codex`). No pass-through relays.

</details>

<details>
<summary><strong>Repository Layout & Test Suite (358 Automated Tests)</strong></summary>

```bash
python3 -m unittest discover -s tests -v
```

```text
agy2codex/
├── bin/agy2codex                       # Symlink-safe CLI entrypoint
├── src/
│   ├── agy2codex.py                    # Core CLI, supervisor & lifecycle orchestration
│   ├── agy2codex_common.py             # Atomic I/O, typed JSON, v1/v2 schema & commit records
│   ├── agy2codex_workspace.py          # Unified checkout state machine, PGID identity & stop proof
│   ├── agy2codex_receipts.py           # Idempotent --request-id receipt store
│   ├── agy2codex_context.py            # Lock-free read, dual-budget handoff & opt-in pitfalls
│   ├── app_server_backend.py           # Codex app-server v2 JSON-RPC, steer, fork, inject & control IPC
│   └── result.schema.json              # v2 9-field Chain-of-Command output schema
├── skills/codex-worker/SKILL.md        # Battle-tested Antigravity orchestration skill
├── tests/                              # 358 unit, mock-process & fault-injection tests
├── docs/
│   ├── RESEARCH-hybrid-agent-orchestration.md
│   └── PLAN-agy2codex-v2-upgrade.md
├── DESIGN.md                           # Full architecture & protocol specification
├── install.sh                          # Idempotent macOS/Linux installer
└── LICENSE                             # Apache-2.0
```

</details>

---

## Deep Dives & Docs

- **[DESIGN.md](DESIGN.md)** — Complete architecture, `app-server` v2 protocol details, checkout state machine, and Manifest v1 contract.
- **[docs/RESEARCH-hybrid-agent-orchestration.md](docs/RESEARCH-hybrid-agent-orchestration.md)** — Source-level research comparing T3 Code, StablyAI Orca, ACP v2, and 10+ multi-model harnesses on cross-model context orchestration.
- **[skills/codex-worker/SKILL.md](skills/codex-worker/SKILL.md)** — The production Antigravity skill encoding parallel DAG planning, 2-round circuit breaking, and P0-only gate remediation.

## License

Apache License 2.0 — see [LICENSE](LICENSE).
