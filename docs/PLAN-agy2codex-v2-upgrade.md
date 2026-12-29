# 技术方案：`agy2codex` 安全底座加固与跨模型上下文编排升级（v2）

> **状态**：v2（已通过 Swarm 双路 **Codex `gpt-6.3-astra --effort high --mode readonly`** 源码级评审，全部 34 项 P0 阻塞问题已完成结构性收口，待审批后实施）  
> **目标仓库**：`agy2codex`（基线提交 `d28d0f20`）  
> **本地 Codex 协议核验**：`codex-cli 0.180.0-alpha.5.1`（已从本机 `codex app-server generate-json-schema` 核实：`thread/inject_items`、`thread/fork`、`turn/steer.clientUserMessageId`、`UserMessageThreadItem.clientId`、`contextCompaction`、`ThreadTokenUsage.modelContextWindow` 均原生支持）  
> **配套调研**：[RESEARCH-hybrid-agent-orchestration.md](./RESEARCH-hybrid-agent-orchestration.md)

---

## 一、改造目标与 4 项核心架构收口

本次改造分两条主线：**主线 A（P0 安全底座与控制可靠性）** 和 **主线 B（跨模型上下文编排与传递）**。初版草案经过双路 Astra 6.3 (`high`) 评审后，我们没有靠打零散补丁应付 34 项 P0 发现，而是直接做了 **4 项结构性模型合并**：

1. **单一 Checkout 状态机（杜绝 `locks/` + `leases/` 双轨脑裂与 AB-BA 死锁）**：把写锁、多只读集合、`human_takeover`（分 `manual` / `exec` 与 `epoch`）、`abandon` 隔离区（`quarantine`）与删除预留（`deleteReservation`）收敛到**同一份 checkout 状态文件**，全局强制单一锁序：`sorted checkout lock(s) -> sorted manifest lock(s)`（回执锁永不嵌套在 manifest/checkout 锁之内）。
2. **不可变每轮提交记录 + 单次读字节验证器**：每轮终态随 Manifest 原子写入不可变 `round-<N>-record.json`；`wait`/`read`/`handoff`/`pitfalls` 共用一次 `read_bytes()` 验证器完成 SHA-256 + UTF-8 解码 + JSON 解析 + 按轮版本化 Schema 校验，彻底消除 TOCTOU 与历史轮次伪证。
3. **Turn 生命周期协调器 + 幂等回执 + Steer 非节流状态机**：`JobControlServer` 限制 `steer` 并发并为 `ping`/`interrupt` 预留专用通道；`--request-id` 先于生命周期检查执行幂等查表并缓存 `{exitCode, response}`；`steer` 状态机兼容乱序早到通知，严格分离 RPC 结果与消费观察结果。
4. **精确协议口径与零冲突执行 DAG**：修正 `contextWindowFillPct` 缓存双计、`handoff` 双上限（独立 token + 最终序列化 UTF-8 字节）、`thread/inject_items` 官方角色编码与 `-32600/-32601` 安全降级、`fork` 冻结已完成 `lastTurnId` + 补齐 `preSubmitTurnIds` 防提前解锁；重排 Phase 0 与 3 条并行 Track 的文件所有权。

### 明确 Non-Goals（本版本不做）
- 不引入常驻多租户 SQLite Daemon 或单连接多线程 `app-server` 多路复用。
- 不开放破坏性工作区自动 `rollback` 或自动 `merge`。
- 暂不接入第二个非 Codex Provider（ACP v2 / Claude SDK），仅通过模块拆分保持演进边界清晰。

---

## 二、详细技术设计

### 2.1 Phase 0：冻结共享原语、版本化 Schema 与不可变轮次契约（串行前置）

- **独占文件**：`src/agy2codex_common.py`、`src/result.schema.json`、`tests/test_common.py`
  - 全部采用顶层 sibling import，兼容 `install.sh:5-30` 与 `bin/agy2codex:8-13`；在 `agy2codex.py` 保留 `atomic_write_json` 等 re-export，保证现有 monkeypatch 故障注入测试零破坏。
