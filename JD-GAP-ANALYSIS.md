# 当前项目 vs JD 差距分析（v0.5）

> 对照对象：用户提供的「AI 应用开发工程师」JD
> 项目状态：`mvp/` v0.5（2026-12-17 更新：安全治理 / 多轮 Agent / 流式 / 预算与限流）
> 当前实测状态（2026-12-17）：DashScope `text-embedding-v4`（1024 维）+ `qwen-plus` 实测；LangGraph 1.3.3 Agent 多轮会话、审批人确认后续跑；**44 个 pytest 通过**；评测 30 题真实与离线均 30/30（hit@1/hit@3 100%，MRR 1.000，`--gate` PASS）；**SSE 流式真实返回 usage（404→179 tokens）**；ACL 在 Qdrant payload filter 与 BM25 两路均生效（含强制向量失败验证）；LLM-as-judge 3 题小样本 1.000（仅供参考）；Git 本地仓库已有提交，CI workflow 已写但**未在 GitHub 实际运行**；Docker / 远程 Qdrant 仍未实测。评测与工单数据仍仅基于 5 篇样例文档与 SQLite 示例工单。

## 一句话结论

当前项目是一个**结构完整、带测试、可观测、具备最小安全治理闭环的 RAG + LangGraph Agent MVP**：真实模型、混合检索、文档部门/密级 ACL、本地登录/RBAC、工具授权与审批确认、多轮会话与确认续跑、SSE 流式、请求日志/token/费用/反馈/预算/限流都已跑通。
但距离 JD 的「企业级落地」仍有实质差距：**没有接任何真实业务系统/真实用户/真实语料**；Agent 工具仍是 SQLite mock 且只有 3 个工具；没有输出护栏/红队、无 SSO、无 Langfuse/Ragas 级评测追踪、CI 未在远端跑、Docker 未验证；资格项（学历/经验/完整 PoC→实际使用）仍需个人经历回答。

## 一、逐项对照

### 1. AI 应用开发

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| 基于 LLM 开发智能问答、知识检索 | 真实 `qwen-plus` 单轮 RAG + **SSE 流式**（meta/delta/done、usage、降级、`llm_partial`）+ **多轮 Agent 会话**；带 [n] 引用与引用片段 | 🟢 基本具备 | 无结构化输出/JSON mode 强制；无查询改写；多轮 Agent 上下文只保留最近 4 轮；无 Agent 流式 |
| 文档生成 / 审核 | 无 | 🔴 缺失 | JD 列举方向之一，作品集至少还需一个生成/审核 PoC |
| 研发辅助 / 数据分析 / 流程自动化 | 仅工单查询/创建 demo（SQLite mock） | 🟡 部分 | 无代码库辅助、SQL/图表、真实 BPM/ITSM 流程 |
| AI Agent | LangGraph `agent ↔ tools`；最大步数/工具次数；LLM 失败降级 RAG；**多轮线程持久化 + 确认后续跑** | 🟡 部分 | 单 Agent、工具 3 个、数据源为 mock；自建线程持久化非官方 checkpointer；无规划/反思/多 Agent |
| RAG / Embedding / Vector Search | 切块、真实 Embedding、Qdrant、BM25+向量 RRF、阈值、降级、**部门/密级 ACL 召回过滤** | 🟢 已具备（样例级） | 缺 Rerank、Query 改写、版本替换、Docling 复杂解析；阈值只在 5 篇样例校准 |
| Function Calling / Tool Calling / Workflow | 3 工具 JSON Schema + `tool_calls` 循环；写操作 pending + approver/admin 确认（幂等/过期/拒绝）+ 确认写回线程续跑 + 审计 | 🟡 部分 | 无真实系统 API/MCP；写工具仅 `create_ticket`；无审批链/配额/异步补偿 |

