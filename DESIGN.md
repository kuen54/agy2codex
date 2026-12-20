# agy2codex Architecture & Design

`agy2codex` bridges two complementary strengths: **Google Antigravity (`agy` + Neon)** excels as a daily primary agent (1M context, communication, long-horizon planning, creativity, plus peer-to-peer **Swarm**, code-defined **Dynamic Workflow**, and cross-model review gates), while **OpenAI Codex CLI (`gpt-6.3-astra`)** delivers tighter, more rigorous code implementation but only exposes hierarchical single-ecosystem `spawn_agent` trees rather than open multi-agent orchestration.

`agy2codex` is a zero-dependency Python 3.9+ delegation harness and Antigravity Skill that lets `agy` (including Swarm workers and workflows) dispatch, observe, steer, resume, and safely hand over Codex coding runs over both the `exec` CLI backend and the `codex app-server` v2 JSON-RPC 2.0 backend.

---

## 1. High-Level Architecture

```text
┌──────────────────────────────┐
│  Parent Antigravity (agy)    │  Reads skills/codex-worker/SKILL.md
└──────────────┬───────────────┘
               │ agy2codex start / wait / watch / steer / resume / cancel / takeover
               ▼
┌──────────────────────────────┐
│  bin/agy2codex -> agy2codex  │  Resolves backend/model/effort/tier, acquires fenced
│  (short-lived CLI client)    │  repo lock (or managed worktree), spawns supervisor
└──────┬───────────────────┬───┘
       │ start_new_session │  private 0600 AF_UNIX control socket (app-server: steer/interrupt/ping)
       ▼                   ▼
┌──────────────────────────────┐       atomic JSON writes (flock + fsync + os.replace)
│  Detached Supervisor         ├────────────────────────► ~/.gemini/antigravity-cli/
│  (agy2codex.py _supervise)   │                            delegations/<jobId>.json
└──────┬───────────────────┬───┘                            delegations/locks/<hash>.lock
       │ scrubbed env      │ scrubbed env                   delegations/worktrees/<jobId>/
       ▼ (exec backend)    ▼ (app-server v2 backend)        delegations/jobs/<jobId>/...
┌────────────────────┐  ┌────────────────────────────────┐
│ codex exec         │  │ codex app-server               │  JSON-RPC 2.0 (stdio:// or unix://)
│ [--worktree]       │  │ thread/start|resume            │  turn/start|steer|interrupt
│ --json -o ...      │  │ NotificationNormalizer         │  -> events.jsonl + stream.jsonl
└────────────────────┘  └────────────────────────────────┘
               ▲
               │ read-only polling / discovery
┌──────────────┴───────────────┐
│  AGYMonitor (or any monitor) │  Reads Delegation Manifest v1 (schemaVersion: 1)
└──────────────────────────────┘
```

### Canonical Cross-Surface Store

All standard Antigravity surfaces (`~/.gemini/antigravity`, `~/.gemini/antigravity-cli`, etc.) canonicalize to a single store:

```text
~/.gemini/antigravity-cli/delegations/
├── <jobId>.json                      # Delegation Manifest v1 (atomic snapshot)
├── locks/
│   ├── job-<jobId>.flock             # Per-job flock serializing manifest RMW updates (kept outside jobs/<jobId>/ so cleanup never deletes a live job's mutex)
│   ├── <sha256(repoRoot)[:16]>.lock
│   └── <sha256(repoRoot)[:16]>.lock.flock
├── worktrees/
│   └── <jobId>/                      # Managed detached Git worktree (app-server --worktree)
└── jobs/
    └── <jobId>/
        ├── result.schema.json        # Copy of 4-status JSON schema passed to Codex
        ├── supervisor.log            # Detached supervisor stderr
        ├── control-<runId>.sock      # Unique per-round 0600 AF_UNIX IPC socket (app-server, <= 96B; else /tmp fallback)
        ├── events.jsonl              # Cumulative exec-compatible JSONL event log across rounds
        ├── stream.jsonl              # Timestamped live event stream (deltas/plan/diff/usage/steer)
        ├── result.json               # Latest validated round result
        └── round-<N>-{prompt.md,cmd.json,events.jsonl,stderr.log,timings.json,result.json}
```

