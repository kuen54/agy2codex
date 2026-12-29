<p align="center">
  <img src="assets/logo.png" alt="agy2codex logo" width="320" />
</p>

<h1 align="center">agy2codex</h1>

<p align="center">
  <strong>Use Google Antigravity (<code>agy</code> + Neon) as your single primary agent &amp; long-horizon orchestrator, and run OpenAI Codex (<code>gpt-6.3-astra</code>) behind the scenes as a concurrent, race-safe execution subagent.</strong>
</p>

<p align="center">
  把 <strong>Google Antigravity（<code>agy</code> + Neon）</strong> 当作你唯一需要交互的主 Agent 与长程编排中枢，把 <strong>OpenAI Codex（默认 <code>gpt-6.3-astra</code>）</strong> 收编为幕后并发执行的 coding subagent，并通过开放的 Delegation Manifest v1 协议与 <a href="https://github.com/kuen54/AGYMonitor">AGYMonitor</a> 无缝联动观测。
</p>

---

## Why agy2codex? / 为什么做 agy2codex？

1. **`gpt-6.3-astra` shines at aesthetics & rigorous coding, but drifts on long-horizon tasks / `gpt-6.3-astra` 审美和写代码都很稳，但意图把控与长程任务容易走偏**
   `gpt-6.3-astra` delivers crisp UI taste, tight production code, and disciplined edge-case handling—but in long multi-round sessions its intent alignment tends to drift after the first couple of turns. It is much better as a **scoped execution subagent** than as the primary conversational driver.
   `gpt-6.3-astra` 的界面审美、代码严谨度和边界处理都非常扎实，但在长程任务里经常前两轮聊得很好、做着做着就开始走偏——它更适合作为专注执行的**幕后 subagent**，而不是由人直接长期对话的主 Agent。
2. **Neon + `agy` nails intent understanding & long-horizon orchestration / Neon 懂意图，`agy` 有成熟的长程编排底座**
   With a 1M-token context window, strong intent alignment, and native orchestration primitives (**peer-to-peer shared-board Swarms**, **code-defined Dynamic Workflows**, and cross-model review gates), `agy` + Neon is built to talk to the user, hold the big picture, and coordinate complex workstreams.
   Neon 对用户意图的拿捏非常到位，而 `agy` 原生具备 **Swarm**、**Dynamic Workflow** 等专门服务长程任务的编排能力，天然适合由它统一对接人、管规划、盯验收。
3. **Single-thread `gpt-6.3-astra` is slow (~35 tok/s) — safe concurrency is the only lossless way to speed up / 单路输出偏慢（实测约 ~35 tok/s），只有并发 subagent 才能不降质量地提速**
   Running Codex serially on large projects feels sluggish, yet downgrading reasoning effort destroys code quality. Fanning out **multiple concurrent Codex subagents** under `agy` (with isolated Git worktrees) is how you unlock speed without trading away quality.
   `gpt-6.3-astra` 单路输出速度只有约 35 tok/s，串行干大活非常慢；想提速又不能靠降思考深度（实测会直接拖垮质量）。让 `agy` 并发拉起多路隔离的 Codex subagent，是不掉质量提速的唯一正解。

**Together:** You talk **only** to `agy` (Neon). `agy2codex` acts as the lightweight glue layer that turns Codex (`gpt-6.3-astra`) into a controllable, concurrent, observable execution team behind `agy`—no window-switching or hand-holding Codex directly.

---

## Why Not Call `codex cli` / `codex app-server` Directly? / 为什么不直接调 `codex cli` 或 `app-server`？

Wiring up a 10-line bash wrapper for a one-off task is easy. Running **multiple concurrent Codex subagents under a parent Agent / Swarm on real multi-hour projects** immediately hits concurrency, deadlock, takeover, and observability pitfalls. `agy2codex` handles that entire control plane in zero-dependency Python:

跑一两次小需求直接调 `codex` 没问题；但只要让主 Agent / Swarm 持续、并发地驱使 Codex 干重活，下面这些工程问题马上会冒出来：

