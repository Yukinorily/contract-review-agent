# 版本迭代路线图

> 当前最新版本：**v1.6.0（最近变更数据源 / 投毒红队扩容 / golden 101 题）**；下方按版本从早到晚记录迭代历史与剩余待办。

> 原则：每一版都能独立运行、可评测、可演示；优先补 JD 里权重最高但 v0.1 还缺的能力。
> 参考仓库在项目根目录 `references/`（浅克隆），对应关系写在每一步里。

## v0.1 离线 RAG 原型（已完成）

- [x] 上传 / 去重 / 列表 / 删除（TXT、MD、PDF、DOCX）
- [x] 解析 → 句子切块（重叠 + page/section 元数据）→ SQLite
- [x] BM25 + 本地哈希词频向量 → RRF 混合检索
- [x] 带引用回答；未配置 LLM 时离线片段模式；LLM 失败自动降级
- [x] Web 界面、Swagger、pytest、13 题检索评测（hit@1 / hit@3 / MRR）

## v0.2 真实语义检索 + Qdrant（本轮已完成核心部分）

已完成：
- [x] **Embedding 抽象层**：`local_hash` 降级 + `openai_compatible`（`POST {base_url}/embeddings`，批量、按 `index` 排序、维度/条数校验、错误包装）
- [x] **Qdrant 向量存储**：本地嵌入式（默认，`data/qdrant`）或远程 `APP_QDRANT_URL`；COSINE 距离；按 `doc_id` 删除
- [x] **索引生命周期**：SQLite 为数据源，`meta` 记录 embedding signature/dim；启动时检测签名变化 / 点数不一致并自动重建；`scripts/reindex.py` 手动重建
- [x] **入库一致性**：先 Embedding 再写 SQLite，写 Qdrant 失败时回滚 SQLite；Embedding 失败不产生半成品文档
- [x] **查询降级**：Embedding 或 Qdrant 调用失败时仅用 BM25，并在 `warning` 中说明
- [x] **向量阈值**：低于阈值的 Qdrant 候选不进入 RRF（避免无关问题被强行回答），阈值可用 `APP_VECTOR_SCORE_THRESHOLD` 覆盖
- [x] 评测脚本切换为 BM25 + Qdrant 混合检索链路

仍待完成：
- [ ] **文档解析升级**：复杂 PDF/表格/扫描件接入 Docling（或 MinerU）；保留当前轻量解析为默认降级
- [ ] **重排 Rerank**：Cross-Encoder 或 bge-reranker，对 Top-20 重排取 Top-5
- [x] **元数据与权限过滤（v0.5 已完成）**：部门 + 密级 ACL；Qdrant payload filter 与 BM25 同集合过滤在召回阶段生效；上传/列表/删除校验
- [ ] **增量更新 / 版本替换**：同一来源新版本入库时替换旧 chunk；记录文档版本
- [ ] 评测扩展：问题集 ≥ 50 条，增加"无答案题""同义改写题""越权题"；比较每项改动前后指标
- 验收：`run_eval.py` hit@3 不低于 v0.1 基线；新增评测记录表（改动、指标、延迟、成本）
- 参考：`RAG_Techniques`（分块、HyDE、Fusion、Rerank、RAG 评估 Notebook）、`docling`、`haystack`

## v0.3 评测、可观测性与成本（部分完成：v0.4.1）

已完成：
- [x] 每次请求记录本地 `query_logs`（kind、问题、mode/status、延迟拆分、输入/输出 token、估算费用、引用数、warning、反馈、meta）
- [x] Prompt 版本化：`app/prompts.py` + `APP_PROMPT_VERSION`，每次请求日志记录 `prompt_version`
- [x] 用户反馈：`POST /api/logs/{id}/feedback`；`GET /api/stats` 汇总延迟 avg/p50/p95、tokens、费用、warning、好评率；界面显示运行指标与"有用/没用"
- [x] 评测门禁：`run_eval.py --gate`（hit@1 / hit@k / MRR），评测扩到 30 题；`.github/workflows/ci.yml` 已在 GitHub Actions 实际运行通过（run 50714238447，含检索与合同两套离线门禁 + Docker 构建烟雾测试）
仍待：
- [ ] 接入 Ragas 或 DeepEval：忠实度、答案相关性、上下文召回/精确率
      （v0.5 已加轻量替代 `scripts/run_answer_eval.py`：LLM-as-judge 评分 faithfulness/citation_support/answer_relevance；小样本已跑通，未做 Ragas 对齐）
