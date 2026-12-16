# 当前项目 vs JD 差距分析

> 对照对象：用户提供的「AI 应用开发工程师」JD
> 项目状态：`mvp/` v0.4.1（2026-12-16 更新：LangGraph Agent + 工程化/可观测性）
> 当前实测状态（2026-12-16）：DashScope `text-embedding-v4`（1024 维）+ `qwen-plus` 实测；LangGraph 1.3.3 Agent 实测查工单 / 知识检索带引用 / 创建工单人工确认；**38 个 pytest 通过**；评测扩到 **30 条**合成题，真实 Embedding 与离线 `local_hash` 均 30/30（hit@1/hit@3 100%，MRR 1.000，`--gate` PASS）；请求日志/token/费用估算/反馈/Prompt 版本已落库；Git 已初始化、CI workflow 已写（未在 GitHub 实际运行）；本机 8001 服务可运行。评测与工单数据仍仅基于 5 篇样例文档与 SQLite 示例工单。

## 一句话结论

当前项目是一个**结构清楚、带测试、可观测的 RAG 知识库 + LangGraph Agent MVP**，证明了 FastAPI、混合检索、向量库、工具调用与人工确认，以及 Git/CI 配置、评测门禁、日志与成本统计的基本工程能力；
但距离 JD 的"企业级落地"仍有明显差距：Agent 是单轮 + Mock 工具、权限/安全治理基本空白、CI 未在远端跑过、Docker 未实测、Ragas/Langfuse 等评估与追踪未接；最关键的是没有真实业务语料、真实用户与采用指标。

## 一、逐项对照

### 1. AI 应用开发

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| 基于 LLM 开发智能问答、知识检索 | 已用真实 `qwen-plus` 实测单轮知识库问答：带 [1][2][3] 引用，一次约 4.9 秒；离线片段降级仍保留 | 🟡 部分 | 无多轮对话/会话记忆/流式输出/结构化输出；未统计 token 与费用 |
| 文档生成 / 审核 | 无 | 🔴 缺失 | 可基于 RAG + 结构化输出另做一个审核/生成 PoC |
| 研发辅助 / 数据分析 / 流程自动化 | 无 | 🔴 缺失 | JD 列举的是方向，作品集至少应覆盖 1 个 |
| AI Agent | `agent_service.py`：LangGraph `agent ↔ tools` 循环；真实 `qwen-plus` 工具调用（查工单 / 知识检索 / 创建工单待确认） | 🟡 部分 | 单轮、无 checkpointer/会话记忆；工单为 SQLite mock；无真实系统集成与工具级权限 |
| RAG / Embedding / Vector Search | 已做切块、Embedding 抽象、Qdrant、BM25+向量 RRF、引用、阈值、降级；真实 `text-embedding-v4` 已实测（样例级） | 🟢 已具备（样例级） | 缺 Rerank、Query 改写、元数据过滤、文档版本；阈值只在 5 篇样例校准 |
| Function Calling / Tool Calling / Workflow | 3 个工具的 JSON Schema + `tool_calls` 循环；写操作 `pending_actions` + `/api/agent/confirm`（确认/拒绝/过期/幂等）；审计与轨迹；qwen-plus 实测 | 🟡 部分 | 仅 mock 工单与写工具 `create_ticket`；无真实 API/MCP 集成、多轮/确认后续跑、工具级授权 |

