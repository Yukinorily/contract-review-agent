# 企业知识库助手 MVP（v0.4.1）

一个可以离线跑通、也能直接接真实模型的企业知识库与 Agent 应用：
上传 TXT / Markdown / PDF / DOCX → 解析切块 → Embedding → **Qdrant 向量 + SQLite** → **BM25 + 向量混合检索（RRF）** → 带引用回答；
在此之上提供 **LangGraph Agent**（`search_knowledge` / `get_ticket` / `create_ticket`，写操作必须人工确认）与**工程化配套**：请求日志、token/费用估算、用户反馈、Prompt 版本、30 题评测 + CI 门禁。

> 学习型项目，不是生产系统。已实测与未实测的边界都写在"当前限制"里。
> 当前工作区的 `mvp/.env` 已配置 DashScope（`text-embedding-v4` + `qwen-plus`），该文件已 gitignore；没有 Key 时会自动回退到 `local_hash` 演示向量与离线片段回答。

## 现在能做什么

### 知识库 / RAG（v0.1–v0.2）

- 多文件上传、SHA-256 去重、文档列表、删除（SQLite 与 Qdrant 同步删除）
- `TXT / Markdown / PDF / DOCX` 解析；Markdown 保留章节，PDF 保留页码，DOCX 解析标题与表格（stdlib，不依赖 python-docx）
- 句子切块 + 字符重叠 + `page/section` 元数据
- Embedding Provider：`openai_compatible`（真实语义向量，支持可选 `dimensions` 与 `batch_size`）/ `local_hash`（离线降级）/ `auto`
- Qdrant：本地嵌入式（默认）或远程 `MVP_QDRANT_URL`；COSINE；collection 名带 embedding 签名后缀，切换模型自动重建
- 混合检索：BM25（章节标题加权）+ Qdrant 余弦 → RRF；向量阈值 + BM25 阈值过滤；Embedding/Qdrant 失败自动降级 BM25 并返回 `warning`
- 离线片段回答 / OpenAI 兼容 LLM 回答，LLM 失败自动降级
- 30 题检索评测（hit@1 / hit@3 / MRR）+ 门禁参数 `--gate`

### LangGraph Agent（v0.4）

- `app/agent_service.py`：LangGraph `StateGraph`，`agent ↔ tools` 循环；无工具调用时直接回答，最多 `MVP_AGENT_MAX_STEPS`（默认 6）步、最多 `MVP_AGENT_MAX_TOOL_CALLS`（默认 8）次工具调用
- 工具契约（OpenAI `tools` JSON Schema）：
  - `search_knowledge(query)`：复用混合检索，返回带 `[n]` 编号的资料片段与 citations
  - `get_ticket(ticket_id)`：查询 SQLite `tickets` 表（内置 3 条示例工单 `INC-1001`–`INC-1003`）
  - `create_ticket(title, description, priority)`：**写操作，不直接执行**。生成待确认记录后图停止，返回 `status=pending_confirmation` 与确认单
- 人工确认：`POST /api/agent/confirm`，`approve=true` 才真正写入工单；`false` 拒绝；超过 `MVP_PENDING_TTL_SECONDS`（默认 600 秒）过期；重复确认幂等（返回 `already_approved`，不会重复创建）
- 审计日志：`audit_log` 记录 `agent_chat`、`propose_create_ticket`、确认后的 `create_ticket`、`query_feedback` 等；`GET /api/audit`
- 示例工单查询 `GET /api/tickets`
- 可控性：未知工具 / 非法 JSON / 参数校验失败会回传模型；超步数或超工具次数返回 `stopped_limit`；未配置 LLM 或 LLM 调用失败时降级为知识库问答（`agent_fallback_rag`）
- Web 界面：**Agent 助手 / 知识库问答** 模式切换、工具调用轨迹、待确认卡片（确认创建 / 取消按钮）

### 工程化与持续优化（v0.4.1）

