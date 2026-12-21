# 企业知识库、Agent 与合同审核平台（v1.0.0）

一个可离线运行、也能接真实模型的企业 AI 应用：

- **知识库 / RAG**：上传 TXT / Markdown / PDF / DOCX → 解析切块 → Embedding → Qdrant + SQLite → BM25 + 向量混合检索（RRF）→ 带引用回答
- **LangGraph Agent**：知识检索 / 查工单 / 创建工单，写操作必须由审批人确认，并可在确认后继续会话
- **安全与治理**：本地登录 + RBAC（含 `legal_reviewer` 法务复核角色）、部门/密级 ACL、工具级授权、注入筛查、限流、每日预算、多轮会话、SSE 流式
- **合同审核**：条款解析、双规则库（采购/服务、NDA）、缺失/启发式/交叉一致性检查、实体抽取、规则预筛、可逆 PII 脱敏、LLM 初审 + 独立校验、可执行修订（改写/新增/删除/仅提示 + 谈判优先级）、**Word 原生修订稿导出**、异步审查任务与进度、缓存复用、版本对比、法务复核、规则统计与评测

**在线仓库**：<https://github.com/Yukinorily/contract-review-agent> · **技术栈**：Python 3.12 · FastAPI · LangGraph · Qdrant · SQLite · DashScope `qwen-plus` / `text-embedding-v4` · python-docx / OOXML · 原生 HTML/CSS/JS · pytest · GitHub Actions · Docker

## 最新版本 v1.0.0

- **合同审核主线完善**：可执行修订（`action` / `replacement_text` / `negotiation_tier`）、Word 原生修订稿（`w:ins / w:del`，支持 `only_accepted` 过滤）、缺失/启发式/4 类交叉一致性检查、实体抽取、规则 `triggers` 预筛、可逆 PII 脱敏、独立校验员过滤过度报告、JSON 修复与重试、异步审查任务（轮询 + SSE 进度）、审查缓存、版本 `diff`、DOCX 隐藏修订检测
- **双规则库**：`purchase_service`（采购/服务合同：10 规则 + 3 启发式 + 4 项一致性检查，v2026-12-21.r2）与 `nda`（保密协议：8 规则 + 1 项一致性检查，v2026-12-21.r1）
- **法务复核与权限收敛**：新增 `legal_reviewer` 角色（可见全部部门/密级、可复核合同发现、可看规则统计）；`member` 调用复核返回 403 并写入审计
- **版本定稿**：API 版本 `1.0.0`；配置前缀统一为 `APP_`；启动脚本 `start_server.bat`；界面与文档统一为正式版本表述
- **工程化**：**63** 个 pytest 测试；30 题检索评测门禁；合同规则离线评测门禁；CI 内置密钥泄漏扫描；GitHub Actions 实跑通过（测试 + 两套离线门禁 + Docker 构建 + 容器烟雾测试）
- **真实模型链路已实测**（`text-embedding-v4` 1024 维 + `qwen-plus`）；无 Key 时自动降级为 `local_hash` 与离线片段/规则模式

> **定位说明**：本项目是可运行、可评测、可部署的工程化版本，但尚未经过真实业务试点与生产级验证，也**不提供法律意见**。已实测与未实测的边界都写在「当前限制」里。
> 仓库不包含任何 Key；`.env` 已 gitignore，没有 Key 时会自动回退到 `local_hash` 演示向量与离线片段回答。

## 界面截图（功能页）

### 1. 登录与 RBAC

本地账号登录（PBKDF2 密码哈希 + Bearer 会话）；演示账号点击可填入。角色：`member` / `legal_reviewer` / `approver` / `admin`，合同复核仅法务复核人、审批人或管理员可操作。

![登录页](docs/screenshots/01-login.png)

### 2. Agent 助手：工具调用

LangGraph Agent 调用 `get_ticket` 查询工单，界面显示工具轨迹、调用步数、耗时与 token。

![Agent 助手 · 工单查询](docs/screenshots/02-agent-assistant.png)

### 3. Agent 写操作：人工确认

`create_ticket` 是写操作，Agent 不会直接执行：先暂停并生成待确认卡片，只有审批人/管理员确认后才写入，并在确认后继续生成后续回答。

![Agent 助手 · 人工确认](docs/screenshots/03-agent-confirm.png)

### 4. 知识库问答：混合检索 + 引用溯源

BM25 + Qdrant 向量 RRF 融合检索，回答带 `[n]` 引用；展开可查看原文片段、章节与 BM25/向量/RRF 分数；支持 SSE 流式回答。

![知识库问答](docs/screenshots/04-knowledge-qa.png)

### 5. 合同审核：审查概览（法务视角）

以法务复核人 `legal` 登录：审查在后台异步执行并显示进度；概览展示规则+LLM 模式、token、独立校验丢弃数、风险分布、摘要、关键信息抽取（当事人/金额/比例/日期/争议机构）与待复核发现。

