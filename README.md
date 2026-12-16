# 企业知识库助手 MVP（v0.4）

一个可以离线跑通、也能直接接真实模型的企业知识库与 Agent 应用：
上传 TXT / Markdown / PDF / DOCX → 解析切块 → Embedding → **Qdrant 向量 + SQLite** → **BM25 + 向量混合检索（RRF）** → 带引用回答；
在此之上提供 **LangGraph Agent**：`search_knowledge` / `get_ticket` / `create_ticket` 三个工具，其中**创建工单必须人工确认后才执行**，带步数/工具次数上限与审计日志。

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
- 13 题检索评测脚本（hit@1 / hit@3 / MRR）

### LangGraph Agent（v0.4）

- `app/agent_service.py`：LangGraph `StateGraph`，`agent ↔ tools` 循环；无工具调用时直接回答，最多 `MVP_AGENT_MAX_STEPS`（默认 6）步、最多 `MVP_AGENT_MAX_TOOL_CALLS`（默认 8）次工具调用
- 工具契约（OpenAI `tools` JSON Schema）：
  - `search_knowledge(query)`：复用混合检索，返回带 `[n]` 编号的资料片段与 citations
  - `get_ticket(ticket_id)`：查询 SQLite `tickets` 表（内置 3 条示例工单 `INC-1001`–`INC-1003`）
  - `create_ticket(title, description, priority)`：**写操作，不直接执行**。生成待确认记录后图停止，返回 `status=pending_confirmation` 与确认单
- 人工确认：`POST /api/agent/confirm`，`approve=true` 才真正写入工单；`false` 拒绝；超过 `MVP_PENDING_TTL_SECONDS`（默认 600 秒）过期；重复确认幂等（返回 `already_approved`，不会重复创建）
- 审计日志：`audit_log` 记录 `agent_chat`、`propose_create_ticket`、确认后的 `create_ticket` 等（含 actor/参数/结果）；`GET /api/audit`
- 示例工单查询 `GET /api/tickets`
- 可控性：未知工具 / 非法 JSON / 参数校验失败会回传模型；超步数或超工具次数返回 `stopped_limit`；未配置 LLM 或 LLM 调用失败时降级为知识库问答（`agent_fallback_rag`）
- Web 界面：**Agent 助手 / 知识库问答** 模式切换、工具调用轨迹、待确认卡片（确认创建 / 取消按钮）

### 通用

- FastAPI + Swagger `/docs`，34 个 pytest 测试，原生 HTML/CSS/JS 单页界面（无外部 CDN）
- `start_mvp.bat`：Windows 双击常驻启动 8001 端口

## 架构

```text
浏览器（app/static/index.html）
   │ 上传 / RAG 提问 / Agent 消息 / 确认卡片
   ▼
FastAPI（app/main.py）
   ├─ ingest.py → parsers.py → chunking.py → embeddings.py → SQLite + Qdrant
   ├─ query_service.py（RAG）
   │    ├─ embeddings.py（问题向量化）
   │    ├─ vector_store.py（Qdrant Top-N）
   │    ├─ retrieval.py（BM25 + 向量 → 阈值过滤 → RRF）
   │    └─ generation.py（qwen-plus / OpenAI 兼容 / 离线片段）
   ├─ agent_service.py（LangGraph StateGraph）
   │    ├─ agent 节点：LLM tool calling（qwen-plus）
   │    ├─ tools 节点：
   │    │    ├─ search_knowledge → query_service.retrieve（带 citations）
   │    │    ├─ get_ticket → SQLite tickets
   │    │    └─ create_ticket → pending_actions（不写工单）
   │    └─ 路由：answered / pending_confirmation / stopped_limit
   └─ store.py：documents / chunks / meta / tickets / pending_actions / audit_log
```

`POST /api/agent/confirm` 读取 `pending_actions`：批准时在同一个 SQLite 事务里创建工单并更新确认单状态、写审计；拒绝或过期只更新状态并写审计。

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

## 配置模型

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
- Agent 配置：`MVP_AGENT_MAX_STEPS=6`、`MVP_AGENT_MAX_TOOL_CALLS=8`、`MVP_PENDING_TTL_SECONDS=600`
- Qdrant：默认本地嵌入式 `mvp/data/qdrant`；远程设置 `MVP_QDRANT_URL` 与可选 `MVP_QDRANT_API_KEY`（远程模式与 Docker 均未在本机实测）

## API 示例