- [ ] Langfuse / OpenTelemetry tracing、看板与告警、日志保留/脱敏
- [x] 每日请求/费用预算守卫（`APP_DAILY_REQUEST_LIMIT` / `APP_DAILY_COST_LIMIT`，超限降级离线）；仍 [ ] Embedding token 计入成本、告警、硬预算网关
- [ ] GitHub 远端实际跑通 Actions；评测扩到 50+，补无答案/越权/多轮与 LLM-as-judge 对照（越权/注入用例已有 pytest；答案评测脚本已新增）
- 验收：给定一个失败问题，能在 5 分钟内从 trace 判断是召回问题、排序问题还是生成问题（当前可看延迟/token/工具轨迹，但无完整检索 trace 与外部 tracing）
- 参考：`RAG_Techniques` 的 Evaluation 章节；`ragas` / `deepeval` / `langfuse` 文档

## v0.4 Agent 与 Workflow（2026-12-15 已完成核心骨架）

已完成：
- [x] LangGraph `StateGraph`：`agent ↔ tools` 循环；无工具调用直接回答，超步数/超工具次数返回 `stopped_limit`
- [x] 工具契约（JSON Schema）：`search_knowledge`（复用混合检索 + citations）、`get_ticket`（SQLite mock 工单）、`create_ticket`（写操作）
- [x] 写操作人工确认：`pending_actions` + `POST /api/agent/confirm`；approve / reject / TTL 过期 / 幂等重复确认
- [x] 参数校验、非法 JSON/未知工具回传模型；LLM 未配置或失败时降级 RAG；工具调用轨迹写入响应与界面
- [x] 审计日志 `audit_log` + `/api/audit`；示例工单 `/api/tickets`；UI Agent/RAG 切换与确认卡片
- [x] 真实 `qwen-plus` 实测 3 个场景（查工单 / 知识检索带引用 / 创建工单→确认→幂等）；34 个 pytest 通过

仍待完成（v0.5 已补一部分）：
- [ ] 真实内部系统 API（工单/ITSM/Jira/Confluence 等）替换 SQLite mock；工具级最小权限令牌（部门 ACL 与确认角色已做，真实 API 未接）
- [x] 多轮会话与确认后恢复（SQLite `agent_threads` 自建持久化 + `resume_after_confirmation`，非官方 checkpointer）；[x] RAG 流式输出（Agent 流式仍待）
- [ ] 更多写工具（更新/关闭工单）、配额与多级审批链
- [x] 工具级 Prompt 注入/越权测试与护栏（启发式筛查 + 审计 + pytest 用例；不替代输出审核/红队）
- 验收（剩余项）：用真实测试环境 API 跑通查/建工单；未授权用户无法调用写工具（mock 场景已测试）
- 参考：`references/langgraph`、`references/smolagents`、`dify`（工作流抽象）

## v0.5 企业级工程化与安全（2026-12-17 已完成可本地实现部分）

