# 混合模型 Agent 编排调研：T3 Code、Orca 与主流生态是怎么做的？

> **调研说明**  
> 本调研结合了 **Gemini Neon (High)** 的生态广度扫描与 **GPT-6.3-Astra (`medium`)** 的源码级拆解，直接核验了截至 2026 年 12 月的开源代码（`pingdotgg/t3code`、`stablyai/orca`、`BloopAI/vibe-kanban`）、公开协议（ACP v2、MCP Tasks、Codex `app-server` v2、Claude Agent SDK）以及本地 `agy2codex` 实现。  
> 本文重点把**「这些产品到底怎么编排多模型、怎么在模型之间传递和管理上下文」**用直白的话讲清楚，并对照出 `agy2codex` 真正值得学什么、以及哪些坑不要踩。

---

## 一、先建立心智模型：2026 年的编程 Agent 为什么分成了三层？

过去我们习惯把 AI 编程当成「一个 IDE 里的聊天框」，但 2026 年大家都在同时用好几家模型（比如用 Gemini / Claude 做全局规划与评审，用 Codex 做深度实现和疑难排错，用快模型做代码搜索）。要让不同厂商的模型协同干活，行业逐渐收敛出一个清晰的三层架构：

```text
┌──────────────────────────────────────────────────────────────────────┐
│  第 3 层：编排器 / 控制面（“餐厅总控”）                                 │
│  T3 Code / StablyAI Orca / Antigravity Swarm / Vibe Kanban / acpx    │
│  管任务拆解、跨模型派发、上下文交接、Worktree 隔离、审批路由、崩溃恢复     │
├──────────────────────────────────────────────────────────────────────┤
│  第 2 层：Agent Harness（“厨房”）                                      │
│  Codex CLI (app-server) / Claude Code (SDK) / OpenCode / Gemini CLI  │
│  管工具执行、文件读写、命令沙箱、会话持久化、模型自身上下文压缩             │
├──────────────────────────────────────────────────────────────────────┤
│  第 1 层：底层模型循环（“厨师”）                                        │
│  GPT-6.3-Astra / Claude 5.5 / Gemini Neon 等推理与工具调用循环          │
└──────────────────────────────────────────────────────────────────────┘
```

支撑这三层打通的，是三条各司其职的协议通道（**主流项目早已淘汰了对 Claude / Codex 终端界面的正则刮屏**）：

1. **原生强协议（保真度最高）**：比如 Codex 的 `app-server` v2（JSON-RPC）、Claude Code 的官方 Agent SDK / `stream-json`、OpenCode 的 HTTP + SSE 服务。能用到中途插话（`steer`）、原生历史注入、会话分叉（`fork`）等全部能力。
2. **ACP v2（Agent Client Protocol，跨厂商统一标准）**：由 Zed 和 JetBrains 牵头，定位类似「编程 Agent 界的 LSP」。如果不想给每家 CLI 写一套适配器，接一个 ACP v2 就能同时连上 Gemini CLI、Antigravity、OpenCode、Cursor 以及社区维护的 `codex-acp` / `claude-agent-acp`。
3. **MCP（Model Context Protocol，控制面总线）**：如果说 ACP 是「总控台怎么驱动一个工人」，那 MCP 就是「工人怎么反过来调用总控台的能力」（比如让一个模型去派发另一个模型、读写别的线程、向父级提问）。

**核心共识：上下文编排难的从来不是「怎么把两段话拼在一起」，而是解决四个根本矛盾：**
- **隔离 vs 共享**：传太少，下游模型不了解背景、重复踩坑；传太多，上游的废话、报错垃圾和思维惯性会污染下游判断（尤其是做独立 Code Review 时）。
- **省 Token / 吃缓存 vs 防腐烂**：一直在同一个线程里 `resume`，上下文飙到 150k–240k 后模型会变笨变慢；重开新线程又丢失了之前的探索成果和 Prompt Cache。
- **结构化 vs 原始日志**：工具执行动辄吐出几万字日志，全塞进上下文会立刻撑爆；只写两句总结又会丢失关键的报错栈和 `file:line` 证据。
- **跨模型语言不通**：A 模型的推理过程（reasoning trace）、内部工具格式，B 模型根本看不懂，甚至会当成噪声。

