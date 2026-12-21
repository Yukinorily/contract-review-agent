# 当前项目 vs JD 差距分析（v1.0.0 正式版）

> 对照对象：用户提供的「AI 应用开发工程师」JD
> 项目状态：v1.0.0 正式版（2026-12-21：合同审核深化 + 法务复核角色）
> 当前实测状态（2026-12-21）：DashScope `text-embedding-v4` + `qwen-plus` 实测；**63 个 pytest 通过**；检索 30 题真实与离线均 30/30；v0.5 的 RBAC/ACL/多轮 Agent/确认续跑/SSE 流式已实测；**v1.0 合同审核**：规则离线评测问题召回 8/11、缺失 2/2、额外 0、引用 10/10；真实 LLM + 独立校验员评测问题召回 **11/11**、缺失 2/2、引用逐字 **23/23**、可执行修订 19/25，校验丢弃 3 条但仍有 **4 个规则级额外发现**（过度报告仍存在）；真实异步审查 `software_procurement_risky` 墙钟 53.1 秒、tokens 6691→2289、12 条发现（11 条带改写/新增文本）、校验 valid7/invalid1、修订稿 DOCX 40,633 字节含原生 `w:ins/w:del`；新增 `legal_reviewer` 角色、PII 脱敏、实体抽取、异步任务/缓存、版本 diff、DOCX 隐藏修订检测、规则统计；CI 增加密钥扫描；远程 Qdrant、docker-compose、release-image、live-eval 未实测。评测仅基于 5 篇样例文档、4 份合成合同与 SQLite 示例工单。

## 一句话结论

当前项目是一个**具备 RAG、LangGraph Agent、安全治理和较完整合同审核场景的完整功能版本（v1.0.0）**：真实模型、混合检索、部门/密级 ACL、本地登录/RBAC（含法务复核角色）、写入确认、多轮 Agent、SSE 流式、合同条款解析 + 两套规则库（采购/服务、NDA）+ 缺失/启发式/交叉一致性检查 + 实体抽取 + 规则预筛 + PII 脱敏 + LLM 初审 + 独立校验 + 逐字引用校验 + 可执行修订 + Word 原生修订稿 + 异步任务/缓存 + 版本对比 + 人工复核 + 规则统计均已可运行并有测试。
但距离 JD 的「企业级实际使用」仍有硬差距：**没有真实业务系统/真实用户/真实合同**；合同规则库为合成演示且 LLM 仍有过度报告（4 个额外规则发现）；Agent 工具仍是 SQLite mock；无法规检索/标准条款库/Word 插件；只做了单级复核无双人审批；无 SSO、无 Langfuse/Ragas 接入；docker-compose、远程 Qdrant、release-image、live-eval 未验证；资格项仍需个人经历回答。

## 一、逐项对照

### 1. AI 应用开发

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| 基于 LLM 开发智能问答、知识检索 | 真实 `qwen-plus` 单轮 RAG + **SSE 流式**（meta/delta/done、usage、降级、`llm_partial`）+ **多轮 Agent 会话**；带 [n] 引用与引用片段 | 🟢 基本具备 | 无结构化输出/JSON mode 强制；无查询改写；多轮 Agent 上下文只保留最近 4 轮；无 Agent 流式 |
| 文档生成 / 审核 | **合同审核模块（v1.0）**：条款解析 + 规则库（采购/服务 10 规则/3 启发式/4 一致性检查；NDA 8 规则）+ 实体抽取 + LLM JSON 审查 + 规则预筛 + PII 脱敏 + 独立校验 + 逐字引用校验 + 缺失/一致性确定性检查 + 可执行修订 + Word 原生修订稿 + 异步任务/缓存 + 版本 diff + 法务复核 + 报告/统计；真实 `qwen-plus` 实测 + 4 份合成合同评测 | 🟡 部分（较完整实现） | 仅 2 种合同类型与合成规则库（未经法务实审）；无真实合同/用户；真实 LLM 仍有 4 个规则级额外发现；无法规/标准条款库、无 OCR、无 Word 插件/OnlyOffice、修订稿不保留原样式 |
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
| PoC → 业务反馈 → 持续迭代 | v0.1→v1.0 技术迭代（含合同场景从 0 到完整模块）+ 自测反馈闭环，但无真实法务/业务用户反馈 | 🟡 部分 | 无真实用户试用、bad case 归因报告、上线决策与采用指标 |
| 从 Demo 走向实际使用 | 本地可运行演示；无真实用户使用 | 🔴 缺失 | JD 明确要求「至少完整参与过一个从 PoC 到实际使用的 AI 项目」；这是最硬差距 |