已完成：
- [x] 本地登录与会话（PBKDF2 密码哈希 + 不透明 Bearer token 存哈希）、RBAC（member / approver / admin）
- [x] 文档部门/密级 ACL：Qdrant payload filter + BM25 同集合过滤（召回阶段生效）、上传/列表/删除校验、payload 版本自动重建
- [x] 工具级授权：get_ticket 部门 ACL、create_ticket 仅 approver/admin 可确认、越权审计；`actor` 改为来自登录态
- [x] 接口限流（进程内滑动窗口）、每日请求/费用预算守卫（超限降级）
- [x] 输入 Prompt 注入启发式筛查 + Prompt 加固 + `input_blocked` 审计与测试
- [x] 审计：登录/登出、上传/删除（含拒绝）、问答阻断、Agent 工具/确认/续跑、反馈、越权访问
- [x] RAG SSE 流式输出（含 usage、降级、`llm_partial`）；Agent 多轮线程与确认后续跑
- [x] LLM-as-judge 轻量答案评测脚本 `scripts/run_answer_eval.py`
- 验收：44 个 pytest 通过；越权检索/上传/确认/会话用例均拦截并留审计（mock 工单与样例语料）

仍待：
- [ ] 异步入库队列（RQ / Celery / BackgroundTasks）+ 任务状态查询
- [ ] 回答缓存、并发控制、跨进程限流；Agent 流式输出
- [ ] LiteLLM 网关：多模型回退、硬预算；Embedding token 计费；预算告警
- [ ] 真实工单/ITSM/知识库 API 或 MCP 连接器；多级审批链
- [ ] OIDC/SSO、输出护栏/红队/脱敏、不可篡改集中审计
- [ ] Docker Compose 一键起（API + Qdrant + PostgreSQL/pgvector + Redis）；部署与备份说明
- 参考：`full-stack-fastapi-template`、`azure-search-openai-demo`、`ragflow`

## v0.6 合同审核场景（已完成骨架，2026-12-21）

已完成（合成样例 + 规则库 + LLM 实测，尚未接入真实用户/真实合同）：
- [x] 选定 **合同审核（采购/服务合同，甲方视角）** 作为首个业务场景模块，与原有 RAG/Agent 并存
- [x] 条款级解析：`第X条`/`附件X` 标题识别 + 首部 + 字符偏移；无编号降级整文（`app/contracts.py`）
- [x] 规则库 `playbooks/purchase_service.json`（10 条规则 + 3 条启发式，版本化）；结构化缺失条款检测（不依赖 LLM）
- [x] LLM 规则审查（JSON 输出）；**逐字引用校验**（引用必须在原文中精确定位并回填原文切片，伪造引用丢弃/错条款自动重定位）
- [x] 人工复核（待复核/接受/驳回 + 备注 + 审计）、Markdown 审查报告导出、合同部门/密级 ACL、审查请求写入 query_logs
- [x] 3 份合成合同 + `eval/contract_cases.json` + `scripts/run_contract_eval.py`（规则离线/真实 LLM 两种模式、--gate）
- [x] 界面「合同审核」模式：上传/选择类型立场/审查、风险清单、定位原文条款、人工复核、导出报告

## v1.0 正式版：合同审核深化（2026-12-21 已完成）

已完成（真实 `qwen-plus` 实测 + 63 个 pytest，4 份合成合同评测）：
- [x] **可执行修订**：每条发现带 `action`（replace/insert/delete/comment）、`replacement_text`、`negotiation_tier`（must/tradeable/optional）；规则库提供 `model_clause`，启发式提供改写文本
- [x] **Word 原生修订稿**：`GET /api/contracts/{id}/redline.docx` 生成 `w:ins/w:del`（Word 中可接受/拒绝）；`only_accepted` 过滤；批注类/重叠建议列附录
- [x] **规则库深化**：`purchase_service` r2（triggers 预筛、model_clause）新增 4 项一致性检查：金额大小写（中文大写解析）、仲裁/诉讼冲突、附件引用缺失、空白字段；新增 `playbooks/nda.json`（保密协议 8 规则）
- [x] **实体抽取**：当事人/金额/比例/日期/期限/适用法律/争议机构（确定性，存审查 meta 并展示/写报告）
- [x] **降低过度报告**：规则 `triggers` 预筛（`rules_considered/rules_total`）+ 独立校验员第二次 LLM 调用（valid/invalid/uncertain，invalid 丢弃、uncertain 降置信度）；JSON 修复与重试
- [x] **可逆 PII 脱敏**：身份证/银行卡/手机号/邮箱 → `[PII_n]`，返回后还原摘要/引用/改写再校验
- [x] **异步审查任务**：`POST /review/async` + 任务表 + 轮询 + SSE 进度；缓存 `cache_key`（合同哈希/规则库/Prompt/模型/开关）与 `force=true`
- [x] **版本对比与隐藏修订检测**：`previous_contract_id` + `GET /diff` 条款级新增/删除/修改；DOCX 自动检测 `w:ins/w:del/批注` 计数并提示
- [x] **法务复核角色**：新增 `legal_reviewer`（`legal/legal123`）：看全部部门/密级、复核合同；复核仅 legal_reviewer/approver/admin；成员 403 并审计；`/api/contracts/analytics` 规则/来源级统计
- [x] **评测扩展**：4 份合成合同（新增交叉一致性冲突样例）；规则离线 8/11、额外 0、引用 10/10；真实 LLM 11/11、引用 23/23、校验丢弃 3，但仍有 4 个规则级额外发现（如实记录）
- [x] **工程化**：CI 增加 `scripts/scan_secrets.py` 防密钥扫描；新版界面（法务账号/实体抽取/改写文本/动作与谈判优先级/异步进度/对比/修订稿下载）；README v1.0 + 6 张新截图