### 2. 企业知识与数据应用

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| 解析 TXT/MD/PDF/DOCX | 支持；Markdown 章节、PDF 页码、DOCX 标题/表格 | 🟢 已具备（轻量） | 扫描件、复杂表格、双栏 PDF 不行；未接 Docling/MinerU |
| Chunking | 句子级切块 + 重叠 + page/section | 🟢 已具备（基础） | 无结构感知/父子块；参数未用真实语料调优 |
| Embedding | `text-embedding-v4` 1024 维（batch=10）实测；`local_hash` 离线降级 | 🟢 已具备（样例级） | 换语料需重标阈值；Embedding token 未计费；其他服务商未测 |
| Retrieval | BM25 + Qdrant + 阈值 + RRF + **Qdrant payload filter 与 BM25 同集合 ACL** | 🟢 已具备（基础） | 无 Rerank、HyDE/多查询、多路调权；无负载性能数据 |
| Prompt 设计 | 中文 system prompt + **注入防护措辞**（资料视为数据、拒绝忽略规则/泄露提示）+ 版本管理 | 🟡 部分 | 无结构化输出约束、few-shot 对照；注入防护主要靠启发式规则 + 模型自觉 |
| 检索效果优化 | 30 题检索评测 + 门禁；**LLM-as-judge 答案评测脚本**（faithfulness/citation/relevance） | 🟡 部分 | 仍是 5 篇样例合成题；judge 仅小样本验证，未接 Ragas/DeepEval，无人工标注与真实语料评测 |
| 多数据源与业务系统集成 | 仅文件上传 | 🔴 缺失 | 无 Confluence/飞书/工单/数据库连接器或 API 集成方案 |
| 增量更新 / 版本管理 | SHA-256 去重、删除、**部门/密级/上传者元数据** | 🟡 部分 | 无文档版本替换/失效/增量更新；换标签需重新上传或改库重建 |

### 3. Agent 及流程自动化

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| 设计 AI Agent（工具调用、规划、状态） | LangGraph 状态图 + 3 工具 + 最大 6 步/8 次 + 失败降级 + SQLite 多轮线程 | 🟡 部分 | 无真实数据源；无官方 checkpointer/时间旅行；规划依赖单个 qwen-plus |
| 自动化 Workflow 连接业务流程 | 查/建工单 + 人工确认 + 幂等 + 确认后续跑 + 审计；`/api/audit`、`/api/tickets` | 🟡 部分 | 无真实 ITSM/工单 API、无异步编排/失败补偿/重试队列；审批链只有单级角色 |
| 探索研发/测试/产品/质量/供应链场景 | 仅工单 demo | 🟡 部分 | 无场景调研、流程材料与其他部门流程数据 |

### 4. 业务场景落地

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| 理解实际工作流程和痛点 | 样例文档为虚构制度；无真实访谈/流程材料 | 🔴 缺失 | 需选定真实或高仿真场景并写流程痛点分析 |
| PoC → 业务反馈 → 持续迭代 | v0.1→v0.5 技术迭代 + 自测反馈闭环（反馈按钮/日志/评测），但无真实用户反馈 | 🟡 部分 | 无真实用户试用、bad case 归因报告、上线决策与采用指标 |
| 从 Demo 走向实际使用 | 本地可运行演示；无真实用户使用 | 🔴 缺失 | JD 明确要求「至少完整参与过一个从 PoC 到实际使用的 AI 项目」；这是最硬差距 |