| Problem / 场景痛点 | Raw `codex cli` / `app-server` / 直接调用 | With `agy2codex` / 使用 `agy2codex` |
| --- | --- | --- |
| **Concurrent coding & reviews / 并发开发与只读审查** | Concurrent edits can collide. Cleanup can interrupt a review. | Each checkout tracks one writer and multiple `--mode readonly` readers. Use `--worktree` for parallel writes. Cleanup checks every holder before removal. |
| **Headless deadlocks & mid-run drift / 后台死锁与中途纠偏** | Unhandled bidirectional approval / user-input requests hang headless runs; fixing drift means killing the process and losing context. | Detached `app-server` supervisor auto-handles server requests, enforces 4-status handoffs back to parent `agy`, and supports live **`steer`** mid-turn. |
| **Human takeover / 人工接管** | Parent retries can interfere with a human session. | `takeover` fences retries, verifies the stop and reserves the checkout until `handback`. |
| **Config traps, secrets & lock conflicts / 配置防呆、脱敏与容错** | Inherits `service_tier = "priority"` from `~/.codex/config.toml` silently; leaks host env tokens; fails abruptly on `-32600` writer-lock conflicts. | Fast mode **OFF by default** (`--fast` opt-in), strips `ANTIGRAVITY_*` secrets, bounded backoff retry + clear diagnostics on `thread/resume` writer-lock conflicts. |
| **Black-box runs & patch loops / 黑盒执行与反复打补丁** | Outer agent only sees a stalled shell command; fresh jobs lose track of files thrashed across rounds. | Live `watch` / `--heartbeat`, **Delegation Manifest v1** (plugs straight into AGYMonitor), and cross-job/cross-worktree **`repeatedFileEdits`** telemetry (JSON + single-line `stderr` notice on `wait`). |

---

## Battle-Tested in Real Projects / 实战多轮迭代沉淀

`agy2codex` was not written once from CLI docs—it was dogfooded across dozens of real multi-hour refactors and iterated directly from execution logs and token telemetry, pairing the Python harness with a battle-tested [`codex-worker` Skill](skills/codex-worker/SKILL.md):

`agy2codex` 是在真实中大型工程里高强度跑了几十个长程任务、对照执行日志和 token 明细多轮迭代磨出来的，所有踩过的坑都沉淀进了默认策略与配套 Skill：

- **Output quality first — never trade reasoning depth for speed / 质量永远优先，绝不靠降智提速**: Early speed experiments using `--effort medium` collapsed `gpt-6.3-astra` reasoning tokens by >20× and triggered multi-round rework. Defaults and `SKILL.md` now lock in `high` effort across coding, reviews, and `resume` follow-ups; speed comes strictly from parallelism and lossless tooling.
- **Real parallelism over "fake parallel" Swarms / 治好「开了多 Agent 却还在排队」**: Auditing hundreds of active minutes showed real concurrency stalling at 1.0–1.6× due to linear plans and monolithic 40-minute reviews. `SKILL.md` codifies practical parallel DAG planning, build/benchmark isolation under high concurrency, and sharded `--mode readonly` reviews (while respecting genuine sequential dependencies).
- **Stop single-file patch-stacking loops / 治好单文件越修越乱**: Instead of hardcoding project logic into the CLI, `agy2codex` emits neutral cross-job/cross-worktree `repeatedFileEdits` facts (default threshold `3`, plus a single-line `stderr` notice on `wait`) while `SKILL.md` enforces mandatory Swarm pass-through, a **2-round circuit breaker** (no fresh-worker bypass), **P0-only gate remediation**, and **counterexample + invariant fix specs** (never prescriptive micro-patches).
- **Zero third-party dependencies & automated tests / 零第三方依赖与自动化测试**: Pure Python 3.9+ stdlib, never mutates `~/.codex/config.toml`, with unit and mock-process integration coverage across locking, crash recovery, worktree safety, and protocol edges.

---

## Key Capabilities / 核心特性