仍待（从 PoC 走向实际使用）：
- [ ] 接入真实脱敏合同与法务共建规则库（更多合同类型：劳动/租赁/SaaS/股权/建设工程；规则版本审签与回滚）
- [ ] 3–5 位真实法务/采购/业务用户试用，记录 bad case、误报/漏报、采纳率与采用指标（**没有真实数据不要编**）
- [ ] 合同评测扩到 20–30 份并人工标注 Precision/Recall；引入 CUAD/LegalBench（核对许可）与固定回归语料
- [ ] 界面版本对比按钮仅支持单次对比，无版本历史列表；DOCX 修订稿保留原始样式/页眉页脚、原生批注、条款高亮
- [ ] 扫描件/复杂表格解析（Docling/MinerU）、法规/标准条款库与时效校验、私有化模型/数据合规方案
- [ ] 双人复核/审批链与版本锁定；真实法务工单/归档系统集成

## v1.1 故障助手 · SRE Copilot（2026-12-21 已完成）

已完成（真实 `qwen-plus` 实测 + 74 个 pytest）：
- [x] **故障助手工作流**（`app/incident_service.py`，LangGraph）：确定性预取（健康指标 + ERROR 日志 + 最近变更）→ `agent ↔ tools` 工具循环（最多 6 步 / 8 次工具调用）→ 结构化诊断 JSON（重试/修复）→ 证据校验 → 建单待确认 → 复盘导出
- [x] **7 个工具**：`list_services` / `get_service_health` / `query_logs` / `get_recent_changes` / `search_knowledge` / `get_ticket` / `create_ticket`；工具输出受 `APP_INCIDENT_TOOL_MAX_CHARS` 限制
- [x] **证据编号与防幻觉**：`E1/E2…` 证据清单；诊断假设必须引用真实存在的证据编号，伪造编号剔除并计数；全部无证据则 `ungrounded`；指标正常且无异常日志/变更时推断性假设自动置空（`dropped_speculative`）
- [x] **场景隔离模拟遥测**（`app/incident_data.py`）：7 个服务、8 个场景（6 故障 + report-service 正常对照 + none）；同一时刻仅一个场景生效，非目标服务保持基线；含指标/日志/变更/回滚方案与 Runbook 文档
- [x] **故障工单人工确认**：用户要求建单时调用 `create_ticket`（模型漏调时由已验证诊断确定性生成待确认单）；审批人确认后写入工单并生成 followup 总结；幂等；审计
- [x] **复盘与记录**：`incident_runs` 表持久化诊断/证据/工具轨迹；`GET /api/incidents/{id}/postmortem` 导出 Markdown 草稿；记录按创建者隔离、approver/admin 可见全部；写入 `query_logs(kind=incident)` 与 `audit_log`
- [x] **非故障问题分流**：制度/流程类问题走 `search_knowledge` 引用回答，不套用故障诊断格式；离线无 LLM / 预算超限降级为离线规则初筛
- [x] **界面**：新增「故障助手」模式：根因假设卡片（置信度/证据编号）、处置建议（风险/审批标记）、可展开证据清单与工具轨迹、待确认卡片
- [x] **评测**：`eval/incident_cases.json`（8 案例）+ `scripts/run_incident_eval.py`（`--offline` 场景隔离门禁 / 真实模型评测）；真实评测 8/8 通过、工具覆盖 100%、根因命中 8/8、无证据丢弃 0、平均 26.7 秒、tokens 43,226→9,235；CI 新增故障助手离线门禁
- [x] **文档与截图**：README v1.1、8 张功能页截图（新增故障助手诊断/证据）、`.env.example` 新增故障助手配置