- **核心设计**：
  1. **原子 I/O 与无掩盖的类型化 JSON 读取**：
     - 收口 `atomic_write_text` / `atomic_write_json`、`SCRUBBED_CHILD_ENV_VARS`、`build_child_codex_env()`、`_unwrap_shell_command()`。
     - `read_json_typed(path) -> JsonReadResult(status: "missing"|"valid"|"corrupt"|"io_error", data, error)`：直接 `open()`，仅 `FileNotFoundError` 判 `missing`，**禁止先调 `path.exists()` 掩盖权限或 I/O 异常**。
  2. **单一协议模板生成器**：
     - 由同一份权威模板生成 `exec` 完整 footer 与 `app-server` 完整 `developerInstructions`（完整保留 `question_for_parent/options`、`blocker_reason`、逐项 `verification` 退出码、`files_changed`、`discovered_invariants`、`tried_and_rejected` 及 `start/resume/fork` 语义）。
     - `app-server` 模式下 user prompt 尾部仅保留 2 行紧凑提醒，消除双重契约注入又不损失约束强度。
  3. **版本化结果 Schema（v1 7 字段 vs v2 9 字段）与单次读字节验证器**：
     - `src/result.schema.json` 升级为 **v2（9 字段）**，保持 `additionalProperties: false` 且全部属性列入 `required`，新增：
       - `discovered_invariants`: `array<string>`（`maxItems: 8`, `maxLength: 240`）—— 本轮新确认的关键代码库不变量/隐含约定（优先带 `file:line`）。
       - `tried_and_rejected`: `array<string>`（`maxItems: 6`, `maxLength: 240`）—— 尝试过但走不通的方案与简短根因，防下游重踩旧坑。
     - `agy2codex_common.py` 同阶段同步定义 `RESULT_SCHEMA_V2`（单测断言与 `src/result.schema.json` 等价），并提供不含 `maxItems`/`maxLength` 的兼容 wire 投影（防微调模型拒绝限制关键字，本地仍强校验上限）。
     - **严格版本化读取**：
       - 历史 `schemaVersion == 1`（7 字段）：按 7 字段校验且**不原地改写返回对象**（保护现有单测精确相等断言），仅在消费层（`read`/`handoff`）按空数组读取。
       - 新轮次 `schemaVersion == 2`（9 字段）：强制 9 字段齐备，且 `need_parent_input` 必须含非空 `question_for_parent`、`blocked` 必须含非空 `blocker_reason`。
     - **单次读字节验证器 `verify_committed_result_bytes(...)`**：一次 `read_bytes()` 完成 `missing / io_error / decode_error / digest_mismatch / schema_invalid / status_mismatch / ok` 判定，零 TOCTOU；辅助文件保持现有 `result.json` 命名。
  4. **不可变每轮提交记录 `round-<N>-record.json`**：
     - 每轮 finalize 原子落盘：`round`、`runId`、`state`、`committed: bool`、`schemaVersion`、`resultPath`、`resultSha256`、`turnId`、`usage`、`compactionCount`、`baseCommit`、`diffStatFromBase`、`endedAt`。

---

### 2.2 Track 1A：单一 Checkout 状态机、坏锁防御、`StopEvidence`、`abandon` 与安全清理