Override the store location with `AGY2CODEX_DIR` (legacy fallback: `DELEGATE_CODEX_DIR`). Custom `ANTIGRAVITY_APP_DATA_DIR` paths outside `~/.gemini/antigravity*` remain isolated at `<appDataDir>/delegations`.

---

## 2. Dual-Backend Execution (`exec` & `app-server` v2)

### Backend Selection & Inheritance
- **`--backend app-server|exec`** on `start` (default resolved via `AGY2CODEX_BACKEND`, fallback `"app-server"`).
- **`app-server`-only flags**: `--app-server-url`, `--disable-plugin`, and `--clear-disabled-plugins` are rejected under `--backend exec`, and blank/whitespace plugin IDs are rejected.
- **`resume`** automatically inherits `manifest["backend"]` (defaulting to `"exec"` for legacy manifests), `mode` (`"yolo"`, `"workspace"`, or `"readonly"`), plus `appServerUrl` and `disabledPluginIds` unless explicitly overridden (pass `--clear-disabled-plugins` under `app-server` to forward `disabledPluginIds: []` and clear inherited values).
- **`models [--json]`** reports `defaultBackend`, `supportedBackends` (`["exec", "app-server"]`), `defaultEffortOverride`, `defaultEffortSource`, and `codexConfigEffort` alongside model/tier metadata.

### `exec` Backend (Fallback)
- Runs `codex exec` / `codex exec resume` without `--ephemeral` using `--json`, `--output-schema`, and `-o <round-N-result.json>`.
- Permission mode mapping: `--mode yolo` (default) passes `--dangerously-bypass-approvals-and-sandbox`; `--mode workspace` passes `-c approval_policy="never" --sandbox workspace-write`; `--mode readonly` passes `-c approval_policy="never" --sandbox read-only` on `start` (and `-c approval_policy="never" -c sandbox_mode="read-only"` on `exec resume`), skips the repo single-writer lock, and is preserved across `resume`.
- Quality-first execution footers (`PROTOCOL_EXECUTION_DISCIPLINE`) are appended to both `start` and `resume` prompts to prioritize thorough context reading and edge-case verification while keeping lossless tool latency (`yield_time_ms` `60000`–`120000` instead of tight `poll()` loops, and not spinning on broken throwaway `/tmp` scripts).
- `AGY2CODEX_DEFAULT_EFFORT` (legacy fallback `DELEGATE_CODEX_DEFAULT_EFFORT`) overrides the default reasoning effort (`low|medium|high|xhigh|max|ultra|config|inherit`); when unset, inherits `~/.codex/config.toml`.

### `app-server` v2 Backend (Default, `src/app_server_backend.py`)
- **Transport**: Newline-delimited JSON-RPC 2.0 over either:
  - `stdio://` (default): spawns `[codex_bin, "app-server", "--listen", "stdio://"]` with scrubbed environment variables per round (`manifest.appServerUrl` remains `null`).
  - `unix:///path/to/socket` (`--app-server-url`, `app-server`-only): connects to an existing shared `codex app-server` daemon and records the custom URL in `manifest.appServerUrl`.
- **Lifecycle**:
  1. `initialize` (`clientInfo: {name: "agy2codex", version: "2.0.0"}`, `capabilities: {experimentalApi: true}`) + `initialized` notification.
  2. `thread/start` (round 1, `ephemeral: false`) or `thread/resume` (round 2+, reusing `childThreadId`), forwarding `developerInstructions` (`PROTOCOL_DEVELOPER_INSTRUCTIONS`) to anchor role boundaries, output quality first (thorough reading & edge-case verification over rushing), and lossless tool latency (`yield_time_ms` `60000`–`120000`, avoiding broken `/tmp` spin loops) at developer priority. On `thread/resume`, transient thread-store active-writer conflicts (`-32600: ... already has an active writer`) are retried with short bounded backoff (~4.2s total, aborting immediately on external stop) and report an actionable diagnostic if another Codex process still holds the writer lock.
  3. `turn/start` passing `input` (text + `localImage` items), `cwd`, `model`, `effort`, `serviceTier`, `approvalPolicy`, `sandboxPolicy`, `outputSchema` (`src/result.schema.json`), and optional `disabledPluginIds` (from repeatable `--disable-plugin <pluginId>`, or explicit `[]` via `--clear-disabled-plugins`; both `app-server`-only, blank/whitespace IDs rejected). Permission modes map cleanly via `map_mode_to_policies`: `--mode yolo` (`danger-full-access` + `approvalPolicy="never"`), `--mode workspace` (`workspace-write` + `approvalPolicy="never"`), and `--mode readonly` (`sandbox: "read-only"` on `thread/start` & `thread/resume`, `sandboxPolicy: {"type": "readOnly"}` on `turn/start`, and `approvalPolicy="never"`, skipping the repo single-writer lock and preserved across `resume`). Forwarding `disabledPluginIds` persists the disabled-plugin preference on the thread, **but per Codex `app-server` v2 schema (`ThreadResumeResponse`), the server may not currently filter all plugin capabilities based on this list alone — treat it as a persisted preference rather than a guaranteed hard capability isolation boundary**.