![合同审核 · 审查概览](docs/screenshots/05-contract-review.png)

### 6. 合同审核：可执行修订与逐条复核

每条发现带动作（替换/新增/删除/仅提示）、谈判优先级（必须修改/可谈判/可选完善）与**建议改写文本**；法务可接受/驳回/重置并填写备注；可导出 Markdown 报告与 **DOCX 原生修订稿**。

![合同审核 · 风险发现与人工复核](docs/screenshots/06-contract-findings.png)

> 截图来自本地演示库与合成合同样例（`sample_contracts/`），审查结果由真实 `qwen-plus` 生成（含独立校验丢弃 1 条）；登录页演示账号仅用于本地演示。

## 功能总览

### 知识库 / RAG

- 多文件上传、SHA-256 去重、文档列表、删除（SQLite 与 Qdrant 同步删除）
- `TXT / Markdown / PDF / DOCX` 解析；Markdown 保留章节，PDF 保留页码，DOCX 解析标题与表格
- 句子切块 + 字符重叠 + `page/section` 元数据
- Embedding Provider：`openai_compatible`（真实语义向量，支持 `dimensions` 与 `batch_size`）/ `local_hash`（离线降级）/ `auto`
- Qdrant：本地嵌入式（默认）或远程 `APP_QDRANT_URL`；COSINE；collection 名带 embedding 签名后缀，切换模型自动重建
- 混合检索：BM25（章节标题加权）+ Qdrant 余弦 → RRF；向量阈值 + BM25 阈值过滤；Embedding/Qdrant 失败自动降级 BM25 并返回 `warning`
- 离线片段回答 / OpenAI 兼容 LLM 回答，LLM 失败自动降级
- 30 题检索评测（hit@1 / hit@3 / MRR）+ `--gate`；可选 LLM-as-judge 答案评测脚本

### 合同审核

- **规则库**：`playbooks/purchase_service.json`（采购/服务合同，10 规则 + 3 启发式 + 4 项一致性检查，v2026-12-21.r2）与 `playbooks/nda.json`（保密协议，8 规则 + 1 项一致性检查，v2026-12-21.r1）。每条规则带 `triggers`（规则预筛）、`check_points`、`guidance`、`suggested_fix`、`negotiation_tier`、`model_clause`（缺失条款可插入文本）
- **条款级解析**：识别 `第X条` / `附件X` / `1.`（Markdown 前缀兼容），保留 `clause_id`、原文、页码、字符偏移；无编号时降级为 `1.` 标题或整文单一事项；首部单列为 `首部`
- **确定性检查（不依赖 LLM）**：
  1. **缺失条款**：`required` 规则的关键词（`presence_any/presence_all`）未覆盖时直接生成 `source=deterministic, category=missing` 发现，并附 `insert` 动作与可插入条款文本；
  2. **启发式规则**：可配置正则 + 阈值（预付款 > 30%、境外仲裁/境外法律、无限责任/不设上限），命中即给出 `replace` 改写文本或 `comment`；
  3. **交叉一致性检查**：金额大小写一致性（内置中文大写金额解析）、仲裁与诉讼并存冲突、引用附件但无对应附件正文、空白待填字段（`source=consistency, category=consistency`）
- **实体抽取**（确定性）：当事人、金额（数值 + 大写折算）、比例、日期、期限、适用法律、争议机构；随审查结果保存并展示、写入报告
- **LLM 审查与护栏**：
  - **规则预筛**：按规则 `triggers` 只把与本文本相关的规则送模型（`rules_considered / rules_total` 可观测）
  - **可逆 PII 脱敏**（`app/redaction.py`）：送模型前把身份证号、银行卡/账号、手机号、邮箱替换为 `[PII_n]`，返回后还原到摘要/引用/改写文本再校验；不脱敏姓名、公司名等，属于启发式而非合规保证
  - **强制逐字引用**：每条 LLM 发现必须带 `quote`；服务端按忽略空白差异定位并回填**合同原文精确切片**；找不到引用/规则不存在/空问题/越界规则丢弃并计数（`dropped_unverified`、`dropped_invalid`）；引用落在其他条款时自动重定位条款号
  - **JSON 修复与重试**：解析器容忍 Markdown 代码块、尾随逗号、非严格换行；解析失败按 `APP_CONTRACT_JSON_RETRIES` 自动重试（默认 1 次）