下面我们直接看 T3 Code、Orca 和其他主流产品是怎么解这四道题的。

---

## 二、T3 Code (`pingdotgg/t3code`)：把「上下文预算、按需反查与原生注入」做到极致

T3 Code 是 Ping Labs（Theo 团队）开源的本地多模型总控台。它的核心哲学是**纯粹的结构化协议控制面**：用 Effect TS + SQLite 事件溯源管理所有线程，把 Codex、Claude Code、Antigravity、OpenCode、Cursor 全都抽象在统一的 `ProviderAdapter` 背后，并且把**自己暴露成一个本地鉴权 MCP Server (`/mcp`)**，自动注入进每一个运行中的 Agent 会话里。

### 2.1 它怎么区分「派活给别人」和「换个模型接着聊」？

T3 Code 在源码里把这两种场景切得非常干净，**绝不混为一谈**：

1. **场景 A：跨模型派活（`delegate_task` MCP 工具）—— 刻意「零历史隔离」**
   - 当主线程（比如 Claude 或 Antigravity）通过 `/mcp` 调用 `delegate_task` 派一个子任务给 Codex 时，T3 Code 的工具契约明确规定：**子任务只收到你写的 `task` 描述，完全不继承父线程的聊天历史**。
   - **为什么这么设计？** 避免父线程里几万字的试错过程和主观假设污染子模型。子任务会成为一个独立可追踪的子线程，可以跑在任何模型、独立 Git worktree、甚至另一台远程机器上。
   - **权限单调递减**：子任务的权限模式永远不能高于父线程（父线程是受限模式，绝不允许派一个 Full Access 的子任务偷偷提权）。

2. **场景 B：中途换模型 / 线程快爆了 / 跨模型分叉（Portable Context Handoff）——「硬预算筛选 + 按需反查」**
   - 当你在同一个任务里把 Claude 切到 Codex，或者当前会话快触及上下文上限时，T3 Code 不会傻傻地把全部聊天记录糊过去，而是跑一套极其精细的 `ContextHandoffService` + `handoffBudget` 流程：
   - **第一步：先算硬预算（绝不截断用户的新指令）**
     - 历史摘要默认最多给 `16,000 tokens`（硬上限 `64 KB`）。
     - 还要从目标模型的上下文窗口里先扣掉：**你这次新发的消息（一字不删）** + **附件保守估算（每张图按 8,192 tokens、其他附件按 4,096 tokens）** + **留给新模型干活的余量（至少 16,000 tokens 或窗口的 25%）**。
     - 剩下的空间才是历史上下文真正能用的配额。
   - **第二步：按信息密度从高到低装袋，主动「剥垃圾」**
     - **最优先保留**：最初的任务需求、最近几轮的用户/助手对话（包含被打断轮次的半成品），以及用户手工划选的代码行批注、页面元素标注。
     - **高密度压缩命令输出**：所有终端命令的执行结果，**只保留最后 2,000 个字符**（前面加 `[truncated]`）。理由非常务实——编译报错、测试失败堆栈和最终结论几乎永远出现在输出的**尾部**。
     - **彻底剥离的垃圾**：模型内部的思考过程（reasoning trace）、大段原始工具调用入参和返回值（统一折叠成一句 `Tool call: <name> (arguments and result not included)`）、历史附件文件。
   - **第三步：用「指针」代替「全量塞」—— 忘了细节自己去查**
     - T3 Code 敢大胆删掉原始工具输出和旧轮次，是因为每条保留下来的摘要都会挂上元数据标签：`[Historical assistant; thread=...; run=...; item=<itemId>]`。
     - 接棒的新模型如果真觉得某次被删掉的工具结果很关键，可以直接调用 MCP 工具 **`t3_thread_read`**，拿着 `itemId` 按页或按字符偏移量**按需精准拉取**。这叫 **Pointer-Based Pull（指针按需拉取）**，彻底打破了「塞太满爆窗口、塞太少丢信息」的死循环。
   - **第四步：按目标模型选最佳注入方式**
     - 如果接棒的是 **Codex**：T3 Code 不会把历史拼成一大坨普通文本，而是直接调用 Codex `app-server` 的原生接口 **`thread/inject_items`**，把筛选后的历史条目直接写进 Codex 线程的模型可见历史里（如果碰到老版本 Codex 不支持该接口，再优雅降级为内联文本）。
     - 如果接棒的是其他模型：则渲染成带角色归属标注的内联上下文块。