- **独占文件**：`src/agy2codex_workspace.py`、`tests/test_workspace_safety.py`
- **A1. 单一 Checkout 状态机**：
  - 复用并升级 `<delegations_dir>/locks/<sha256(realpath(checkout_root))[:16]>.json`（兼容旧版单写者锁自动升级），全局唯一锁序：`sorted checkout lock(s) -> sorted manifest lock(s)`：
    ```json
    {
      "lockSchemaVersion": 2,
      "checkoutRealpath": "/abs/realpath/to/checkout",
      "writer": { "jobId": "...", "runId": "...", "pid": 123, "pidStartTime": "...", "acquiredAt": "..." },
      "readers": { "cdx-ro-1": { "runId": "...", "pid": 456, "pidStartTime": "...", "acquiredAt": "..." } },
      "takeover": { "kind": "manual | exec", "jobId": "...", "epoch": "tk-...", "pid": null, "pidStartTime": null, "acquiredAt": "..." },
      "quarantine": { "jobId": "...", "reason": "...", "physicalStopProven": false, "remoteThreadId": "...", "quarantinedAt": "..." },
      "deleteReservation": { "jobId": "...", "reservedAt": "..." }
    }
    ```
  - **并发只读与托管树保护**：多个 `--mode readonly` 独立写入/清理 `readers[jobId]`，互不阻塞，但**阻止 `cleanup` 删除该托管工作树**；`--repo` 指向他人托管工作树（含子目录）时 mutating `start` 默认拒绝；`exec --worktree` 发现真实目录后立即登记 checkout 状态；`--force-worktree` 仅跳过脏/孤立 HEAD 内容检查，**绝不跳过活跃占用或 `quarantine` 检查**。
  - **`human_takeover` 分型与防绕过**：
    - `manual` takeover（无 `--exec`）：无可靠 PID，**仅允许显式 `agy2codex handback <jobId>` 解除**（永不因空 PID 或超时失效）。
    - `exec` takeover（带 `--exec`）：登记 `epoch` 与继承 PID/启动时间；`takeover` 在同一 checkout 锁事务内把 `writer` 原子切换为 `takeover`（消灭释放旧锁后的空窗）。
    - 新增只读预览 `agy2codex takeover <jobId> --print-only`；`resume --force` 严禁绕过活跃 `takeover`。
- **A2. 语义级坏锁防御**：
  - 所有安全关键锁/manifest 读取强制走 `read_json_typed()` + 语义 Schema 校验（合法 JSON `{}` 或缺必要字段均视为 `corrupt`），遇到 `corrupt` / `io_error` 一律 **Fail Closed**。
  - 新增 `agy2codex cleanup --repair-corrupt-lock <repo>`：在持有 checkout 锁下二次核验损坏且全扫所有 manifest 确认零活跃/未确认停止/takeover 引用后才允许清理。
- **A3. 统一 `StopEvidence` 与 `abandon` 隔离区**：
  - `cancel`、`takeover`、`resume`、`cleanup`、双 supervisor `finally` 统一走 `evaluate_stop_evidence()`（记录 `childStopped`、`treeVerdict`、`killDelivered`、`remoteStatus`）。
  - 新增 **`agy2codex abandon <jobId> [--reason "..."]`**：物理停机未证实时，写 `state: "cancelled"`、`abandoned: true`，并**在 checkout/远端线程挂 `quarantine` 隔离记录而非直接解锁**，防残留进程与新任务并写；确认安全后用 `agy2codex cleanup --clear-quarantine <repo|jobId>` 解除。
- **A4. Git 基线与清理顺序安全**：
  - `cmd_start` 通过真实参数 **`ref=base_commit`** 传给 `create_managed_worktree`（处理 unborn HEAD / 非 git 目录），回读 `HEAD` 核验一致并记 `baseDirty`。
  - `cleanup` 先 `unlink(manifest)`，成功后再删 `jobDir`（失败记入 `partialFailures`，绝不留下「`done` manifest 指向已删结果」的死记录）；保留 `--dry-run` 下的 `removedJobs` 统计兼容旧测试。

---

### 2.3 Track 1B：幂等回执、`app-server` 执行引擎（Steer / Inject / Fork / Prune / 遥测）与 IPC 加固