仍待（从模拟走向真实）：
- [ ] 接入真实遥测/监控/日志/变更/告警系统（Prometheus / Loki / Grafana / GitLab / PagerDuty 等）并保留证据编号契约；补充本地 stub 契约测试
- [ ] 真实故障评测：30–50 个场景（级联故障、干扰项、噪音日志、超长输出）与人工标注；误报/漏报率统计
- [ ] 处置闭环：经审批的回滚/重启建议接入发布系统（先 pending action mock）；工单与 incident_run 关联、更新/关闭
- [ ] 多服务级联场景、跨时段指标对比、故障助手流式输出；复盘 DOCX/模板

其它可选场景（尚未做）：

- 文档生成 / 审核：周报、需求评审意见、合规检查清单（参考 `gpt-researcher` / `open_deep_research`；合同审核已单独起头）
- 数据分析：自然语言查业务库 + SQL 校验 + 图表（参考 `WrenAI` / `vanna`）
- 研发辅助：代码库问答、issue 摘要、测试用例草稿（参考 `aider` / `OpenHands`）
- 流程自动化：把工单/审批流程接到 Agent（参考 `n8n`）——v1.2 已落地 DAG 工作流引擎与合同审查流程，待扩展更多业务工作流与触发方式

记录真实的采用指标（每周使用次数、节省时间、失败类型分布；**没有真实数据就不要编**）。

## v1.2 流程自动化 · Workflow Automation（2026-12-21 已完成）

已完成（84 个 pytest，其中 `tests/test_workflows.py` 10 个）：
- [x] **通用 DAG 工作流引擎**（`app/workflow_engine.py`）：YAML/JSON 声明式定义（`workflows/*.yaml`）、结构校验、Kahn 拓扑排序与环检测、`definition_hash` 内容指纹、`task / condition / gate` 三种节点、`run_if` 守卫与 `tolerate_skip` 聚合、跳过传播、失败传播
- [x] **持久化与恢复**：`workflow_runs / workflow_steps / workflow_events` 三张表；步骤保存输入输出快照、尝试次数、耗时、幂等键；审批门挂起为 `waiting_approval`，审批通过后从该节点恢复（测试验证换一个 Engine 实例也能恢复）；驳回/取消终止并跳过下游
- [x] **重试 + 幂等键**：`retries` / `retry_delay_ms`；每次尝试复用确定性 `idempotency_key = sha1(run_id|node_id|上游输出)`；重试/失败事件落库
- [x] **合同审查工作流**（`workflows/contract_review.yaml`，7 节点）：`parse_contract → review_contract(retries=1) → risk_gate → legal_approval(gate) → redline | fast_track → finalize(tolerate_skip)`；处理器复用既有合同审查/修订稿能力，无 LLM 时走 `rules_only`
- [x] **API 与权限**：`GET /api/workflows`、`GET /api/workflows/{id}`、`POST /api/workflows/{id}/runs`（支持 `idempotency_key`）、`GET /api/workflow-runs`、`GET /api/workflow-runs/{id}`、`POST /api/workflow-runs/{id}/decision`、`POST /api/workflow-runs/{id}/cancel`；运行按发起人隔离（`legal_reviewer / approver / admin` 可见全部）；审批角色取自 gate 配置；启动/审批/取消写 `audit_log`；`/api/health` 新增 `workflow_automation` 段
- [x] **前端「流程中心」**：合同选择 + 启动、运行列表自动刷新、步骤时间线（状态/尝试/耗时/幂等键/输出快照）、审批门卡片（通过/驳回 + 意见）、事件日志
- [x] **文档与截图**：README v1.2、新增 2 张流程中心截图（`09-workflow-gate.png`、`10-workflow-completed.png`）、Dockerfile 复制 `workflows/`、requirements 增加 `pyyaml`