### 2.2 T3 Code 还有 4 个非常聪明的编排设计

1. **零停顿后台预压缩（`claudePreparedCompaction`）**：
   - 平时模型触发 `/compact` 时，整个会话要卡住干等几十秒。T3 Code 会在主线程还在正常干活的时候，偷偷把聊天记录截到上一个已完成节点复制一份副本，在后台独立跑压缩；等主线程这一轮干完，只把切点之后新增的那一点尾巴重放上去，直接无缝切到压缩后的线程。
2. **子代理提问自动唤醒父线程（`DelegatedTaskQuestionReactor`）**：
   - 当子任务在执行中触发 `requestUserInput` 提问时，T3 Code 不会让子任务干等人类，而是自动往父线程排队发一条唤醒消息，让父线程调用 `t3_pending_request` 读题并回答（注意：父线程只能回答澄清类问题，**不能越权替人类批准危险权限**）。如果父线程还没醒过来、人类就已经把问题答了，T3 Code 会自动撤销那条多余的唤醒。
3. **Steer 送达回执（`CodexSteerReceipts`）**：
   - T3 团队踩过一个非常隐蔽的真实坑：给 Codex `app-server` 发 `turn/steer`（中途插话），就算 JSON-RPC 返回成功了，如果刚好撞上 `Stop` 或轮次结束，这条插话依然可能**被静默吃掉、模型根本没读到**！
   - 所以 T3 Code 会给每条 `steer` 挂上 `clientUserMessageId`，标记为 `pending`，**只有等到 Codex 真正吐出一条 `clientId` 匹配的 `userMessage` 事件时才算 `delivered`**；如果没读到就被中断了，自动把它重排成下一轮独立消息。
4. **密文卡（`request_secret`）与 4 泳道任务队列**：
   - Agent 需要密钥/Token 时不让用户贴进聊天记录，而是弹一张私有输入框，通过一次性临时文件把密钥递给命令，**密钥永不进入大模型上下文和日志**。
   - 后台副作用拆成 `control`（停止/回滚）、`turns`（模型执行）、`titles`、`housekeeping`（检查点/清理）4 条独立泳道，保证一个卡死的模型轮次永远堵不住用户的「停止」按钮。

---

## 三、StablyAI Orca (`stablyai/orca`)：CLI 任务图 + 推送信箱 + 极硬核的系统边界

很多人第一眼以为 Orca 只是个「能开很多 Worktree 终端分屏的 Electron 套壳」，但读完源码会发现它其实非常硬核。它同时维护了**两套执行平面**：
- **终端平面（PTY）**：底层用 Rust 写了一个脱离式 PTY 宿主（`orca-terminal-host`），支持任何 CLI 工具，App 崩溃重启、甚至 JS 守护进程热升级时终端都能**零丢字节无缝接管**。
- **结构化聊天平面**：原生接了 Codex `app-server`、Claude Agent SDK、Pi/Muse，而且与 T3 Code「通用 ACP 绝不写厂商补丁」相反，Orca 极其务实——直接写了 **~20 个厂商专属 ACP 方言（`acp-dialects`）**（包括 Antigravity、Cursor、Gemini、OpenCode、Grok 等），把每家的配额提示、子会话、提问和取消都精准接进来。

### 3.1 Orca 的跨模型上下文编排逻辑是什么？

跟 T3 Code 靠注入 `/mcp` 不同，Orca 选择了一套**完全不挑客户端的「CLI + 推送信箱 + SQLite 任务图」架构**：

1. **用「版本匹配的动态 Skill」替代静态长 Prompt**
   - Orca 不在每个 Agent 里硬塞一份几百行的固定编排说明书，而是只给一个极短的引导桩，让 Agent 启动时执行 `orca orchestration skills get` 按需拉取和当前宿主机二进制**版本严格一致**的操作手册（比如遇到故障恢复时才按需加载 `recovery-and-cleanup` 参考页），省上下文又绝不会文档过时。