- **Git 仓库**：`mvp/` 已 `git init`（`main` 分支），基线 v0.4 与工程化改动分开提交；`.env` / `data/` / `.venv` 均在 `.gitignore`
- **CI 配置**：`.github/workflows/ci.yml`——Ubuntu + Python 3.12，安装依赖 → `pytest` → `seed_samples` → `run_eval --gate`（离线 `local_hash` 环境，不需要任何 Key）。**注意：workflow 文件已做 YAML 校验与本地等价命令验证，尚未 push 到 GitHub 实际执行**
- **请求日志与运行指标**（SQLite `query_logs`，`app/observability.py`）：
  - 每次 RAG / Agent 请求记录：kind、actor、prompt 版本、问题、mode/status、模型、延迟（总 / 检索 / 生成）、输入输出 token、估算费用、步数/工具次数、引用数、warning、反馈、meta
  - `GET /api/logs?limit=20` 查看最近日志；`GET /api/stats` 汇总请求数、模式分布、延迟 avg/p50/p95/max、token 合计、费用合计、warning 数、反馈好评率
  - 回答返回新增字段：`log_id`、`prompt_version`、`input_tokens`、`output_tokens`、`cost`、`currency`、`retrieval_ms`、`generation_ms`
- **用户反馈**：`POST /api/logs/{log_id}/feedback`（`helpful` + 可选 `comment`/`actor`），写入 `query_logs` 并记审计；界面每条回答带"有用 / 没用"按钮
- **Prompt 版本**：`app/prompts.py` 统一管理 RAG / Agent system prompt 与 `PROMPT_VERSION`（当前 `2026-12-16.r1`）；可用 `MVP_PROMPT_VERSION` 覆盖；每次请求日志都记录版本
- **费用估算**：按配置的每百万 token 单价（`MVP_LLM_PRICE_INPUT_PER_1M`、`MVP_LLM_PRICE_OUTPUT_PER_1M`、`MVP_COST_CURRENCY`，默认 0 = 不计价只记 token）计算 `cost` 并累计到 stats
- **评测集扩充与门禁**：`eval/questions.json` 从 13 扩到 **30 条**（含同义/改写问法）；`scripts/run_eval.py --gate --min-hit1 0.85 --min-hitk 0.95 --min-mrr 0.90` 不达标退出 1
- `.dockerignore` 补齐；Web 顶部显示"运行指标"（请求数 / 平均与 P95 延迟 / tokens / 费用 / 反馈）

### 通用

- FastAPI + Swagger `/docs`，**38 个 pytest 测试**，原生 HTML/CSS/JS 单页界面（无外部 CDN）
- `start_mvp.bat`：Windows 双击常驻启动 8001 端口

## 架构

```text
浏览器（app/static/index.html）
   │ 上传 / RAG 提问 / Agent 消息 / 确认卡片 / 反馈
   ▼
FastAPI（app/main.py）
   ├─ ingest.py → parsers.py → chunking.py → embeddings.py → SQLite + Qdrant
   ├─ query_service.py（RAG）
   │    ├─ retrieval.py（BM25 + Qdrant Top-N → 阈值过滤 → RRF）
   │    └─ generation.py（qwen-plus / OpenAI 兼容 / 离线片段）→ prompts.py
   ├─ agent_service.py（LangGraph StateGraph）
   │    ├─ agent 节点：LLM tool calling（qwen-plus）
   │    ├─ tools 节点：search_knowledge / get_ticket / create_ticket
   │    └─ 路由：answered / pending_confirmation / stopped_limit
   ├─ observability.py → store.query_logs / query_stats（tokens、cost、latency、feedback）
   └─ store.py：documents / chunks / meta / tickets / pending_actions / audit_log / query_logs
```

写操作：`create_ticket` 只生成 `pending_actions`；`POST /api/agent/confirm` 批准时在同一 SQLite 事务里创建工单、更新确认单状态并写审计。

## 快速开始

假设当前目录是 `mvp/`。以下命令使用项目内虚拟环境；Git Bash 下把 `.venv\Scripts\python` 写成 `.venv/Scripts/python`。

```bash
cd mvp
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python scripts\seed_samples.py
.venv\Scripts\python -m uvicorn app.main:app --reload --port 8001
```

打开：

- Web 界面：<http://127.0.0.1:8001>（8000 端口在本机被其他服务占用，统一用 8001）
- API 文档：<http://127.0.0.1:8001/docs>

