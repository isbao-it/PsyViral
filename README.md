# 爆款心法 · PsyViral

短视频/短剧创作者的「爆款心法」分析与共创平台：从真实视频案例里提炼心理词与内容规律，
产出可解释的热点方向，辅助剧本创作。

> 这个仓库是项目的公开版本：只包含可运行的代码、测试和文档，不含个人配置、数据库数据与内部开发流程材料。

## 功能一览

- **案例采集分析**：采集 B 站视频（标题/标签/评论/字幕）→ LLM 输出心理词标签与结论，每条结论都带可回指的原文证据
- **心理词库**：周批从未标注语料里抽取候选词 → ADMIN 人工审核（批准/拒绝）→ 只有批准词才进入正式词库
- **周度统计**：每周词频快照 + 4 周滚动窗口的「统计集」（带可复现的 manifest 哈希）
- **热点方向推荐**：近 28 天窗口内按内容类目聚合真实案例 → LLM 生成 ≤3 个方向候选（必须引用输入里的真实案例 ID）
- **剧本共创**：确认方向 → 基于心理词评分（Top-3）→ 对话式修改剧本，保留版本、diff 与提案
- **账号与额度**：注册用户 / 游客体验（按设备次数额度）、ADMIN 管理
- **运营能力**：案例列表/修订/软删/恢复、重复案例检查、审核台、任务查询
- **调度与采集**：APScheduler 每日定时任务、关键词批量采集、单视频链接采集

## 技术栈

| 层 | 技术 |
|---|---|
| 后端 | Python 3.11+、FastAPI、SQLAlchemy 2、SQLite + Alembic、APScheduler |
| 前端 | Vue 3、Vite、Pinia、Vue Router |
| LLM | 任意 OpenAI 兼容接口（DeepSeek / 通义千问 / 本地服务……）；另带离线「开发桩」供无密钥开发 |
| 采集 | Bilibili HTTP API；可选 faster-whisper（ASR） |

## 架构

```
            frontend/ (Vue 3)                app/devtools/* (CLI)
                    │ HTTP /api/v1                │
                    ▼                              ▼
            app/api/          路由、请求/响应模型、统一错误信封、CSRF/Cookie
                    ▼
            app/application/  组合根与 ApiFacade（装配仓储/服务/适配器）
                    ▼
            app/services/     业务规则编排（认证、创作、评分、审核、采集…）
              ├─ app/agents/  LLM 任务 Agent（案例分析 / 周词库 / 热点推荐 / 共创）
                    ▼
            app/domain/       领域实体 + 端口（不依赖框架）
                    ▲
     app/repositories/ (SQL 仓储)      app/adapters/ (LLM、Bilibili、ASR、Argon2 等外部适配)
                    ▼
            app/db/ (SQLite + Alembic 迁移)   app/core/ (配置 Settings)
```

依赖方向是单向的：`api → application → services → domain`，仓储和适配器实现 `domain` 里定义的端口；
`app/api` 不直接碰 SQL/仓储。

### 目录

```
app/
  api/           FastAPI 路由、schema、错误处理器
  application/   组合根与门面
  services/      业务服务
  agents/        LLM Agent（结构化输出 + 语义校验 + 证据回指）
  domain/        实体与端口
  repositories/  SQLAlchemy 仓储
  adapters/      OpenAI 兼容 LLM / Bilibili / ASR / 密码哈希 适配器
  db/            ORM 模型与引擎
  devtools/      数据/采集/种子/调度 CLI
  scheduler/     独立调度进程
migrations/      Alembic 迁移（0001..0003）
frontend/        Vue3 前端源码
scripts/         create_admin.py（本机创建/修复管理员）
tests/           pytest / vitest 测试
docs/            ARCHITECTURE.md 等
```

## 快速开始（离线开发桩模式，零费用、不联网）

需要 Python 3.11+ 与 Node 18+。

```bash
# 1) 后端依赖
python -m venv .venv
.venv\Scripts\activate            # Linux/macOS: source .venv/bin/activate
pip install -e .

# 2) 配置：复制模板并填写
copy .env.example .env            # Linux/macOS: cp .env.example .env
#   按 .env.example 注释生成并填入 JWT_SECRET / GUEST_DEVICE_HMAC_SECRET（≥32 字节、互不相同）
#   启用开发桩（本地假数据、不调用真实模型）：
#     APP_ENV=development
#     LLM_PROVIDER=dev_stub
#     DEV_LLM_STUB_ACK=I_ACCEPT_FAKE_LOCAL_CONTENT
#     DATA_PATH=data/dev-llm-stub

# 3) 建开发桩数据库（建表 + 种子数据）
python -m app.devtools.seed_llm_stub

# 4) 启动后端（8012）
python -m uvicorn app.main:app --host 127.0.0.1 --port 8012

# 5) 启动前端（5173，已配 /api 代理到 8012）
cd frontend
npm install
npm run dev
```

打开 <http://localhost:5173> 即可体验。创建管理员账号：

```bash
python scripts/create_admin.py --email admin@example.com --password-stdin
```

## 接入真实模型与真实数据