- **独立校验员**：第二次 LLM 调用逐条判断初审发现 `valid / invalid / uncertain`；`invalid` 自动丢弃（`dropped_validator`），`uncertain` 置信度 ×0.7；校验失败时保留初审发现并写 `warning`；同样先脱敏再送模型
- **可执行修订**：每条发现含 `action`（`replace/insert/delete/comment`）、`replacement_text`（可直接替换/新增的文本）、`negotiation_tier`（`must/tradeable/optional`）
- **Word 原生修订稿**：`GET /api/contracts/{id}/redline.docx` 生成含 `w:ins / w:del` 的 DOCX（可在 Word 中逐条接受/拒绝）；未驳回发现（已接受 + 待复核）默认纳入，`only_accepted=true` 只含已接受；批注类/重叠冲突建议列在文末附录
- **人工复核**：`legal_reviewer / approver / admin` 可标记 `accepted / rejected / pending` 并填备注；`member` 调用返回 403 并写审计；记录复核人与时间
- **异步审查与缓存**：`POST /api/contracts/{id}/review/async?force=` 在后台线程执行并持续更新任务表；`GET /api/contracts/review-jobs/{job_id}` 轮询、`GET .../events` SSE 进度；审查结果按 `sha256 + 合同类型/立场 + 规则库版本 + Prompt 版本 + 模型 + 脱敏/校验开关` 生成 `cache_key` 复用（`force=true` 强制重算，缓存命中会克隆为新批次并标记 `cached_from`）
- **版本对比**：上传时可关联 `previous_contract_id`；`GET /api/contracts/{id}/diff[?against=other_id]` 输出条款级新增/删除/修改；DOCX 上传自动检测 Word 修订/批注标记数（`tracked_changes`）并在审查时提示
- **报告与统计**：Markdown 报告（含关键信息抽取、动作/优先级、改写文本、复核备注）；`GET /api/contracts/analytics` 按规则/来源聚合接受/驳回率、审查 token/延迟/丢弃计数（法务/审批人/管理员可看）
- **离线降级**：未配置 LLM 时只执行缺失条款 + 启发式 + 一致性检查（`mode=rules_only`）；LLM 失败时保留结构化结果并标记 `status=partial`

### LangGraph Agent

- `app/agent_service.py`：LangGraph `StateGraph`，`agent ↔ tools` 循环；最多 `APP_AGENT_MAX_STEPS`（默认 6）步、`APP_AGENT_MAX_TOOL_CALLS`（默认 8）次工具调用
- 工具：`search_knowledge(query)`（复用混合检索 + ACL）、`get_ticket(ticket_id)`（SQLite 示例工单，按部门过滤）、`create_ticket(title, description, priority)`（写操作，只生成待确认单）
- 人工确认：仅 `approver / admin` 可调用 `/api/agent/confirm`；拒绝/过期/重复确认幂等；确认结果写回线程并继续生成后续回答（`followup`）
- 多轮会话：`thread_id` 持久化在 SQLite `agent_threads`（保留最近 4 轮，不拆散工具调用对）；他人线程返回 403
- 可控性：最大步数/工具次数、未知工具/非法参数回传模型、超限 `stopped_limit`、未配置 LLM 或失败降级为知识库问答
- 界面：**Agent 助手 / 知识库问答 / 合同审核** 三模式切换、工具轨迹、待确认卡片、确认后续答、流式开关、反馈按钮

### 安全与 AI Governance

- **本地登录会话**：PBKDF2-HMAC-SHA256（120k 次迭代 + 随机盐）+ 不透明 Bearer token（库中只存 SHA-256 哈希，默认 8 小时）；除健康检查、登录、首页外均需登录
- **RBAC 四角色**：`member`（问答/上传本部门文档/发起审查）、`legal_reviewer`（看全部部门与密级、复核合同发现、查看合同统计）、`approver`（+ 确认写操作、查看运行指标/日志/审计）、`admin`（+ 上传任意部门、删除任意文档）
- **文档/合同 ACL**：按「部门 + 密级」；可见范围 = `general`（管理员/法务复核人可见全部部门）+ 密级 ≤ clearance；Qdrant 召回阶段 payload filter 与 BM25 语料同时过滤；合同沿用同一规则，越权返回 403 并写审计
- **安全护栏**：Prompt 注入启发式拦截（RAG / 流式 RAG / Agent 入口）、Prompt 加固（资料只是数据）、限流（按用户/IP 滑动窗口）、每日请求/费用预算守卫；CI 运行 `scripts/scan_secrets.py` 扫描被跟踪文件中的 Key/PAT/私钥
- **审计**：`audit_log` 记录登录、上传/删除、合同审查/缓存命中/任务/复核（含 forbidden）/报告/修订稿/对比、Agent 对话/确认、注入拦截等；`GET /api/audit`（approver/admin）

### 流式输出

- `POST /api/query/stream`（SSE）：`meta → delta… → done`；调用 OpenAI 兼容 `stream: true` 并带 `stream_options.include_usage`；失败降级离线片段，流式中断已有内容时 `mode=llm_partial`
- Agent 仍为同步 JSON 返回；合同审查进度用任务轮询/SSE（见上）