```bash
BASE=http://127.0.0.1:8001

# 健康检查（模型、Qdrant、Agent 工具与限额）
curl "$BASE/api/health"

# 上传文档 / 知识库问答（RAG）
curl -X POST "$BASE/api/documents" -F "files=@sample_docs/员工年假与请假制度.md"
curl -X POST "$BASE/api/query" -H "Content-Type: application/json" \
  -d "{\"question\":\"年假有几天？怎么申请？\"}"

# Agent：查工单
curl -X POST "$BASE/api/agent/chat" -H "Content-Type: application/json" \
  -d "{\"message\":\"帮我查一下工单 INC-1001\",\"actor\":\"demo-user\"}"

# Agent：创建工单（第一次只返回 pending_confirmation，不会写库）
curl -X POST "$BASE/api/agent/chat" -H "Content-Type: application/json" \
  -d "{\"message\":\"请帮我创建一个工单：VPN 一直连不上，影响远程办公，优先级 P2\",\"actor\":\"demo-user\"}"

# 人工确认（confirmation_id 来自上一步）
curl -X POST "$BASE/api/agent/confirm" -H "Content-Type: application/json" \
  -d "{\"confirmation_id\":\"conf_...\",\"approve\":true,\"actor\":\"demo-approver\"}"

# 示例工单 / 审计日志
curl "$BASE/api/tickets"
curl "$BASE/api/audit?limit=20"
```

`/api/agent/chat` 关键返回字段：

```json
{
  "answer": "准备创建工单「VPN 连接失败，影响远程办公」（优先级 P2）。请人工确认后才会真正创建。",
  "mode": "agent_llm",
  "status": "pending_confirmation",
  "model": "qwen-plus",
  "steps": 1,
  "tool_trace": [
    {"tool": "create_ticket", "status": "pending_confirmation", "confirmation_id": "conf_…"}
  ],
  "pending_confirmation": {
    "id": "conf_…", "tool": "create_ticket",
    "args": {"title": "VPN 连接失败，影响远程办公", "description": "…", "priority": "P2"},
    "summary": "创建工单「VPN 连接失败，影响远程办公」（优先级 P2）",
    "expires_at": "2026-12-15T16:07:56+00:00"
  },
  "citations": [],
  "latency_ms": 2083.6
}
```

确认接口返回 `status`: `approved` / `already_approved` / `rejected` / `expired`（不存在返回 404）。`approved` 时带 `ticket`（如 `INC-1004`）。

RAG `/api/query` 仍返回 `mode`（`llm` / `offline_extractive` / `no_answer` / `no_documents`）、`citations`（含 `bm25_score`、`vector_score`、`rrf_score`）与 `retrieval` 参数。

## 测试与评测

```bash
cd mvp
.venv\Scripts\python -m pytest -q          # 34 passed
.venv\Scripts\python scripts\run_eval.py   # 13 题：hit@1 / hit@3 / MRR
```

- `run_eval.py` 使用真实检索链路；当前 13 题是围绕 5 篇样例文档编写的简单合成题，**不能代表真实语料**。
- `tests/test_agent.py` 用注入的 fake LLM 覆盖：工具调用循环、查工单、写操作待确认/幂等/拒绝/过期、参数校验、步数与工具次数上限、API 确认流程、无 LLM 与 LLM 失败降级。

### 实测记录（2026-12-15，DashScope）

**RAG（v0.2）**
- `text-embedding-v4` 1024 维（batch=10）；Qdrant collection `knowledge_chunks__ed134faa` 16 points
- `run_eval.py` 13/13，hit@1 100%、hit@3 100%、MRR 1.000（向量阈值 0.55 / BM25 2.5）
- 单轮真实 LLM 回答约 4.9s，带 `[1][2][3]` 引用；无关问题"公司食堂几点开门？"→ `no_answer`
- 真实 Embedding 上传/删除：临时文档可检索（vec 0.8997），删除后 SQLite/Qdrant 回到 16 块

**Agent（v0.4，LangGraph 1.3.3 + qwen-plus）**
- "帮我查一下工单 INC-1001" → `answered`，2 步，`get_ticket ok`，约 4.1s，回答含工单标题/状态/P2
- "年假有几天？怎么申请？" → `answered`，`search_knowledge ok`，3 citations，约 6.4s，回答带 [1][2]
- "请帮我创建一个工单：VPN 一直连不上，影响远程办公，优先级 P2" → `pending_confirmation`（约 2.1s），工单表仍为 3 条
- 确认 `approve=true` → 创建 `INC-1004`；重复确认返回 `already_approved`，工单数仍为 4；审计含 `agent_chat` / `propose_create_ticket` / `create_ticket`

## 目录结构

```text
mvp/
├─ app/
│  ├─ main.py            # FastAPI 路由（RAG + Agent + 确认 + 工单/审计）
│  ├─ config.py          # 环境变量 / .env
│  ├─ ingest.py          # 上传 → 解析 → 切块 → Embedding → SQLite + Qdrant
│  ├─ parsers.py / chunking.py / text.py
│  ├─ embeddings.py      # local_hash + openai_compatible
│  ├─ vector_store.py    # Qdrant（本地 / 远程）
│  ├─ index.py           # 签名、自动重建、payload
│  ├─ retrieval.py       # BM25 + 向量 + 阈值 + RRF
│  ├─ query_service.py   # RAG 编排、降级、citations
│  ├─ generation.py      # LLM 回答 + 离线片段降级
│  ├─ agent_service.py   # LangGraph Agent + 工具 + 人工确认记录 + 审计
│  ├─ store.py           # documents/chunks/meta/tickets/pending_actions/audit_log
│  └─ static/index.html  # Agent / RAG 双模式界面
├─ sample_docs/          # 5 篇演示文档
├─ eval/questions.json   # 13 条检索评测问题
├─ scripts/              # seed_samples.py / run_eval.py / reindex.py
├─ tests/                # 34 个 pytest（含 test_agent.py）
├─ requirements.txt      # fastapi / uvicorn / pypdf / httpx / qdrant-client / langgraph / pytest
├─ .env.example          # 配置模板（.env 不入库）
├─ Dockerfile / docker-compose.yml / start_mvp.bat
├─ README.md / ROADMAP.md / JD-GAP-ANALYSIS.md
```