- **Non-blocking ServerRequest Handler**: Automatically answers bidirectional server requests so headless turns never deadlock:
  - `item/commandExecution/requestApproval` / `item/fileChange/requestApproval` (and legacy `execCommandApproval` / `applyPatchApproval`): only `--mode yolo` auto-approves (`accept`); `--mode workspace` and `--mode readonly` **decline** escalated command and file-change approvals.
  - `item/permissions/requestApproval`: only `--mode yolo` grants requested permissions (`"turn"` scope); `--mode workspace` and `--mode readonly` **decline** escalated permission requests (returning empty permissions).
  - `item/tool/requestUserInput` (returns a structured instruction telling Codex to finish with `status: "need_parent_input"` and `question_for_parent`).
  - `mcpServer/elicitation/request` (`{"action": "decline"}`) and `item/tool/call` (`success: false`); unknown methods return JSON-RPC `-32601`.
- **Dual-Stream `NotificationNormalizer`**:
  - Emits `codex exec --json`-compatible events to `round-<N>-events.jsonl` and `events.jsonl`.
  - Emits rich timestamped events (`agent_message.delta`, `command.output_delta`, `file_change.output_delta`, `reasoning.delta`, `plan.delta`, `item.started`, `item.completed`, `turn.plan.updated`, `turn.diff.updated`, `token_usage.updated`, `steer`, `interrupt`, `turn.completed`) to `stream.jsonl`.
  - Consumed in real time by **`agy2codex watch <jobId> [--timeout <sec>] [--poll-interval <sec>] [--raw]`** (tails `stream.jsonl`, falling back to `events.jsonl`, and exits with `EXIT_CODE_BY_STATE[final_state]` or `124` on timeout).
- **Private Per-Round Job Control IPC (`0600` AF_UNIX)**:
  - Each active `app-server` round binds a unique private `0600` Unix socket at `<jobDir>/control-<runId>.sock` when the UTF-8 path length is `<= 96` bytes, or falls back to a `<= 96`-byte socket path under `/tmp` to respect macOS's 104-byte `sockaddr_un.sun_path` limit. Only the owning round's socket is unlinked on round exit or crash recovery.
  - Supports `ping`, `steer` (invoked by **`agy2codex steer <jobId> (--message ... | --message-file ... | --spec ...) [--image ...]`**, forwarding to `turn/steer`), and `interrupt` (invoked by `cancel` / `takeover`, forwarding to `turn/interrupt`). IPC requests carry and verify `runId` and `expectedTurnId` so late control commands can never target a subsequent round.

---

## 3. State Machine & Strict Finalization

Every delegation job transitions through a well-defined finite state machine:

```text
                       ┌──────────────────────────┐
                       │         starting         │
                       └─────────────┬────────────┘
                                     │ supervisor spawns codex / starts turn
                                     ▼
                       ┌──────────────────────────┐
                ┌──────┤   running (phase: ...)   ├──────┐
                │      └────┬───────┬────────┬────┘      │
                │           │       │        │           │
     takeover   │    done   │ need_ │blocked/│  cancel   │
    (external)  │           │parent_│ failed │(external) │
                ▼           ▼ input ▼        ▼           ▼
       ┌──────────────┐  ┌────┐  ┌────┐  ┌────────┐  ┌─────────┐
       │human_takeover│  │done│  │need│  │blocked/│  │cancelled│
       └──────┬───────┘  └──┬─┘  │_inp│  │ failed │  └─────────┘
              │             │    └──┬─┘  └────────┘
              │ --force     │       │
              │ only        └───────┴──► agy2codex resume ──► starting (round + 1)
              ▼
         (resumable only after explicit human handback)
```