**打不开时**：由 WorkBuddy 后台任务启动的 uvicorn 进程可能在闲置或会话切换后被回收（端口无监听），不是代码问题。在 `mvp/` 双击 `start_mvp.bat`（保持窗口打开），或重新执行 `uvicorn` 命令，再访问 8001。

**本地嵌入式 Qdrant 单进程提示**：同一数据目录同一时间只允许一个进程打开；本项目每次操作开/关客户端，单 worker 服务运行时偶尔在另一进程跑 `run_eval.py` 实测可用，但并发请求与脚本同时访问可能抢锁失败，也不要用多 worker / 多进程并发写同一目录。需要多进程请改用远程 Qdrant。

## 配置模型与成本

复制 `.env.example` 为 `.env` 填写。当前工作区的 `.env` 已配置 DashScope（Key 不写进本文档/代码）：

```env
# LLM（OpenAI 兼容 Chat Completions）
MVP_LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
MVP_LLM_API_KEY=你的Key
MVP_LLM_MODEL=qwen-plus

# Embedding（OpenAI 兼容 /embeddings）
MVP_EMBEDDING_PROVIDER=openai_compatible
MVP_EMBEDDING_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
MVP_EMBEDDING_API_KEY=你的Key
MVP_EMBEDDING_MODEL=text-embedding-v4
MVP_EMBEDDING_DIMENSIONS=1024
MVP_EMBEDDING_BATCH_SIZE=10   # v4 单次最多 10 条
```

- 接口要求：`POST {BASE_URL}/embeddings`（`{"model","input":[...],"encoding_format":"float","dimensions":?}` → `{"data":[{"index","embedding"}]}`）；LLM 走 `POST {BASE_URL}/chat/completions`，Agent 需要模型支持 OpenAI `tools` / `tool_calls`。
- `MVP_EMBEDDING_API_KEY` 留空时回退使用 `MVP_LLM_API_KEY` / `MVP_LLM_BASE_URL`（同一服务商适用）。
- 切换模型/维度后：重启自动重建索引（签名绑定新 collection；旧 collection 保留在磁盘，需要时手动清理），或运行 `.venv\Scripts\python scripts\reindex.py`。
- 阈值（只在 5 篇样例文档 + `text-embedding-v4` 上校准，**换真实语料必须重标**）：
  - `MVP_VECTOR_SCORE_THRESHOLD=0.55`（不填时 local_hash=0.08 / openai_compatible=0.25）
  - `MVP_BM25_SCORE_THRESHOLD=2.5`（默认 0 表示不过滤）
- 成本估算（可选）：`MVP_LLM_PRICE_INPUT_PER_1M`、`MVP_LLM_PRICE_OUTPUT_PER_1M`、`MVP_COST_CURRENCY=CNY`；价格按你的账单/合同填写，**默认 0 只统计 token 不计价**，不内置任何可能过时的定价。
- Prompt 版本：`MVP_PROMPT_VERSION`（留空使用 `app/prompts.py` 的 `PROMPT_VERSION=2026-12-16.r1`）。
- Agent 配置：`MVP_AGENT_MAX_STEPS=6`、`MVP_AGENT_MAX_TOOL_CALLS=8`、`MVP_PENDING_TTL_SECONDS=600`
- Qdrant：默认本地嵌入式 `mvp/data/qdrant`；远程设置 `MVP_QDRANT_URL` 与可选 `MVP_QDRANT_API_KEY`（远程模式与 Docker 均未在本机实测）

## API 示例

