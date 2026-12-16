# MVP 迭代路线图

> 原则：每一版都能独立运行、可评测、可演示；优先补 JD 里权重最高但 v0.1 还缺的能力。
> 参考仓库在项目根目录 `references/`（浅克隆），对应关系写在每一步里。

## v0.1（已完成）离线 RAG MVP

- [x] 上传 / 去重 / 列表 / 删除（TXT、MD、PDF、DOCX）
- [x] 解析 → 句子切块（重叠 + page/section 元数据）→ SQLite
- [x] BM25 + 本地哈希词频向量 → RRF 混合检索
- [x] 带引用回答；未配置 LLM 时离线片段模式；LLM 失败自动降级
- [x] Web 界面、Swagger、pytest、13 题检索评测（hit@1 / hit@3 / MRR）

## v0.2 真实语义检索 + Qdrant（本轮已完成核心部分）

已完成：
- [x] **Embedding 抽象层**：`local_hash` 降级 + `openai_compatible`（`POST {base_url}/embeddings`，批量、按 `index` 排序、维度/条数校验、错误包装）
- [x] **Qdrant 向量存储**：本地嵌入式（默认，`mvp/data/qdrant`）或远程 `MVP_QDRANT_URL`；COSINE 距离；按 `doc_id` 删除
- [x] **索引生命周期**：SQLite 为数据源，`meta` 记录 embedding signature/dim；启动时检测签名变化 / 点数不一致并自动重建；`scripts/reindex.py` 手动重建
- [x] **入库一致性**：先 Embedding 再写 SQLite，写 Qdrant 失败时回滚 SQLite；Embedding 失败不产生半成品文档
- [x] **查询降级**：Embedding 或 Qdrant 调用失败时仅用 BM25，并在 `warning` 中说明
- [x] **向量阈值**：低于阈值的 Qdrant 候选不进入 RRF（避免无关问题被强行回答），阈值可用 `MVP_VECTOR_SCORE_THRESHOLD` 覆盖
- [x] 评测脚本切换为 BM25 + Qdrant 混合检索链路

仍待完成：
- [ ] **文档解析升级**：复杂 PDF/表格/扫描件接入 Docling（或 MinerU）；保留当前轻量解析为默认降级
- [ ] **重排 Rerank**：Cross-Encoder 或 bge-reranker，对 Top-20 重排取 Top-5
- [ ] **元数据与权限过滤**：部门、密级、文档版本；过滤必须在 Qdrant 召回阶段通过 payload filter 生效
- [ ] **增量更新 / 版本替换**：同一来源新版本入库时替换旧 chunk；记录文档版本
- [ ] 评测扩展：问题集 ≥ 50 条，增加"无答案题""同义改写题""越权题"；比较每项改动前后指标
- 验收：`run_eval.py` hit@3 不低于 v0.1 基线；新增评测记录表（改动、指标、延迟、成本）
- 参考：`RAG_Techniques`（分块、HyDE、Fusion、Rerank、RAG 评估 Notebook）、`docling`、`haystack`

## v0.3 评测、可观测性与成本（部分完成：v0.4.1）

已完成：
- [x] 每次请求记录本地 `query_logs`（kind、问题、mode/status、延迟拆分、输入/输出 token、估算费用、引用数、warning、反馈、meta）
- [x] Prompt 版本化：`app/prompts.py` + `MVP_PROMPT_VERSION`，每次请求日志记录 `prompt_version`
- [x] 用户反馈：`POST /api/logs/{id}/feedback`；`GET /api/stats` 汇总延迟 avg/p50/p95、tokens、费用、warning、好评率；界面显示运行指标与"有用/没用"
- [x] 评测门禁：`run_eval.py --gate`（hit@1 / hit@k / MRR），评测扩到 30 题；`.github/workflows/ci.yml` 已写并校验（未在 GitHub 实际运行）
仍待：
- [ ] 接入 Ragas 或 DeepEval：忠实度、答案相关性、上下文召回/精确率
- [ ] Langfuse / OpenTelemetry tracing、看板与告警、日志保留/脱敏
- [ ] Embedding token 计入成本；单价/预算体系（当前价格默认 0，按合同价配置）
- [ ] GitHub 远端实际跑通 Actions；评测扩到 50+，补无答案/越权/多轮与 LLM-as-judge 对照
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

仍待完成：
- [ ] 真实内部系统 API（工单/ITSM/Jira/Confluence 等）替换 SQLite mock；工具级最小权限令牌
- [ ] LangGraph checkpointer 多轮会话、确认后恢复图执行；流式输出
- [ ] 更多写工具（更新/关闭工单）、配额与人工审批角色
- [ ] 工具级 Prompt 注入/越权测试与护栏
- 验收（剩余项）：用真实测试环境 API 跑通查/建工单；多轮对话能引用上一轮；未授权用户无法调用写工具
- 参考：`references/langgraph`、`references/smolagents`、`dify`（工作流抽象）

## v0.5 企业级工程化与安全

- [ ] 鉴权与 RBAC：登录、角色、知识库/文档级权限；检索阶段做权限过滤
- [ ] 异步入库队列（RQ / Celery / BackgroundTasks）+ 任务状态查询
- [ ] 接口限流、回答缓存、并发控制
- [ ] 审计日志：谁在什么时候问了什么、检索了哪些 chunk、调用了哪些工具
      （部分完成：`audit_log` 已记录 agent_chat / propose_create_ticket / create_ticket / confirm_action；检索 chunk 与 query_logs 未记录）
- [ ] LLM 网关（LiteLLM）：多模型回退、预算与成本上限
- [ ] 流式输出（SSE）、会话历史与多轮改写（query rewrite）
- [ ] Docker Compose 一键起（API + PostgreSQL/pgvector + Redis + Qdrant）；部署与备份说明
- 验收：从零 `docker compose up` 可用；关键路径有测试；权限越权用例被拦截并留审计记录
- 参考：`full-stack-fastapi-template`、`azure-search-openai-demo`（引用、权限、配置化）、`ragflow`（解析与检索流水线）

## v0.6 场景 PoC 与作品集

从下面选 **1 个** 做深，接入 3–5 位真实用户并收集反馈：

- 文档生成 / 审核：周报、需求评审意见、合规检查清单（参考 `gpt-researcher` / `open_deep_research`）
- 数据分析：自然语言查业务库 + SQL 校验 + 图表（参考 `WrenAI` / `vanna`）
- 研发辅助：代码库问答、issue 摘要、测试用例草稿（参考 `aider` / `OpenHands`）
- 流程自动化：把工单/审批流程接到 Agent（参考 `n8n`）

记录真实的采用指标（每周使用次数、节省时间、失败类型分布；**没有真实数据就不要编**）。

## 面试时应该能讲清的 6 件事

1. 为什么选 BM25 + 向量混合检索、RRF 的 k 怎么定，换真实 embedding 后指标变化多少
2. 一个检索失败案例：是 chunk 边界、query 改写、embedding 还是 rerank 的问题，怎么定位
3. 引用怎样保证落到正确页码/章节，权限过滤为什么必须发生在召回阶段
4. Agent 的最大步数、重试、人工确认、写操作保护怎么设计，失败时如何回退
5. 如何用评测集和 trace 证明改动有效；LLM-as-judge 的偏差如何处理
6. 成本、延迟、准确率、可解释性的权衡；安全与 AI Governance 的具体落点