- **Active states**: `starting`, `running`
- **Terminal states**: `done`, `need_parent_input`, `blocked`, `failed`, `human_takeover`, `cancelled`
- **Protected external states**: `human_takeover`, `cancelled` — once written to disk, the detached supervisor MUST NEVER overwrite them when Codex exits with an interrupt, signal, or non-zero exit code.
- **Strict Finalization for Local Execution Results (`phase: "finalizing"`)**:
  - When `turn.completed` arrives on `exec` (or while an `app-server` turn completes and closes out), the supervisor keeps `state: "running"` and sets additive `phase: "finalizing"` while draining stdout/events and waiting for clean process exit.
  - For **local execution results** (`done`, `need_parent_input`, `blocked`, `failed`), a terminal state is **NEVER** published before process exit. Only after the child exits cleanly (and `runId` fence + `PROTECTED_EXTERNAL_STATES` pass under `locks/job-<jobId>.flock`) does the supervisor validate the payload strictly against `src/result.schema.json`, atomically write `result.json`, commit the terminal `state` with `phase: null` / `activeTurnId: null` / `controlSocketPath: null`, record `timings`, and release the fenced repo lock.
  - This eliminates premature lock reclamation, concurrent double-resume on the same rollout, `cleanup` races, and `git diff` reads while Codex is still exiting.
- **External Stop Semantics (`cancel` / `takeover`)**:
  - Unlike local execution results, **external stop commands (`cancel` / `takeover`)** intentionally write the protected terminal state (`cancelled` / `human_takeover`) immediately under `locks/job-<jobId>.flock` to fence against races before signaling the worker. They then stop the worker and verify `childStopped` before releasing the repo lock or launching `takeover --exec`; if stop is unconfirmed, the repo lock is kept and verification is required on retry.
- **Liveness reconciliation**: `status`, `list`, `wait`, `watch`, and `resume` check `supervisorPid` and `childPid` liveness (allowing a brief startup grace window keyed off `lastEventAt` so Round 2+ resumes are never prematurely marked crashed). Dead active jobs are reconciled to `failed` and their repo lock is released.

### `agy2codex wait` / `watch` Exit Codes & Ergonomics

| Exit Code | Meaning |
| --- | --- |
| `0` | Normal control-flow handoff: `done`, `need_parent_input`, or `human_takeover` |
| `1` | `failed` (process crash, signal, transport error, missing/invalid result, or Codex reported `failed`) |
| `2` | `blocked` (external blocker reported by Codex) |
| `3` | `cancelled` |
| `124` | Wait/watch timeout reached while job is still active (the job keeps running; re-run `wait` or `watch`) |

- `wait`'s `result` field distinguishes **committed structured `status: "failed"` results** from **uncommitted execution failures** and external stops: when Codex exits cleanly and commits a schema-valid `{"status": "failed", ...}` payload matching `committedResultRunId == runId`, `wait` returns that structured `result` object (with exit code `1`); for uncommitted execution failures (process crash, non-zero exit, `turn.failed`, or missing/invalid/unmatched result) and external stops (`cancelled`, `human_takeover`), `wait` returns `result: null` and never leaks a rejected or stale `done` payload.
- `wait --heartbeat <seconds>` (default `0` = disabled) writes compact single-line progress status (`job`, `state`, `phase`, `round`, `elapsed`, `lastTool`) to **`stderr` only**, preserving `stdout` as a strict single JSON object.
- **Cross-job `repeatedFileEdits` telemetry & `stderr` notice**: `wait` and `status` compute factual `repeatedFileEdits` across recent modifying jobs sharing the same `rootConversationId` and canonical `repoCommonDir` (automatically spanning worktrees and skipping 0-file read-only jobs). The default threshold is `DEFAULT_REPEATED_FILE_EDITS_THRESHOLD = 3` (overridable via `AGY2CODEX_REPEATED_FILE_EDITS_THRESHOLD`, legacy fallback `DELEGATE_CODEX_REPEATED_FILE_EDITS_THRESHOLD`; `<= 0` disables). When `wait` returns a non-null `repeatedFileEdits`, it also emits a concise single-line neutral notice to **`stderr` only** (e.g., `[agy2codex] repeatedFileEdits: <N> file(s) modified across >=<threshold> recent jobs (top: <path> recent=<r> consecutive=<c>)`), keeping `stdout` a single pure JSON object.
- `resume --spec <path>` is an alias for `--message-file <path>` (mutually exclusive with `--message-file` -> exit code `2`; either can be combined with inline `--message`).