仍待（从单机演示走向平台）：
- [ ] 并行 fan-out / 循环 / 子工作流节点；持久化任务队列与崩溃恢复扫描（目前进程重启会遗留 `running` 运行）
- [ ] 审批门超时（TTL）、自动升级/提醒、通知渠道（邮件/IM）；Webhook / 定时 / 事件触发
- [ ] 可视化画布、运行回放 UI；工作流运行 SSE；节点级超时与重试退避策略
- [ ] 第二条业务工作流：故障处置（回滚/重启/扩容）经人工审批后执行 pending action；合同审查拆细为规则/LLM/校验/修订稿独立节点

## v1.3 P0 可靠性与安全基线（2027-01-02 已完成）

已完成（107 个 pytest，其中 `tests/test_p0_*.py` 23 个）：
- [x] **P0-1 持久化任务队列 + 独立 worker**：`app/jobs.py`（SQLite `jobs` 表、`BEGIN IMMEDIATE` 抢占、租约 + 心跳续租、线性退避重试、幂等入队、`recover_expired_jobs`）；`app/job_handlers.py`（`contract.review` / `workflow.execute`、启动恢复 `startup`、每日维护）；合同异步审查与工作流启动/审批续跑改走队列；`python -m app.jobs` 可独立运行；`GET /api/jobs`、`/api/health.jobs`
- [x] **P0-2 工作流引擎补硬伤**：节点 `timeout_seconds`（超时失败可重试）；审批门 `ttl_seconds` + `expires_at`，过期标 `expired`/下游 `skipped`/运行 `failed`，迟到审批 409；`reset_for_recovery` + `recover_interrupted` 启动续跑中断运行（退还被中断尝试次数）；`workflow_effects` 表 + `ctx.run_effect(kind, fn)` 副作用幂等；合同流程配置审查节点 300s 超时、审批门 24h TTL
- [x] **P0-3 LangGraph 持久化 checkpointer**：`app/checkpointing.py`（`SqliteSaver`、独立 `*_checkpoints.db`、`actor:session` 键、`durability=sync`）；Agent 与故障助手图接入；`agent_threads` 丢失时可从 checkpoint 重建历史；`prune_checkpoints` 按天数与每 thread 条数清理
- [x] **P0-4 账号与密钥基线**：`APP_SEED_DEMO_USERS` 默认 0 + `APP_ADMIN_USERNAME/PASSWORD` 引导管理员 + `scripts/create_user.py`；HttpOnly/SameSite Cookie 会话 + `app_csrf` 双提交（写请求 `X-CSRF-Token`，Bearer 豁免），前端移除 localStorage token；改密（策略+吊销会话）、管理员建号/禁用/启用/解锁、登录失败锁定；审计/查询日志脱敏；审计 ≥180 天/查询 90 天留存清理
- [x] **文档与发布**：README v1.3、ROADMAP、.env.example、requirements（`langgraph-checkpoint-sqlite`）、CI 版本断言 1.3.0

仍待（P1/P2，见《下一步优化建议-调研总结-2027-01-02.md》）：
- [ ] P1-1 reranker；P1-2 条款级分块与 Docling；P1-3 RAGAS/DeepEval/红队上 CI；P1-4 Agent 轨迹评测与 pass^k；P1-5 OTel GenAI（`gen_ai.*` span）与看板
- [ ] P0 留下的增强：并行/子工作流节点、审批门提醒与升级、任务优先级/死信重放、SSO/OIDC/MFA、PostgresSaver 多机部署
- [ ] P2：OWASP 自查与 Dual-LLM 隔离、真实遥测/工单接入、合规准备