在 `.env` 中切换到真实 OpenAI 兼容 Provider（默认 `LLM_PROVIDER=disabled`，不配置不会自动回落开发桩）：

```ini
LLM_PROVIDER=openai_compatible
LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1   # 或 https://api.deepseek.com/v1
LLM_API_KEY_SOURCE=generic
LLM_API_KEY=sk-...
BATCH_MODEL=qwen3.7-flash
CREATIVE_MODEL=qwen3.7-flash
LLM_INPUT_PRICE_PER_MILLION=0.2
LLM_OUTPUT_PRICE_PER_MILLION=0.8
LLM_PRICE_SOURCE=your-price-source
LLM_STRUCTURED_OUTPUT_MODE=json_schema     # 端点不支持 json_schema 时用 prompt_json
```

正式库（`DATA_PATH=data` → `data/cases.sqlite3`）的数据工具与命令行：

```bash
python -m app.devtools.real_data init                     # 初始化/迁移正式库
python -m app.devtools.real_data import --source <db> [--apply]   # 并入采集数据
python -m app.devtools.real_data seed-baseline --manifest <json> [--apply]  # 基线类目/心理词（需人工批准清单）
python -m app.devtools.real_data repair-initial-revisions [--apply]        # 给历史案例补首版修订
python -m app.devtools.real_data analyze-pending           # 给待分析案例跑分析
python -m app.devtools.real_data weekly --week-start YYYY-MM-DD   # 周批统计发布（已闭合整周）
```

B 站采集（需要 `BILIBILI_HTTP_ENABLED=true` 与 ≥32 字节的 `BILIBILI_AUTHOR_HMAC_SECRET`）：

```bash
python -m app.devtools.collect_by_keyword --keyword 心理学 --max-videos 3
python -m app.devtools.collect_bilibili_link --url https://www.bilibili.com/video/BVxxxx
python -m app.scheduler.main          # 独立调度进程（默认每日 03:30 Asia/Shanghai）
```

## 配置项（常用）

| 变量 | 说明 |
|---|---|
| `APP_ENV` | `production`（默认）/`development` |
| `DATA_PATH` | SQLite 所在目录，默认 `data` |
| `LLM_PROVIDER` | `disabled`（默认）/`openai_compatible`/`dev_stub` |
| `JWT_SECRET`、`GUEST_DEVICE_HMAC_SECRET` | 两把 ≥32 字节随机密钥，缺失时认证接口 fail-closed |
| `COOKIE_SECURE` | 本地 http 联调设 `false`，生产 `true` |
| `LLM_*` | 模型地址/密钥/模型名/超时/费率等，见 `.env.example` |
| `BILIBILI_*` | 采集开关与密钥，见 `.env.example` |

完整变量见 `.env.example` 与 `app/core/config.py`。

## API 一览（前缀 `/api/v1`）

| 分组 | 端点 |
|---|---|
| 认证 | `POST /auth/login`、`POST /auth/logout`、`GET /auth/me`、`POST /auth/password` |
| 游客 | `POST /guest/bootstrap`、`GET /guest/quota` |
| 用量 | `GET /usage/me` |
| 用户管理(ADMIN) | `GET /users`、`PATCH /users/{id}` |
| 案例(ADMIN) | `GET /cases`、`GET /cases/{id}`、`PATCH /cases/{id}`、`POST /cases/{id}/analyses`、`PATCH /cases/{id}/visibility`、`DELETE /cases/{id}`、`POST /cases/{id}/restore`、`GET /cases/{id}/duplicates` |
| 会话/创作 | `POST/GET /sessions`、`GET/PATCH/DELETE /sessions/{id}`、`POST /sessions/{id}/trends`、`POST /sessions/{id}/direction/confirm`、`POST/GET /sessions/{id}/messages` |
| 剧本 | `PUT /scripts/{id}/draft`、`GET /scripts/{id}/versions`、`POST/GET /scripts/{id}/proposals` |
| 词库审核(ADMIN) | `GET /lexicon/candidates`、`POST /lexicon/candidates/reviews` |
| 任务/采集(ADMIN) | `POST /collections`、`POST /jobs/daily-collection`、`POST /jobs/weekly-lexicon`、`GET /jobs/{id}`、`GET /jobs/{id}/inputs` |

启动后可在 <http://127.0.0.1:8012/docs> 查看完整 OpenAPI 文档。

## 测试与质量门

```bash
python -m pytest tests/ -q             # 后端全量测试
python -m ruff check app tests         # lint
python -m ruff format --check app tests
cd frontend && npm test                # 前端 vitest
```

## 设计要点

- **可解释**：每条心理词结论/方向推荐都带可回指的证据（原文片段或真实案例 ID），不允许编造
- **人工把关**：新的心理词必须经过 ADMIN 人工批准才生效；审核记录不可篡改
- **可复现**：周统计集带 manifest 哈希；评分/推荐输入可稳定重算
- **证据保全**：案例用归档/软删，不物理删除
- **安全默认**：非法配置启动即失败、不回退；Cookie 鉴权 + double-submit CSRF；游客次数额度；外部文本清洗与截断

更多细节见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## License

[MIT](LICENSE)