### 5. 工程化与持续优化

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| Python / FastAPI / REST API | FastAPI + REST + 配置/模块拆分；auth/documents/query/stream/agent/confirm/tickets/logs/stats/audit/feedback 接口；44 个测试 | 🟢 已具备（基础） | 同步入库、无任务队列/异步；外部系统仍 mock |
| Git | 本地仓库 `main`，多次提交；`.env`/`data`/`.venv` 忽略 | 🟡 部分 | 无远端、无 PR/分支协作历史 |
| Docker | Dockerfile / compose / `.dockerignore` 已有 | 🟡 部分 | 本机无 Docker，**未构建运行验证**；compose 无独立 Qdrant/PG/Redis |
| 测试 | 44 个 pytest 通过：解析/切块/检索/Embedding/HTTP stub/观测/Agent/安全（401/RBAC/ACL/注入/限流/预算/审批/工单 ACL）/多轮线程/确认续跑/SSE | 🟢 基本 | 无真实外部系统集成测试、无并发/负载/性能测试 |
| 部署 / CI/CD | `.github/workflows/ci.yml`：pytest → seed → 离线 `run_eval --gate`；本地等价命令已跑通 | 🟡 部分 | **未 push 到 GitHub 实际运行**；无部署脚本/镜像验证 |
| 监控 | `query_logs` 延迟 avg/p50/p95、模式/状态、tokens、费用估算、warning、反馈、今日用量；`/api/stats`、`/api/logs` | 🟡 部分 | 无 Langfuse/OTel、看板、告警；无日志保留/脱敏；无完整检索 chunk 留痕 |
| 成本 / 性能 | Chat/Agent token + 可配置单价估算；**每日请求/费用预算守卫**；进程内限流；SSE 降低首字等待 | 🟡 部分 | Embedding token 未计费；单价默认 0；限流不跨进程；无缓存/LiteLLM/负载测试/告警 |
| 可解释性 | 引用片段 + BM25/向量/RRF 分数 + Agent 轨迹 + 审计 + 白盒拒答/阻断 warning | 🟢 有基础 | 无系统化「为何拒答/为何召回失败」归因报告 |
| 用户体验 | 登录页/用户信息、上传部门/密级、文档标签、Agent/RAG 切换、新会话、流式开关、确认卡片 + 后续回答、反馈按钮、运行指标 | 🟢 基础 | 无会话历史列表/重命名/删除、无纠错提交表单、无移动端深度打磨 |
| 流式 / 异步任务 | RAG SSE 已实现（真实 usage）；Agent 同步 | 🟡 部分 | Agent 流式、异步入库队列、任务状态查询、并发控制缺失 |

### 6. 安全、合规与 AI Governance

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| 认证鉴权 / 多租户 | 本地登录 + PBKDF2 + 不透明 Bearer 会话（存哈希、TTL）+ 三角色 RBAC；演示账号 | 🟡 部分 | 本地演示实现，非 SSO/OIDC/MFA；无密码修改/重置；单租户，仅部门/密级 ACL；演示密码公开 |
| 权限过滤 | ACL 在 Qdrant payload filter + BM25 语料过滤同时生效；上传/列表/删除校验；工具/确认角色校验 | 🟢 基本具备（本地级） | 无字段级脱敏、临时授权、动态策略引擎；payload 变更需重建索引 |
| 审计日志 | `audit_log` 覆盖登录/登出/上传（含拒绝）/删除/阻断/提案/确认/工单创建/续跑/越权/反馈；`query_logs` 全请求；`/api/audit` 仅 approver/admin | 🟡 部分 | SQLite 本地可改，非不可篡改集中审计；无保留轮转/PII 脱敏；检索 chunk 列表未完整留痕 |
| 数据安全 / Gov | key 仅在 `.env`（gitignore）；演示账号可关闭；写操作双角色确认；失败不写库/回滚 | 🟡 部分 | 无密钥托管/KMS、数据保留删除策略、PII 识别、模型/数据合规说明 |
| AI 输出安全 | 输入注入启发式拦截（RAG/流式/Agent 三入口）+ Prompt 加固 + 工具参数校验 + 写操作确认与越权 403 + 测试 | 🟡 部分 | 启发式可绕过；无输出审核/引用强制校验/PII 过滤/红队测试；本文档如实说明非完整防护 |
| 架构 / IT / 网安协作 | 代码中已有权限、审计、护栏、限流、预算等抓手与文档 | 🟡 部分 | 无正式数据流图/威胁建模/合规评审材料；需在作品集补充 |

### 7. 资格项（非代码）

| JD 要求 | 说明 |
|---|---|
| 本科及以上相关专业 | 个人学历条件，项目无法补足 |
| 2 年以上软件开发经验，Python 扎实 | 个人经历；项目只能佐证 Python 能力 |
| 至少完整参与过一个 PoC→实际使用的 AI 项目 | 当前未被真实用户使用；需真实试点或如实写边界 |
| 英语阅读与全球团队沟通 | 文档以中文为主；英语沟通是个人能力项 |

## 二、对匹配度影响最大的 5 个差距（按优先级）