### 2. 企业知识与数据应用

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| 解析 TXT/MD/PDF/DOCX | 支持；Markdown 保留章节、PDF 保留页码、DOCX 解析标题/表格 | 🟢 已具备（轻量） | 扫描件、复杂表格、双栏 PDF 不行；未接 Docling/MinerU |
| Chunking | 句子级切块 + 字符重叠 + page/section 元数据 | 🟢 已具备（基础） | 无结构感知分块、父子块、表格专用切分；参数未用真实语料调优 |
| Embedding | 已用 DashScope 实测 `text-embedding-v4`（1024 维，batch=10）；`local_hash` 保留为无 Key 降级 | 🟢 已具备（样例级） | 阈值仅在 5 篇样例文档上校准，真实语料需重标；其他服务商未测 |
| Retrieval | BM25 + Qdrant 向量 + RRF + 阈值；向量失败降级 BM25 | 🟢 已具备（基础） | 无 Rerank、无 Query 改写（HyDE/多查询）、无多路召回调权 |
| Prompt 设计 | 有中文 system prompt 和上下文拼接 | 🟡 部分 | 无结构化输出、few-shot 对照、Prompt 版本管理、Prompt 注入防护、拒答策略评测 |
| 检索效果优化 | 有 13 题评测脚本，但题目为样例文档的简单合成题，全部命中 | 🟡 部分 | 评测太简单；缺真实员工问法、同义改写、无答案、越权等困难样本；缺忠实度/引用正确率 |
| 多数据源与业务系统集成 | 仅上传文件 | 🔴 缺失 | 无 Confluence/飞书/工单/数据库等连接器，无 API 集成方案 |
| 增量更新/版本管理 | 仅按 SHA-256 去重、删除 | 🔴 缺失 | 文档改版不会替换旧块；无版本、失效、审计 |

### 3. Agent 及流程自动化

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| 设计 AI Agent（工具调用、规划、状态） | LangGraph `StateGraph` + tool calling；最大 6 步/8 次工具调用；参数校验；LLM 失败降级 RAG | 🟡 部分 | 单轮无 checkpointer/多轮；无真实数据源；规划能力依赖单个 qwen-plus |
| 自动化 Workflow 连接业务流程 | 单轮 `agent ↔ tools` 工作流 + 人工确认 + 幂等 + 审计；`audit_log` / `/api/audit`；示例工单 `tickets` | 🟡 部分 | 无真实业务系统 API/连接器、异步编排与失败补偿；actor 由请求传入、无鉴权 |
| 探索研发/测试/产品/质量/供应链场景 | 仅工单查询/创建 demo（SQLite mock） | 🟡 部分 | 无真实研发/测试/质量/供应链流程数据；需真实场景试点与流程材料 |

### 4. 业务场景落地

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| 理解实际工作流程和痛点 | 样例文档是虚构制度，无真实业务访谈/流程材料 | 🔴 缺失 | 需选定一个真实或高仿真场景，写出业务流程与痛点分析 |
| PoC → 业务反馈 → 持续迭代 | 有 v0.1→v0.2→v0.4 技术迭代与真实模型验证，但属于技术驱动，不是业务反馈驱动 | 🟡 部分 | 无用户反馈记录、bad case 归因、上线决策和采用指标 |
| 从 Demo 走向实际使用 | 目前只有本地演示；没有真实用户使用 | 🔴 缺失 | JD 明确要求"至少完整参与过一个从 PoC 到实际使用的 AI 项目"；这是当前最实质的差距 |

### 5. 工程化与持续优化

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| Python / FastAPI / REST API | FastAPI + REST + 配置/模块拆分；RAG/Agent/确认/工单/审计/logs/stats/feedback 接口；38 个测试 | 🟢 已具备（基础） | 缺异步与更强分层；外部系统集成仍是 mock |
| Git | 已 `git init`（`main` 分支）并有基线/工程化提交；`.env`、`data/` 已忽略 | 🟡 部分 | 仅本地仓库，无远端、无 PR/分支协作历史 |
| Docker | 有 Dockerfile / docker-compose.yml / `.dockerignore`，但本机无 Docker，**未构建验证** | 🟡 部分 | 需真实 `docker compose up` 验证，并编排 Qdrant/Postgres/Redis（当前 compose 未含独立 Qdrant） |
| 测试 | 38 个 pytest 通过（含 8 个 Agent、4 个可观测性测试：日志/token 成本/反馈/stats/prompt 版本） | 🟢 基本 | 无真实外部系统集成测试、无负载/性能测试 |
| 部署 / CI/CD | 有 `.github/workflows/ci.yml`：pytest → seed → `run_eval --gate`（离线 local_hash）；本地等价命令已跑通 | 🟡 部分 | **workflow 未 push 到 GitHub 实际运行**；无部署脚本/镜像构建验证 |
| 监控 | `query_logs` + `/api/logs` + `/api/stats`：延迟 avg/p50/p95、模式/状态分布、tokens、费用估算、warning、反馈；界面运行指标 | 🟡 部分 | 无 Langfuse/OpenTelemetry、告警、看板、日志保留与脱敏；query_logs 未保存完整检索 chunk 列表 |
| 成本 / 性能 | 统计 Chat/Agent 真实 token（含 Agent 多步累计），可按配置单价估算费用；有响应延迟拆分 | 🟡 部分 | Embedding token 未入账；单价默认 0；无预算/缓存/限流/LiteLLM 网关；未做负载测试 |
| 可解释性 | 引用片段 + BM25/向量/RRF 分数 + Agent 工具轨迹 + 审计 + 请求日志 | 🟢 有基础 | 无检索/排序归因报告、无"为何拒答"的结构化解释 |
| 用户体验 | 单页原生界面；Agent/RAG 切换、工具轨迹、确认卡片、**每答"有用/没用"反馈**、顶部运行指标 | 🟢 基础 | 无流式输出、多轮会话、纠错/评论输入、加载与错误态细节 |
| 流式/异步任务 | 全部同步；入库同步执行 | 🔴 缺失 | 大文件/批量导入阻塞；无 SSE、无任务队列 |