- **Zero external dependencies / 零第三方依赖**: Pure Python 3.9+ stdlib CLI + detached supervisor.
- **Dual execution backends (`exec` & `app-server` v2) / 双后端架构**:
  - **`app-server` v2 (default)**: Full newline-delimited JSON-RPC 2.0 integration over `stdio://` or a shared `unix:///path/to/socket` daemon (`--app-server-url`, `app-server`-only), giving sub-second startup/teardown, **mid-flight `agy2codex steer`** (`turn/steer`), **live `agy2codex watch`** streaming (`stream.jsonl`), **persisted disabled-plugin preferences** (`--disable-plugin` / `--clear-disabled-plugins`, `app-server`-only; note Codex `app-server` may not filter all plugin capabilities from this list alone), and graceful **`turn/interrupt`** cancellation/takeover over a unique per-round `0600` control socket (`control-<runId>.sock`, with macOS `<=96`-byte `/tmp` fallback; IPC verifies `runId` + `expectedTurnId`).
  - **`exec` (fallback)**: Runs `codex exec` / `codex exec resume` without `--ephemeral` (`--backend exec` or `AGY2CODEX_BACKEND=exec`).
- **Persistent sessions, never ephemeral / 持久化会话**: Every job on both `exec` and `app-server` persists its Codex thread so it can be resumed across rounds or taken over interactively via `codex resume --all --include-non-interactive <threadId>`.
- **Predictable defaults & effort controls / 稳健默认策略与推理深度控制**:
  - Default model: `gpt-6.3-astra` (with dynamic short aliases `sol`, `astra`, `terra`, `luna` from `~/.codex/models_cache.json`).
  - Optional default effort override via `AGY2CODEX_DEFAULT_EFFORT` (unset inherits `~/.codex/config.toml`).
  - **Fast mode OFF by default**: Explicitly passes `service_tier="default"` so a global `service_tier = "priority"` in `~/.codex/config.toml` never silently burns Fast quota; opt in explicitly via `--fast`.
  - Default mode: `--mode yolo` (non-interactive without approval deadlocks; the only mode that auto-approves escalated requests on `app-server`), with optional `--mode workspace` (declines escalated permission/command/file approvals under `app-server`) and **`--mode readonly`** (`read-only` sandbox, `approvalPolicy="never"`, declines escalated approvals, **skips the repo single-writer lock** on both `exec` and `app-server`, and is preserved across `resume` rounds).
- **Checkout safety / 工作区保护**. Readers can review alongside a writer. A managed app-server `--worktree` starts at the recorded `baseCommit`, excluding dirty edits. Check `baseDirty` and `roundDiffStat` before merging. `exec --worktree` registers the checkout upon discovery. Writes inside another job’s managed checkout require `--allow-foreign-worktree`, which grants no ownership or lock override.
- **Chain-of-Command 4-status contract & strict finalization / 指挥链契约与严格终态发布**: Enforces `src/result.schema.json` (`done` / `need_parent_input` / `blocked` / `failed`), injects a quality-first worker contract via `developerInstructions` on `app-server` (and footers on `exec`: thorough context reading and edge-case verification, lossless `yield_time_ms` instead of tight `poll()` loops), reports `phase: "finalizing"` while draining/closing, and **never** publishes local execution result terminal states (`done` / `need_parent_input` / `blocked` / `failed`) before process exit.
- **Cancellation and takeover / 取消与接管**. `cancel` releases occupancy only after verified stop. `takeover` converts occupancy into a manual or interactive reservation. An unconfirmed stop keeps protection in place.
- **Credential scrubbing / 凭证隔离**: Automatically reads `ANTIGRAVITY_CONVERSATION_ID` / `ANTIGRAVITY_ROOT_CONVERSATION_ID` for lineage, then strips `ANTIGRAVITY_CSRF_TOKEN` and related Antigravity control env vars from child Codex processes.

---

## Quick Start / 快速安装

### Prerequisites / 环境要求

