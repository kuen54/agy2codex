---
name: codex-worker
description: Delegate implementation, UI engineering, refactoring, or coding subtasks to OpenAI Codex CLI via `agy2codex` (legacy alias: `delegate-codex`), plan/structure parallel multi-phase implementation DAGs for Codex/Swarm execution, manage multi-round Chain-of-Command handoffs, live-watch or steer `app-server` turns, inspect status, and verify results. Use when the user asks to delegate coding/UI/implementation work to Codex, asks to write a dev plan following `agy2codex`/`codex-worker` rules, asks Codex to build or fix something, or names a Codex model or reasoning effort (e.g. "让 codex 做", "交给 codex", "用 codex astra high", "codex sol", "按 agy2codex skill 写 plan", "delegate to codex", "agy2codex").
---

# codex-worker

Orchestrate OpenAI Codex CLI as a delegated coding worker from Antigravity (`agy`) using `agy2codex` (`~/.local/bin/agy2codex`; legacy backwards-compatibility alias: `delegate-codex`). You stay the architect, single point of contact with the user, and final verifier; Codex executes scoped coding/UI work non-interactively with persisted sessions over either the `exec` or `app-server` v2 backend.

## Core Rules

1. **Permission modes**:
   - Default is `--mode yolo` (`--dangerously-bypass-approvals-and-sandbox` on `exec`; `approvalPolicy="never"` + `danger-full-access` on `app-server`, where only `--mode yolo` auto-approves escalated approval requests): full-speed non-interactive execution without approval deadlocks.
   - Use `--mode workspace` (`-c approval_policy="never" --sandbox workspace-write` on `exec`; `workspace-write` on `app-server`, where escalated permission/command/file approvals are **declined** rather than auto-approved) when the user asks for lighter workspace-only sandboxing.
   - **Use `--mode readonly` as the standard mode for all read-only code/design reviews and audits** (`-c approval_policy="never" --sandbox read-only` on `exec`; `sandbox: "read-only"` / `sandboxPolicy: {"type": "readOnly"}` + `approvalPolicy="never"` on `app-server`, where escalated approvals are **declined** just like `workspace`): **registers a checkout reader** on both backends and is preserved across `resume` rounds. Sharded module reviews on the same repo can run concurrently on the main checkout with **zero `--worktree` overhead** and zero write-lock contention.
   - Never pass `--ephemeral` (breaks session persistence and `codex resume` takeover) or `--full-auto`.
   - Always rely on Git (`baseCommit` is recorded automatically), repo single-writer locks (or `--worktree` for concurrent writes / `--mode readonly` for concurrent read-only reviews), and explicit forbidden actions in the spec for safety.