### 工程化与可观测

- **Git / CI/CD**：仓库 `main`；GitHub Actions `ci.yml`（自建 SHA-256 checkout → 密钥扫描 → pytest 63 → 离线检索/合同门禁 → Docker 构建 + 容器烟雾测试）、`release-image.yml`（tag 或手动推 GHCR）、`live-eval.yml`（手动真实模型评测）、Dependabot
- **请求日志与指标**：`query_logs` 记录 kind / actor / prompt 版本 / mode / status / 模型 / 延迟拆分 / 输入输出 token / 估算费用 / 引用数 / warning / 反馈 / meta；`GET /api/logs`、`GET /api/stats`；回答下方「有用/没用」反馈
- **Prompt 版本**：`app/prompts.py`：`PROMPT_VERSION=2026-12-21.r1`（RAG/Agent）、`CONTRACT_REVIEW_PROMPT_VERSION=2026-12-21.r2`、`CONTRACT_VALIDATOR_PROMPT_VERSION=2026-12-21.r1`；可用 `APP_PROMPT_VERSION` 覆盖主版本
- **评测**：`scripts/run_eval.py` 30 题检索门禁；`scripts/run_contract_eval.py` 4 份合成合同评测（规则离线/真实 LLM、`--gate`）；`scripts/run_answer_eval.py` 可选 LLM-as-judge 小样本；`scripts/scan_secrets.py` 密钥扫描
- **通用**：FastAPI + Swagger `/docs`；**63 个 pytest**；原生 HTML/CSS/JS 单页界面（无外部 CDN）；`start_server.bat`（Windows 双击常驻 8001）

## 架构

```text
浏览器（app/static/index.html：登录 → 上传/Agent/RAG → 合同审核三模式 → 复核/修订稿/对比）
   │ Authorization: Bearer <session token>
   ▼
FastAPI（app/main.py：current_user / contract_ops_user / ops_user / approver_user + RateLimiter）
   ├─ security.py       → PBKDF2、会话、user_acl、can_upload / view / delete / confirm / review_contract
   ├─ ingest / RAG      → parsers → chunking → embeddings → SQLite + Qdrant(payload=dept/classification)
   │                      retrieval（BM25 + Qdrant RRF + ACL）→ query_service / generation（SSE）
   ├─ agent_service.py  → LangGraph StateGraph + 3 工具 + SQLite 线程 + 确认后续跑
   ├─ contracts.py      → 条款解析 / 缺失+启发式+一致性检查 / 实体抽取 / 规则预筛 / PII 脱敏
   │                      LLM 初审（JSON 修复重试）+ 独立校验员 → 逐字引用回填 / 可执行修订
   │                      异步任务（threading + contract_review_jobs）/ 缓存（cache_key）
   │                      复核决策 / 版本 diff / 报告 / 修订稿 / 统计
   ├─ redaction.py      → 可逆 PII 脱敏（身份证/银行卡/手机号/邮箱 → [PII_n]）
   ├─ redline_docx.py   → OOXML 原生修订（w:ins / w:del）+ 批注类附录
   ├─ observability.py  → query_logs / usage_since / query_stats
   └─ store.py          → users / sessions / documents(chunks) / meta / tickets / pending_actions /
                          agent_threads / audit_log / query_logs / contracts(contract_clauses,
                          contract_reviews, contract_findings, contract_review_jobs)
```

写操作路径：`create_ticket` 只生成 `pending_actions` → approver/admin 调 `/api/agent/confirm` → 同一 SQLite 事务内建单、更新状态、写审计 → `resume_after_confirmation` 写回线程并继续 Agent 总结。
合同审查写路径：上传 → 条款解析/实体抽取 → 异步任务（确定性检查 → 规则预筛 + 脱敏 LLM 初审 → 独立校验 → 逐字引用回填）→ 保存审查批次与发现 → 法务/审批人复核 → 导出 Markdown 报告与 Word 原生修订稿。

## 快速开始

```bash
git clone https://github.com/Yukinorily/contract-review-agent.git
cd contract-review-agent
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env          # 可选：填写模型服务与 Key；不填也能离线运行
.venv\Scripts\python scripts\seed_samples.py
.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8001
```

打开 <http://127.0.0.1:8001> 登录。API 文档：<http://127.0.0.1:8001/docs>（先 `/api/auth/login` 拿 token，在 Swagger 点 Authorize 填 `Bearer ...`）。

**演示账号**（`APP_SEED_DEMO_USERS=1` 且用户表为空时写入；仅本地演示，上线前必须设 0 并改密）：