- macOS or Linux with **Python 3.9+** and **Git**
- **OpenAI Codex CLI** (`codex` on `PATH`, `$CODEX_BIN`, or macOS ChatGPT.app bundled Codex CLI)
- **Google Antigravity (`agy`)**

### Install / 安装

```bash
git clone https://github.com/kuen54/agy2codex.git
cd agy2codex
bash install.sh
```

`install.sh` is idempotent and links:
- `~/.local/bin/agy2codex` → `<repo>/bin/agy2codex`
- `~/.local/bin/delegate-codex` → `<repo>/bin/agy2codex` (backwards-compatibility alias)
- `~/.gemini/config/skills/codex-worker` → `<repo>/skills/codex-worker` (Antigravity skill)
- `~/.local/bin/codex` → macOS ChatGPT.app bundled Codex CLI (only if `codex` is not already installed)

Verify installation / 验证安装：

```bash
agy2codex models --json
```

---

## Usage / 使用示例

### 1. Inspect available models, aliases, & defaults / 查看模型与默认配置

```bash
agy2codex models
agy2codex models --json
```

### 2. Delegate a scoped task & wait / 发起委托任务并等待结果

```bash
# Default: gpt-6.3-astra + config.toml reasoning effort (quality-first high) + Fast mode OFF + app-server backend
agy2codex start \
  --repo /path/to/repo \
  --spec /path/to/spec.md \
  --title "Implement settings modal"

# Wait for terminal state (prints manifest + parsed result + gitDiffStat + repeatedFileEdits JSON on stdout)
# CLI default --timeout is 600; use --timeout 1800 for longer tasks.
# Optional --heartbeat <sec> emits compact single-line progress to stderr ONLY (stdout remains strict JSON).
# When repeatedFileEdits triggers (default threshold 3), wait also emits a single-line notice to stderr ONLY.
agy2codex wait <jobId> --timeout 1800 --heartbeat 60
```

> **Note on exit code `124` & `result` semantics / 关于退出码 `124` 与 `result` 语义**：Exit `124` only means the `wait` window expired while Codex is still running—the job continues in the background. Simply run `agy2codex wait <jobId>` again (and ensure any outer tool timeout covers `--timeout`). When Codex exits cleanly and commits a schema-valid structured `{"status": "failed", ...}` payload matching `committedResultRunId == runId`, `wait` returns that structured `result` object (with exit code `1`). For uncommitted execution failures (process crash, non-zero exit, `turn.failed`, or missing/invalid/unmatched result) and external stops (`cancelled`, `human_takeover`), `wait` returns `result: null` and never leaks a rejected or stale `done` payload.

### 3. Override model, reasoning effort, Fast mode, worktree, or `app-server` backend / 指定模型、推理深度、Worktree 或 `app-server` 后端

```bash
# Quality-first default: keep high effort for all coding, UI/motion, bug fixes, and resume follow-ups
# Reserve --effort medium for pure read-only consultations or doc/copy tweaks
agy2codex start \
  --repo /path/to/repo \
  --spec /path/to/spec.md \
  --model astra --effort high

# Opt-in Fast mode (only when explicitly requested)
agy2codex start \
  --repo /path/to/repo \
  --spec /path/to/spec.md \
  --model astra --effort high --fast

# Isolated Git worktree (bypasses repo single-writer lock on both exec and app-server)
agy2codex start \
  --repo /path/to/repo \
  --spec /path/to/spec.md \
  --worktree

# Full codex app-server v2 backend (live watch, mid-flight steer, & persisted disabled-plugin preference)
agy2codex start \
  --repo /path/to/repo \
  --spec /path/to/spec.md \
  --backend app-server \
  --disable-plugin github@openai-curated \
  --worktree

# Connect to a shared codex app-server daemon over Unix socket (app-server only)
agy2codex start \
  --repo /path/to/repo \
  --spec /path/to/spec.md \
  --backend app-server \
  --app-server-url unix:///tmp/codex-app-server.sock

# Lighter workspace-write sandbox (under app-server, escalated permission/command/file approvals are declined)
agy2codex start \
  --repo /path/to/repo \
  --prompt "Add unit tests for parser" \
  --mode workspace

# Concurrent read-only review (read-only sandbox, approvalPolicy="never", declines escalated approvals,
# registers a reader to keep cleanup from removing the checkout)
agy2codex start \
  --repo /path/to/repo \
  --spec /path/to/review-spec.md \
  --mode readonly
```