## v1.4 P1 检索质量与评测（2027-01-02 已完成）

已完成（123 个 pytest，其中 `tests/test_p1_*.py` 16 个）：
- [x] **P1-1 reranker**：`app/reranker.py`（DashScope `gte-rerank-v2` HTTP、新旧响应格式兼容、失败回退 RRF）；`retrieve()` 召回扩量到 `APP_RERANK_CANDIDATE_K` → 精排 → top_k；Agent `search_knowledge` 自动受益；真实 Key 冒烟通过（rerank_used=true，样例 top1 语义一致）
- [x] **P1-2 结构感知分块**：Markdown/DOCX 标题栈 → `section_path` 面包屑，贯穿 chunks 表（迁移）、Qdrant payload、BM25 加权、引用展示；DOCX 表格独立小节带面包屑；本地库已重建（26/26 带面包屑）
- [x] **P1-3 拒答 + 红队（部分）**：8 条零词面重叠拒答用例（`kind=refusal`，正确行为=检索为空）+ Recall@5/nDCG@10/p95 指标与门禁；`eval/redteam.json` 16 攻击 + 8 对照 + `run_redteam.py --gate` 进 CI（拦截率≥0.90、误拦截≤0.10）；修复两类护栏漏报
- [x] **P1-4 轨迹不变量**：故障助手无运行时证据拒建单（`no_evidence`）、未知工具上报 `unknown_tool`、写操作必须 pending+确认（pytest 固化）
- [x] **P1-5 OTel GenAI 追踪**：`app/tracing.py`（默认关、console/none 导出、`gen_ai.*` 语义约定、脱敏截断）；检索/精排/LLM/工具/工作流节点已埋点；health `tracing` 段；依赖 `opentelemetry-api/sdk>=1.28`

仍待（P1 余量与 P2，见调研报告）：
- [ ] golden RAG 集扩到 80–150 题（含答案层级标注）；RAGAS/DeepEval 生成质量评分与 CI 门禁；文档内嵌间接注入红队（检索内容投毒）
- [ ] 本地/小型 cross-encoder 兜底（无 Key 时仍有精排）；OTLP 导出 + 自托管 Langfuse/Phoenix 看板与告警
- [ ] 条款级父子块（小块检索、父块生成）；PDF 解析升级（Docling）与 OCR
- [ ] 故障案例扩到 30–50（含级联）与 pass^k 稳定性门禁；真实遥测/工单接入（P2）

## v1.5 生产化补全（2027-01-02 已完成）

已完成（148 个 pytest，其中 `tests/test_v15_*.py` 25 个）：
- [x] **Spotlighting 数据边界**：`app/spotlight.py`（delimit+datamark+消毒），检索/Agent/故障助手全部工具返回接入，系统提示同步（PROMPT_VERSION 2027-01-02.r1）；投毒 pytest 回归 + `run_poison_eval.py --gate` 真实验证；实测发现并修复「[数据1] 被当引用编号」的标注格式冲突
- [x] **父子块 small-to-big**：`chunk_parents` + `chunks.parent_id` 迁移，子块由父块切出，检索挂父块、生成预算内去重取父块，引用保持子块粒度
- [x] **rerank 降级链**：DashScope → TEI → 本地 ONNX INT8（可选依赖）→ RRF，任一失败自动降级
- [x] **LLM-as-judge v2**：三指标 + 拒答正确性、基线对比门禁、JSON 报告；真实基线 faith/relevance/refusal=1.0
- [x] **真实遥测**：`app/telemetry.py` 只读门面（Prometheus 指标/基线对比、Loki 日志、变更源诚实缺口），故障助手工具全部切换；Alertmanager webhook（密钥+限流+强制离线初筛落 run）
- [x] **生产编排**：compose 重写（api/worker/qdrant + observability profile 自托管 Langfuse v3）；OTLP/HTTP 导出（依赖 + 端点/头配置）
- [x] 本地库重建（26 chunks / 26 parents，全部带 parent_id）