| 用户名 | 密码 | 角色 | 部门 | clearance | 说明 |
|---|---|---|---|---|---|
| `admin` | `admin123` | admin | platform | confidential | 管理员：跨部门上传、删除任意文档 |
| `approver` | `approver123` | approver | engineering | internal | 审批人：确认写操作、复核合同、看指标/审计 |
| `legal` | `legal123` | legal_reviewer | legal | confidential | 法务复核人：看全部部门/密级、复核合同、看合同统计 |
| `alice` | `alice123` | member | engineering | internal | 普通成员（只能上传本部门且不高于 internal） |
| `carol` | `carol123` | member | engineering | confidential | 普通成员（可处理机密级） |
| `bob` | `bob123` | member | hr | internal | HR 成员（看不到 engineering 合同/文档） |

> 已有旧数据库不会自动补建 `legal` 账号（种子只在空用户表时运行）；可停止服务后重建演示库或手工创建。**打不开时**：双击 `start_server.bat`（保持窗口）或重新执行 uvicorn 命令。

数据库迁移：启动时自动 `CREATE TABLE IF NOT EXISTS` 并对旧表 `ALTER TABLE ADD COLUMN`（为 `contracts` 增加 `previous_contract_id`、`tracked_changes`，`contract_reviews` 增加 `dropped_invalid`、`dropped_validator`、`pii_redacted`、`validator_applied`、`cache_key`，`contract_findings` 增加 `action`、`replacement_text`、`negotiation_tier`，新增 `contract_review_jobs` 表）。

## 配置

复制 `.env.example` 为 `.env` 填写（`.env` 已 gitignore，不要提交或分享）。核心变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `APP_LLM_BASE_URL` / `APP_LLM_API_KEY` / `APP_LLM_MODEL` | `https://api.openai.com/v1` / 空 / `gpt-4o-mini` | Chat Completions（兼容 OpenAI；已用 DashScope `qwen-plus` 实测） |
| `APP_EMBEDDING_PROVIDER` | `auto` | `auto / openai_compatible / local_hash` |
| `APP_EMBEDDING_BASE_URL` / `APP_EMBEDDING_API_KEY` / `APP_EMBEDDING_MODEL` | 同 LLM 基础地址 / 空 / `text-embedding-3-small` | Embedding 接口；DashScope 用 `text-embedding-v4`、`APP_EMBEDDING_DIMENSIONS=1024`、`APP_EMBEDDING_BATCH_SIZE=10` |
| `APP_VECTOR_SCORE_THRESHOLD` / `APP_BM25_SCORE_THRESHOLD` | 空（local_hash 0.08 / 云 0.25）/ 0 | 检索阈值；样例校准值为 `0.55` / `2.5`（换语料必须重标） |
| `APP_CONTRACT_MAX_CHARS` | `24000` | 单次送审的合同条款文本上限（超出截断并提示） |
| `APP_CONTRACT_VERIFY_LLM` | `1` | 是否启用独立校验员第二次 LLM 调用 |
| `APP_CONTRACT_PII_REDACTION` | `1` | 送模型前是否对身份证/银行卡/手机号/邮箱做可逆脱敏 |
| `APP_CONTRACT_JSON_RETRIES` | `1` | LLM 输出非法 JSON 时的自动重试次数（0–3） |
| `APP_AUTH_REQUIRED` | `1` | 是否启用本地登录鉴权（0 = 匿名管理员演示） |
| `APP_SEED_DEMO_USERS` | `1` | 空库写入演示账号（生产设 0） |
| `APP_RATE_LIMIT_PER_MINUTE` | `120` | 每用户/每 IP 每分钟请求上限（0 关闭） |
| `APP_DAILY_REQUEST_LIMIT` / `APP_DAILY_COST_LIMIT` | `0` / `0.0` | 每日请求/费用上限（按 UTC 日，0 不限） |
| `APP_LLM_PRICE_INPUT_PER_1M` / `APP_LLM_PRICE_OUTPUT_PER_1M` / `APP_COST_CURRENCY` | `0` / `0` / `CNY` | 每百万 token 单价，用于费用估算（默认 0 = 只记 token 不计价，未计 Embedding token） |
| `APP_QDRANT_URL` / `APP_QDRANT_PATH` / `APP_QDRANT_COLLECTION` | 空（本地模式）/ `data/qdrant` / `knowledge_chunks` | Qdrant 远程或本地嵌入式 |

> 无 Embedding Key 时自动回退 `local_hash`（非语义）；无 LLM Key 时合同审查进入 `rules_only`，RAG 进入离线片段模式。
> 本地模型（如 Ollama/vLLM）可通过任意 OpenAI 兼容 `APP_LLM_BASE_URL` 接入（未在本项目实测）。

## API 示例

