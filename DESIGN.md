# agy2codex Architecture & Design

`agy2codex` bridges two complementary strengths: **Google Antigravity (`agy` + Neon)** excels as a daily primary agent (1M context, communication, long-horizon planning, creativity, plus peer-to-peer **Swarm**, code-defined **Dynamic Workflow**, and cross-model review gates), while **OpenAI Codex CLI (`gpt-6.3-astra`)** delivers tighter, more rigorous code implementation but only exposes hierarchical single-ecosystem `spawn_agent` trees rather than open multi-agent orchestration.

`agy2codex` is a zero-dependency Python 3.9+ delegation harness and Antigravity Skill that lets `agy` (including Swarm workers and workflows) dispatch, resume, observe, and safely hand over Codex coding runs.

---

## 1. High-Level Architecture

```text
┌──────────────────────────────┐
│  Parent Antigravity (agy)    │  Reads skills/codex-worker/SKILL.md
└──────────────┬───────────────┘
               │ agy2codex start / wait / resume / cancel / takeover
               ▼
┌──────────────────────────────┐
│  bin/agy2codex -> agy2codex  │  Resolves model/effort/tier, acquires repo lock,
│  (short-lived CLI client)    │  writes round spec & manifest, spawns supervisor
└──────────────┬───────────────┘
               │ start_new_session=True (detached)
               ▼
┌──────────────────────────────┐       atomic JSON writes (flock + fsync + os.replace)
│  Detached Supervisor         ├────────────────────────► ~/.gemini/antigravity-cli/
│  (agy2codex.py _supervise)   │                            delegations/<jobId>.json
└──────────────┬───────────────┘                            delegations/locks/<hash>.lock
               │ scrubbed env (no ANTIGRAVITY_CSRF_TOKEN)   delegations/jobs/<jobId>/...
               ▼
┌──────────────────────────────┐
│  OpenAI Codex CLI            │  codex exec [--worktree] --json --output-schema ... -o ...
│  (persisted rollout thread)  │  codex exec resume ... <threadId> -
└──────────────────────────────┘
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
├── <jobId>.json                  # Delegation Manifest v1 (atomic snapshot)
├── locks/
│   ├── <sha256(repoRoot)[:16]>.lock
│   └── <sha256(repoRoot)[:16]>.lock.flock
└── jobs/
    └── <jobId>/
        ├── manifest.lock         # Per-job flock serializing manifest RMW updates
        ├── result.schema.json    # Copy of 4-status JSON schema passed to Codex
        ├── supervisor.log        # Detached supervisor stderr
        ├── events.jsonl          # Cumulative JSONL event log across rounds
        ├── result.json           # Latest validated round result
        └── round-<N>-{prompt.md,cmd.json,events.jsonl,stderr.log,result.json}
```

Override the store location with `AGY2CODEX_DIR` (legacy fallback: `DELEGATE_CODEX_DIR`). Custom `ANTIGRAVITY_APP_DATA_DIR` paths outside `~/.gemini/antigravity*` remain isolated at `<appDataDir>/delegations`.

---

## 2. State Machine

Every delegation job transitions through a well-defined finite state machine:

```text
                       ┌──────────────────────────┐
                       │         starting         │
                       └─────────────┬────────────┘
                                     │ supervisor spawns codex
                                     ▼
                       ┌──────────────────────────┐
                ┌──────┤         running          ├──────┐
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
- **Protected external states**: `human_takeover`, `cancelled` — once written to disk, the detached supervisor MUST NEVER overwrite them when Codex exits with a signal or non-zero exit code.
- **Liveness reconciliation**: `status`, `list`, `wait`, and `resume` check `supervisorPid` and `childPid` liveness (allowing a brief startup grace window keyed off `lastEventAt` so Round 2+ resumes are never prematurely marked crashed). Dead active jobs are reconciled to `failed` and their repo lock is released.

### `agy2codex wait` Exit Codes

| Exit Code | Meaning |
| --- | --- |
| `0` | Normal control-flow handoff: `done`, `need_parent_input`, or `human_takeover` |
| `1` | `failed` (process crash, signal, missing/invalid result, or Codex reported `failed`) |
| `2` | `blocked` (external blocker reported by Codex) |
| `3` | `cancelled` |
| `124` | Wait timeout reached while job is still active |

---

## 3. Locking & Concurrency Safety

### Per-Job Manifest Lock (`manifest.lock`)

All manifest mutations go through `update_manifest_locked()`:
1. Acquire `LOCK_EX` via `fcntl.flock` on `jobs/<jobId>/manifest.lock`.
2. Read the latest manifest JSON from disk.
3. Apply a pure mutator function (checking `PROTECTED_EXTERNAL_STATES`).
4. Write to a temp file in the same directory, `fsync()`, and atomically `os.replace()` into `<jobId>.json`.

### Repo-Scoped Single-Writer Lock (`locks/<hash>.lock`)

- Keyed by `sha256(os.path.realpath(repoRoot))[:16]`, serialized by `<hash>.lock.flock`.
- Prevents two non-worktree Codex jobs from modifying the same Git working tree concurrently (`error: "repo_locked"`, exit code `2`, naming `blockingJobId`).
- Stale-lock recovery: if the recorded holder manifest is terminal or all recorded PIDs (`supervisorPid`, `childPid`, `ownerPid`) are dead, a new job cleanly reclaims the lock and records `recoveredStaleFrom`.
- Release ownership check: a job can only release a lock whose `jobId` matches its own.
- **Worktree bypass**: `--worktree` passes `--worktree` to `codex exec` and skips the main repo lock. The supervisor discovers the created worktree path from Codex's rollout JSONL (`session_meta.payload.cwd`, throttled to avoid full-tree scans on live stdout) and updates `manifest.workDir` while preserving `manifest.repoRoot`.

---

## 4. Race-Safe `human_takeover` Protocol

`agy2codex takeover <jobId> [--exec]` executes in a strict three-step order to eliminate the classic kill-before-mark race (where a supervisor sees `SIGINT` / exit `130` and marks `failed`, waking a parent retry loop):

1. **Atomic Mark First**: Under `manifest.lock`, set `state = "human_takeover"`, `endedAt = now`, `errorSummary = None`, and capture the latest `childPid` / `supervisorPid` snapshot.
2. **Graceful Signal Escalation**: Send `SIGINT` (2.0s) → `SIGTERM` (1.0s) → `SIGKILL` (0.5s) to `childPid`, wait briefly for the supervisor to observe `PROTECTED_EXTERNAL_STATES` and exit cleanly (or terminate if stuck).
3. **Lock Release & Interactive Handoff**: Release the repo lock, sync `workDir`, and either emit JSON with `takeoverCommand` or (`--exec`) `os.execvpe` directly into `codex resume --all --include-non-interactive <childThreadId>` inside `workDir` with scrubbed environment variables.

Attempting `agy2codex resume <jobId>` while `state == "human_takeover"` fails fast with `error: "human_takeover_active"` (exit code `2`) unless `--force` is explicitly provided after human handback.

---

## 5. Security & Environment Hygiene

- **Child environment scrubbing**: Before spawning `codex` (or `--exec` takeover), the harness strips `ANTIGRAVITY_CSRF_TOKEN`, `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_AGENT`, `ANTIGRAVITY_CONVERSATION_ID`, `ANTIGRAVITY_ROOT_CONVERSATION_ID`, and `ANTIGRAVITY_SOURCE_METADATA`.
- **Input validation**:
  - `jobId` is strictly validated (`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`, forbidding `..`, `/`, `\`) to prevent path traversal.
  - `baseCommit` is strictly validated as hex (`^[0-9a-fA-F]{7,64}$`) and git diffs use `--` separators to prevent flag injection.
  - Model slugs, reasoning efforts, and service tiers are validated against `~/.codex/models_cache.json` and known tier aliases before process spawn.

---

## 6. Delegation Manifest v1 Schema

Every file at `~/.gemini/antigravity-cli/delegations/<jobId>.json` follows **Delegation Manifest v1**:

```json
{
  "schemaVersion": 1,
  "harness": "agy2codex",
  "jobId": "cdx-20261215-035927-a1b2c3",
  "parentConversationId": "4b2b7ccc-d4a0-4151-b3b9-c7c3a22669d3",
  "rootConversationId": "4b2b7ccc-d4a0-4151-b3b9-c7c3a22669d3",
  "parentAppDataDir": "/path/to/.gemini/antigravity-cli",
  "parentSource": "antigravity",
  "childSource": "codex",
  "childThreadId": "01999999-0000-7000-8000-000000000001",
  "childPid": 12345,
  "supervisorPid": 12340,
  "repoRoot": "/abs/path/to/repo",
  "workDir": "/abs/path/to/repo-or-worktree",
  "isWorktree": false,
  "baseCommit": "0123456789abcdef...",
  "title": "Implement settings modal",
  "model": "gpt-6.3-astra",
  "effort": "high",
  "serviceTier": "default",
  "explicitModel": "gpt-6.3-astra",
  "explicitEffort": null,
  "explicitServiceTier": "default",
  "mode": "yolo",
  "round": 1,
  "maxRounds": 3,
  "state": "running",
  "lastTool": "cmd: pytest -q",
  "lastEventAt": "2026-12-15T04:00:12.345Z",
  "startedAt": "2026-12-15T03:59:27.123Z",
  "endedAt": null,
  "errorSummary": null,
  "takeoverCommand": "codex resume --all --include-non-interactive 01999999-0000-7000-8000-000000000001",
  "jobDir": "/path/to/.gemini/antigravity-cli/delegations/jobs/cdx-20261215-035927-a1b2c3",
  "resultPath": "/path/to/.gemini/antigravity-cli/delegations/jobs/cdx-20261215-035927-a1b2c3/round-1-result.json"
}
```

### Key Fields for External Monitors (e.g., AGYMonitor)

- `schemaVersion`: Always `1`.
- `harness`: Identifies `"agy2codex"` so monitors that support lock-aware takeover can safely construct `agy2codex takeover <jobId> && codex resume --all --include-non-interactive <childThreadId>` (while falling back to plain `codex resume` for unknown/absent harnesses).
- `parentConversationId` / `rootConversationId`: Links the delegated Codex thread into the parent Antigravity conversation tree.
- `state` / `lastTool` / `lastEventAt` / `round`: Powers live status badges, activity subtitles, and urgency bubbling.
- `workDir` vs `repoRoot`: Distinguishes isolated `--worktree` checkouts from the main repository root.