2. **上下文通过「自包含 Spec 文件 + DAG 依赖 + 推送信箱」流转，严禁轮询**
   - 协调者把大需求拆成 SQLite 里的 `Run → Task（支持 --deps 依赖图）→ Dispatch（单次执行尝试）`。
   - 派发给下游 worker 时，强制通过 `--spec-file` 传一份自包含任务书（明确禁止用 shell heredoc `<<`，防止卡死终端）。
   - **核心亮点——零轮询推送唤醒**：Orca 严禁父 Agent 写循环去 `sleep` 查进度，而是要求「把并行任务派出去后，**直接结束当前轮次**」。任务结束或提问时，`AgentMailPart` 会根据接收方类型自动推送唤醒：
     - 如果接收方是**结构化聊天**：直接把信箱正文作为新消息投递进去（超长时退化为短指针，让它自己调 `check` 读）。
     - 如果接收方是**终端里的 TUI Agent**：先靠生命周期钩子或屏幕状态规则确认它处于空闲输入态，再走 Rust 宿主的 **`CMD_FENCED_WRITE`（带前台进程组 `expected_fg_pgid` 校验的围栏写入）**把提示打进去——如果此时 Agent 刚好退回到了 bash，进程组不匹配，写入会直接被拒，彻底消灭「把 Prompt 误当成 shell 命令执行」的经典事故。
3. **原地续接（Dispatch Continuation）+ 按需回读（`worker-read`）**
   - 一个 worker 干完活、哪怕窗口和进程都已经关掉了，协调者只要给它的 `dispatch:<id>` 发一条新消息，Orca 就会**自动重开它保存的底层对话线程**继续往下做，不用重新解释背景；协调者想看它的详细输出，随时按需调用 `orca orchestration worker-read`。
4. **多账号限流自动无缝切换（`AgentUsageLimitsPart`）**
   - 监控 Claude、Codex、Antigravity 的配额窗口，某个账号撞上限流时，自动把运行中/暂停的任务切到备用账号目录并继续跑，如果续跑失败再通知协调者。

### 3.2 Orca 最值得学习的 5 条底层系统工程铁律

读完 Orca 的源码和 `daemon/AGENTS.md`，有 5 个工程设计堪称教科书级别：
1. **绝不把「无法确认（`unverifiable`）」折叠成「已死（`dead`）」**：不管是进程存活探测、socket 探活还是停止确认，超时或权限报错只代表「未知」，绝不能据此把锁抢走或自动重试。
2. **显式拆分 `worker-stop` 和 `worker-abandon`**：确认停不掉进程时，`worker-stop` 必须报错退出；真的要放弃任务，必须走单独的 `worker-abandon`，明确区分「逻辑上放弃」和「物理进程已确认退出」。
3. **幂等变更回执 + 3 次启动失败熔断**：每次派发/发信带 `request_id + payload_hash`，断线重试不会重复起两个 worker；同一任务链连续 3 次**启动失败**自动熔断（与 worker 正常跑完报告「任务失败」分开计数）。
4. **窄白名单 Fail-Closed 自动审批（针对 Antigravity 等 Auto 模式）**：为了防止 worker 回调 `orca orchestration send/ask` 自己把自己卡在权限审批里，Orca 写了严格的命令词法解析器——拒绝一切管道/重定向/子 shell、钉死二进制绝对路径、只放行 6 个安全子命令，并**显式禁止 `--file`、`--to`、`--on` 等参数**，防越权读文件或乱发消息。
5. **极致 Worktree 与检查点性能**：macOS 上用原生 C 写了个 APFS CoW 克隆工具（`clonefile` + 8 线程原地修补 Git index），秒级拉起带依赖缓存的 worktree；检查点放在隐藏引用 `refs/orca/checkpoints` 下，先写私有临时 Git 对象目录，确认磁盘空间够、且不破坏 Git LFS 指针后再发布，回滚前还先做同设备原始文件备份防并发修改。

> **顺便澄清同名项目 `VirtusLab/orca`**：它是 Scala 3 团队做的另一个开源工具，没有桌面端也没有终端宿主，核心思路是用强类型 Scala 3 代码把 `规划 → 实现 → 评审修复` 写死成确定性流水线，把 lint/测试/Git 提交交给普通代码执行，只在需要动脑子的环节调用 Claude Code / Codex / OpenCode 等 CLI。

---

## 四、横向扫盘：其他 10+ 主流产品在「上下文编排」上的 5 大流派