```bash
BASE=http://127.0.0.1:8001
TOKEN=$(curl -s -X POST "$BASE/api/auth/login" -H "Content-Type: application/json" \
  -d '{"username":"legal","password":"legal123"}' | python -c "import sys,json; print(json.load(sys.stdin)['token'])")
AUTH="Authorization: Bearer $TOKEN"

# 上传合同（可带 contract_type=nda、previous_contract_id=上一版本ID）
curl -s -X POST "$BASE/api/contracts" -H "$AUTH" \
  -F file=@sample_contracts/software_procurement_risky.md \
  -F contract_type=purchase_service -F stance=party_a -F department=legal -F classification=internal

# 同步审查 / 强制重新审查
curl -s -X POST "$BASE/api/contracts/$CID/review?force=true" -H "$AUTH"

# 异步审查（推荐）+ 轮询 / SSE 进度
JOB=$(curl -s -X POST "$BASE/api/contracts/$CID/review/async?force=true" -H "$AUTH" | python -c "import sys,json; print(json.load(sys.stdin)['job']['id'])")
curl -s "$BASE/api/contracts/review-jobs/$JOB" -H "$AUTH"
curl -N "$BASE/api/contracts/review-jobs/$JOB/events" -H "$AUTH"

# 复核（仅 legal_reviewer / approver / admin；member 返回 403）
curl -s -X POST "$BASE/api/contracts/$CID/findings/$FID/decision" -H "$AUTH" \
  -H "Content-Type: application/json" -d '{"decision":"accepted","note":"法务确认"}'

# 导出：Markdown 报告 / Word 原生修订稿（默认含待复核，only_accepted=true 仅已接受）
curl -s "$BASE/api/contracts/$CID/report" -H "$AUTH" -o report.md
curl -s "$BASE/api/contracts/$CID/redline.docx" -H "$AUTH" -o redlined.docx

# 版本对比 / 规则统计
curl -s "$BASE/api/contracts/$CID/diff?against=$OLD_CID" -H "$AUTH"
curl -s "$BASE/api/contracts/analytics" -H "$AUTH"
```

主要接口：`POST /api/contracts`、`GET /api/contracts`、`GET /api/contracts/{id}`、`POST /api/contracts/{id}/review[?force=]`、`POST /api/contracts/{id}/review/async[?force=]`、`GET /api/contracts/review-jobs/{job_id}`、`GET /api/contracts/review-jobs/{job_id}/events`、`POST /api/contracts/{id}/findings/{fid}/decision`、`GET /api/contracts/{id}/report`、`GET /api/contracts/{id}/redline.docx`、`GET /api/contracts/{id}/diff`、`GET /api/contracts/analytics`、`DELETE /api/contracts/{id}`。

合同审查响应字段：`review`（`mode=llm_plus_rules|rules_only`、`status`、`summary`、`input_tokens/output_tokens`、`latency_ms`、`dropped_unverified`、`dropped_invalid`、`dropped_validator`、`pii_redacted`、`validator_applied`、`meta{rules_considered, validator_stats, entities, cached, sources…}`）、`findings`（`rule_id/severity/clause_id/quote/issue/suggestion/action/replacement_text/negotiation_tier/confidence/source/decision/meta`）；`GET /api/contracts/{id}` 额外返回 `clauses`、`entities`、`playbook`、`risk_counts`、`decision_counts`。

## 测试与评测

```bash
.venv\Scripts\python -m pytest -q                       # 63 passed
.venv\Scripts\python scripts\scan_secrets.py             # 密钥扫描：0 hit

# 合同审核评测（4 份合成合同）：仅规则离线 / 真实 LLM + 校验员
.venv\Scripts\python scripts\run_contract_eval.py --rules-only --gate --min-recall 0.60 --max-extra 0
.venv\Scripts\python scripts\run_contract_eval.py --json-out data/contract_eval_v1.json

# 检索评测（真实 Embedding / 离线 local_hash 两种方式）
.venv\Scripts\python scripts\run_eval.py --top-k 3 --gate --min-hit1 0.85 --min-hitk 0.95 --min-mrr 0.90
```

测试覆盖（63 个）：解析/切块/检索/Embedding/HTTP stub 端到端、可观测性、Agent（工具/确认/幂等/过期/限额/降级/多轮/确认续跑/SSE），安全（登录/401/RBAC/ACL/注入/限流/预算），合同（条款分段与偏移、逐字定位、规则缺失、启发式、伪造引用丢弃、错条款号重定位、复核、报告、合同 ACL），以及可逆 PII 脱敏、中文大写金额解析、4 类一致性检查、实体抽取、NDA 规则库、可执行修订字段、独立校验员、JSON 修复/重试、缓存复用、异步任务轮询/SSE、版本 diff、DOCX 隐藏修订检测、Word 修订稿导出、法务角色权限与规则统计。

### 评测结果（2026-12-21，4 份合成合同）