```bash
BASE=http://127.0.0.1:8001

# 健康检查（模型、Qdrant、Agent、prompt 版本、可观测性配置）
curl "$BASE/api/health"

# 上传文档 / 知识库问答（RAG）
curl -X POST "$BASE/api/documents" -F "files=@sample_docs/员工年假与请假制度.md"
curl -X POST "$BASE/api/query" -H "Content-Type: application/json" \
  -d "{\"question\":\"年假有几天？怎么申请？\",\"actor\":\"demo-user\"}"

# Agent：查工单 / 创建工单（第一次只返回 pending_confirmation）
curl -X POST "$BASE/api/agent/chat" -H "Content-Type: application/json" \
  -d "{\"message\":\"帮我查一下工单 INC-1001\",\"actor\":\"demo-user\"}"
curl -X POST "$BASE/api/agent/chat" -H "Content-Type: application/json" \
  -d "{\"message\":\"请帮我创建一个工单：VPN 一直连不上，影响远程办公，优先级 P2\",\"actor\":\"demo-user\"}"
curl -X POST "$BASE/api/agent/confirm" -H "Content-Type: application/json" \
  -d "{\"confirmation_id\":\"conf_...\",\"approve\":true,\"actor\":\"demo-approver\"}"

# 工单 / 审计 / 请求日志 / 运行指标 / 反馈
curl "$BASE/api/tickets"
curl "$BASE/api/audit?limit=20"
curl "$BASE/api/logs?limit=20"
curl "$BASE/api/stats"
curl -X POST "$BASE/api/logs/<log_id>/feedback" -H "Content-Type: application/json" \
  -d "{\"helpful\":true,\"comment\":\"回答准确\",\"actor\":\"demo-user\"}"
```

回答响应（RAG / Agent）新增的可观测字段：

```json
{
  "log_id": "q_0c094878107b4e0c",
  "prompt_version": "2026-12-16.r1",
  "input_tokens": 440,
  "output_tokens": 176,
  "cost": 0.0,
  "currency": "CNY",
  "latency_ms": 5365.7,
  "retrieval_ms": 949.8,
  "generation_ms": 4415.9
}
```

Agent 额外返回 `status`、`steps`、`llm_calls`、`tool_trace`、`pending_confirmation`、`citations` 等。确认接口返回 `status`: `approved` / `already_approved` / `rejected` / `expired`（不存在返回 404）。

## 测试与评测

```bash
cd mvp
.venv\Scripts\python -m pytest -q          # 38 passed

# 真实模型（.env 已配置时）评测 + 门禁
.venv\Scripts\python scripts\run_eval.py --top-k 3 --gate \
  --min-hit1 0.85 --min-hitk 0.95 --min-mrr 0.90
```

- `run_eval.py` 使用真实检索链路；当前 30 题是围绕 5 篇样例文档编写的合成题（含同义/改写问法），**不能代表真实语料**；CI 使用 `local_hash` 离线跑同一脚本。
- `tests/` 共 38 个测试：解析/切块/检索/Embedding/HTTP stub 端到端、Agent 工具/确认/幂等/过期/限额/降级，以及可观测性（日志、token 成本、反馈、stats、prompt 版本）。
- CI 等价本地命令（无 `.env`、离线）：

```bash
env MVP_EMBEDDING_PROVIDER=local_hash MVP_LLM_API_KEY="" MVP_EMBEDDING_API_KEY="" \
    MVP_VECTOR_SCORE_THRESHOLD="" MVP_BM25_SCORE_THRESHOLD=2.5 \
    MVP_DB_PATH=./data/ci.db MVP_QDRANT_PATH=./data/qdrant_ci \
    python -m pytest -q
env ... python scripts/seed_samples.py
env ... python scripts/run_eval.py --top-k 3 --gate
```

### 实测记录（2026-12-15 ~ 12-16，DashScope）

**RAG（v0.2）**
- `text-embedding-v4` 1024 维（batch=10）；Qdrant collection `knowledge_chunks__ed134faa` 16 points
- 13 题评测 13/13；扩充到 30 题后仍 **30/30**（hit@1 100%、hit@3 100%、MRR 1.000）；离线 `local_hash` + 同样 30 题也 30/30，GATE PASS
- 真实 `qwen-plus` 回答带 [1][2][3] 引用；无关问题"公司食堂几点开门？"→ `no_answer`

**Agent（v0.4，LangGraph 1.3.3 + qwen-plus）**
- 查 `INC-1001` → `answered`、2 步、`get_ticket ok`；年假问题 → `search_knowledge ok` + 3 citations；创建工单 → `pending_confirmation`（工单表仍 3 条）→ 确认后建 `INC-1004` → 重复确认 `already_approved`（仍 4 条）