跳出 T3 Code 和 Orca，2025–2026 年整个开源与商业生态在「跨模型上下文编排」上分化出了 **5 种非常有代表性的流派**，各有绝活：

### 流派 1：「显式 Handoff 取代 `/compact`」派（Amp、`pi-durable`、Roo Code）
- **核心洞察**：2026 年行业越来越不信任原地 `/compact`（有损摘要依然拖着大量旧工具噪声和失效假设，越压越傻）。
- **做法**：
  - **Amp (`Handoffs`)** 与 **`pi-durable` (`Reset and Handoff`)**：在上下文变脏或切换阶段前，让模型把当前进度提炼成一份**干净、可审阅的下一阶段交接 Prompt + 精确文件指针**，直接开启一个**全新线程**继续干活。
  - **Amp (`Oracle`)** 与 **Roo Code (`Boomerang`)**：常规编码模型遇到硬骨头时，不是自己死磕把上下文写爆，而是把浓缩后的问题现场交给更强的推理模型（`Oracle`）会诊，或者派一个限定角色的子任务（`Architect/Debug`）干完只带回几行精炼结论（回旋镖模式），主线程上下文始终保持清爽。

### 流派 2：「外置图账本 / 共享黑板」派（Beads / Gas City、Vibe Kanban、Traycer）
- **核心洞察**：如果任务状态和上下文只存在某个模型的聊天历史里，worker 一崩或者一换模型，知识就全没了。
- **做法**：
  - **Beads + Gas City**（Steve Yegge 团队）：用 Dolt（支持 Git 版本控制的 SQL 数据库）维护外部任务依赖图和带「语义衰减压缩」的长期记忆账本。每个 Worker 是无状态短命的，开工前只按需认领节点并拉取相关上下文；代码合入由独立的 **`Refinery`（合并队列 + 确定性验证门禁）**统一处理。
  - **Traycer** & **Vibe Kanban**：前者强调「先生成可验证的分阶段 Spec 计划，再分发给任意模型执行，最后拿 diff 对照 Spec 验收」；后者把所有执行器的异构日志实时归一化成统一结构 `NormalizedEntry`，并通过内置 MCP 看板让任何外部/内部 Agent 都能读写任务和查看兄弟分支 diff。

### 流派 3：「前缀缓存分叉（`fork`）」派（ACP v2、OpenCode、`codex-acp`）
- **核心洞察**：多个并行任务如果都要读同一个大型代码库，各自从零探索既慢又贵。
- **做法**：
  - **ACP v2 (`session/fork` at `cursorId`)** 与 **OpenCode (`--fork`)**：先跑一轮只读侦察把代码库架构和关键文件装进上下文，然后从这个精确游标原地分叉出 2–3 个并行实现/修复分支，**直接共享底层的 Prompt Cache 前缀**！
  - **`codex-acp` 还补了两个神级扩展**：免锁只读回放 `_session/read`（不用抢写锁就能读线程历史），以及非阻塞异步提问（把问题转成表单收集，答案直接 `steer` 回活轮，不用撕毁整轮重开）。
  - **反面教材提醒**：源码审阅发现 `vibe-kanban` 的 Codex 执行器在 `resume_session` 时底层实际调了 `thread/fork`——把「续聊」和「分叉」混为一谈，极易造成线程谱系混乱，必须严格分开成两个显式动作。

### 流派 4：「角色路由 + 旁观记忆顾问」派（Oh-My-OpenAgent / OmO、Factory）
- **核心洞察**：不要指望一个模型干所有活，也不要给不同家族的模型喂同一套 Prompt。
- **做法**：
  - **OmO（原 Oh-My-OpenCode）**：把工作拆成规划、快搜侦察、主编码、架构顾问、对抗评审等明确角色，按类别路由到不同模型（并针对不同模型家族定制系统提示词）。
  - **最有意思的创新——Kibitzer（廉价旁观顾问）**：把项目经验存成 Git 里的 Markdown 记忆库，在昂贵的主力编码模型干活时，旁边挂一个**极便宜的小模型**实时旁观，一旦发现主力模型快要重复过去踩过的坑，立刻轻推一条短提醒纠偏。
  - **Factory Droids**：强调「编排者–执行者–对抗验证者」三元分离，绝不盲信编码模型自称「测试全过」。