---

## 4. Locking, Fencing & Worktree Safety

### Per-Job Manifest Lock (`locks/job-<jobId>.flock`) & `runId` Fencing
All manifest mutations go through `update_manifest_locked()`:
1. Acquire `LOCK_EX` via `fcntl.flock` on `locks/job-<jobId>.flock` (kept outside `jobs/<jobId>/` so `cleanup` never deletes a live job's mutex).
2. Read the latest manifest JSON from disk.
3. Verify the per-round fencing token (`jobId + round + runId`, formatted `r<round>-<hex10>`) and `PROTECTED_EXTERNAL_STATES` so a stale supervisor from an older round can never overwrite a newer round's manifest, publish results, or release a newer round's repo lock.
4. Write to a temp file in the same directory, `fsync()`, and atomically `os.replace()` into `<jobId>.json`.

Concurrent double-resume (including on `--worktree` jobs) is blocked atomically inside `_prep_resume` under `locks/job-<jobId>.flock`.

### Repo-Scoped Single-Writer Lock (`locks/<hash>.lock`) & Lock-Free `--mode readonly`
- Keyed by `sha256(os.path.realpath(repoRoot))[:16]`, serialized by `<hash>.lock.flock`.
- Prevents two mutating non-worktree Codex jobs (`--mode yolo` / `--mode workspace`) from modifying the same Git working tree concurrently (`error: "repo_locked"`, exit code `2`, naming `blockingJobId`).
- **Lock-free `--mode readonly`**: Jobs started with `--mode readonly` skip the repo single-writer lock across `start`, `resume`, `finalize`, `cancel`, `takeover`, and liveness reconciliation on both `exec` and `app-server`. Multiple concurrent read-only reviews/audits share the main checkout with **zero `--worktree` overhead** and zero write-lock contention, and a `readonly` job never touches or releases another writer's repo lock.
- Stale-lock recovery: if the recorded holder manifest is terminal or all recorded PIDs (`supervisorPid`, `childPid`, `ownerPid`) are dead, a new job cleanly reclaims the lock and records `recoveredStaleFrom`.
- Fenced PID updates and release: a round can only update or release a lock matching its `(jobId, round, runId)`.

### Worktree Isolation (`--worktree`) & Targeted `cleanup`
- **`exec --worktree`**: Skips the main repo lock, passes `--worktree` to `codex exec`, discovers the created worktree path from Codex's rollout JSONL (`session_meta.payload.cwd`, throttled to avoid full-tree scans), and updates `manifest.workDir` while preserving `manifest.repoRoot`.
- **`app-server --worktree`**: Skips the main repo lock, creates a managed detached Git worktree via `git worktree add --detach` under `<delegations_dir>/worktrees/<jobId>`, and sets `workDir = <worktreePath>`, `isWorktree = true`, `managedWorktree = true`. The worktree is **preserved on `done`** so parent AGY can inspect `git diff` and verify/merge `manifest.workDir`.
- **Safe & targeted `agy2codex cleanup`**:
  - **Default (`agy2codex cleanup [--max-age-hours 24] [--dry-run]`)**: Remains 100% backwards-compatible and **non-forceful** — dirty worktrees containing uncommitted or untracked files, as well as detached-HEAD worktrees with unreferenced commits (not reachable from any branch or tag), are preserved along with their manifests so unique edits and commits are never lost.
  - **`--job <jobId>`** (repeatable, validated via `validate_job_id`): Targets specific finished job(s) immediately, **bypassing `--max-age-hours`**; missing IDs are reported in `notFoundJobs`.
  - **`--worktree-only`**: Deletes ONLY the managed worktree(s) while keeping the job manifest, `jobs/<jobId>/` logs/results, and `repeatedFileEdits` history intact, and stamps additive `worktreeCleanedAt` ISO timestamp on the manifest (skipped under `--dry-run`). Without `--force-worktree`, targeted removal unregisters only the removed worktree cleanly and does **not** run repo-wide `git worktree prune`, keeping preserved sibling worktree refs (e.g., missing-dir detached commits) intact.
  - **`--force-worktree`**: Explicit opt-in to delete dirty, locked, or detached-unreferenced managed worktrees (e.g., after parent audit/merge/verification, including untracked build caches) via `git worktree remove --force --force` with strictly bounded fallback removal, and runs repo-wide `git worktree prune` on affected parent repo(s) (resolving the parent Git common dir via `repoRoot` → `repoCommonDir` → `<workDir>/.git` `gitdir:`/`commondir` when an outer checkout was already deleted, or falling back safely when the parent `.git` repo no longer exists). During full cleanup (without `--job`), `--force-worktree` also removes orphan directories under `<delegations_dir>/worktrees/` that have no manifest and are not active (`--dry-run` reports `orphanWorktrees` read-only; `cmd_start` holds `locks/job-<jobId>.flock` across `create_managed_worktree` through initial manifest creation so orphan sweeps serialize cleanly against starting jobs). Additive `cleanup` JSON fields: `worktreeOnly`, `forceWorktree`, `targetJobs`, `notFoundJobs`, `orphanWorktrees`.
  - **Active-job safety invariant**: `cleanup` **NEVER** deletes or force-removes symlinks or a worktree for an active (`starting`/`running`), live-PID, or remote-unconfirmed-stop job, even when `--job` and/or `--force-worktree` are specified.

---

## 5. Race-Safe `human_takeover` & `cancel` Protocol

`agy2codex takeover <jobId> [--exec]` (and `agy2codex cancel <jobId>`) execute in a strict three-step order to eliminate the kill-before-mark race (where a supervisor observes `SIGINT` / exit `130` and marks `failed`, waking a parent retry loop):

1. **Atomic Mark First**: Under `locks/job-<jobId>.flock`, immediately write the protected state `state = "human_takeover"` (or `"cancelled"`), `endedAt = now`, `errorSummary = None` to fence against races, and capture the latest `childPid` / `supervisorPid` / `controlSocketPath` snapshot.
2. **Graceful Interrupt & Signal Escalation**:
   - On `app-server` with an active `controlSocketPath`: send `{"cmd": "interrupt", "runId": ..., "expectedTurnId": ...}` (`turn/interrupt`) over the round's private `0600` control socket first and wait briefly (~2s) for clean exit.
   - Fall back to `SIGINT` (2.0s) → `SIGTERM` (1.0s) → `SIGKILL` (0.5s) if `childPid` is still alive, and wait briefly for the supervisor to observe `PROTECTED_EXTERNAL_STATES` and exit cleanly.
   - **Strict `childStopped` enforcement**: if stop cannot be confirmed (child is still alive after escalation, process identity is unconfirmed, or remote daemon turn stop is unconfirmed), the repo lock is retained, the command returns non-zero (`child_still_alive` / unconfirmed stop), `takeover --exec` refuses to `os.execvpe`, and retries must re-verify stop before releasing the lock or launching interactive takeover.
3. **Lock Release & Interactive Handoff**: Once `childStopped` is confirmed, release the repo lock, sync `workDir`, and (for `takeover`) either emit JSON with `takeoverCommand` or (`--exec`) `os.execvpe` directly into `codex resume --all --include-non-interactive <childThreadId>` inside `workDir` with scrubbed environment variables. Interactive takeover is identical across both `exec` and `app-server` backends.

Attempting `agy2codex resume <jobId>` while `state == "human_takeover"` fails fast with `error: "human_takeover_active"` (exit code `2`) unless `--force` is explicitly provided after human handback.

---

## 6. Security & Environment Hygiene

- **Child environment scrubbing**: Before spawning `codex` (either `exec` or `app-server`, or `--exec` takeover), the harness strips `ANTIGRAVITY_CSRF_TOKEN`, `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_AGENT`, `ANTIGRAVITY_CONVERSATION_ID`, `ANTIGRAVITY_ROOT_CONVERSATION_ID`, and `ANTIGRAVITY_SOURCE_METADATA`.
- **Private IPC permissions & round verification**: `JobControlServer` binds a unique per-round socket (`control-<runId>.sock`, or a `<= 96`-byte `/tmp` fallback) with `0600` permissions, verifies `runId` + `expectedTurnId` on IPC requests, and unlinks only the current round's socket on teardown.
- **Input validation**:
  - `jobId` is strictly validated (`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`, forbidding `..`, `/`, `\`) to prevent path traversal.
  - `baseCommit` is strictly validated as hex (`^[0-9a-fA-F]{7,64}$`) and git diffs use `--` separators to prevent flag injection.
  - Backend names, model slugs, reasoning efforts, service tiers, `app-server`-only flags (`--app-server-url`, `--disable-plugin`, `--clear-disabled-plugins` rejected under `--backend exec`), and non-blank plugin IDs are validated before process spawn.
  - Final result payloads are strictly validated against `src/result.schema.json` (all required keys, nullable types, string arrays, verification item keys/types, no extra properties).

---

## 7. Delegation Manifest v1 Schema

Every file at `~/.gemini/antigravity-cli/delegations/<jobId>.json` follows **Delegation Manifest v1**. `schemaVersion: 1` and the `state` enum remain **100% backwards-compatible** with AGYMonitor and any Delegation Manifest v1 consumer; all new fields below are strictly additive and optional.

```json
{
  "schemaVersion": 1,
  "harness": "agy2codex",
  "backend": "app-server",
  "appServerUrl": null,
  "jobId": "cdx-20261215-035927-a1b2c3",
  "parentConversationId": "4b2b7ccc-d4a0-4151-b3b9-c7c3a22669d3",
  "rootConversationId": "4b2b7ccc-d4a0-4151-b3b9-c7c3a22669d3",
  "parentAppDataDir": "/path/to/.gemini/antigravity-cli",
  "parentSource": "antigravity",
  "childSource": "codex",
  "childThreadId": "01999999-0000-7000-8000-000000000001",
  "activeTurnId": "turn-01999999-0001",
  "childPid": 12345,
  "supervisorPid": 12340,
  "controlSocketPath": "/path/to/.gemini/antigravity-cli/delegations/jobs/cdx-20261215-035927-a1b2c3/control-r1-9f8e7d6c5b.sock",
  "repoRoot": "/abs/path/to/repo",
  "repoCommonDir": "/abs/path/to/repo/.git",
  "workDir": "/path/to/.gemini/antigravity-cli/delegations/worktrees/cdx-20261215-035927-a1b2c3",
  "isWorktree": true,
  "managedWorktree": true,
  "worktreeCleanedAt": null,
  "baseCommit": "0123456789abcdef...",
  "changedFiles": ["src/settings.tsx"],
  "title": "Implement settings modal",
  "model": "gpt-6.3-astra",
  "effort": "high",
  "serviceTier": "default",
  "explicitModel": "gpt-6.3-astra",
  "explicitEffort": null,
  "explicitServiceTier": "default",
  "disabledPluginIds": ["github@openai-curated"],
  "mode": "yolo",
  "round": 1,
  "runId": "r1-9f8e7d6c5b",
  "maxRounds": 3,
  "state": "running",
  "phase": "executing_command",
  "lastTool": "cmd: pytest -q",
  "lastEventAt": "2026-12-15T04:00:12.345Z",
  "startedAt": "2026-12-15T03:59:27.123Z",
  "endedAt": null,
  "timings": {
    "spawnedAt": "2026-12-15T03:59:27.200Z",
    "initializedAt": "2026-12-15T03:59:27.450Z",
    "threadReadyAt": "2026-12-15T03:59:27.600Z",
    "turnStartedAt": "2026-12-15T03:59:27.710Z",
    "firstEventAt": "2026-12-15T03:59:28.050Z",
    "turnCompletedAt": null,
    "processExitedAt": null,
    "finalizedAt": null
  },
  "errorSummary": null,
  "takeoverCommand": "codex resume --all --include-non-interactive 01999999-0000-7000-8000-000000000001",
  "jobDir": "/path/to/.gemini/antigravity-cli/delegations/jobs/cdx-20261215-035927-a1b2c3",
  "resultPath": "/path/to/.gemini/antigravity-cli/delegations/jobs/cdx-20261215-035927-a1b2c3/round-1-result.json"
}
```

### Key & Additive Optional Fields for External Monitors (e.g., AGYMonitor)

- **Core v1 fields (unchanged)**:
  - `schemaVersion`: Always `1`.
  - `harness`: Identifies `"agy2codex"` so monitors that support lock-aware takeover can safely construct `agy2codex takeover <jobId> && codex resume --all --include-non-interactive <childThreadId>` (while falling back to plain `codex resume` for unknown/absent harnesses).
  - `parentConversationId` / `rootConversationId`: Links the delegated Codex thread into the parent Antigravity conversation tree.
  - `state` / `lastTool` / `lastEventAt` / `round`: Powers live status badges, activity subtitles, and urgency bubbling.
  - `workDir` vs `repoRoot`: Distinguishes isolated `--worktree` checkouts from the main repository root.
- **Additive optional v1 fields**:
  - `backend` & `appServerUrl`: `backend` is `"app-server"` (default) or `"exec"`. `appServerUrl` is `null` for the default `stdio://` transport and is only populated when a custom endpoint (e.g., `unix:///path/to/socket`) is explicitly configured via `--app-server-url` (`app-server`-only).
  - `mode`: Permission mode (`"yolo"`, `"workspace"`, or `"readonly"`), persisted across `resume` rounds (`"readonly"` uses read-only sandboxing and skips the repo single-writer lock on both backends).
  - `activeTurnId`: Active v2 turn ID while an `app-server` turn is running (`null` when idle or terminal); used for `turn/steer` and `turn/interrupt`.
  - `phase`: Live execution phase (e.g., `"thinking"`, `"executing_command"`, `"editing_files"`, `"responding"`, or `"finalizing"` when the answer is received and the supervisor is draining/closing; cleared to `null` once terminal). For local execution results (`done` / `need_parent_input` / `blocked` / `failed`), terminal `state` is never published before process exit; external stop commands (`cancel` / `takeover`) write `cancelled` / `human_takeover` immediately to fence against races and verify `childStopped` before releasing the repo lock or launching `takeover --exec`.
  - `runId`: Per-round fencing token (`r<round>-<hex10>`) preventing stale rounds from mutating newer manifests or locks.
  - `timings`: Per-round phase timestamps (`spawnedAt`, `firstEventAt`, `turnCompletedAt`, `stdoutEofAt` / `processExitedAt`, `finalizedAt`, plus `initializedAt` / `threadReadyAt` / `turnStartedAt` on `app-server`), also persisted in `round-<N>-timings.json`.
  - `disabledPluginIds`: Persisted disabled-plugin preference list forwarded on `app-server` (`turn/start.disabledPluginIds`, or `[]` via `--clear-disabled-plugins`; both flags are `app-server`-only and reject blank/whitespace IDs). Per Codex `app-server` v2 schema (`ThreadResumeResponse`), the server may not currently filter all plugin capabilities based on this list alone — treat it as a persisted preference rather than a guaranteed hard capability isolation boundary.
  - `controlSocketPath`: Unique per-round path (`control-<runId>.sock`, or macOS `<=96`-byte `/tmp` fallback) to the active `app-server` round's private `0600` control socket (IPC verifies `runId` + `expectedTurnId`; cleared to `null` on completion).
  - `managedWorktree` & `worktreeCleanedAt`: `managedWorktree` is `true` when `agy2codex` created a detached worktree under `<delegations_dir>/worktrees/<jobId>` (removed non-forcefully on default `cleanup` when expired, or immediately via `cleanup --job <jobId> --worktree-only --force-worktree` after merge/verification). `worktreeCleanedAt` records the ISO timestamp when `--worktree-only` removed the managed worktree while preserving the manifest, logs, and `repeatedFileEdits` history (`null`/absent before cleanup).
  - `repoCommonDir` & `changedFiles`: Canonical shared Git common dir across worktrees (`repoCommonDir`) and recorded modified file list (`changedFiles`), powering cross-job/cross-worktree `repeatedFileEdits` telemetry.