- **独占文件**：`src/agy2codex_receipts.py`、`src/app_server_backend.py`、`tests/test_app_server_backend.py`
- **B1. 幂等命令回执 `agy2codex_receipts.py`**：
  - 支持 `start`、`resume`、`steer`、`handoff`、`fork` 的 `--request-id <id>`（`handoff --dry-run` 严禁消费回执）。
  - `payloadHash` 仅对规范化用户意图计算（`realpath(--repo)`、spec/message 文本内容哈希、图片内容 SHA-256、归一化模型与 tier，排除动态 `HEAD`/round）。
  - **先于生命周期检查查表**，缓存完整 `{exitCode, response, jobId, round, runId, turnId}`；崩溃恢复区分 `pre_spawn` 与 `dispatched_uncertain`（后者保留 `unknown` + `jobId` 引导查 `status`）；损坏回执 fail-closed；`cleanup --max-age-hours 0` 保护仍关联活跃/未完结 job 的回执。
- **B2. `turn/steer` 非节流消费状态机**：
  - 在 `NotificationNormalizer` 内独立按 `(jobId, runId, threadId, turnId, clientId)` 追踪，支持 `item/started` / `item/completed` / `turn/completed` 早于 RPC ACK 到达的乱序场景。
  - 分离 RPC 结果（`acked | rejected | rpc_timeout | disconnected`）与消费观察结果（`delivered | not_observed | unverifiable`），支持 `thread/read` 辅助核证，老版 Codex 不回显 `clientId` 时标 `unverifiable` 而非误报 `undelivered`。
  - 保留旧 `steer` 流事件兼容 `watch`，新增增量 `steer.delivery` 事件并落盘 `manifest.steerReceipts`。
- **B3. `JobControlServer` 防头阻塞与 Turn 生命周期协调器**：
  - Turn 生命周期显式经历 `accepting -> interrupting -> closing -> closed`：限制 `steer` 并发 ≤ 2 + 短写超时（3s），为 `ping`/`interrupt` 预留专用准入通道；部分写入污染传输时立即断连；停机严格按 `turn -> closing → 停止 control server 并 join 所有 handler 线程 → 排空 normalizer → 关闭 client` 顺序执行。
  - `update_manifest_locked` 返回显式状态（`updated | noop_fenced | missing_manifest`）；若 `turn/start` 发出后 `controlSocketPath`/`activeTurnId` 注册失败，立即撤销自动审批并主动 `turn/interrupt` + 核验停止。
  - 共享传输边界统一拒绝相对路径 `unix://relative.sock`（覆盖 `start` 及继承 URL 的 `resume`/`fork`/`probe`）。
- **B4. `app_server_backend.py` Runner 扩展与精准遥测**：
  - **上下文遥测**：实测本机 Codex `last.inputTokens` 已包含 `cachedInputTokens`，故按 `contextWindowFillPct = round(last.totalTokens / modelContextWindow * 100, 1)` 与 `lastInputFillPct = round(last.inputTokens / modelContextWindow * 100, 1)` 计算（绝不重复加缓存/推理）；单轮增量按可信基线做差（fork/重置标 `null`）；`compactionCount` 按 `(threadId, turnId, item.id)` 仅对 `item/completed` 去重计数并在 finalize 强制落盘。
  - **`thread/inject_items`（用于 `handoff`）**：`AppServerRoundConfig` 显式支持 `session_op: "start" | "resume" | "handoff_inject" | "fork"`；按 Codex 官方角色编码（`user -> input_text`、`assistant -> output_text`，或单一结构化 `user` 数据项）；仅在确认未执行的未知方法错误（`-32601` 或反序列化未知方法 `-32600`）时降级内联；超时/断连后标 `inject_uncertain` 隔离该线程，交付成功前禁止普通 `resume`。
  - **`thread/fork`（用于 `fork`）**：核验 `codexHome` / `appServerUrl` 存储身份；只读 `thread/read` 验证源线程与**已完成**的 `lastTurnId`（禁止对 in-progress turn 分叉，默认也冻结当前最新已完成 `lastTurnId`）；`ephemeral=false`；校验返回 `newThreadId != sourceThreadId`；**提交首轮 `turn/start` 前强制读取并持久化完整 `preSubmitTurnIds`**（缺失/省略则标 `unknown`，彻底修复 `probe_unix_turn_status` 提前解锁漏洞）；`effort`/`sandboxPolicy`/`disabledPluginIds`/`outputSchema` 通过首轮 `turn/start` 下发。
  - **后端 Prune 作用域解耦**：`remove_managed_worktree(..., prune_repo: bool = False)` 将 `_unlock_and_prune` 全仓 prune 参数化，定向 `--worktree-only` 传 `False`。

