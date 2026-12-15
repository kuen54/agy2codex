---
name: codex-worker
description: Delegate implementation, UI engineering, refactoring, or coding subtasks to OpenAI Codex CLI via `agy2codex` (legacy alias: `delegate-codex`), manage multi-round Chain-of-Command handoffs, inspect live status, and verify results. Use when the user asks to delegate coding/UI/implementation work to Codex, asks Codex to build or fix something, or names a Codex model or reasoning effort (e.g. "让 codex 做", "交给 codex", "用 codex astra high", "codex sol", "delegate to codex", "agy2codex").
---

# codex-worker

Orchestrate OpenAI Codex CLI as a delegated coding worker from Antigravity (`agy`) using `agy2codex` (`~/.local/bin/agy2codex`; legacy backwards-compatibility alias: `delegate-codex`). You stay the architect, single point of contact with the user, and final verifier; Codex executes scoped coding/UI work non-interactively with persisted sessions.

## Core Rules

1. **Permission modes**:
   - Default is `--mode yolo` (`--dangerously-bypass-approvals-and-sandbox`): full-speed non-interactive execution without approval deadlocks.
   - Use `--mode workspace` (`-c approval_policy="never" --sandbox workspace-write`) when the user asks for lighter workspace-only sandboxing.
   - Never pass `--ephemeral` (breaks session persistence and `codex resume` takeover) or `--full-auto`.
   - Always rely on Git (`baseCommit` is recorded automatically), repo single-writer locks (or `--worktree`), and explicit forbidden actions in the spec for safety.