| 模式 | 问题规则召回 | 缺失条款召回 | 规则级额外发现 | 引用逐字校验 | 可执行修订/发现 | 说明 |
|---|---|---|---|---|---|---|
| 仅规则离线（`--rules-only --gate`） | **8/11（72.7%）** | 2/2 | **0** | 10/10 | 6/12 | CI 门禁 PASS；无 LLM，不含语义审查 |
| 真实 `qwen-plus` + 独立校验员 | **11/11（100%）** | 2/2 | **4** | 23/23 | 19/25 | 校验员共丢弃 3 条，但仍在“缺条款”样例多报 R03/R04、对照合同多报 R02/R06（存在过度报告） |

- 真实异步实测（`software_procurement_risky.md`）：任务阶段 `llm_review 45% → validating 78% → completed 100%`，墙钟 **53.1 秒**；tokens **6691→2289**；校验员 `valid 7 / invalid 1 / uncertain 0`，自动丢弃 1 条；共 12 条发现（10 高 / 2 中），**11 条带可执行改写/新增文本**；生成修订稿 DOCX **40,633 字节**，含原生修订标记（`w:ins` / `w:del`）。
- 样例规模小且为合成合同（含 1 份高风险、1 份缺条款、1 份对照、1 份交叉一致性冲突）；指标只作冒烟与方向参考，**不代表真实合同或真实语料效果**。换语料需重新校准阈值与预期规则。

## 目录结构

```text
contract-review-agent/
├─ app/
│  ├─ main.py            # 路由：auth / documents / query(+stream) / agent(+confirm) / tickets /
│  │                     #       contracts(+async/diff/redline/report/analytics) / logs / stats / audit
│  ├─ contracts.py       # 合同：解析、缺失/启发式/一致性检查、实体抽取、规则预筛、LLM 校验、可执行修订、缓存、异步任务、diff、报告
│  ├─ redaction.py       # 可逆 PII 脱敏（身份证/银行卡/手机号/邮箱 → [PII_n]）
│  ├─ redline_docx.py    # OOXML 原生修订稿（w:ins / w:del）+ 批注附录
│  ├─ security.py        # PBKDF2、会话、RBAC（member/legal_reviewer/approver/admin）、ACL 与授权
│  ├─ guardrails.py / rate_limit.py / config.py / prompts.py
│  ├─ ingest.py / parsers.py / chunking.py / text.py
│  ├─ embeddings.py / vector_store.py / index.py / retrieval.py
│  ├─ query_service.py / generation.py / agent_service.py / observability.py
│  ├─ store.py           # users/sessions/documents/chunks/meta/tickets/pending_actions/agent_threads/
│  │                     # audit_log/query_logs/contracts*/contract_review_jobs
│  └─ static/index.html  # 登录、上传、Agent/RAG、合同审核（异步进度/修订/复核/对比/修订稿下载）
├─ playbooks/purchase_service.json   # 采购/服务合同：10 规则 + 3 启发式 + 4 一致性检查（v2026-12-21.r2）
├─ playbooks/nda.json                # 保密协议：8 规则 + 1 一致性检查（v2026-12-21.r1）
├─ sample_contracts/                 # 4 份合成合同（高风险 / 缺条款 / 对照 / 交叉一致性冲突）
├─ eval/questions.json               # 30 条检索评测题
├─ eval/contract_cases.json          # 4 份合同评测期望
├─ scripts/                          # seed_samples.py / run_eval.py / run_answer_eval.py /
│                                    # run_contract_eval.py / reindex.py / scan_secrets.py
├─ docs/screenshots/                 # README 6 张界面截图
├─ tests/                            # 63 个 pytest
├─ .github/workflows/                # ci.yml（密钥扫描 + 测试 + 离线门禁 + Docker 烟雾）/ release-image.yml / live-eval.yml
├─ .github/dependabot.yml
├─ Dockerfile / docker-compose.yml / .dockerignore / .env.example / start_server.bat
└─ README.md / ROADMAP.md / JD-GAP-ANALYSIS.md
```

## 关键设计取舍

- **逐字引用回填而非采信模型字符串**：LLM 只提供引文与条款号，服务端按忽略空白差异定位后回填合同原文切片，引用永远可在原文逐字验证；找不到引用的发现直接丢弃并计数。
- **确定性优先 + LLM 只做语义补充**：缺失条款、金额大小写、仲裁/诉讼冲突、附件引用、空白字段、预付款比例等不依赖模型；LLM 负责规则库内的语义风险，且先按 `triggers` 预筛规则以降低 token 与无关规则诱发误报。
- **独立校验员过滤过度报告**：第二次调用只输出 `valid/invalid/uncertain` 判定，不生成新发现；`invalid` 丢弃、`uncertain` 降低置信度，校验失败保留初审并显式告警。
- **可逆 PII 脱敏**：用确定性 token 替换后再送模型，返回后还原，保证存储与原文引用不变；边界是仅覆盖正则识别的高置信标识符。
- **Word 原生修订**：直接写 OOXML `w:ins / w:del`（非纯文本 diff），可在 Word 中接受/拒绝；重叠修订与仅批注类建议降级到附录，避免破坏正文。
- **异步任务与缓存**：审查在进程内后台线程执行并落库任务状态（轮询/SSE 均可），适合单机部署；缓存键覆盖合同哈希、规则库、Prompt、模型与关键开关，强制重审走 `force=true`。
- **角色最小权限**：合同发现复核只允许 `legal_reviewer / approver / admin`；法务复核人只读跨部门、不获得管理员的删除权；普通成员只能查看自己可见合同。