### 1. 没有真实业务落地证据（最硬）
文档是虚构制度；没有真实用户、真实流程、反馈迭代与采用指标。JD 要求「从 PoC 到实际使用」。
→ 选一个场景（文档审核 / 研发辅助 / 数据分析 / 工单流程），用脱敏真实语料 + 3–5 位真实用户试用，记录 bad case、改动前后指标与采用情况；没有数据就如实写边界，不编造。

### 2. 没有接真实业务系统，Agent 仍是 Mock 工具
权限、确认、多轮、续跑都已在 mock 上验证，但工单表是 SQLite 示例数据，工具只有 3 个。
→ 用 HTTP/OpenAPI/MCP 接一个真实测试环境（工单/ITSM/知识库），先写本地 stub 契约测试，再上测试环境；补工单更新/关闭等写工具与审批链。

### 3. 评测与真实语料不足
30 题合成题 + 3 题 LLM-judge 不足以证明真实效果；阈值 0.55/2.5 只是样例校准。
→ 换真实脱敏语料，扩到 50+ 含同义改写/无答案/越权/多轮题，重标阈值，建立评测记录表（改动/指标/延迟/成本）；引入 Ragas/DeepEval 或人工抽检校准 judge。

### 4. 工程交付与观测闭环未完成
CI 未在 GitHub 真跑、Docker 未实测、无 Langfuse/OTel、无告警、日志未脱敏/轮转、Embedding token 未计费、无异步入库/缓存/并发控制。
→ push 到 GitHub 触发 Actions；实测 docker compose（含独立 Qdrant）；接 Langfuse/OTel；补预算告警与日志保留；再做小规模并发/负载测试。

### 5. 安全治理仍是「本地演示级」
本地账号体系、启发式注入筛查、进程内限流、SQLite 审计可被改写；无 SSO/MFA、输出护栏/红队、PII 脱敏、动态审批链。
→ 接 OIDC/SSO；输出侧引用校验与内容审核；红队用例（间接注入、编码绕过、越权）；集中不可篡改审计与脱敏保留策略。

## 三、建议补齐顺序

1. **真实系统接入（最高优先）**：工单/知识系统 API 或 MCP 替换 SQLite mock，本地 stub 契约测试 + 测试环境实测。
2. **真实语料 + 评测升级**：真实文档、50+ 题、重标阈值、Ragas/DeepEval 或人工抽检；固定评测记录表。
3. **工程交付闭环**：GitHub Actions 真跑、Docker Compose 实测、Langfuse/OTel、预算告警、Embedding 计费、异步入库。
4. **安全治理进阶**：OIDC/SSO、输出护栏与红队、PII 脱敏、集中审计、动态审批链/最小权限。
5. **RAG 深化**：Rerank、Query 改写、Docling 复杂解析、文档版本替换，每项用评测证明收益。
6. **真实试点与作品集材料**：3–5 位用户、bad case 复盘、架构图、ADR（为何召回阶段做 ACL、为何确认必须审批角色、Agent 如何防失控）。

## 四、诚实边界

- 本文不把「写了但未实测」算成已具备：DashScope Embedding/LLM、LangGraph Agent、流式、ACL（含强制 Embedding 失败走 BM25）、确认续跑均已用真实服务或测试验证，但**仅覆盖 5 篇样例语料与 SQLite 示例工单**；**GitHub Actions 未在远端实际运行、Docker 与远程 Qdrant 未实测**；Rerank、Ragas/DeepEval、Langfuse、真实系统集成尚未实现。
- v0.5 的认证/授权是本地演示实现（PBKDF2 + SQLite 会话 + 三角色 + 部门/密级 ACL），不是企业级 IAM；演示账号密码公开，上线前需关闭种子并改密。
- Prompt 注入防护是启发式模式匹配 + Prompt 约束，**可被绕过**，不能作为完整安全方案。
- 30/30 只说明样例链路没坏；LLM-as-judge 仅 3 题小样本；阈值 0.55/2.5 与门禁阈值均为样例设定；费用估算默认单价 0，不代表真实账单。
- 作品集里不要写「已上线/已规模化/提升 X%」等无数据支撑表述；真实使用数据需要真实用户试点产生。
- 学历、2 年以上开发经验、英语沟通等资格项由个人经历回答，代码项目只能作为佐证。