### 6. 安全、合规与 AI Governance

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| 认证鉴权 / 多租户 | 无登录、无权限 | 🔴 缺失 | 任何人可访问所有 API 与文档 |
| 权限过滤 | 无；检索没有 doc-level ACL | 🔴 缺失 | 应在 Qdrant payload filter + SQLite 元数据层做部门/密级过滤 |
| 审计日志 | `audit_log` 记录 `agent_chat` / `propose_create_ticket` / `create_ticket` / `confirm_action` / `query_feedback`；`query_logs` 记录每次问答/Agent 请求；`/api/audit`、`/api/logs` | 🟡 部分 | 无鉴权身份（actor 由请求传入）、无集中/不可篡改日志、日志保留/脱敏策略缺失、检索 chunk 列表未完整留痕 |
| 数据安全/Gov | 只有 `.env` 不入库（文档约定） | 🔴 缺失 | 无密钥托管、敏感信息脱敏、数据保留/删除策略、模型/数据合规说明 |
| AI 输出安全 | 有工具参数校验、写操作人工确认、Prompt 基本约束 | 🟡 部分 | 无系统化输入/输出护栏、Prompt 注入测试、越权测试、工具最小权限 |
| 架构/IT/网安协作 | 无对接材料 | 🔴 缺失 | 在面试中需用权限、审计、数据流图说明如何协作；代码中目前没有对应抓手 |

### 7. 资格项（非代码）

| JD 要求 | 说明 |
|---|---|
| 本科及以上相关专业 | 个人学历条件，项目无法补足 |
| 2 年以上软件开发经验，Python 扎实 | 个人经历；项目只能作为 Python 能力佐证 |
| 至少完整参与过一个 PoC→实际使用的 AI 项目 | 当前项目尚未被真实用户使用；至少要有一个真实试用/试点，或如实说明边界 |
| 英语阅读与全球团队沟通 | 当前项目文档以中文为主；英语沟通是个人能力项，不是代码差距 |

## 二、对匹配度影响最大的 5 个差距（按优先级）

### 1. Agent / Workflow 仍是单轮 Mock 骨架，离企业系统集成有距离
LangGraph + 3 个工具 + 人工确认/幂等/审计已用 `qwen-plus` 实测，但工单是 SQLite 示例数据、没有 checkpointer/多轮、确认后不恢复原图、写工具只有 `create_ticket`，`actor` 由请求传入不可信。
→ 接真实工单/知识系统 API（最小权限工具令牌）、LangGraph checkpointer 多轮与确认后恢复、工具级 RBAC；至少用真实测试环境跑通查/建流程。

### 2. 评测集太小，阈值与检索配置存在样例过拟合
真实 `text-embedding-v4` + `qwen-plus` 已跑通，但 13 题全部是围绕 5 篇样例文档的简单题，阈值 0.55 / 2.5 也是在这 5 篇上校准的；没有同义改写、无答案、越权、多轮等困难样本，也没有忠实度/引用正确率/token 费用/延迟分布评测，无法证明真实业务效果。
→ 建 30–50 条以上真实风格评测集（含同义改写、无答案、越权、多轮），用 Ragas/DeepEval 或自建脚本对比每次改动，并记录准确率、延迟、费用。