> **Note on `app-server`-only flags & `--disable-plugin` scope / 关于 `app-server` 专用参数与插件禁用边界**：`--app-server-url`, `--disable-plugin`, and `--clear-disabled-plugins` are accepted only with `--backend app-server` (rejected under `--backend exec`), and blank/whitespace plugin IDs are rejected. Passing `--disable-plugin` or `--clear-disabled-plugins` forwards `disabledPluginIds` (`[]` to clear) and persists the disabled-plugin preference on the thread, **but per Codex `app-server` v2 schema (`ThreadResumeResponse`), the server may not currently filter all plugin capabilities based on this list alone — treat it as a persisted preference rather than a guaranteed hard capability isolation boundary**.

### 4. Live streaming (`watch`) & mid-flight steering (`steer`) / 实时流式观测与中途纠偏

```bash
# Stream real-time agent deltas, tool calls, plan/diff updates, token usage, and steer events
# (tails stream.jsonl when present, falling back to events.jsonl; use --raw for raw JSONL)
agy2codex watch <jobId> --timeout 1800
agy2codex watch <jobId> --raw

# Inject a mid-flight turn/steer update into an active app-server turn without cancelling or losing context
agy2codex steer <jobId> --message "Do not change the CLI output schema; add a unit test for empty input."
agy2codex steer <jobId> --spec /path/to/correction.md --image /path/to/screenshot.png
```

### 5. Multi-round Chain-of-Command resume / 多轮接续

When `wait` exits `0` with `state: "need_parent_input"`, inspect `result.question_for_parent` and reply:

```bash
agy2codex resume <jobId> --message "Use the existing theme tokens in tokens.css."
# Or pass a follow-up spec/message file (--spec is an alias for --message-file; combinable with --message)
agy2codex resume <jobId> --spec /path/to/followup.md --message "Focus on the edge cases first."
agy2codex wait <jobId> --timeout 1800
```

`resume` automatically inherits the job's `backend` (`exec` or `app-server`), `mode` (`yolo`, `workspace`, or `readonly`), model/effort/tier, and `disabledPluginIds` unless explicitly overridden (under `app-server`, pass `--clear-disabled-plugins` to forward `disabledPluginIds: []` and clear inherited disabled-plugin preferences; transient thread writer-lock conflicts on `thread/resume` are retried briefly with bounded backoff before failing with a diagnostic message if an external Codex client still holds the lock).

### 6. Inspect and transfer context / 查阅与交接上下文

```bash
agy2codex read <jobId> --view summary --json
agy2codex read <jobId> --round 2 --view commands --cmd-tail 2000
agy2codex handoff <jobId> --message "Continue the audit" --from-round 2 --dry-run
agy2codex handoff <jobId> --message "Continue the audit" --model <model> --request-id audit-2
agy2codex fork <jobId> --at-turn <turnId> --message "Try a different approach" --worktree
```

