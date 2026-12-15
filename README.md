# agy2codex

**Async cross-agent delegation harness & Antigravity Skill for orchestrating OpenAI Codex CLI from Google Antigravity (`agy`).**

面向 Google Antigravity（`agy`）与 OpenAI Codex CLI 的异步跨 Agent 委托调度器与 Skill，支持持久化会话、Chain-of-Command 多轮协作、仓库单写者锁、原子 `human_takeover` 人类接管，以及开放的 Delegation Manifest v1 协议（可与 [AGYMonitor](https://github.com/kuen54/AGYMonitor) 无缝联动）。

---

## Why agy2codex? / 为什么需要 agy2codex？

- **Zero external dependencies / 零第三方依赖**: Pure Python 3.9+ stdlib CLI + detached supervisor.
- **Persistent sessions, never ephemeral / 持久化会话**: Runs `codex exec` / `codex exec resume` without `--ephemeral` so every job can be resumed across rounds or taken over interactively via `codex resume --all --include-non-interactive <threadId>`.
- **Predictable defaults / 稳健默认策略**:
  - Default model: `gpt-6.3-astra` (with dynamic short aliases `sol`, `astra`, `terra`, `luna` from `~/.codex/models_cache.json`).
  - **Fast mode OFF by default**: Explicitly passes `-c service_tier="default"` so a global `service_tier = "priority"` in `~/.codex/config.toml` never silently burns Fast quota; opt in explicitly via `--fast`.
  - Default mode: `--mode yolo` (non-interactive without approval deadlocks), with optional `--mode workspace`.
- **Single-writer & Worktree safety / 单写者锁与 Worktree 隔离**: Per-repo flock prevents concurrent edits to the same checkout; `--worktree` runs Codex in a managed Git worktree and discovers its real `workDir` from `session_meta.payload.cwd`.
- **Chain-of-Command 4-status contract / 指挥链结构化回传**: Enforces `src/result.schema.json` (`done` / `need_parent_input` / `blocked` / `failed`) so the parent `agy` stays the sole point of contact with the user.
- **Race-safe `human_takeover` / 原子人类接管**: Marks `state: "human_takeover"` under lock *before* signaling Codex, preventing parent retry loops from overwriting or resuming a human-owned session.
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

### 2. Delegate a scoped task / 发起委托任务

```bash
# Default: gpt-6.3-astra + config.toml reasoning effort + Fast mode OFF
agy2codex start \
  --repo /path/to/repo \
  --spec /path/to/spec.md \
  --title "Implement settings modal"

# Wait for terminal state (returns manifest + parsed result + gitDiffStat JSON)
agy2codex wait <jobId> --timeout 600
```

### 3. Override model, reasoning effort, Fast mode, or worktree / 指定模型、推理深度、Fast 模式或 Worktree

```bash
# Alias + explicit effort + opt-in Fast mode
agy2codex start \
  --repo /path/to/repo \
  --spec /path/to/spec.md \
  --model astra --effort high --fast

# Isolated Git worktree (bypasses repo single-writer lock)
agy2codex start \
  --repo /path/to/repo \
  --spec /path/to/spec.md \
  --worktree

# Lighter workspace-write sandbox
agy2codex start \
  --repo /path/to/repo \
  --prompt "Add unit tests for parser" \
  --mode workspace
```

### 4. Multi-round Chain-of-Command resume / 多轮接续

When `wait` exits `0` with `state: "need_parent_input"`, inspect `result.question_for_parent` and reply:

```bash
agy2codex resume <jobId> --message "Use the existing theme tokens in tokens.css."
agy2codex wait <jobId> --timeout 600
```

### 5. Monitor, cancel, takeover, & cleanup / 状态监控、取消、人类接管与清理

```bash
agy2codex status <jobId>
agy2codex list --active
agy2codex cancel <jobId>

# Atomically mark human_takeover, stop background Codex safely, and print interactive resume command
agy2codex takeover <jobId>
# Or jump straight into interactive Codex CLI:
agy2codex takeover <jobId> --exec

# Prune finished manifests/artifacts older than 24 hours
agy2codex cleanup --max-age-hours 24
```

---

## Model & Fast Mode Policy / 模型与 Fast 模式策略

| Setting | Default | CLI Override | Environment Override (Legacy Fallback) |
| --- | --- | --- | --- |
| **Model** | `gpt-6.3-astra` | `--model <slug\|alias\|config\|inherit>` | `AGY2CODEX_DEFAULT_MODEL` (`DELEGATE_CODEX_DEFAULT_MODEL`) |
| **Reasoning Effort** | Inherit `~/.codex/config.toml` (clamped if unsupported) | `--effort <low\|medium\|high\|xhigh\|max\|ultra\|persistent>` | `~/.codex/config.toml` `model_reasoning_effort` |
| **Service Tier (Fast)** | `default` (**Fast OFF**) | `--fast`, `--no-fast`, `--service-tier <fast\|priority\|flex\|standard\|default\|off\|none\|config\|inherit>` | `AGY2CODEX_DEFAULT_SERVICE_TIER` (`DELEGATE_CODEX_DEFAULT_SERVICE_TIER`) |
| **Delegations Store** | `~/.gemini/antigravity-cli/delegations/` | — | `AGY2CODEX_DIR` (`DELEGATE_CODEX_DIR`) |
| **Unknown Model Guard** | Strict when `models_cache.json` exists | — | `AGY2CODEX_ALLOW_UNKNOWN_MODEL=1` (`DELEGATE_CODEX_ALLOW_UNKNOWN_MODEL=1`) |

- **Why Fast mode is OFF by default / 为什么默认关闭 Fast 模式**: Even if you enable `service_tier = "priority"` in `~/.codex/config.toml` for interactive use, automated background delegations explicitly pass `-c service_tier="default"` unless you opt in with `--fast` (or `--service-tier config` / env override). Settings chosen on `start` are persisted and carried forward automatically on `resume`.

---

## Chain-of-Command Workflow / 指挥链协作协议

```text
Human User <──> Parent AGY (Architect & Verifier) <──> agy2codex <──> Codex CLI (Worker)
```

1. **Parent writes a structured Spec**: Goal, UI/design tokens (if applicable), Allowed Files, Forbidden Actions, Deterministic Verification Commands.
2. **Codex returns strict JSON** (`src/result.schema.json`) with one of four statuses: `done`, `need_parent_input`, `blocked`, or `failed`.
3. **Autonomous triage**: On `need_parent_input`, parent AGY resolves technical questions directly via `agy2codex resume` and escalates to the user only for genuine product/UX trade-offs, irreversible out-of-spec actions, or when `round >= 3` without convergence.
4. **Hard-stop on `human_takeover`**: If the user runs `agy2codex takeover <jobId>`, parent AGY immediately halts all edits and retries on that repository.
5. **Mandatory verification**: Parent AGY audits `git diff <baseCommit>` in `manifest.workDir` and independently runs verification commands before reporting completion.

---

## AGYMonitor Integration (Open Delegation Manifest v1)

`agy2codex` writes atomic manifest files to `~/.gemini/antigravity-cli/delegations/<jobId>.json` conforming to **Open Delegation Manifest v1** (`"schemaVersion": 1`, `"harness": "agy2codex"`):

- Links child Codex sessions (`CDX`) directly beneath their parent Antigravity conversation (`AGY`) in [AGYMonitor](https://github.com/kuen54/AGYMonitor).
- Streams live progress (`lastTool`, `lastEventAt`, `state`, `round`) and bubbles `need_parent_input` / `blocked` / `failed` attention states to the parent.
- Enables one-click **Copy Takeover Command** (`agy2codex takeover <jobId> && codex resume --all --include-non-interactive <threadId>`) and unified cross-surface visibility across Antigravity CLI, Desktop, and IDE.

---

## AGY Swarm Discipline / Swarm 协同规范

When delegating from an Antigravity Swarm:
- **Workspace isolation is mandatory**: Any Swarm Worker calling `agy2codex` must run in its own `workspace: "share"` (or `"branch"`), or pass `--worktree` to `agy2codex start`.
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
│   └── agy2codex               # Symlink-safe executable CLI entrypoint
├── src/
│   ├── agy2codex.py            # Core CLI & detached supervisor (stdlib-only)
│   └── result.schema.json      # 4-status Chain-of-Command output schema
├── skills/
│   └── codex-worker/
│       └── SKILL.md            # Antigravity skill definition
├── tests/
│   └── test_agy2codex.py       # Unit & mock-process lifecycle test suite
├── install.sh                  # Idempotent macOS/Linux installer
├── DESIGN.md                   # Architecture, state machine, locking & manifest v1
├── README.md                   # Bilingual user documentation
└── LICENSE                     # Apache-2.0
```

## License

Apache License 2.0 — see [LICENSE](LICENSE).