### 3. 权限与安全治理仍基本空白（只有审计雏形）
已有 `audit_log` 与写操作人工确认，但无鉴权/RBAC、无文档级权限过滤、无工具级授权、`actor` 由请求体传入，也没有系统化 Prompt 注入/越权测试、PII 脱敏与限流。
→ 加登录与角色、文档部门/密级 Qdrant payload 过滤（召回阶段）、工具最小权限令牌、完整 query/tool 审计（`query_logs`）、输入输出护栏与注入/越权用例。

### 4. 工程化有起色，但仍未形成完整交付/观测闭环
v0.4.1 已补：Git 初始化 + 分支/提交、CI workflow（离线 pytest + 30 题评测门禁）、`query_logs`/`/api/logs`/`/api/stats`、真实 token 统计与可配置费用估算、用户反馈、Prompt 版本化。
仍缺：**Actions 未在 GitHub 实际运行、Docker 未实测、无部署流程**；未接 Langfuse/OTel 与告警；未接 Ragas/DeepEval；无 Embedding token 计费、缓存、限流、异步队列或负载测试；日志无保留/脱敏。
→ push 到 GitHub 让 CI 真跑；实测 `docker compose up`；接 Langfuse/OTel 与 Ragas/DeepEval；补缓存/限流/异步入库与价格配置，再做一次小规模负载测试。

### 5. 没有真实业务落地证据
当前文档是虚构制度；没有真实用户、没有反馈迭代、没有采用指标。JD 要求"从 PoC 到实际使用"。
→ 选一个场景（文档审核 / 研发辅助 / 数据分析 / 工单流程），找 3–5 位真实用户试用，记录真实问题、bad case、改动前后指标。没有真实指标就如实写成作品集边界，不要编造。

## 三、建议补齐顺序（与 ROADMAP 对齐）

1. **真实模型与评测已验收（2026-12-16）**：`text-embedding-v4` + `qwen-plus` 跑通；评测扩到 30 题（真实/离线均 30/30，门禁通过）。下一步换成真实业务语料、扩到 50+ 并补无答案/越权/多轮题，重标阈值。
2. **Agent 骨架已完成（v0.4）**：LangGraph + 3 工具 + 人工确认 + 最大步数 + 审计，`qwen-plus` 实测；下一步接真实系统 API、多轮/checkpoint 与工具级权限。
3. **补权限与安全最小闭环**：登录、部门/密级 ACL、Qdrant 过滤、工具授权、完整审计、护栏、越权用例测试。
4. **工程化继续（v0.4.1 已补 Git/CI 配置/日志/token/费用/反馈/Prompt 版本/评测门禁）**：push 触发真实 Actions、实测 Docker Compose、接 Langfuse/OTel 与 Ragas/DeepEval、补缓存/限流/异步入库与 Embedding 计费。
5. **业务试点与作品集材料**：3–5 位真实用户、反馈记录、评测报告、架构图、ADR（为什么选混合检索/为何召回阶段做权限/Agent 如何防失控）。
6. **再补 RAG 深度**：Rerank、Query 改写、Docling 复杂解析、文档版本替换；每项用评测对比证明收益。

## 四、诚实边界

- 本文不把"写了但未实测"算成已具备：DashScope Embedding/LLM 与 LangGraph Agent 已用真实服务验证（**仅 5 篇样例语料与 SQLite 示例工单**）；v0.4.1 的日志/token/费用公式/反馈/评测门禁已本地实测，但 **GitHub Actions 未在 GitHub 实际运行、远程 Qdrant 与 Docker 未实测**；Rerank、鉴权/RBAC、真实系统集成、多轮记忆/checkpoint、Langfuse/Ragas 尚未实现。
- 30/30 只说明样例链路没坏，不代表真实语料效果；换语料需重新评测并校准阈值（0.55 / 2.5 与门禁阈值均为样例设定）；费用预估默认单价为 0，不代表真实账单。
- 作品集里不要写"已上线/已规模化/提升 X%"之类没有数据支撑的表述；真实使用数据需要真实用户试点产生。
- 学历、2 年以上开发经验、英语沟通等资格项需要由个人经历回答，代码项目只能作为加分佐证。