### 5. 工程化与持续优化

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| Python / FastAPI / REST API | FastAPI + REST + 配置/模块拆分；auth/documents/query/stream/agent/confirm/tickets/contracts(+async/jobs/diff/redline/report/analytics)/logs/stats/audit/feedback 接口；63 个测试 | 🟢 已具备（基础） | 入库仍同步、审查为进程内线程任务，无外部队列/多实例；外部系统仍 mock |
| 合同审核工程化 | 合同 ACL、法务复核角色、异步任务+轮询/SSE 进度、审查缓存、版本 diff、DOCX 隐藏修订检测、Word 原生修订稿、Markdown 报告、规则统计、`run_contract_eval.py` 双模式评测、4 份合成样例 | 🟡 部分 | 无真实合同语料/金标，误报率未人工标注；修订稿不保留原 DOCX 样式；任务无重启恢复；无 OCR/扫描件解析 |
| Git | 已推送到 GitHub 公开仓库 `Yukinorily/contract-review-agent`（`main`，SHA-256 对象格式），有多次提交历史、Dependabot PR | 🟢 基本 | 个人仓库，无团队 PR 评审/分支保护实际协作记录 |
| Docker | Dockerfile / compose / `.dockerignore` 已有 | 🟡 部分 | 本机无 Docker；CI 在 GitHub Runner 上 `docker build` + 容器烟雾测试成功；`docker-compose.yml` 仍未实际运行，compose 无独立 Qdrant/PG/Redis |
| 测试 | 63 个 pytest 通过：解析/切块/检索/Embedding/HTTP stub/观测/Agent/安全（401/RBAC/ACL/注入/限流/预算/审批/工单 ACL）/多轮/确认续跑/SSE/**合同**（解析、引用定位、缺失/启发式/一致性、实体、PII、校验员、JSON 重试、可执行字段、修订稿、缓存、异步任务、SSE 进度、diff、隐藏修订、法务角色/统计） | 🟢 基本 | 无真实外部系统/真实合同测试、无并发/负载/性能测试 |
| 部署 / CI/CD | `.github/workflows/ci.yml`：SHA-256 自建 checkout → 密钥扫描 → pytest 63 + 两套离线门禁 → Docker 构建 + 容器烟雾；`release-image.yml` / `live-eval.yml` / Dependabot 已配置；push `main` 已实测通过 | 🟡 部分 | PR 事件、`release-image`（GHCR 推送）、`live-eval`（需仓库 Secret）未触发验证；无全自动部署脚本/环境 |
| 监控 | `query_logs` 延迟、模式/状态、tokens、费用估算、warning、反馈；`/api/stats`、`/api/logs`、合同规则统计 `/api/contracts/analytics` | 🟡 部分 | 无 Langfuse/OTel、看板、告警；无日志保留/脱敏；合同审查有内部 state 但无外部 tracing |
| 成本 / 性能 | Chat/Agent/合同审查 token + 可配置单价估算；每日请求/费用预算守卫；合同审查缓存复用；SSE 降低首字等待 | 🟡 部分 | Embedding token 未计费；单价默认 0；限流不跨进程；缓存无 TTL/租户隔离；无负载测试/告警 |
| 可解释性 | 引用片段 + BM25/向量/RRF 分数 + Agent 轨迹 + 合同逐字引用/动作/改写文本/谈判优先级/独立校验理由 + 审计 | 🟢 有基础 | 无系统化「为何拒答/为何召回失败」归因报告；校验员判定仅在 meta 中简要记录 |
| 用户体验 | 登录/用户信息、上传部门/密级、Agent/RAG/合同三模式、异步审查进度、可执行修订卡片、实体抽取、版本对比、修订稿/报告下载、合同统计、新会话、流式开关、确认卡片、反馈 | 🟢 基础 | 无会话历史列表、合同版本历史列表（仅上一版本单次对比）、无纠错提交表单、无移动端深度打磨 |
| 流式 / 异步任务 | RAG SSE 已实现（真实 usage）；合同审查异步任务 + 轮询/SSE 进度；Agent 同步 | 🟡 部分 | Agent 流式、异步入库队列、任务重启恢复、并发控制/取消仍缺 |

### 6. 安全、合规与 AI Governance

| JD 要求 | 当前项目 | 判定 | 差距 |
|---|---|---|---|
| 认证鉴权 / 多租户 | 本地登录 + PBKDF2 + 不透明 Bearer 会话（存哈希、TTL）+ 四角色 RBAC（member/legal_reviewer/approver/admin）；合同复核仅法务复核人/审批人/管理员 | 🟡 部分 | 本地演示实现，非 SSO/OIDC/MFA；无密码修改/重置；单租户，仅部门/密级 ACL；演示密码公开；无双人复核/审批链 |
| 权限过滤 | ACL 在 Qdrant payload filter + BM25 语料过滤同时生效；上传/列表/删除校验；合同查看/复核/统计角色校验；工具/确认角色校验 | 🟢 基本具备（本地级） | 无字段级脱敏、临时授权、动态策略引擎；payload 变更需重建索引 |
| 审计日志 | `audit_log` 覆盖登录/登出/上传（含拒绝）/删除/阻断/提案/确认/工单创建/续跑/越权/合同审查/缓存命中/任务/复核(forbidden)/报告/修订稿/对比；`query_logs` 全请求；`/api/audit` 仅 approver/admin | 🟡 部分 | SQLite 本地可改，非不可篡改集中审计；无保留轮转/PII 脱敏；检索 chunk 列表未完整留痕 |
| 数据安全 / Gov | key 仅在 `.env`（gitignore）；CI 密钥扫描；演示账号可关闭；写操作确认；合同送模型前可逆 PII 脱敏（身份证/银行卡/手机号/邮箱）；`legal_reviewer` 权限收敛 | 🟡 部分 | 无密钥托管/KMS、数据保留删除策略、字段级脱敏/完整 PII 识别（姓名/公司名不脱敏）、模型/数据合规说明仍需完善 |
| AI 输出安全 | 输入注入启发式拦截 + Prompt 加固 + 工具参数校验 + 写操作确认/越权 403 + 合同发现逐字引用回填/越界规则丢弃 + 独立校验员过滤 + Word 修订稿人工接受/拒绝 | 🟡 部分 | 启发式可绕过；无输出审核/红队测试；校验员本身也是 LLM，存在漏判/误判；不构成完整防护 |
| 架构 / IT / 网安协作 | 代码中已有权限、审计、护栏、限流、预算、PII 脱敏、CI 密钥扫描与文档 | 🟡 部分 | 无正式数据流图/威胁建模/合规评审材料；需在作品集补充 |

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
docker-compose、远程 Qdrant、release-image、live-eval 未实测；无 Langfuse/OTel、无告警、日志未脱敏/轮转、Embedding token 未计费、无异步入库/缓存/并发控制。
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

- 本文不把「写了但未实测」算成已具备：DashScope Embedding/LLM、LangGraph Agent、流式、ACL、确认续跑、合同审查（规则预筛、PII 脱敏、独立校验、可执行修订、Word 修订稿、异步任务、版本 diff、统计，真实 qwen-plus 端到端）均已用真实服务或测试验证，但**仅覆盖 5 篇样例语料、4 份合成合同与 SQLite 示例工单**；**GitHub Actions `ci`（push main）与 Docker 构建已实际跑通（上一版 run 50714238447），但 docker-compose、远程 Qdrant、release-image、live-eval 未实测**；Rerank、Ragas/DeepEval、Langfuse、OCR/Docling、法规检索、Word 插件、真实系统集成尚未实现。
- v1.0 合同审核规则库为合成演示用规则（采购/服务 10 条 + 3 启发式 + 4 一致性；NDA 8 条 + 1 一致性），未经法务审核；评测 4 份合成合同：规则离线问题召回 8/11、额外 0、引用 10/10；真实 LLM + 校验员问题召回 11/11、缺失 2/2、引用逐字 23/23、可执行修订 19/25、校验丢弃 3，但**仍有 4 个规则级额外发现（过度报告仍存在）**；结论仅作初审辅助，不构成法律意见，不能代表真实合同审查质量或 Precision。
- v0.5 的认证/授权是本地演示实现（PBKDF2 + SQLite 会话 + 三角色 + 部门/密级 ACL），不是企业级 IAM；演示账号密码公开，上线前需关闭种子并改密。
- Prompt 注入防护是启发式模式匹配 + Prompt 约束，**可被绕过**，不能作为完整安全方案。
- 30/30 只说明样例链路没坏；LLM-as-judge 仅 3 题小样本；阈值 0.55/2.5 与门禁阈值均为样例设定；费用估算默认单价 0，不代表真实账单。
- 作品集里不要写「已上线/已规模化/提升 X%」等无数据支撑表述；真实使用数据需要真实用户试点产生。
- 学历、2 年以上开发经验、英语沟通等资格项由个人经历回答，代码项目只能作为佐证。