2. **Model, reasoning effort, & service tier (Fast mode)**:
   - **Default & Quality-First Effort Policy**:
     - **Model**: Omit `--model` unless the user asked for one or a task explicitly requires a different tier. `agy2codex` defaults to **`gpt-6.3-astra`** (passed explicitly and preserved across `resume` rounds; overridable via `AGY2CODEX_DEFAULT_MODEL`, legacy fallback `DELEGATE_CODEX_DEFAULT_MODEL`, or `config`/`inherit` for `~/.codex/config.toml`).
     - **Reasoning effort — output quality comes first (default `high`)**: Empirical traces show `gpt-6.3-astra` at `--effort medium` drops reasoning depth by ~20–25× and causes subtle implementation bugs, shallow UI/motion work, and multi-round rework. Never trade away reasoning quality for speed:
       - **Use `high` (default)** for ALL code implementation, UI/animation/layout engineering, performance work, bug fixes, refactors, code/design audits, and **all `resume` follow-up / review-fix rounds** (omit `--effort` when `~/.codex/config.toml` already defaults to `high`, or pass `--effort high` explicitly if unsure).
       - **Never downgrade effort on `resume`**: Follow-up fix rounds must keep the original round's `high` effort (or upgrade to `high`), never drop to `medium`.
       - **Only use `--effort medium`** for strictly zero-logic-risk tasks (pure read-only Q&A/brainstorming, docs/copy/comment edits) OR when the user explicitly requests `medium`.
       - **Swarm propagation rule**: Whenever the user or coordinator specifies an effort policy (e.g. "all astra agents use high"), every Swarm worker MUST propagate it verbatim and never silently downgrade to `medium`.
       - (CLI fallback when `--effort` is omitted: uses `AGY2CODEX_DEFAULT_EFFORT` / `DELEGATE_CODEX_DEFAULT_EFFORT` if set, otherwise inherits `~/.codex/config.toml`, clamping gracefully if unsupported. On `resume`, prefers an explicit `--effort` flag and otherwise carries forward the previous round's effective effort.)
     - **Fast mode (`service_tier`) is OFF by default**: `agy2codex` explicitly passes `-c service_tier="default"` (or `serviceTier="default"` on `app-server`) by default so `~/.codex/config.toml`'s `service_tier = "priority"` does **not** accidentally turn Fast mode on. **Do NOT pass `--fast` unless the user explicitly asks for Fast mode** (e.g., "用 fast 模式", "开启 fast", "fast mode").
   - **Opt-in Fast mode & tier overrides**:
     - Pass `--fast` (or `--service-tier fast` / `--service-tier priority`) on `start` or `resume` when the user explicitly requests Fast mode (`service_tier="priority"`, preserved across subsequent `resume` rounds).
     - Pass `--no-fast` (or `--service-tier standard|default|off|none`) to force standard tier (`service_tier="default"`), e.g., to turn Fast mode off on `resume` or override `AGY2CODEX_DEFAULT_SERVICE_TIER`.
     - Pass `--service-tier flex` for flex tier, or `--service-tier config` (`inherit`) to inherit `~/.codex/config.toml`'s `service_tier` without overriding it.
     - Environment default override: `AGY2CODEX_DEFAULT_SERVICE_TIER` (fallback `DELEGATE_CODEX_DEFAULT_SERVICE_TIER`) accepts `fast`/`priority`, `flex`, `standard`/`default`/`off`/`none`, or `config`/`inherit`.
   - **When unsure what models/efforts/tiers/backends are configured**: Run `agy2codex models` (or `agy2codex models --json`) to inspect effective `agy2codex` defaults (`defaultModel`, `defaultEffortOverride`, `defaultEffortSource`, `defaultServiceTier`, `defaultBackend`, `supportedBackends`), `~/.codex/config.toml` settings (`codexConfigModel`, `codexConfigEffort`, `codexConfigServiceTier`), visible slugs from `~/.codex/models_cache.json`, supported reasoning efforts, and dynamic short aliases (`sol`, `astra`, `terra`, `luna`).
   - **Natural-language mapping**: When the user explicitly specifies a model, effort, or Fast mode, map it directly:
     - "用 codex astra high" / "codex astra, high effort" → `--model astra --effort high`
     - "用 codex astra high fast 模式" / "codex fast" → `--model astra --effort high --fast` (or just `--fast` when model/effort omitted)
     - "用 codex sol ultra" → `--model sol --effort ultra`
     - "用 codex terra medium" → `--model terra --effort medium`
     - "用 codex luna max" → `--model luna --effort max`
     - Pass `--model config` (or `inherit`) to follow `~/.codex/config.toml`'s `model`, or exact slugs like `gpt-6.3-astra` / `gpt-6.2-astra` directly via `--model <slug>`.

3. **Backend selection (`exec` vs `app-server` v2)**:
   - Default backend is `app-server` (Codex `app-server` v2 JSON-RPC 2.0 over `stdio://` with sub-second startup/teardown, `watch`, and live `steer`), overridable via `--backend exec|app-server` on `start` or `AGY2CODEX_BACKEND=exec`. `resume` automatically inherits the job's recorded `backend` (legacy pre-v2 manifests without `backend` default to `exec`).
   - Use `--backend app-server` when you want the full `codex app-server` v2 JSON-RPC 2.0 integration:
     - **Mid-flight steering**: inject corrections or extra constraints into a running turn via `agy2codex steer <jobId>` (`turn/steer`) without cancelling or losing context.
     - **Live streaming**: tail real-time agent deltas, tool calls, plan/diff updates, token usage, and steer events via `agy2codex watch <jobId>`.
     - **Shared daemon support (`app-server`-only)**: `--app-server-url <url>` (rejected under `--backend exec`) defaults to `stdio://` (isolated child process per round; `appServerUrl: null` in manifest) or accepts `unix:///path/to/socket` to connect to a shared `codex app-server` daemon.
     - **Disabled-plugin preferences (`app-server`-only)**: pass repeatable `--disable-plugin <pluginId>` on `start` / `resume`, or `--clear-disabled-plugins` on `resume` to clear (`disabledPluginIds: []`). Both flags are rejected under `--backend exec`, and blank/whitespace plugin IDs are rejected. They forward `disabledPluginIds` and persist the disabled-plugin preference on the thread, **but per Codex `app-server` v2 schema (`ThreadResumeResponse`), the server may not currently filter all plugin capabilities based on this list alone — treat this as a persisted preference rather than a guaranteed hard capability isolation boundary**.
     - **Graceful interrupt & identical takeover**: `cancel` and `takeover` send `turn/interrupt` over the round's unique private `0600` control socket (`control-<runId>.sock`, with a macOS `<=96`-byte `/tmp` fallback; IPC verifies `runId` + `expectedTurnId`) before falling back to signals, and interactive takeover uses the exact same `codex resume --all --include-non-interactive <childThreadId>` command.

4. **Zero-config parent lineage & Delegation Manifest v1**:
   - `agy2codex` automatically reads `ANTIGRAVITY_CONVERSATION_ID`, `ANTIGRAVITY_ROOT_CONVERSATION_ID`, and `ANTIGRAVITY_APP_DATA_DIR` from the environment, scrubs Antigravity secrets from the child Codex process, and writes live Delegation Manifest v1 files (`schemaVersion: 1`, `harness: "agy2codex"`) to `~/.gemini/antigravity-cli/delegations/<jobId>.json` so monitors like AGYMonitor link parent `AGY` and child `CDX` automatically.
   - For **local execution results** (`done` / `need_parent_input` / `blocked` / `failed`), `phase: "finalizing"` may appear while `state` is still `"running"` (draining/closing), and terminal state is never published before process exit. By contrast, **external stop commands (`cancel` / `takeover`)** write the protected state (`cancelled` / `human_takeover`) immediately to fence against races, then stop the worker and verify `childStopped` before releasing or converting occupancy (if stop is unconfirmed, the repo lock is kept and verification is required on retry).
   - Only pass `--parent` / `--root-parent` when running outside an Antigravity session or testing explicitly.

5. **Single-writer safety, `--mode readonly`, & `--worktree` isolation**:
   - By default, mutating `agy2codex start` jobs (`--mode yolo` / `--mode workspace`) acquire a repo-scoped single-writer lock (`~/.gemini/antigravity-cli/delegations/locks/`). If another active Codex job holds the repo lock, it fails fast naming the blocking `jobId`—never force-delete another live job's lock.
   - `--mode readonly` registers a reader alongside other readers or a writer. Cleanup must wait for all of them. Foreign writes inside a managed checkout need `--allow-foreign-worktree` and normal writer access.
   - Pass `--worktree` to run concurrent **mutating** Codex jobs in isolated Git worktrees on the same repository (bypasses the repo single-writer lock on both backends):
     - On `exec`: uses Codex CLI's `--worktree` checkout (discovered into `manifest.workDir`).
     - On `app-server`: `agy2codex` creates a managed detached Git worktree under `<delegations_dir>/worktrees/<jobId>` (`isWorktree: true`, `managedWorktree: true`) and leaves it intact on `done` so you can inspect/verify/merge `manifest.workDir`. Default `agy2codex cleanup` removes expired managed worktrees **non-forcefully** (dirty worktrees with uncommitted/untracked files and detached-HEAD worktrees with unreferenced commits not reachable from any branch or tag are preserved along with their manifests so edits and commits are never lost). Once you have audited, merged/applied, and verified edits from a managed worktree, immediately run `agy2codex cleanup --job <jobId> --worktree-only --force-worktree` to remove only the worktree and unregister it while keeping the manifest, logs, and `repeatedFileEdits` history intact (stamps `worktreeCleanedAt`; never touches active jobs).

## Context and recovery

- Use `--request-id ID` on start, resume, steer, handoff or fork for safe replay. Investigate pending or unknown receipts before retrying. Match steer `clientUserMessageId` with `steerReceipts` and check `undeliveredSteers`. Unverifiable delivery remains unknown.
- New results include `discovered_invariants` and `tried_and_rejected`. Inspect `round-<N>-record.json`, `baseDirty` and `roundDiffStat`. Treat `wait` integrity errors (exit 1 with null result) as failed verification.
- Inspect history with `read <jobId> --view summary|items|commands|diff|result [--round N] [--from-round N] [--item ID] [--cmd-tail N] [--max-bytes N] --json`. This takes no locks.
- At 75% fill or after compaction, consider `handoff <jobId> --spec <file> --dry-run`. Review the bundle before live delivery. Limit it with `--from-round`, `--max-handoff-tokens`, `--max-handoff-bytes` and `--cmd-tail`. If injection is uncertain, avoid resume. On start or handoff, opt into prior lessons with `--include-pitfalls job:<id>|same-lineage` only when relevant (default off, suppressed for readonly).
- `fork <jobId> --message ... [--at-turn ID]` requires the same app-server URL and Codex home. Use absolute Unix socket paths. Fork and handoff inherit mode by default and create independent jobs. Use `--worktree` for concurrent writes.

## Parallel Planning & Swarm Concurrency Blueprint (Writing Plans for Codex)

Whenever you write an implementation plan (e.g., `PLAN-*.md` / dev spec) or orchestrate a `/swarm` that will delegate coding to Codex via `agy2codex`, **actively design for multi-agent parallelism where modules are independent** while still respecting genuine sequential dependencies:

1. **Prefer Parallel-Ready DAGs over Unnecessary Serial Chains**:
   - Look for independent workstreams instead of defaulting to an all-serial `Phase 1 → Phase 2 → Phase 3 → Phase 4` layout when modules don't actually depend on each other.
   - Where shared types, protocols, or interfaces unblock multiple modules, consider extracting a **thin Phase 0** (contracts only) so **2–4 independent Tracks with disjoint `Allowed Files`** can run concurrently (e.g., `Core/Engine`, `Sync/Persistence`, `UI/Motion`, `Tests/Tooling`), followed by a thin Integration Phase.
   - **Respect real dependencies**: If Step B genuinely depends on Step A's implementation details or runtime behavior, keep them ordered — never manufacture artificial splits or brittle abstractions just to force parallelism.
   - Include a brief **Execution DAG** in the plan showing each Track's `Allowed Files`, upstream dependencies, and which Tracks can run in parallel (via Swarm workers or `--worktree`).

2. **Balanced Track Sizing & Optional Tail-Shaving**:
   - When multiple Tracks run in parallel, try to keep their scope roughly balanced so one 30-minute monolith doesn't leave shorter Tracks idle.
   - **Optional internal Codex `spawn_agent`**: For an indivisible large single module when outer concurrency is low (≤1–2 active Codex jobs), you may explicitly authorize Codex inside that spec to use its built-in `multi_agent_v2` `spawn_agent` tool with guardrails: **max 2–3 subagents, strictly disjoint files per subagent, no concurrent build/test lock contention, and unified final build/test verification by `/root`**.

3. **Shard Large Reviews & Multi-Module Fixes When Practical**:
   - For large multi-module Phases, prefer sharding independent read-only reviews across **2–3 concurrent `--mode readonly` module/concern reviewers** (e.g., `Core/State`, `Sync/DB`, `UI/Interaction`) directly on the main checkout — **zero `--worktree` overhead** and zero write-lock contention — rather than bottlenecking on a single 30–40 min monolithic reviewer; for small single-module changes, a single `--mode readonly` reviewer is fine.
   - When review findings (P0/P1) fall across disjoint modules, dispatch parallel fix jobs to the owning Tracks/worktrees instead of funneling everything serially through one worker.

4. **Prefer 1 Swarm Worker per Parallel Track**:
   - Under `/swarm`, assigning **one dedicated Swarm worker per parallel Track** keeps context clean and makes concurrent progress clearly visible in the Swarm UI.

5. **Output Quality First Is Non-Negotiable**:
   - Speed comes from **parallelism (`--worktree` / `--mode readonly` / Swarm fan-out / sharded reviews) and lossless tooling (`app-server`, `yield_time_ms`)** — **NEVER** from downgrading coding/fix/resume tasks to `--effort medium`. Every coding, UI/motion, performance, review, and follow-up fix Track defaults to `high` effort and propagates explicit user/coordinator effort directives verbatim across all Swarm workers.

6. **High-Concurrency Build & Benchmark Isolation**:
   - Parallel `--worktree` tracks should run **functional/unit tests and incremental builds only**. **Timing-sensitive microbenchmarks and heavy load tests** must run serially in a quiet window after merge (concurrent builds distort benchmark latency and cause false failures).
   - Cap concurrent heavy-compile worktrees (e.g., Swift, Gradle, C++, Rust) to roughly **3–4 per machine** to avoid CPU/IO thrashing.

## Workflow & Lossless Speed Discipline

Optimize wall-clock speed **without sacrificing output quality** (never lower reasoning effort or discourage thorough reading/verification to save seconds):

- **Lean review outputs**: For read-only code or design reviews, instruct Codex in the spec to report **ONLY net-new findings**, concrete `file:line` evidence, severity, and unverified items — never rewrite multi-thousand-word summaries every round.
- **Scope checkpoints (~5–8 min / ~120k context)**: Treat ~5–8 minutes of active execution or ~120k context tokens as a checkpoint to split independent acceptance units cleanly. This prevents ~240k context bloat and slow context-compaction stalls. When a thread approaches compaction and the remaining tasks are independent, start a fresh thread with a short, crisp handoff instead of infinitely resuming one bloated thread.
- **Default to concurrent `--worktree` for independent mutating modules/phases (and `--mode readonly` for concurrent read-only reviews)**: Whenever mutating work breaks into **2+ independent modules or phases with disjoint file sets** (e.g., frontend vs backend, separate feature modules) that do NOT depend on uncommitted edits from each other, **default to launching them concurrently with `--worktree`** (keeping `high` effort on each, capped at ~3–4 heavy-compile worktrees per machine) instead of serializing Phase A → Phase B:
  ```bash
  # Launch independent mutating modules back-to-back in isolated worktrees (quality-first default: high effort)
  agy2codex start --repo /abs/path/to/repo --worktree --spec /tmp/spec-a.md --title "Module A"
  agy2codex start --repo /abs/path/to/repo --worktree --spec /tmp/spec-b.md --title "Module B"
  # Wait for both in parallel (separate background tool calls), audit each manifest.workDir,
  # merge/apply patches back to the main checkout, verify, then immediately clean each managed worktree:
  agy2codex cleanup --job <jobIdA> --job <jobIdB> --worktree-only --force-worktree
  ```
  **Do NOT use `--worktree`** when:
  1. It is a single small task, quick bug fix, or **read-only review/audit** — for read-only reviews (single or sharded concurrently across modules), use `--mode readonly` directly on the main checkout for **zero `--worktree` overhead** and zero write-lock contention;
  2. Phase B depends on Phase A's **uncommitted** edits (worktrees cut from `HEAD` and cannot see dirty main-checkout edits);
  3. Multiple concurrent jobs contend on a single un-isolated global runtime (e.g., one shared iOS Simulator or fixed dev port) unless tests are isolated or sequenced; or
  4. Running **timing-sensitive microbenchmarks or heavy load tests** (keep parallel `--worktree` runs to functional/unit tests and incremental builds only, and run benchmarks serially in a quiet window post-merge).
- **Role fit**: Avoid burning 3–4 serial read-only review rounds on slow Codex when faster Antigravity agents can handle initial review passes. Reserve Codex for core implementation, tricky migrations/concurrency fixes, or a crisp final sign-off.
- **Automatic quality-first contract (`developerInstructions` + footers)**: Under `app-server`, `agy2codex` sends `developerInstructions` on `thread/start` and `thread/resume` (and appends the contract to `exec` footers) anchoring: (a) worker role boundaries (`need_parent_input`, never talk to human directly), (b) output quality first — complete context reading and thorough edge-case verification over rushing, and (c) lossless tool latency (adequate `yield_time_ms` `60000`–`120000` for builds/tests instead of short `poll()` loops, and not spinning on broken throwaway `/tmp` scripts). You do not need to duplicate that boilerplate in every spec.

## Convergence, Fix-Spec & Review Discipline

Prevent patch-stacking loops and over-broad review blockers across both single-thread `resume` rounds and fresh cross-job iterations:

1. **2-Round Circuit Breaker, Stop-on-Regression & No Fresh-Worker Bypass**:
   - Monitor both per-job `manifest.round` AND cross-job **`repeatedFileEdits`** reported by `agy2codex wait` / `status` (which tracks files modified across `>= 3` recent modifying jobs in the same root session and repository by default, overridable via `AGY2CODEX_REPEATED_FILE_EDITS_THRESHOLD`, automatically spanning worktrees and skipping 0-file read-only jobs; `wait` also emits a concise single-line neutral notice to `stderr` when triggered while keeping `stdout` strict JSON).
   - **Mandatory Swarm pass-through**: When a Swarm worker sees non-null `repeatedFileEdits`, it MUST include `repeatedFileEdits` verbatim in its report to the Coordinator — never silently drop it when summarizing "tests pass".
   - If the **same module/file fails review or verification for 2 consecutive rounds**, OR a **fix round introduces a new regression** in that module, **STOP** issuing incremental symptom patches.
   - **No fresh-worker bypass**: Never evade the 2-round circuit breaker by spawning a brand-new Swarm worker for R3/R4/R5+ on the same file; pause to re-examine the module's **core invariants, single source of truth, and state/data flow** (structural model consolidation, collapsing redundant flags/persisted states rather than layering another workaround on top) or escalate to the user.
2. **Problem-and-Invariant Fix Specs (Never Prescriptive Micro-Patches)**:
   - When writing a fix spec for Codex (or handing a fix task to a Swarm worker), provide:
     1. The **concrete failing counterexample(s)** / reproduction trace;
     2. The **core invariants** and contract that must hold; and
     3. Explicit **permission to simplify or consolidate internal state/implementation** within the allowed scope.
   - **Do NOT** translate review findings into step-by-step ad-hoc micro-patches (e.g., prescribing specific boolean flags, extra persisted fields, or scattered guard branches) that force Codex to pile patches onto patches.
3. **Calibrated Severity, P0-Only Gate Remediation & Root-Cause Review Standard**:
   - For read-only code or design reviews, separate blocking defects from low-probability defense-in-depth items using a clear severity bar:
     - **`P0 Blocking`**: Main-path defects, or issues triggered by **1–2 realistic faults**, that cause data loss/corruption, crashes, security/isolation breaches, contract violations, or regressions of existing behavior.
     - **`P1 Non-Blocking (Tracked)`**: Defense-in-depth edge cases requiring **3+ rare or precisely-timed simultaneous faults**, or non-critical maintainability hardening — record for follow-up tracking, do **not** block gate sign-off.
   - **P0-only Gate remediation**: During review-fix / gate closure rounds, fix **ONLY `P0 Blocking`** defects — **do NOT bundle `P1 Non-Blocking`** polish items into remediation rounds (P1s stay logged for separate follow-up), because mixing P1 tweaks into gate rounds expands churn and introduces new regressions.
   - **Structural Root-Cause Mandate**: Whenever multiple findings share an underlying design flaw (coupled state, split sources of truth, or accumulating ad-hoc flags), explicitly name the structural root cause and recommend consolidating the model instead of prescribing per-symptom patches.

## Standard Delegation Workflow

### Step 1: Write a crisp Spec file

Write a self-contained spec (e.g. under your scratch directory or `/tmp/codex-spec-<slug>.md`) before calling `agy2codex start`. Every spec MUST include these five sections:

```markdown
# Task: <Short imperative title>

## Goal
<Exact problem to solve, user-facing outcome, and acceptance criteria.>
<!-- For read-only reviews: explicitly ask for ONLY net-new findings, file:line evidence, severity, and unverified items—no full summary rewrites. -->

## UI / Design Tokens & States (if applicable)
- Palette / typography / spacing tokens (cite exact files or CSS variables)
- Responsive breakpoints & layout constraints
- Required states: default, loading, empty, error, disabled, hover/focus
- Visual references (pass screenshots via repeatable `--image <path>`)

## Allowed Files
- <Explicit list of files/directories Codex may create or modify>
- <Key existing files to read for patterns/types>

## Forbidden Actions
- Do NOT run `git push`, `git push --force`, `git reset --hard`, or rewrite git history.
- Do NOT delete files outside the allowed scope or touch credentials/config outside this repo.
- Do NOT modify unrelated modules, lockfiles, or CI configs unless explicitly listed above.
- Do NOT address the human user directly; return `status: "need_parent_input"` with `question_for_parent` if blocked on a decision.

## Deterministic Verification Commands
- `<exact build/typecheck command, e.g. swift build / npm run typecheck>`
- `<exact unit/integration test command, e.g. swift test / pytest / vitest run>`
- `<exact lint or smoke check command>`
```

For **read-only code/design reviews**, launch with **`--mode readonly`** (registered on the main checkout, zero `--worktree` overhead, safe for concurrent sharded module reviews) and use this compact Review Spec pattern (keeping the same `Allowed Files` / `Forbidden Actions` / `Deterministic Verification Commands` sections):

```markdown
# Task: Read-Only Review — <Scope / Commit Range>

## Goal
Perform an independent, read-only review of `<diff range or module list>`.
- Report **ONLY net-new findings** with exact `file:line`, severity, concrete counterexample, and minimal fix direction (no full summary rewrites).
- **Severity Bar**:
  - `P0 Blocking`: Main-path defects or issues triggered by 1–2 realistic faults causing data loss/corruption, crash, security/isolation breach, contract breakage, or regression.
  - `P1 Non-Blocking`: Defense-in-depth edge cases requiring 3+ rare/simultaneous faults or general hardening (log for tracking; do NOT block).
- **Root-Cause Check**: If >= 2 findings stem from coupled state, split sources of truth, or ad-hoc flags, explicitly call out the structural root cause and recommend model consolidation rather than per-symptom patches.
- End with an explicit **Gate Verdict**: `PASS (0 P0 Blocking)` or `BLOCKED (N P0 Blocking)`.

## Allowed Files
- **READ-ONLY**: Do NOT modify, create, or delete any repository files.
```

### Step 2: Start, observe/steer (optional), and wait for the Codex job

```bash
# 1. Start (defaults to gpt-6.3-astra + config.toml effort + Fast mode OFF + app-server backend)
agy2codex start \
  --repo /abs/path/to/repo \
  --spec /abs/path/to/spec.md \
  --title "Implement settings modal" \
  [--backend exec|app-server] \
  [--app-server-url stdio://|unix:///path/to/socket] \
  [--disable-plugin <pluginId>] \
  [--model astra --effort high] \
  [--fast | --no-fast | --service-tier fast|priority|flex|standard|config] \
  [--mode yolo|workspace|readonly] \
  [--worktree] \
  [--image /abs/path/to/mockup.png]

# Sharded read-only reviews run concurrently on the main checkout with --mode readonly (registered reader, zero --worktree overhead)
agy2codex start --repo /abs/path/to/repo --mode readonly --spec /abs/path/to/review-a.md --title "Audit module A"
agy2codex start --repo /abs/path/to/repo --mode readonly --spec /abs/path/to/review-b.md --title "Audit module B"

# 2. Wait for terminal state (recommended: --timeout 1800; CLI default remains 600)
#    Optional --heartbeat <sec> writes compact single-line progress to stderr ONLY while stdout stays a single JSON object.
agy2codex wait <jobId> --timeout 1800 --heartbeat 60
```

- `start` returns fast (~1–5s) with `{jobId, harness, backend, state, childThreadId, childPid, repoRoot, workDir, isWorktree, managedWorktree, manifestPath, jobDir}` once Codex reports the thread started (for `--worktree`, `workDir` resolves to the created checkout while `repoRoot` stays the main repository).
- `wait` blocks cleanly until the job reaches a terminal state (`done`, `need_parent_input`, `blocked`, `failed`, `human_takeover`, `cancelled`), returning combined manifest + parsed `result` + `gitDiffStat` + `repeatedFileEdits` JSON on `stdout` (when Codex exits cleanly and commits a schema-valid `{"status": "failed", ...}` payload matching `committedResultRunId == runId`, `wait` returns that structured `result` object; for uncommitted execution failures—process crash, non-zero exit, `turn.failed`, or missing/invalid/unmatched result—and external stops `cancelled` / `human_takeover`, `wait` returns `result: null` and never leaks a rejected or stale `done` payload; `repeatedFileEdits` is `null` unless one or more files modified by this job also appeared in recent modifying jobs in the same root session and repo, default threshold `3`, overridable via `AGY2CODEX_REPEATED_FILE_EDITS_THRESHOLD`; when triggered, `wait` also emits a concise single-line neutral notice to `stderr` ONLY while keeping `stdout` a single JSON object):
  - Exit code `0`: `done`, `need_parent_input`, or `human_takeover` (normal control-flow handoffs).
  - Exit code `1` / `2` / `3`: `failed` / `blocked` / `cancelled`.
  - Exit code `124`: **Wait window expired only — the Codex job is still running!** Do NOT panic or cancel; simply run `agy2codex wait <jobId> --timeout 1800` again. Make sure your outer tool notification timeout covers `--timeout`.
- **Optional live streaming & mid-flight steering (`app-server` backend)**:
  ```bash
  # Live stream agent deltas, tool calls, plan/diff updates, token usage, and steer events
  agy2codex watch <jobId> [--timeout 1800] [--raw]

  # Inject a mid-flight correction/constraint into an active app-server turn without cancelling
  agy2codex steer <jobId> --message "Keep the existing public signature intact and add a regression test."
  # Also supports --message-file <path>, --spec <path>, and repeatable --image <path>
  ```
- You can also inspect jobs anytime via `agy2codex status <jobId>` or `agy2codex list --active`.

### Step 3: Chain-of-Command Escalation (`need_parent_input`)

The human user talks **only** to you (parent `agy`). Codex reports **only** to you via its structured JSON output (`done` / `need_parent_input` / `blocked` / `failed`).

When `wait` returns `state: "need_parent_input"`:

1. Read `result.question_for_parent` and `result.options`.
2. **Resolve autonomously whenever possible**: If the question is technical, architectural within existing codebase conventions, or answerable by inspecting files/docs/tests, inspect the codebase yourself and reply via:
   ```bash
   agy2codex resume <jobId> --message "<clear, decisive answer and any updated constraints>"
   agy2codex wait <jobId> --timeout 1800
   ```
   - For long follow-ups or follow-up specs, use `--spec <path>` or `--message-file <path>` (`--spec` is an alias for `--message-file`; they are mutually exclusive with each other, and either can be combined with inline `--message`).
   - `resume` automatically inherits the job's `backend` (`exec` or `app-server`), `mode` (`yolo`, `workspace`, or `readonly`), previous model/effort/tier, and `disabledPluginIds`; you may optionally attach `--image` or override `--model`/`--effort`/`--fast`/`--no-fast`/`--service-tier`, or (under `app-server` only) pass `--disable-plugin` / `--clear-disabled-plugins` (`disabledPluginIds: []`).
3. **Escalate to the human user ONLY when**:
   - The decision involves a genuine **product/UX trade-off** or ambiguous user requirement not settled by existing code/docs;
   - The next step requires a **destructive or irreversible action** outside the agreed spec; or
   - Automatic parent↔child round-trips reach **`>= 3` rounds** (`manifest.round >= 3`) without convergence.
   When escalating, summarize the exact question, concrete options, and your recommendation in one short prompt; once the user answers, resume `<jobId>` with their decision.

### Step 4: `human_takeover` Rule (HARD STOP)

If the user runs `agy2codex takeover <jobId>` (e.g., from AGYMonitor's "Copy Takeover Command" or directly in terminal), the manifest atomically flips to `state: "human_takeover"` immediately to fence against races, then stops Codex (via graceful `turn/interrupt` over the private control socket on `app-server`, then signal fallback if needed) and verifies `childStopped` before releasing or converting occupancy (if stop is unconfirmed, the repo lock is kept and verification is required on retry).

When `wait` or `status` reports `state: "human_takeover"`:
- **IMMEDIATELY STOP** editing files in that repository.
- **DO NOT** retry, **DO NOT** call `agy2codex resume`, and **DO NOT** spawn another job on the same repo.
- Inform the user briefly that you saw `human_takeover` for `<jobId>` and have paused all repo actions until they hand control back.

### Step 5: Mandatory Post-`done` Verification

Never accept Codex's `status: "done"` on faith. Before reporting completion to the user, you MUST:
1. Inspect `gitDiffStat` and `gitStatus` from `wait` output AND run `git -C <manifest.workDir> status` and `git -C <manifest.workDir> diff <baseCommit>` to audit scope, code quality, and unintended edits (note: when `--worktree` was used, all edits live in `manifest.workDir`, not the main `manifest.repoRoot` checkout!).
2. Run deterministic verification commands yourself inside `manifest.workDir` (build, typecheck, unit/integration tests, or UI/browser check if UI changed).
3. If verification fails or scope drifted: either fix small issues directly or send a concrete fix list back with `agy2codex resume <jobId> --message "..."` (respecting the 2-round circuit breaker and 3-round escalation cap; during gate closure rounds, remediate ONLY `P0 Blocking` defects).
4. **Mandatory post-merge worktree cleanup (`--worktree` jobs)**: Once edits from a managed worktree are audited, merged/applied to the main checkout, and verified (never run before merging!), immediately run:
   ```bash
   agy2codex cleanup --job <jobId> --worktree-only --force-worktree
   ```
   This retains logs, manifest and edit history. Repo-wide pruning in this mode requires `--prune-git`.

## Lifecycle Utilities

- `agy2codex models [--json]`: Show effective `agy2codex` default model, effort override/source, service tier, default/supported backends, `config.toml` defaults, visible models, reasoning efforts, and short aliases.
- `agy2codex status <jobId>`: Current manifest JSON (with live PID health check).
- `agy2codex list [--active] [--parent <id>]`: List tracked jobs.
- `agy2codex watch <jobId> [--timeout <sec>] [--raw]`: Stream live deltas, tool calls, plan/diff updates, token usage, and steer events from `stream.jsonl` / `events.jsonl`.
- `agy2codex steer <jobId> (--message ... | --message-file ... | --spec ...) [--image ...]`: Inject mid-flight `turn/steer` input into an active `app-server` turn.
- `agy2codex cancel <jobId>`: Immediately write protected `cancelled` state to fence against races, stop Codex cleanly (`turn/interrupt` on `app-server` before signal fallback), and verify `childStopped` before releasing the repo lock (if unconfirmed, keep the lock and verify on retry).
- `takeover <jobId> --print-only` previews without changing the job. Live takeover reserves the checkout until explicit `handback <jobId> [--epoch ID] [--clear-stale]`. Even `resume --force` cannot bypass takeover.
- `abandon <jobId> [--reason ...]` marks cancellation and quarantine without confirming physical stop. Verify independently before `cleanup --clear-quarantine <repo|jobId>`. For corrupt state first preview `cleanup --repair-corrupt-lock <repo> --dry-run`.
- `cleanup [--max-age-hours 24] [--job <jobId> ...] [--worktree-only] [--force-worktree] [--prune-git] [--dry-run]` removes expired jobs and receipts. `--job` targets finished jobs immediately. Force can discard unmerged data. Active readers, writers, takeovers and quarantines still block removal.

## AGY Swarm Discipline

When running inside an AGY Swarm:
- **Workspace isolation for writes; `--mode readonly` for reviews**: Any Swarm Worker delegating **mutating** work to Codex MUST run in its own `workspace: "share"` (or `"branch"`), OR pass `--worktree` to `agy2codex start`, so Codex edits never collide with other workers or the coordinator's working tree. Pure read-only reviewers/auditors should use `--mode readonly` directly on the main checkout (registered reader, zero `--worktree` overhead).
- **Mandatory `repeatedFileEdits` pass-through & no fresh-worker bypass**: Any Swarm Worker that sees non-null `repeatedFileEdits` from `wait` or `status` MUST include it verbatim in its report to the Coordinator (never silently drop it behind "tests pass"), and must never evade the 2-round circuit breaker by spawning a fresh worker for R3/R4/R5+ on the same file.
- **Maximum depth = 2 layers**: Allow `Coordinator -> Codex` or `Coordinator -> Swarm Worker -> Codex`. Never chain deeper (`Worker -> Sub-worker -> Codex`).
- **No pass-through relays**: The agent invoking `agy2codex` MUST write the concrete spec, triage `need_parent_input`, and perform post-`done` `git diff` + test verification itself—never act as a dumb message forwarder.