- `read` takes no locks and leaves the job unchanged. Select `summary|items|commands|diff|result`, `--item ID`, `--round N` or `--from-round N`. `--max-bytes` defaults to 2047 for summaries and 64000 otherwise.
- `handoff` creates a fresh job using a bounded bundle (`--max-handoff-tokens 16000 --max-handoff-bytes 64000 --cmd-tail 2000`). Preview with `--dry-run` without consuming a request ID. Delivery uses app-server injection, inline fallback when unsupported, or inline text on exec. If `injectUncertain` is true, inspect the source and start a fresh handoff. Resume is blocked.
- `fork` requires an app-server thread, matching Codex home and the same server URL. Unix sockets require absolute paths, e.g. `unix:///tmp/codex.sock`. Both commands inherit the source permission mode unless overridden, accept `--message`, `--message-file` or `--spec`, and never inherit worktree ownership. Use `--worktree` or `--mode readonly` when a writer is active.
- On `start` or `handoff`, `--include-pitfalls off|job:<id>|same-lineage` defaults to off. Scoped prior lessons are suppressed for readonly jobs.
- Supply `--request-id ID` to `start`, `resume`, `steer`, `handoff` or `fork` to replay the same completed request. Changed payloads, unresolved dispatches and corrupt receipts fail closed. Check `clientUserMessageId` and `status` / `wait` → `undeliveredSteers` for failed RPCs and unobserved deliveries. Unverifiable delivery remains unknown.
- New results add `discovered_invariants` and `tried_and_rejected` to the seven legacy fields. Each terminal round writes `round-<N>-record.json`. Failed verification of an expected commit yields `result: null`, `resultIntegrity`, `resultIntegrityError` and exit 1. `wait` suggests a handoff at 75% context fill or after compaction.

### 7. Monitor, cancel, takeover, & cleanup / 状态监控、取消、人类接管与清理

```bash
agy2codex status <jobId>
agy2codex list --active

# On app-server, sends turn/interrupt over the private control socket first before signal fallback
agy2codex cancel <jobId>

# Preview safely, or stop and reserve the checkout until explicit handback
agy2codex takeover <jobId> --print-only
agy2codex takeover <jobId>
# Or jump straight into interactive Codex CLI (identical on both exec and app-server):
agy2codex takeover <jobId> --exec

# After human work ends, hand back explicitly. resume --force cannot bypass a holder.
agy2codex handback <jobId> [--epoch <epoch>] [--clear-stale]
# Abandonment marks cancellation without proving a stop. Verify independently before clearing.
agy2codex abandon <jobId> --reason "Cannot verify worker exit"
agy2codex cleanup --clear-quarantine <repo-or-jobId>
# Preview corrupt-lock repair, then repeat without --dry-run to apply
agy2codex cleanup --repair-corrupt-lock <repo> --dry-run
# Prune finished jobs, expired receipts and unused managed worktrees
# (default is non-forceful: dirty worktrees and detached-HEAD worktrees with unreferenced commits
#  not reachable from any branch or tag are preserved along with their manifests)
agy2codex cleanup --max-age-hours 24

# Post-merge targeted worktree cleanup: remove ONLY managed worktree(s) immediately after merging/verifying
# (--job is repeatable and bypasses --max-age-hours; --worktree-only keeps manifest/logs/repeatedFileEdits,
#  stamps worktreeCleanedAt. Even forced worktree-only cleanup needs --prune-git for repo-wide pruning.
#  --force-worktree can discard unmerged data. Readers, writers, takeovers and quarantine block removal.)
agy2codex cleanup --job <jobId> --worktree-only --force-worktree
agy2codex cleanup --job <jobId> --worktree-only --force-worktree --dry-run
```

---

## Configuration & Policy / 模型、后端与 Fast 模式策略

