# 架构说明

本文档补充 README 之外的模块职责、主要数据流与关键约束。代码目录即边界，详细注释在各模块源码与 docstring 内。

## 1. 分层与依赖规则

```
app/api/            FastAPI 路由与 Pydantic 请求/响应模型、错误信封、鉴权依赖
app/application/    组合根与门面（装配 services / repositories / adapters）
app/services/       业务规则（认证、会话、评分、审核、创作编排、用量…）
app/agents/         LLM 任务 Agent：结构化输出 + 语义校验 + 证据/ID 校验
app/domain/         领域实体（pydantic 模型）与端口（Protocol）
app/repositories/   SQLAlchemy 仓储（实现 domain 端口）
app/adapters/       OpenAI 兼容 LLM、Bilibili HTTP、faster-whisper ASR、Argon2 哈希
app/db/             ORM 模型与 Session/Engine 工厂
app/core/           Settings（pydantic-settings）与配置校验
app/devtools/       数据/采集/种子/任务 CLI
app/scheduler/      APScheduler 每日调度进程
```

规则：

- `app/api` 不 import `app.repositories` / `app.db` / `sqlalchemy`；只调门面
- `domain` 不依赖 FastAPI/SQLAlchemy；端口由仓储/适配器实现
- 仓储不调用 Agent/HTTP；适配器不碰 ORM；Agent 不做 SQL/HTTP
- 横切能力（哈希、限速、时钟、错误信封、鉴权、事务作用域）复用既有实现，不重复造

## 2. 主要数据流

### 2.1 案例采集 → 分析

```
Bilibili API (collect_by_keyword / collect_bilibili_link / scheduler)
   └→ video_cases + video_tags + video_comments + transcript_segments
        └→ analyze-pending / POST /cases/{id}/analyses
             └→ 请求 LLM（结构化输出）→ 校验证据引用、类目/词合法性
                  └→ case_analyses（current_analysis_id 指向当前成功分析）
                       └→ case_categories / case_term_labels
```

- 案例有 `revision`（乐观锁）；每次修改/修订写入 `case_revisions`（首版 `revision_no=1`）
- 删除是软删（保留证据，可恢复）；隐藏（visible=false）与软删是两种状态
- 同一输入内容的分析按幂等键/输入哈希防重复调用

### 2.2 周度词库（周批 09）

```
weekly --week-start <周一>
  └→ 锁定该周内 visible、current 分析为 SUCCESS 的案例（weekly_run_inputs）
       └→ LLM 逐条抽取候选词（raw_term_extractions）
            └→ 归并词簇 → 生成 lexicon_candidates（待审核）
                 └→ 发布 statistics_sets（PUBLISHED）+ 4 周桶快照 + statistics_set_cases
```

- 周批只接受**已闭合整周**（`week_start+7天 <= now`），按 `week_start:日期:pipeline_version` 幂等
- 统计集窗口固定为「当前周一往前 4 周」；发布时校验 4 个周桶快照齐全、manifest 哈希一致

### 2.3 词库人工审核（卡 10）

```
ADMIN 批准/拒绝候选  → lexicon_reviews（终决不可改）→ 批准词成为 psych_terms（ACTIVE）
```

- 只有 `status=ACTIVE` 且 `approved_by/approved_at` 非空的词才进入评分与 Prompt
- 审核记录是历史证据：不允许原地撤销终决或改批

### 2.4 热点方向推荐（趋势）

```
POST /sessions/{id}/trends
  └→ 聚合近 28 天窗口：visible 案例 ∧ SUCCESS 当前分析 ∧ case_categories ∧ active 类目
       └→ 每类最多 3 条证据案例 → 载荷（外部文本清洗、截断、标注 UNTRUSTED）
            └→ LLM（TREND_ADVISOR）→ 校验：类目只能来自输入、证据 ID 必须是输入里的真实 case_id、
                最多 3 个候选 → 失败（证据类）自动重试一次
                 └→ 写入 ai_proposals(PENDING) + 两条 chat_messages；同输入哈希重放已保存结果
```

### 2.5 方向确认 → 心理词评分