**工程化与观测（v0.4.1）**
- 真实 RAG 请求：`input_tokens=440`、`output_tokens=176`，`retrieval_ms=949.8`、`generation_ms=4415.9`、total 5365.7；`log_id`、`prompt_version=2026-12-16.r1` 正常写日志
- 真实 Agent 请求：`llm_calls=2`、`input_tokens=1537`、`output_tokens=131`、3842.6 ms；只产生 1 条 `kind=agent` 日志（降级 RAG 不重复记账）
- 反馈：`POST /api/logs/q_.../feedback {"helpful":true}` → 200；`/api/stats` 汇总 2 次请求、tokens 1977→307、平均 4604.1 ms、P95 5289.5 ms、好评率 1.0
- 费用：本机未填单价（`pricing_configured=false`），`estimated_cost=0`，只统计真实 token；配单价后的计费公式由单元测试覆盖（1000/500 tokens × 2/8 元每百万 = 0.006）

## 目录结构

```text
mvp/
├─ app/
│  ├─ main.py            # FastAPI 路由（RAG / Agent / 确认 / 工单 / 审计 / logs / stats / feedback）
│  ├─ config.py          # 环境变量 / .env
│  ├─ prompts.py         # Prompt 注册表 + PROMPT_VERSION
│  ├─ ingest.py / parsers.py / chunking.py / text.py
│  ├─ embeddings.py      # local_hash + openai_compatible
│  ├─ vector_store.py    # Qdrant（本地 / 远程）
│  ├─ index.py           # 签名、自动重建、payload
│  ├─ retrieval.py       # BM25 + 向量 + 阈值 + RRF
│  ├─ query_service.py   # RAG 编排、降级、citations、计时、请求日志
│  ├─ generation.py      # LLM 回答 + usage 提取 + 离线片段降级
│  ├─ agent_service.py   # LangGraph Agent + 工具 + 人工确认 + 审计 + usage 累计
│  ├─ observability.py   # 请求日志 / token 成本 / 反馈 / stats
│  ├─ store.py           # documents/chunks/meta/tickets/pending_actions/audit_log/query_logs
│  └─ static/index.html  # Agent / RAG 双模式 + 确认卡片 + 运行指标 + 反馈按钮
├─ eval/questions.json   # 30 条检索评测问题
├─ scripts/              # seed_samples.py / run_eval.py(--gate) / reindex.py
├─ tests/                # 38 个 pytest（含 test_agent.py / test_observability.py）
├─ .github/workflows/ci.yml  # pytest + 离线评测门禁（未在 GitHub 实际运行）
├─ .dockerignore / .gitignore
├─ requirements.txt      # fastapi / uvicorn / pypdf / httpx / qdrant-client / langgraph / pytest
├─ .env.example / start_mvp.bat
├─ Dockerfile / docker-compose.yml
├─ README.md / ROADMAP.md / JD-GAP-ANALYSIS.md
```

## 关键设计取舍

| 选择 | 原因 | 代价 / 何时替换 |
|---|---|---|
| 写操作不交给 LLM 直接执行 | `create_ticket` 只生成 `pending_actions`，由 `POST /api/agent/confirm` 确认后在同一事务落库 | 确认后不恢复原图；需前端/调用方展示结果 |
| 确认单持久化 + 幂等 | 防重复点击/重试重复建单；重复确认返回 `already_approved` | 需清理过期记录；生产需更强锁/事务 |
| 每次 Agent 请求独立执行图 | 先保证单轮工具循环可控、可测 | 无跨请求会话状态/checkpoint |
| 本地 SQLite 请求日志替代完整 tracing | 零依赖记录每次请求的延迟、token、费用、反馈，便于回归分析 | 无分布式 trace、无集中检索/采样/告警；规模化需 Langfuse/OTel + 日志仓库 |
| LLM 调用内解析 usage，未跟踪 Embedding token | 生成质量与主要成本在 Chat/Agent；实现改动小 |  Embedding 请求 token 未入账；需要更完整成本核算时给 Provider 加 usage 回调 |
| 单价默认 0、通过环境变量配置 | 避免内置会过时的价格产生误导 | 默认 `estimated_cost=0`，需按合同价填写才可比较费用 |
| Prompt 文件化 + 版本号 + 每日志记录 | 改 Prompt 后可对比不同版本的指标与反馈 | 版本号需手动 bump；尚无 A/B 分流 |
| 评测集 30 题 + `--gate` | 用可执行门槛防止检索回退；CI 可离线运行 | 仍是 5 篇样例上的合成题，阈值/门禁不能代表真实语料 |
| `local_hash` 作为无 Key 降级 | 离线/CI 可跑测试，不依赖外部 API | 非语义向量，不能代表真实检索效果 |
| 向量阈值 + BM25 阈值 | 过滤弱候选，避免无关问题被硬答 | 当前值 0.55/2.5 只在样例上校准，换语料需重标 |
| 启动按签名自动重建 Qdrant | 换模型/旧库升级无需手工步骤 | 大语料会产生 Embedding 费用，生产应改用显式任务 |