### 流派 5：「温热会话 + 确定性门禁」派（`acpx`、Emdash、Cline、Claude Code / Gemini CLI）
- **核心洞察**：**「Worker 不是工作流引擎（The worker is not the workflow engine）」**——凡是能用代码机械检查的规则（文件白名单、危险命令拦截、构建测试门禁、token 预算），都不要只靠写进 Prompt 祈祷模型听话。
- **做法**：
  - **`acpx`**：最像 `agy2codex` 的同生态参考，主打三招——① **脱离式温热会话持有者**（CLI 返回即结束，轻量后台进程保活底层连接直到空闲超时，兼顾零运维和免冷启动）；② **分层权限策略**（`autoDeny > autoApprove > escalate`，`deny` 永远压过 `yolo`，命中 `escalate` 携带结构化工具参数上报父 Agent）；③ 用代码定义 DAG 流程 `defineFlow`。
  - **Claude Code / Gemini CLI**：原生支持 `deny` 压过一切旁路模式，以及 `PreToolUse` / `AfterAgent` 同步生命周期钩子，能在越界写入发生前直接拦下。
  - **Emdash / Cline / OpenCode**：Emdash 靠后台预热 Worktree 池把并行启动压到亚秒级；Cline 和 OpenCode 在每次改文件前后打轻量影子 Git 快照，实现对话和代码同步 `/undo`。

### 主流产品核心机制速查表

| 代表项目 | 控制面形态 | 跨模型协议 | 上下文编排绝活 | 最值得 `agy2codex` 借鉴的一点 |
| :--- | :--- | :--- | :--- | :--- |
| **T3 Code** | Effect TS + SQLite + `/mcp` | 原生 SDK/RPC + 严格 ACP | 16k/64KB 预算裁剪 + 命令截尾 2000 字 + `itemId` 按需反查 + Codex `thread/inject_items` | **预算化 `handoff`、按需 `read`、Steer 消费回执** |
| **StablyAI Orca** | 双平面 ADE + Rust PTY + SQLite DAG | 原生 + ~20 ACP 方言 + PTY | CLI 动态 Skill + 推送信箱零轮询 + 原地续接 + 限流自动切号 | **幂等 `request_id`、`unverifiable ≠ dead`、`abandon` 分离、窄白名单审批** |
| **`acpx`** | CLI + 单会话温热持有者 | ACP v1/v2 | 流程代码与模型解耦 + 结构化权限升级回传 | **分层策略（`deny > yolo`）、温热会话思路** |
| **Vibe Kanban** | Rust 守护进程 + 看板 + MCP | 10 执行器 + ACP | `NormalizedEntry` 统一日志 + 能力枚举 | **显式能力声明、统一事件规范化** |
| **Amp / `pi-durable`** | 商业 Agent / 写前持久化 SDK | 直连 SDK + MCP | 显式 `Handoff` 替代 `/compact` + `Oracle` 会诊 + 写前落盘 | **用干净新线程 Handoff 对抗上下文腐烂** |
| **OmO** | 多模型 Agent 图 | 多厂商直连 + LSP/AST | 角色路由 + 模型定制 Prompt + **Kibitzer 旁观纠偏** | **把「踩过的坑」精炼回喂，防换模型重踩** |
| **Beads / Gas City** | Dolt 图数据库 + 巡检 | tmux / ACP / K8s | 外置版本化任务账本 + `Refinery` 合并队列 | **状态与产物独立于单次模型上下文存在** |

---

## 五、回头照镜子：`agy2codex` 现在在哪、该学什么、千万别抄什么？

用这套行业标尺加上 Astra 6.3 对本地 `agy2codex` 源码（`src/agy2codex.py` + `src/app_server_backend.py`）的深度探针体检，我们可以得出非常清醒的结论：

### 5.1 我们已经做得很稳的护城河（必须守住）
很多开源项目 UI 做得很炫，但底层状态机其实不如 `agy2codex` 扎实。我们已经有 5 项非常硬的优势：
1. **把四种「完成/停止」分得很清**：模型说完（`finalizing`）≠ 结果已提交（`committedResultRunId`）；进程崩溃 ≠ 模型合法返回 `status: "failed"`；发出了停止意图 ≠ 证明进程真死了（`childStopped`）；本地退出 ≠ 远端 Unix daemon 的 turn 停了。
2. **比 Orca 更严的接管安全门禁**：`agy2codex takeover --exec` 在未证实 `childStopped` 前坚决拒绝切进交互式 `codex resume`，防止人机同时写盘。
3. **3 态 UTC `ps` 进程身份校验**：防 OS PID 复用误杀，查不到绝不当已退出。
4. **免锁 `--mode readonly` 并发只读审查 + 跨工作树 `repeatedFileEdits` 循环检测**。
5. **零第三方依赖 CLI + Manifest v1 谱系**，运维成本几乎为零，故障可直接离线诊断。