## 关键设计取舍

| 选择 | 原因 | 代价 / 何时替换 |
|---|---|---|
| 写操作不交给 LLM 直接执行 | `create_ticket` 只生成 `pending_actions`，由 `POST /api/agent/confirm` 显式确认后在同一事务落库 | 确认后不会恢复原图继续推理；需要前端/调用方展示结果 |
| 确认单持久化 + 幂等 | 防重复点击/重试导致重复建单；重复确认返回 `already_approved` | 需自行清理过期记录；生产需加分布式锁/更强事务 |
| 每次 Agent 请求独立执行图 | 先保证单轮工具循环可控、可测 | 无跨请求会话状态/checkpoint、无确认后的自动续跑（ROADMAP 待办） |
| Agent 工单用 SQLite 示例表 | 不依赖外部系统即可演示查/建与审计 | 生产要换成真实工单/Jira/ITSM API，并加最小权限工具令牌；当前 actor 由请求传入、不可信 |
| `local_hash` 作为无 Key 降级 | 离线可跑测试 | 非语义向量，不能代表真实检索效果 |
| 向量阈值 + BM25 阈值 | 过滤弱候选，避免无关问题被硬答 | 当前值 0.55/2.5 只在 5 篇样例校准，换语料需重标 |
| 启动时按签名自动重建 Qdrant | 换模型/旧库升级无需手工步骤 | 大语料会产生大量 Embedding 调用与费用，生产应改用显式重索引任务 |
| 向量 + BM25 RRF；未做 Rerank | 简单、可解释、延迟低 | 缺 Cross-Encoder / bge-reranker，高阶检索质量待补 |

## 当前限制（诚实说明）

- **Agent 是单轮、Mock 工具**：`tickets` 是 SQLite 示例数据；无真实工单/ITSM/知识库系统 API 集成；无多轮对话/checkpoint、无确认后自动续跑 Agent。
- **无鉴权/RBAC**：`actor` 由请求体传入，任何人可调用确认接口；没有工具级权限、租户隔离或操作人身份验证。**不要暴露到公网或存真实敏感数据**。
- **安全护栏有限**：Prompt 做了基本约束与工具参数校验，但没有系统化的 Prompt 注入防护、越权测试、PII 脱敏、限流或内容安全审核。
- **写工具只有 `create_ticket`**；更新/关闭工单、批量操作未实现；文档删除无审计。
- **无流式输出、无跨请求会话记忆、无 token/费用统计、无 Langfuse/OpenTelemetry tracing**；审计目前是 SQLite 表 + `/api/audit`。
- **阈值与评测仍是小语料级**：13 题简单合成题、0.55/2.5 阈值仅在 5 篇样例上校准；真实语料必须重新评测与校准。
- **只实测了 DashScope**：`text-embedding-v4` + `qwen-plus`；其他 OpenAI 兼容服务未验证。
- **Qdrant 本地嵌入式单进程已实测**；`MVP_QDRANT_URL` 远程模式与 Docker（本机无 Docker）未实测；compose 未包含独立 Qdrant 服务。
- **无 Rerank、无元数据/密级权限过滤、无文档版本管理与增量更新、无 Docling 复杂解析**；PDF 仅文本抽取，扫描件/复杂表格不支持。
- 每次查询仍全量读取 chunk 计算 BM25；未做大规模性能优化。
- 旧 embedding collection 不会自动清理；切换模型后需自行清理磁盘。
- **API Key 只保存在本地 `mvp/.env`（gitignore）**：不要提交 `.env` 或把带 `.env` 的目录分享给他人；如在聊天/公开场合暴露过 Key，请到控制台轮换。

## 下一步

- v0.3：Ragas/DeepEval 评测集扩充（50+，含同义改写/无答案/越权/多轮）、Langfuse tracing、token/费用统计、评测 CI 门禁
- v0.4 完善：LangGraph checkpointer 多轮会话与确认后恢复、接入真实工单/知识系统 API（MCP/Function Calling 工具网关）、工具级权限
- v0.5：登录/RBAC、Qdrant payload 权限过滤、审计强化、限流/缓存、流式输出、异步入库、Docker Compose 实测

详见 `ROADMAP.md` 与 `JD-GAP-ANALYSIS.md`。