## 当前限制（诚实说明）

- **Agent 是单轮、Mock 工具**：`tickets` 是 SQLite 示例数据；无真实工单/ITSM/知识库系统 API 集成；无多轮对话/checkpoint、无确认后自动续跑 Agent。
- **无鉴权/RBAC**：`actor` 由请求体传入，任何人可调用确认/反馈接口；无工具级权限、租户隔离或身份校验。**不要暴露到公网或存真实敏感数据**。
- **安全护栏有限**：有工具参数校验、写操作确认与基本 Prompt 约束，但没有系统化的 Prompt 注入防护、越权测试、PII 脱敏、限流或内容安全审核。
- **可观测性仍是本地简化版**：请求日志/指标/反馈都在 SQLite + `/api/logs`、`/api/stats`，没有 Langfuse/OpenTelemetry、看板、告警、日志轮转/保留策略；`query_logs.question` 会保存问题文本（最多 500 字），未做脱敏。
- **成本估算不完整**：只统计 Chat/Agent 的输入输出 token（来自响应 `usage`）；不统计 Embedding token；价格默认 0；货币只做展示不做汇率换算；`DashScope` 返回的 token 已实测记录。
- **评测仍是小语料**：30 题简单合成题，阈值 0.55/2.5 与门禁阈值均针对样例集设定，真实语料必须重新评测与校准；没有 Ragas/DeepEval 的忠实度/引用正确率评估。
- **CI 尚未在 GitHub 实际运行**：`.github/workflows/ci.yml` 已通过 YAML 解析校验，且同样命令已在本机离线环境跑通（38 tests + 30/30 eval gate），但还没有 push 到 GitHub 触发真实 Actions。
- **Docker 未验证**：本机没有 Docker；`Dockerfile` / `docker-compose.yml` 未实际构建；compose 未包含独立 Qdrant 服务。
- **无 Rerank、无元数据/密级权限过滤、无文档版本管理与增量更新、无 Docling 复杂解析**；PDF 仅文本抽取，扫描件/复杂表格不支持。
- **无流式输出、无跨请求会话记忆**；写工具只有 `create_ticket`；未做缓存/限流/异步入库/负载测试。
- **只实测了 DashScope**：`text-embedding-v4` + `qwen-plus`；其他 OpenAI 兼容服务未验证；Qdrant 远程模式未实测。
- **API Key 只保存在本地 `mvp/.env`（gitignore）**：不要提交 `.env` 或把带 `.env` 的目录分享给他人；如在聊天/公开场合暴露过 Key，请到控制台轮换。

## 下一步

- 安全治理：登录/RBAC、文档部门/密级 Qdrant payload 过滤、工具级授权、完整查询审计、Prompt 注入/越权测试
- Agent 完善：LangGraph checkpointer 多轮会话与确认后恢复、接真实工单/知识系统 API（MCP/工具网关）
- 工程化继续：GitHub 远端 push 后跑通 Actions、Docker Compose 实测、远程 Qdrant、Ragas/DeepEval、Langfuse/OTel tracing、流式输出、缓存/限流/异步入库
- 业务试点：用真实业务文档与 3–5 位用户试用，重新校准阈值/评测集并记录采用指标

详见 `ROADMAP.md` 与 `JD-GAP-ANALYSIS.md`。
