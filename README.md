# Trump Alpha Engine 0.2

[v0.2.1 缺陷修复、迁移与验收记录](docs/v021.md)
[审查修复与重跑说明](docs/review-hardening.md) · [备份、升级与运维](docs/operations.md)

macOS 可双击 [`start-service.command`](start-service.command)，启动独立的本地模拟与研究服务。默认使用项目内 `.data` 和 `http://127.0.0.1:8794`。终端按 `Ctrl+C` 停止。可用 `ALPHA_PORT` 和 `ALPHA_DATA_DIR` 指定其他端口和数据目录。

本地运行的政策事件研究与美股模拟盘。系统从公开政策、披露和媒体源接收事件，经本地去重、分类、图谱与行情核验后，把少量高分事件送往 `gemini-4-hydrogen`。策略、行情与定时回填保存在本地。模拟组合以每个账户 ¥10,000 独立运行，支持 Shadow 模拟执行及 Alpaca Paper。

## 启动

本机实测档位为 C：Apple M1，8 核 CPU，8 核集成 GPU，8 GiB 统一内存。使用 Python 3.13、按需启动的 Qwen2.5 1.5B Q4_K_M、CPU INT8 FinBERT 和 BGE。PyMuPDF 负责 PDF 文本及表格提取，Faster-Whisper worker 仅处理高优先级音视频。Redpanda 单节点，Kuzu 与 DuckDB 为内嵌库。

```sh
make install              # 安装 Python 和 Node.js 依赖并构建前端
make models               # 下载固定版本模型，校验 ONNX 和 GGUF 权重 SHA-256
make doctor               # 检查硬件、llama.cpp 和本地模型
cp -n .env.example .env   # 按需填入源配置与凭证
make up                  # 启动 Redpanda、Redis、Qdrant，然后运行主进程
```