| Setting | Default | CLI Override | Environment Override (Legacy Fallback) |
| --- | --- | --- | --- |
| **Backend** | `app-server` | `--backend <app-server\|exec>`; `app-server`-only: `--app-server-url <stdio://\|unix://...>`, `--disable-plugin <pluginId>`, `--clear-disabled-plugins` | `AGY2CODEX_BACKEND` |
| **Permission Mode** | `yolo` | `--mode <yolo\|workspace\|readonly>` (`readonly` registers a reader; preserved on `resume`) | — |
| **Model** | `gpt-6.3-astra` | `--model <slug\|alias\|config\|inherit>` | `AGY2CODEX_DEFAULT_MODEL` (`DELEGATE_CODEX_DEFAULT_MODEL`) |
| **Reasoning Effort** | Inherit `~/.codex/config.toml` (clamped if unsupported) | `--effort <low\|medium\|high\|xhigh\|max\|ultra\|config\|inherit>` | `AGY2CODEX_DEFAULT_EFFORT` (`DELEGATE_CODEX_DEFAULT_EFFORT`) |
| **Service Tier (Fast)** | `default` (**Fast OFF**) | `--fast`, `--no-fast`, `--service-tier <fast\|priority\|flex\|standard\|default\|off\|none\|config\|inherit>` | `AGY2CODEX_DEFAULT_SERVICE_TIER` (`DELEGATE_CODEX_DEFAULT_SERVICE_TIER`) |
| **Delegations Store** | `~/.gemini/antigravity-cli/delegations/` | — | `AGY2CODEX_DIR` (`DELEGATE_CODEX_DIR`) |
| **Unknown Model Guard** | Strict when `models_cache.json` exists | — | `AGY2CODEX_ALLOW_UNKNOWN_MODEL=1` (`DELEGATE_CODEX_ALLOW_UNKNOWN_MODEL=1`) |
| **Repeated File Edit Telemetry** | Threshold `3` recent modifying jobs (`<= 0` disables; `wait` also emits single-line `stderr` notice) | — | `AGY2CODEX_REPEATED_FILE_EDITS_THRESHOLD` (`DELEGATE_CODEX_REPEATED_FILE_EDITS_THRESHOLD`) |

- **Quality-first effort & Fast guidance / 质量优先的推理深度与 Fast 建议**: Keep `high` effort as the baseline for all code implementation, UI/motion engineering, performance work, bug fixes, and `resume` follow-up rounds (never downgrade `high` to `medium` on follow-up fixes); reserve `--effort medium` strictly for pure read-only Q&A or doc/copy edits. Even if you enable `service_tier = "priority"` in `~/.codex/config.toml` for interactive use, automated delegations default to `service_tier="default"` unless you explicitly opt in with `--fast` (or `--service-tier config` / env override). Settings chosen on `start` are persisted and carried forward automatically on `resume`.

---

## Chain-of-Command Workflow / 指挥链协作协议

```text
Human User <──> Parent AGY (Architect & Verifier) <──> agy2codex <──> Codex CLI (Worker)
```

1. **Parent writes a structured Spec**: Goal, UI/design tokens (if applicable), Allowed Files, Forbidden Actions, Deterministic Verification Commands. (For read-only reviews, request only net-new findings with `file:line` evidence, severity, and unverified items.)
2. **Codex returns strict JSON** (`src/result.schema.json`) with one of four statuses: `done`, `need_parent_input`, `blocked`, or `failed`. Quality-first `developerInstructions` (on `app-server`) and prompt footers prioritize thorough reading and edge-case verification while keeping lossless tool latency (`yield_time_ms` instead of tight `poll()` loops).
3. **Autonomous triage**: On `need_parent_input`, parent AGY resolves technical questions directly via `agy2codex resume` (or injects mid-flight guidance via `agy2codex steer` on `app-server`) and escalates to the user only for genuine product/UX trade-offs, irreversible out-of-spec actions, or when `round >= 3` without convergence.
4. **Hard-stop on `human_takeover`**: If the user runs `agy2codex takeover <jobId>`, parent AGY immediately halts all edits and retries on that repository.
5. **Mandatory verification & post-merge worktree cleanup**: Parent AGY audits `git diff <baseCommit>` in `manifest.workDir`, independently runs verification commands before reporting completion, and (for managed `--worktree` jobs) immediately runs `agy2codex cleanup --job <jobId> --worktree-only --force-worktree` once changes are merged and verified.

---

## AGYMonitor Integration (Open Delegation Manifest v1)

`agy2codex` writes atomic manifest files to `~/.gemini/antigravity-cli/delegations/<jobId>.json` conforming to **Open Delegation Manifest v1** (`"schemaVersion": 1`, `"harness": "agy2codex"`):