---

### 2.4 Track 2A：上下文引擎（`read`、`handoff` 双预算引擎与安全 Mini-Kibitzer）

- **独占文件**：`src/agy2codex_context.py`、`tests/test_context_handoff.py`
- **C1. 双上限 `handoff` 预算与冻结包引擎**：
  - 同时强约束独立 **Token 上限**（`--max-handoff-tokens`，默认 `16,000`，范围 `1,024..64,000`）与**最终序列化 UTF-8 字节上限**（`--max-handoff-bytes`，默认 `64,000` 字节，按 CJK 多字节与 JSON 转义后的真实最终字节数核验）。
  - 优先级：原目标 + `discovered_invariants` + `tried_and_rejected` > 最新 `verification` 尾 `2,000` 字符 + `files_changed` / `diffStatFromBase` > 近期轮次对话 > 省略指针；彻底剥离 reasoning trace 与原始大工具载荷。
  - 若新 Prompt + 附件本身已超过目标窗口扣除工作预留的安全空间，直接拒绝并提示缩减；`--dry-run` 与真实交付共享同一份冻结包；`--from-round N` 严格限定仅读取 `<= N` 的已提交轮次记录。
- **C2. 分后端免锁 `read` 解析器**：
  - 严禁调用写操作或 `reconcile_manifest_liveness`；基于已打开 FD 按完整 UTF-8 行有界读取。
  - `app-server` 按 `(round, threadId, turnId, itemId)` 合并 `started` + `delta` + `completed`（不丢仅在 delta 出现的命令输出）；`exec` 读 `round-<N>-events.jsonl`。所有指针统一作用域为 `(round, view, id)`（如 `r2:cmd:cmd-1`）；`--max-bytes` 小于最小信封直接报错拒绝。
- **C3. 安全 Opt-in Mini-Kibitzer**：
  - **默认关闭**，通过 `--include-pitfalls <jobId | same-lineage>` 显式开启（绝不对无关分支/工作树或 `--mode readonly` 评审自动注入）。
  - 仅消费已提交的 `discovered_invariants` 与 `tried_and_rejected`（默认不转发原始 stderr），按后续成功记录淘汰过期项，以带来源标签的非指令数据块纳入统一序列化字节预算。

---

### 2.5 Phase 2：CLI 集成总装、回归验证与文档更新

- **独占文件**：`src/agy2codex.py`、`tests/test_agy2codex.py`、`DESIGN.md`、`README.md`、`skills/codex-worker/SKILL.md`
- **核心接入**：
  - 注册新子命令 `abandon`、`handback`、`read`、`handoff`、`fork`，以及 `--request-id`、`--include-pitfalls`、`takeover --print-only`、`cleanup --repair-corrupt-lock` / `--clear-quarantine`。
  - 接入严格结果完整性检查（已提交结果损坏/缺失/不匹配时 `wait` 保持单 JSON stdout 并强制 `exit 1`，保留历史旧版兼容）。
  - 强制 `handoff`/`fork` **默认不提升源权限**（`readonly` 源不得静默升为 `yolo`），显式记录源/目标 checkout SHA 与脏状态，绝不继承源 `managedWorktree` 所有权；`_prep_resume` 同步清空旧 `tokenUsage` 与 `roundTokenUsage`。
  - 同步更新 mock 夹具、文档与全量回归测试 + 可选真实本机 `codex-cli 0.180.0` 冒烟验证。