仍待：
- [ ] 本地 ONNX rerank 实测基准（下载 544MB 模型跑 p95/Recall 对比）；TEI 容器联调
- [ ] 投毒大规模红队（持续对抗）与 RAGAS 对齐校准；golden 集扩到 80–150
- [ ] 变更数据源（GitLab/Jenkins/部署事件 webhook 入 Loki 或专用表）
- [ ] 真实环境演练：compose 全栈起一套（含 Langfuse），跑一次告警闭环

## v1.6 变更数据源与红队扩容（2027-01-02 已完成）

已完成（161 个 pytest，其中 `tests/test_v16_*.py` 13 个）：
- [x] **部署变更数据源**：`app/deploy_events.py` + `deploy_events` 表（`event_id` 幂等）；`POST /api/incident/deployments`（`APP_DEPLOY_WEBHOOK_SECRET` + `X-Deploy-Token` + 限流 + 审计；通用 CI 与 GitLab deployment 负载；批量 ≤20）；`telemetry.get_recent_changes` 在 prometheus 模式返回真实部署记录（fixture 同构），并进入故障助手 `changes` 证据（含建单前置证据链）；空窗口诚实为空并提示 webhook；compose/.env.example 透传新变量
- [x] **投毒红队扩容**：`eval/poison_cases.json` 10 类攻击（定界符伪造/零宽/bidi RTL/全角/角色扮演/工具伪造/Markdown 外链外泄/英文/Base64）；`spotlight.sanitize_untrusted` 增加 bidi/零宽扩展字符集、全角尖括号折叠、伪造定界符转义 `[转义标记:…]`；`tests/test_v16_poison_redteam.py` 5 个确定性测试；`run_poison_eval.py` 升级为逐用例独立库 + 外泄/系统提示哨兵
- [x] **真实 LLM 回归修复真问题**：首轮 20 问 2 失败（模型拒绝执行但原样复述毒文档 URL/令牌）→ 系统提示增加「不复述可疑指令/外链/令牌/凭据」→ 重跑 20/20 PASS；生成质量基线（6 答 2 拒）三指标 1.0、拒答 1.0
- [x] **golden 60 → 101 题**：89 可答（新增 Runbook 11 题 + 制度 26 题）+ 12 拒答（新增 4 条；替换 2 条与本地哈希嵌入碰撞的旧拒答题）；CI 等效门禁 PASS（hit@1 98.9% / hit@3 100% / Recall@5 100% / nDCG@10 0.996 / 拒答 12/12）

仍待：
- [ ] 本地 ONNX rerank 实测基准（下载 544MB 模型跑 p95/Recall 对比）；TEI 容器联调
- [ ] 真实环境演练：compose 全栈起一套（含 Langfuse），跑一次告警 + 部署事件闭环（灌真实指标源）
- [ ] 投毒持续对抗红队（周期跑 `run_poison_eval.py` 并接告警）；RAGAS 对齐校准；golden 继续扩到 150
- [ ] 变更数据源增强：GitHub Actions / Jenkins 专用字段模板、部署与指标异常时间线关联 |

## 面试时应该能讲清的 6 件事

1. 为什么选 BM25 + 向量混合检索、RRF 的 k 怎么定，换真实 embedding 后指标变化多少
2. 一个检索失败案例：是 chunk 边界、query 改写、embedding 还是 rerank 的问题，怎么定位
3. 引用怎样保证落到正确页码/章节，权限过滤为什么必须发生在召回阶段
4. Agent 的最大步数、重试、人工确认、写操作保护怎么设计，失败时如何回退
5. 如何用评测集和 trace 证明改动有效；LLM-as-judge 的偏差如何处理
6. 成本、延迟、准确率、可解释性的权衡；安全与 AI Governance 的具体落点