## 当前限制（诚实说明）

- **合同范围仍是有限规则库**：仅 `purchase_service`（中国大陆采购/服务合同，甲方视角）与 `nda`（保密协议，披露方视角）两套合成规则库；规则未经法务审核，不构成法律意见；未覆盖劳动/租赁/股权/建设工程等。
- **LLM 仍会过度报告与漏报**：真实评测 4 份样例中校验员丢弃 3 条，但仍有 4 个规则级额外发现（缺条款样例多报 R03/R04，对照合同多报 R02/R06）；样例极小且为合成，必须人工逐条复核，不能当作准确率。
- **一致性检查是确定性启发式**：金额大小写仅识别“合同总价/合同金额…（大写）”常见句式与标准中文大写；仲裁/诉讼冲突只按句判定；附件引用只检查标题是否存在；空白字段只识别下划线；复杂格式、元数据、附件正文一致性未覆盖。
- **PII 脱敏是启发式**：仅识别 18 位身份证、16–19 位账号、手机号、邮箱；姓名、公司名、地址、合同编号、自由文本中的秘密不会脱敏；不是合规保证。
- **修订稿限制**：Word 修订只对 `replace/delete` 的逐字引用与 `insert` 生效；同一处重叠的多个建议只应用第一条，其余进入附录；仅批注类建议不生成 Word 批注，只列在文末附录；不保留原 DOCX 的样式/页眉页脚（重新排版生成）；未做 DOCX→PDF。
- **解析限制**：PDF 仅文本抽取，无 OCR；扫描件/图片/复杂表格仍弱；条款解析限于 `第X条`/`附件X`/`1.` 规则，子条层级未单独建模；DOCX 隐藏修订只做标记计数与提示，未展开/合并修订内容。
- **异步任务是单进程线程**：任务状态存 SQLite，多 worker/多实例部署需外部队列；进程重启会遗留 `running` 任务；缓存不按用户/租户隔离（基于合同内容与配置），跨合同复用审查结果时保留原始合同 ID 来源；无 TTL/清理策略。
- **复核权限为单级**：`legal_reviewer / approver / admin` 任一角色即可接受/驳回，无“双人复核/必审签”与锁定版本；复核记录在 SQLite，不是不可篡改审计。
- **身份为本地实现**：无 SSO/OIDC/MFA/改密/重置；演示账号密码公开，上线前必须 `APP_SEED_DEMO_USERS=0` 并改密；仅单租户部门/密级 ACL；旧数据库不会自动补建 `legal` 账号。
- **未做的能力**：真实工单/ITSM/法务系统 API 或 MCP 集成；法规/司法解释/裁判文书检索与时效校验；市场标准条款库/行业基准；Word 插件/OnlyOffice 在线修订；Docling/OCR 升级；Rerank；真实合同与真实用户试点；Langfuse/OTel、Ragas/DeepEval、预算告警；Embedding token 计费。
- **验证边界**：真实模型实测仅 DashScope `text-embedding-v4` + `qwen-plus`；远程 Qdrant、`docker-compose.yml`、`release-image.yml`（GHCR）、`live-eval.yml`（需仓库 Secret）尚未实际触发；本机没有 Docker；CI 的 Docker 构建与容器烟雾测试在 GitHub Runner 上通过。

## 下一步

- **真实合同试点**：用脱敏真实合同与法务/采购 3–5 位用户试用，记录 bad case/误报率/采纳率，扩充并校准规则库（劳动、租赁、SaaS、股权等）与一致性检查
- **评测升级**：引入 CUAD / LegalBench 等公开基准子集（先核对许可）与 20–30 份分级合同语料，建立 per-rule Precision/Recall 与固定回归语料门禁
- **系统接入**：工单/法务/合同归档系统 API 或 MCP；审查通过后经人工确认创建法务工单（复用现有 `create_ticket` 确认与审计）；双人复核与审批链
- **文档与协作**：保留原 DOCX 样式的修订稿、原生 Word 批注、OnlyOffice/Word 插件、版本管理 UI；OCR/Docling 复杂解析
- **治理与运维**：OIDC/SSO、输出护栏与红队测试、日志脱敏/保留轮转、集中审计；任务队列与多实例；Langfuse/OTel 与成本告警

详见 `ROADMAP.md` 与 `JD-GAP-ANALYSIS.md`。