---

## 三、零冲突并行执行 DAG（批准后直接开 Swarm 实施）

```mermaid
flowchart TD
  P0["Phase 0 (串行前置): agy2codex_common.py + result.schema.json + test_common.py"]
  T1A["Track 1A (并行): agy2codex_workspace.py + test_workspace_safety.py"]
  T1B["Track 1B (并行): agy2codex_receipts.py + app_server_backend.py + test_app_server_backend.py"]
  T2A["Track 2A (并行): agy2codex_context.py + test_context_handoff.py"]
  P2["Phase 2 (集成总装): agy2codex.py + test_agy2codex.py + DESIGN/README/SKILL"]

  P0 --> T1A
  P0 --> T1B
  P0 --> T2A
  T1A --> P2
  T1B --> P2
  T2A --> P2
```

- **执行纪律**：所有编码、集成与验收评审一律使用 Codex **`gpt-6.3-astra --effort high`**（绝不降级 `medium`）；Track 1A / 1B / 2A 分别在独立 `--worktree` 并行开发，文件白名单 100% 互斥；Phase 2 合并后在主仓串行跑全量 `unittest` + 真实本机 `codex-cli` 冒烟验证 + 独立 `--mode readonly` 分片验收评审。

---

## 四、关键验收测试清单与 Astra 6.3 (`high`) 评审摘要

### 确定性验收矩阵
1. **基线零回归**：原有 166 项测试 100% 通过（含旧版 7 字段结果、历史无 `committedResultSha256` manifest、`dc.atomic_write_json` monkeypatch 夹具、`--dry-run` 计数）。
2. **P0 安全故障注入**：跨 job 托管树删前拦截（含 `--force-worktree`）、坏/空 JSON 锁 fail-closed、`manual`/`exec` takeover 拦截与 `handback`、`abandon` 挂 quarantine、单次读字节防 UTF-8 崩/篡改/TOCTOU、慢 `steer` 下 `interrupt` `< 2s` 响应、幂等 `--request-id` 命中缓存与异载荷拒绝、乱序 `steer` 回执与 `unverifiable` 分离。
3. **上下文编排验证**：`contextWindowFillPct` 不重复计入缓存、`compactionCount` 按完成态去重、`handoff` 双上限（含 CJK 多字节）+ `thread/inject_items` 编码与 `-32600/-32601` 降级、`read` 免锁分后端合并与 `(round,view,id)` 指针、`fork` 冻结已完成 `lastTurnId` + 完整 `preSubmitTurnIds` 防提前解锁、opt-in Mini-Kibitzer 跨分支隔离。

### Astra 6.3 (`high`) 双路评审收口摘要
- **Track A（安全/锁/IPC，16 P0 / 2 P1 → 全部收口）**：合并 `locks/`+`leases/` 为单一状态机与全局锁序；拆 `manual`/`exec` takeover；语义校验坏锁；`abandon` 挂 quarantine；修正 `create_managed_worktree` `ref=` 签名、后端 `prune_repo` 与 `cleanup` 先删 manifest 再删 `jobDir`；引入 Turn 生命周期协调器与专用 `interrupt` 通道；校验继承 `unix:///`。
- **Track B（回执/上下文/协议/DAG，18 P0 / 4 P1 → 全部收口）**：实测纠正 `contextWindowFillPct` 缓存双计；改 Mini-Kibitzer 为 opt-in 防跨任务指令注入；引入不可变 `round-<N>-record.json`；修正 `handoff` 双上限与 `thread/inject_items` 官方编码/`-32600` 降级；冻结 `fork` `lastTurnId` 与完整 `preSubmitTurnIds`；统一 Phase 0 Schema 归属与 Track 1B Runner 归属。