2. **Model, reasoning effort, & service tier (Fast mode)**:
   - **Default**: Omit `--model`, `--effort`, and `--fast` / `--service-tier`:
     - **Model**: `agy2codex` defaults to **`gpt-6.3-astra`** (passed explicitly via `-m gpt-6.3-astra` and preserved across `resume` rounds; overridable via `AGY2CODEX_DEFAULT_MODEL`, legacy fallback `DELEGATE_CODEX_DEFAULT_MODEL`, or set to `config`/`inherit` to follow `~/.codex/config.toml`). Do NOT hardcode a `--model` override unless the user asked for one or a task explicitly requires a different tier.
     - **Reasoning effort**: Inherits `model_reasoning_effort` from `~/.codex/config.toml` (clamped gracefully if an inherited effort isn't supported by the resolved model).
     - **Fast mode (`service_tier`) is OFF by default**: `agy2codex` explicitly passes `-c service_tier="default"` by default so `~/.codex/config.toml`'s `service_tier = "priority"` does **not** accidentally turn Fast mode on. **Do NOT pass `--fast` unless the user explicitly asks for Fast mode** (e.g., "用 fast 模式", "开启 fast", "fast mode").
   - **Opt-in Fast mode & tier overrides**:
     - Pass `--fast` (or `--service-tier fast` / `--service-tier priority`) on `start` or `resume` when the user explicitly requests Fast mode (`-c service_tier="priority"`, preserved across subsequent `resume` rounds).
     - Pass `--no-fast` (or `--service-tier standard|default|off|none`) to force standard tier (`-c service_tier="default"`), e.g., to turn Fast mode off on `resume` or override `AGY2CODEX_DEFAULT_SERVICE_TIER`.
     - Pass `--service-tier flex` for flex tier, or `--service-tier config` (`inherit`) to inherit `~/.codex/config.toml`'s `service_tier` without passing `-c service_tier=...`.
     - Environment default override: `AGY2CODEX_DEFAULT_SERVICE_TIER` (fallback `DELEGATE_CODEX_DEFAULT_SERVICE_TIER`) accepts `fast`/`priority`, `flex`, `standard`/`default`/`off`/`none`, or `config`/`inherit`.
   - **When unsure what models/efforts/tiers are configured**: Run `agy2codex models` (or `agy2codex models --json`) to inspect the effective `agy2codex` defaults (`defaultModel`, `defaultServiceTier`), `~/.codex/config.toml` settings (`codexConfigModel`, `defaultEffort`, `codexConfigServiceTier`), visible slugs from `~/.codex/models_cache.json`, supported reasoning efforts, and dynamic short aliases (`sol`, `astra`, `terra`, `luna`).
   - **Natural-language mapping**: When the user explicitly specifies a model, effort, or Fast mode, map it directly:
     - "用 codex astra high" / "codex astra, high effort" → `--model astra --effort high`
     - "用 codex astra high fast 模式" / "codex fast" → `--model astra --effort high --fast` (or just `--fast` when model/effort omitted)
     - "用 codex sol ultra" → `--model sol --effort ultra`
     - "用 codex terra medium" → `--model terra --effort medium`
     - "用 codex luna max" → `--model luna --effort max`
     - Pass `--model config` (or `inherit`) to follow `~/.codex/config.toml`'s `model`, or exact slugs like `gpt-6.3-astra` / `gpt-6.2-astra` directly via `--model <slug>`.

3. **Zero-config parent lineage & Delegation Manifest v1**:
   - `agy2codex` automatically reads `ANTIGRAVITY_CONVERSATION_ID`, `ANTIGRAVITY_ROOT_CONVERSATION_ID`, and `ANTIGRAVITY_APP_DATA_DIR` from the environment, scrubs Antigravity secrets from the child Codex process, and writes live Delegation Manifest v1 files (`schemaVersion: 1`, `harness: "agy2codex"`) to `~/.gemini/antigravity-cli/delegations/<jobId>.json` so monitors like AGYMonitor link parent `AGY` and child `CDX` automatically.
   - Only pass `--parent` / `--root-parent` when running outside an Antigravity session or testing explicitly.

4. **Single-writer safety**:
   - By default, `agy2codex start` acquires a repo-scoped single-writer lock (`~/.gemini/antigravity-cli/delegations/locks/`). If another active Codex job holds the repo lock, it fails fast naming the blocking `jobId`—never force-delete another live job's lock.
   - Pass `--worktree` if you intentionally want Codex to run in an isolated managed Git worktree concurrently with other work in the same repository.

## Standard Delegation Workflow

### Step 1: Write a crisp Spec file

Write a self-contained spec (e.g. under your scratch directory or `/tmp/codex-spec-<slug>.md`) before calling `agy2codex start`. Every spec MUST include these five sections:

```markdown
# Task: <Short imperative title>

## Goal
<Exact problem to solve, user-facing outcome, and acceptance criteria.>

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

### Step 2: Start and wait for the Codex job

```bash
# 1. Start (defaults to gpt-6.3-astra + config.toml reasoning effort + Fast mode OFF; add --model / --effort / --fast only if requested)
agy2codex start \
  --repo /abs/path/to/repo \
  --spec /abs/path/to/spec.md \
  --title "Implement settings modal" \
  [--model astra --effort high] \
  [--fast | --no-fast | --service-tier fast|priority|flex|standard|config] \
  [--mode yolo|workspace] \
  [--worktree] \
  [--image /abs/path/to/mockup.png]

# 2. Wait for terminal state (prints combined manifest + parsed result + gitDiffStat JSON)
agy2codex wait <jobId> --timeout 600
```

- `start` returns fast (~1–5s) with `{jobId, harness, state, childThreadId, childPid, repoRoot, workDir, isWorktree, manifestPath, jobDir}` once Codex emits `thread.started` (for `--worktree`, `workDir` resolves to the created `~/.codex/worktrees/...` checkout while `repoRoot` stays the main repository).
- `wait` blocks cleanly until the job reaches a terminal state (`done`, `need_parent_input`, `blocked`, `failed`, `human_takeover`, `cancelled`).
  - Exit code `0`: `done`, `need_parent_input`, or `human_takeover` (normal control-flow handoffs).
  - Exit code non-zero: `failed`, `blocked`, `cancelled`, or timeout (`124`).
- You can also inspect jobs anytime via `agy2codex status <jobId>` or `agy2codex list --active`.

### Step 3: Chain-of-Command Escalation (`need_parent_input`)

The human user talks **only** to you (parent `agy`). Codex reports **only** to you via its structured JSON output (`done` / `need_parent_input` / `blocked` / `failed`).

When `wait` returns `state: "need_parent_input"`:

1. Read `result.question_for_parent` and `result.options`.
2. **Resolve autonomously whenever possible**: If the question is technical, architectural within existing codebase conventions, or answerable by inspecting files/docs/tests, inspect the codebase yourself and reply via:
   ```bash
   agy2codex resume <jobId> --message "<clear, decisive answer and any updated constraints>"
   agy2codex wait <jobId> --timeout 600
   ```
   (Use `--message-file <path>` for long replies; optionally attach `--image` or adjust `--model`/`--effort`/`--fast`/`--no-fast`/`--service-tier`.)
3. **Escalate to the human user ONLY when**:
   - The decision involves a genuine **product/UX trade-off** or ambiguous user requirement not settled by existing code/docs;
   - The next step requires a **destructive or irreversible action** outside the agreed spec; or
   - Automatic parent↔child round-trips reach **`>= 3` rounds** (`manifest.round >= 3`) without convergence.
   When escalating, summarize the exact question, concrete options, and your recommendation in one short prompt; once the user answers, resume `<jobId>` with their decision.

### Step 4: `human_takeover` Rule (HARD STOP)

If the user runs `agy2codex takeover <jobId>` (e.g., from AGYMonitor's "Copy Takeover Command" or directly in terminal), the manifest atomically flips to `state: "human_takeover"` before Codex receives `SIGINT`.

When `wait` or `status` reports `state: "human_takeover"`:
- **IMMEDIATELY STOP** editing files in that repository.
- **DO NOT** retry, **DO NOT** call `agy2codex resume`, and **DO NOT** spawn another job on the same repo.
- Inform the user briefly that you saw `human_takeover` for `<jobId>` and have paused all repo actions until they hand control back.

### Step 5: Mandatory Post-`done` Verification

Never accept Codex's `status: "done"` on faith. Before reporting completion to the user, you MUST:
1. Inspect `gitDiffStat` and `gitStatus` from `wait` output AND run `git -C <manifest.workDir> status` and `git -C <manifest.workDir> diff <baseCommit>` to audit scope, code quality, and unintended edits (note: when `--worktree` was used, all edits live in `manifest.workDir`, not the main `manifest.repoRoot` checkout!).
2. Run deterministic verification commands yourself inside `manifest.workDir` (build, typecheck, unit/integration tests, or UI/browser check if UI changed).
3. If verification fails or scope drifted: either fix small issues directly or send a concrete fix list back with `agy2codex resume <jobId> --message "..."` (respecting the 3-round escalation cap).

## Lifecycle Utilities

- `agy2codex models [--json]`: Show effective `agy2codex` default model & service tier, `config.toml` defaults, visible models, reasoning efforts, and short aliases.
- `agy2codex status <jobId>`: Current manifest JSON (with live PID health check).
- `agy2codex list [--active] [--parent <id>]`: List tracked jobs.
- `agy2codex cancel <jobId>`: Mark `cancelled`, stop Codex cleanly, and release the repo lock.
- `agy2codex takeover <jobId> [--exec]`: Safely mark `human_takeover`, stop Codex without waking a retry loop, and print (or `--exec`) `codex resume --all --include-non-interactive <childThreadId>`.
- `agy2codex cleanup [--max-age-hours 24]`: Prune old finished manifests and job artifacts.

## AGY Swarm Discipline

When running inside an AGY Swarm:
- **Workspace isolation is mandatory**: Any Swarm Worker that delegates to Codex MUST have been spawned with `workspace: "share"` (or `"branch"`), OR pass `--worktree` to `agy2codex start`, so Codex edits never collide with other workers or the coordinator's working tree.
- **Maximum depth = 2 layers**: Allow `Coordinator -> Codex` or `Coordinator -> Swarm Worker -> Codex`. Never chain deeper (`Worker -> Sub-worker -> Codex`).
- **No pass-through relays**: The agent invoking `agy2codex` MUST write the concrete spec, triage `need_parent_input`, and perform post-`done` `git diff` + test verification itself—never act as a dumb message forwarder.