### 5.2 我们真正的短板（正好分成「安全暗礁」与「上下文编排」两块）

**第一块：高并发下会被放大的隐蔽安全缺陷（源码内存探针已复现）**
1. **托管 Worktree 跨 Job 误删/并写（F1）**：如果任务 B 复用了任务 A 的托管 worktree，清理 A（带 `--force-worktree`）时只看 A 自己的记录，可能把 B 正在改的工作目录直接删掉。
2. **坏锁文件被当作无主锁覆盖（F2）**：读取锁文件遇到损坏 JSON 或 I/O 错误时统一返回 `None`，随后被折叠成空对象误判为「旧持有者已死」直接覆盖——正好踩中 Orca 反复警告的 `unverifiable ≠ dead` 大忌。
3. **`human_takeover` 交互期锁空窗（F3）**：接管释放旧写锁后没有登记人工占用，全靠文档纪律防其他代理误闯。
4. **结果完整性与控制暗礁**：非法 UTF-8 结果文件会让 `wait` 抛异常破坏单 JSON 输出；损坏的 `done` 结果仍可能返回退出码 `0`；`JobControlServer` 串行处理导致慢 `steer` 会堵死 `interrupt`；缺少幂等 `--request-id` 与 `steer` 消费回执。

**第二块：跨模型上下文编排的 4 个核心缺口**
1. **隐性认知在模型边界上全丢了**：`result.schema.json` 只回传摘要和改动文件，**没有回传「发现了哪些隐藏约束（invariants）」和「试过哪些死路（tried_and_rejected）」**，导致换个模型或下一轮修复经常重踩旧坑。
2. **缺少「指针按需拉取」和「预算化换乘」**：既没有免锁只读的 `read` 切片工具，也没有类似 T3 Code 的 `handoff`（用 `thread/inject_items` + 16k 预算 + 命令截尾 2,000 字把快满的线程优雅换乘到干净新线程）。
3. **上下文填充率未暴露、重复注入契约**：`app-server` 同时在 `developerInstructions` 和 user footer 发两遍契约；已收到 `modelContextWindow` 与 `contextCompaction` 却没有算成清晰的填充率与换乘信号。
4. **没有显式 `fork` 复用侦察缓存**：无法做到「先用一轮只读侦察读透大模块，再原地分叉出 2–3 个并行修复线程共享 Prompt Cache」。

### 5.3 明确「千万别照抄」的过度设计
- **别把 `agy2codex` 重写成常驻多租户数据库 Daemon**（如 Paperclip / 全套 Gas Town Dolt / Orca 桌面 relay）：Antigravity 自身的 `/swarm` 已经承担了上层团队编排，`agy2codex` 最核心的价值是**轻量、崩溃安全、CLI 独立可诊断的 Worker 桥接层**。
- **别默认做单连接多线程 `app-server` 多路复用**：T3 Code 共享进程有一个卡死的 `initialize` 就会堵死所有线程，而且 `agy2codex` 当前每个连接只绑定一组审批作用域，盲目复用会打破隔离边界。
- **别做无中介的 Worker 间自由群聊**：生态实证表明放任多个 Worker 互相聊天极易引发 token 爆炸和目标漂移，保持父级中介的 Hub-and-Spoke 或显式 DAG 更稳。
- **别把未实现的权限请求静默返回 `null`**（`vibe-kanban` 反模式），也不要在缺少原始备份和并发修改检测前贸然开放自动回滚或自动合并。

---

> **延伸阅读**：具体的改造设计与并行实施路径（已通过双路 Codex `gpt-6.3-astra --effort high` 源码级评审并收口 34 项 P0 边界问题），见同目录技术方案 [PLAN-agy2codex-v2-upgrade.md](./PLAN-agy2codex-v2-upgrade.md)。