- **100% v1 backwards-compatible**: `schemaVersion: 1` and the `state` enum (`starting`, `running`, `done`, `need_parent_input`, `blocked`, `failed`, `human_takeover`, `cancelled`) are unchanged. All new fields (`backend`, `appServerUrl`, `activeTurnId`, `phase`, `runId`, `timings`, `disabledPluginIds`, `controlSocketPath`, `managedWorktree`, `worktreeCleanedAt`, `repoCommonDir`, `changedFiles`) are strictly additive and optional (`cleanup --worktree-only` preserves the manifest and stamps `worktreeCleanedAt` so AGYMonitor retains full history). `wait` and `status` also report factual cross-job `repeatedFileEdits` telemetry (`null` when below default threshold `3`, overridable via `AGY2CODEX_REPEATED_FILE_EDITS_THRESHOLD`) scoped to the same root session and repository (spanning worktrees and skipping 0-file read-only jobs; `wait` also emits a single-line `stderr` notice when triggered).
- `schemaVersion` describes the monitor manifest. `resultSchemaVersion: 2` describes new worker results. Legacy seven-field results remain readable.
- Links child Codex sessions (`CDX`) directly beneath their parent Antigravity conversation (`AGY`) in [AGYMonitor](https://github.com/kuen54/AGYMonitor).
- Streams live progress (`lastTool`, `phase`, `lastEventAt`, `state`, `round`) and bubbles `need_parent_input` / `blocked` / `failed` attention states to the parent.
- Enables one-click **Copy Takeover Command** (`agy2codex takeover <jobId> && codex resume --all --include-non-interactive <threadId>`) and unified cross-surface visibility across Antigravity CLI, Desktop, and IDE.

---

## AGY Swarm Discipline / Swarm 协同规范

When delegating from an Antigravity Swarm:
- **Workspace isolation for writes; `--mode readonly` for reviews**: Any Swarm Worker delegating **mutating** work to `agy2codex` must run in its own `workspace: "share"` (or `"branch"`), or pass `--worktree` to `agy2codex start`. Pure read-only reviewers/auditors can run concurrently on the main checkout using `--mode readonly` with zero `--worktree` overhead.
- **Mandatory `repeatedFileEdits` pass-through & no fresh-worker bypass**: Workers seeing non-null `repeatedFileEdits` must include it verbatim in their report to the Coordinator, and must never bypass the 2-round circuit breaker by spawning a fresh worker on the same file.
- **Max delegation depth = 2**: Allow `Coordinator -> Codex` or `Coordinator -> Swarm Worker -> Codex`. Do not chain deeper (`Worker -> Sub-worker -> Codex`).
- **No pass-through relays**: The agent invoking `agy2codex` must author the spec, triage `need_parent_input`, and verify `git diff` + tests itself.

---

## Testing / 运行测试

```bash
python3 -m unittest discover -s tests -v
```

---

## Repository Layout

```text
agy2codex/
├── bin/
│   └── agy2codex                   # Symlink-safe executable CLI entrypoint
├── src/
│   ├── agy2codex.py                # Core CLI & detached supervisor (stdlib-only)
│   ├── agy2codex_common.py         # Protocol, schema and typed records
│   ├── agy2codex_workspace.py      # Checkout occupancy and stop evidence
│   ├── agy2codex_receipts.py       # Request replay
│   ├── agy2codex_context.py        # Read views and frozen handoff bundles
│   ├── app_server_backend.py       # app-server JSON-RPC backend and control IPC
│   └── result.schema.json          # 4-status Chain-of-Command output schema
├── skills/
│   └── codex-worker/
│       └── SKILL.md                # Antigravity skill definition
├── tests/
│   ├── test_agy2codex.py           # CLI, lifecycle, fencing & integration test suite
│   ├── test_app_server_backend.py  # Transport and receipt tests
│   └── test_{common,workspace_safety,context_handoff}.py
├── install.sh                      # Idempotent macOS/Linux installer
├── DESIGN.md                       # Architecture, backends, state machine, locking & manifest v1
├── README.md                       # Bilingual user documentation
└── LICENSE                         # Apache-2.0
```

## License

Apache License 2.0 — see [LICENSE](LICENSE).