```
POST /sessions/{id}/direction/confirm
  └→ 采纳方向稿为新剧本版本（current_version_id 前进）
       └→ 评分：读取当前窗口已发布统计集（含 manifest）→ 取 ACTIVE 且已批准的心理词
            └→ 类目分 × 热度分 × 相关性分 → Top-3（每簇只保留最高分主词）
                 └→ scoring_runs + scoring_items（含 explanation_json 解释）
                      └→ chat_sessions.selected_scoring_run_id 绑定
```

- 统计集必须存在且有 ≥1 条 eligible 成员案例，否则按 `published_statistics_not_found` 拒绝
- 评分结果只依赖输入与配置，可复算

### 2.6 剧本共创

```
POST /sessions/{id}/messages
  └→ 校验方向已确认且绑定评分 run → 载荷：当前剧本 + 最近对话 + Top-3 词 + 评分证据
       └→ LLM（SCRIPT_COAUTHOR）→ 校验：used_term_ids 必须等于 Top-3、evidence_case_ids 必须来自证据
            └→ 写入新剧本版本 + 提案 + 消息（同输入哈希重放）
```

## 3. 数据模型要点（SQLite）

| 领域 | 主要表 |
|---|---|
| 身份 | `users`、`guest_devices`、`usage_events`、`usage_daily` |
| 案例 | `video_cases`、`video_tags`、`video_comments`、`transcript_segments`、`case_revisions` |
| 分析 | `case_analyses`、`case_categories`、`case_term_labels`、`content_categories` |
| 词库/统计 | `psych_terms`、`psych_synonyms`、`term_clusters`、`lexicon_candidates`、`lexicon_reviews`、`weekly_lexicon_runs`、`statistics_sets`、`statistics_set_cases`、`statistics_set_snapshots`、`term_frequency_snapshots` |
| 创作 | `chat_sessions`、`script_documents`、`script_versions`、`ai_proposals`、`proposal_decisions`、`chat_messages` |
| 评分 | `scoring_runs`、`scoring_items` |
| 任务/审计 | `job_runs`、`job_steps`、`model_calls` |

- 时间统一 UTC 存储（`UTCDateTime`）；复合主键/外键由迁移维护
- 迁移：`migrations/versions/0001_init.py`、`0002_lexicon_statistics.py`、`0003_usage_event_idempotency_scope.py`
- 大多数 SQL 用参数化 `text()` 或 ORM 表达式；涉及时间等值/范围的字符串比较需与 ORM 写入格式（ISO-8601 `T` 分隔）一致

## 4. 安全与约束

- **认证**：HttpOnly Cookie（access token + 游客设备凭证）；写请求强制同源 `Origin` + `X-CSRF-Token` double-submit
- **密码**：Argon2id；登录有滑动窗口限速与账号锁定；登录/改密失败计数只在服务端
- **额度**：游客按设备总次数额度（原子预占/结算/释放），注册用户当前不限额（`quota_enabled` 开关保留）
- **LLM 安全**：外部文本（标题/评论/字幕）经过 NFKC 规范化、清洗、截断并标记 `UNTRUSTED_*`，Prompt 明确忽略数据内指令
- **采集安全**：URL 仅允许白名单域与 HTTPS/显式本机地址，防 SSRF；B 站每日采集配额原子校验
- **配置 fail-closed**：`LLM_PROVIDER=disabled` 为默认；`dev_stub` 需要四重闸门同时满足；真实 Provider 配置缺失时启动失败而非回退
- **审计**：每次 LLM 调用写 `model_calls`（脱敏，不含 Prompt/响应原文）；用量事件幂等（`request_id`）

## 5. 测试

- `tests/` 下按层/模块划分：`unit/`、`services/`、`analysis/`、`scoring/`、`lexicon/`、`creative/`、`api/`、`adapters/`、`integration/`、`devtools/`
- LLM 相关测试使用确定性假实现（`MeteredLLM` / 开发桩），不访问网络
- 前端 `tests/frontend/*.spec.js`（vitest）
- 质量门：`ruff check`、`ruff format --check`、`pytest`（CI 见 `.github/workflows/backend-quality.yml`）