FastAPI 在同一端口服务四个视图。[政策传导中枢](http://127.0.0.1:8792/) · [组合与双币归因](http://127.0.0.1:8792/portfolio) · [证据链与实验室](http://127.0.0.1:8792/lab) · [设置与风控](http://127.0.0.1:8792/settings)。

使用 Ctrl-C 退出前台进程，使用 `make down` 停止中间件并保留数据卷。`make infra` 只启动中间件，`make run` 只启动主进程。Docker Desktop 或支持 Docker API 的 Linux VM 均可。本机可使用独立 Colima 配置 `trump-alpha`。Docker 不可用时，`make standalone` 启动持久 SQLite 总线和嵌入式 Qdrant。参见 [v0.2 部署与研究手册](docs/v02.md)。

## 界面开发

- 安装 Node.js 后运行 `make frontend`，将 React 构建写入 `app/static/dist/`。`make install` 和 `make launchd-stage` 会先构建前端。
- 启动 FastAPI 后，可用 [预览模式](http://127.0.0.1:8792/?demo=1) 查看设计包中的样例。四条路由均支持 `?demo=1`，预览里的模拟盘控件只更新当前页面状态。
- 日常界面从 `GET /api/graph/pulse`、模拟盘和实验接口读取数据。尚未入库的指标显示为 `—`。`GET /api/graph/pulse?demo=1` 可单独查看接口样例。
- 旧版的事件监控和完整模拟账本仍可从 [政策与市场](http://127.0.0.1:8792/legacy) 与 [详细模拟盘](http://127.0.0.1:8792/legacy/portfolio) 打开。
- 使用 `npm --prefix frontend run dev` 热更新页面，Vite 将 API 请求代理到本地 FastAPI 的 8792 端口。

## 一条事件如何运行

| 层 | 模块 | 职责 |
| --- | --- | --- |
| 1 | `ingestion/`、`docker-compose.yml` | Federal Register 已发布行政令及预审公示、SEC EDGAR、OGE 授权索引、RSS 与受保护新闻 Webhook。异步轮询、持久 cursor、退避、六个 Kafka topic。 |
| 2 | `parsers/` | 保留正文与来源时间，提取 PDF 表格和版本条款 diff，隔离音视频转写进程。 |
| 3 | `storage/` | Kuzu 政策与产业暴露图谱，Qdrant Dense + BM25 RRF，DuckDB 行情、事件 CAR、IV 基准及模拟盘。 |
| 4 | `funnel/` | SHA-256、SimHash、Aho-Corasick、BGE 语义去重、FinBERT 情绪及金融相关性、量化 LLM 结构化 P0/P1/P2。 |
| 5 | `llm_router/` | 审核公开来源、压缩上下文、Redis/Lua 配额、一次 Hydrogen 请求、严格 Pydantic 输出及本地降级。 |
| 6 | `quant/` | Polars 追高检测、历史 CAR 和 Wilson 胜率区间、按交易时钟取得 1h/1d/5d 模拟盘标记。 |
| 7 | `app/` | 持久 inbox/outbox、快讯接入、收盘复盘、Telegram/飞书和 FastAPI 监控。 |

Kafka 使用 `raw.social`、`raw.policy`、`raw.sec`、`raw.media`、`enriched.signals`、`trade.proposals`。原始事件落地后确认 offset。应用用事件 ID 去重，在事务内写入出站队列。下游可用 Kafka key 去重交付重试。一个数据目录对应一个工作进程，重启读取已有进度。

## 免费层与 P1 核验

1. 使用专用且无关联计费账户的 Google Cloud 项目。在 `.env` 填入 `GEMINI_API_KEY`、`GOOGLE_PROJECT_NUMBER` 及 AI Studio 当前显示的该项目 RPM、TPM、RPD。默认额度均为零。项目和授权信息变更后应重新核对额度。 [Google 配额](https://aistudio.google.com/rate-limit)
2. 为运行进程配置 Google Application Default Credentials，可用 `GOOGLE_APPLICATION_CREDENTIALS` 指向本地凭证路径。身份需要 `apikeys.keys.lookup` 和 `resourcemanager.projects.get`，以便把 key 绑定到项目并读取 Cloud Billing 状态。程序先绑定 key 与项目编号，此后每次推理前检查计费，无法确认时自动回退。使用独占项目可让本地 ledger 精确覆盖本系统产生的预约。 [API Key lookup](https://docs.cloud.google.com/api-keys/docs/reference/rest/v2/keys/lookupKey) · [Cloud Billing 状态](https://docs.cloud.google.com/billing/docs/reference/rest/v1/projects/getBillingInfo)
3. 默认按信息价值、去重结果和公开证据为窗口内 P0/P1 排序，按去重后的新事件数累计预约最多 5%。可配置 2–5%，低流量日或级别不足时实际使用可能更低。分钟窗口原子计数，RPD 在太平洋时间午夜切日，按常规盘前/盘中、盘后、收盘复盘分配 70/20/10。仪表盘显示本系统本地预约余额，Provider 429 会触发冷却，失败预约仍计额度。
4. P0 并行准备原文及 diff、图谱、最多三条历史类比和带时间戳行情。目标底稿约 6,000–12,000 token，使用本地估算，证据不足时保留较短底稿。内部 `extra_high` 对应官方 SDK 的 `XHIGH`。P1 用 `low` 核验，命中可信引用且有新颖度与产业敞口的事件可进入本地提案。复盘按输入用 `medium` 或 `high`。 [模型与思考级别](https://aistudio.google.com/docs/models/gemini-4-hydrogen)

Hydrogen 标准文本可使用免费层，Google Search Grounding 在 Hydrogen 免费层不可用。P1 在本地查询 Federal Register 和已入库的公开官方来源，再将公开证据交给 Hydrogen。模型引用必须匹配提供的 URL。云端只接收受信公开来源和图谱、市场字段，个人持仓类披露及 Webhook 输入留在本地。 [Hydrogen 官方定价](https://aistudio.google.com/docs/pricing#gemini-4-hydrogen)

## 数据源与研究口径

- Federal Register 默认运行。把实际组织或姓名及可联系邮箱配入 `SEC_USER_AGENT` 才启用 EDGAR，所有 SEC 请求共享速率限制。RSS URL 由使用者提供，Truth Social 镜像使用同一个公开 RSS 插件。可通过 `POST /api/inbound/news` 接收快讯，要求 `Authorization: Bearer <WEBHOOK_SECRET>`，以及 JSON 字段 `title`、`text`、`published_at`、`url` 和可选 `topic`。
- OGE 监控通过 `OGE_INDEX_URL` 启用，使用有权访问的公开列表。278-T 处理保留 30/45 天披露时序语义，OGE 进入研究图谱。组合候选还需要准确的实际公开时间及可验证的交易动作。 [OGE 披露说明](https://www.oge.gov/web/oge.nsf/publicresources_disclosure-faq)
- 默认 yfinance 获取带来源时间的公开 5 分钟 OHLCV。配置 `ALPACA_API_KEY` 与 `ALPACA_API_SECRET` 可取得免费 IEX 单交易所买卖盘。历史行情超过供应商窗口时保留缺失。仅有发布日期的政策文档不安排依赖精确时刻的 CAR。 [Alpaca 数据范围](https://docs.alpaca.markets/us/v1.1/docs/about-market-data-api)
- CAR 使用相对 SPY 的同步价格计算，云端检索按数据实际可用时间过滤。图谱权重是初始研究假设，无可核验来源的营收占比留空。波动率基准使用 Cboe 每日 VIX 收盘值，带来源写入 DuckDB，可通过同一接口补充标的 IV。 [Cboe 历史数据](https://www.cboe.com/tradable-products/vix/vix-historical-data)
- 模拟盘按 NYSE 营业日和提前收盘规则回填，1h 为 60 个交易分钟，1d/5d 为交易日。进入价格取信号之后的完整 bar。事件观察报告胜率、平均盈亏比及平均事件收益。组合引擎用现金、持仓与真实模拟成交估计净值及最大回撤。

## 验证

```sh
make test      # Redis 本机 Lua、Pacific 跨日、429、存储、量化及历史文档端到端
make dry-run          # 事件研究离线重放
make portfolio-replay # 组合下单、部分成交、重启对账、平仓重放
```

Redis 测试启动独立的 Unix socket，需要宿主机 `redis-server` 可执行文件。Dry-run 使用 GPO 公布的 EO 14257 正文，模型输出与行情取自明确标记的离线夹具，运行时不发云端请求或通知。 [EO 14257 官方原文](https://www.govinfo.gov/content/pkg/FR-2025-04-07/html/2025-06063.htm)
