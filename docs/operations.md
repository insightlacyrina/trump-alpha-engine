# 备份、部署与图谱迁移

## 组合账本检查点

运行中的组合服务将 `portfolio.sqlite3` 和 `portfolio_events.sqlite3` 作为一组备份。它等待正在执行的组合步骤完成，在同一写入屏障中固定两份 SQLite 读取快照，再放开屏障并在后台复制。每份复制执行完整性和外键检查，生成包含文件大小、SHA-256 和 SQLite Schema 版本的 `checkpoint.json`。整组通过检查后以一次目录重命名发布至数据目录的 `backups/`。保留最近 14 天每日最新的有效检查点。旧版无清单备份按原样保留。

恢复前要停止使用目标数据目录的完整引擎和独立组合进程，并把待恢复的整组文件复制到隔离目录，验证清单及两份数据库。对隔离目录运行当前版本的迁移检查，确认账户、订单、成交和决策数量。恢复时保留当前运行目录，以便回退。如使用券商模拟盘，先用远端订单和成交记录对账，防止把恢复后的本地旧状态当成已确认的券商状态。

```sh
.venv/bin/python -c 'import sys; from pathlib import Path; from portfolio.supervision import verify_backup; print(verify_backup(Path(sys.argv[1])))' /path/to/checkpoint
.venv/bin/python deploy/preflight.py . --migration-copy /path/to/isolated-copy
```

这组检查点的范围是两份组合 SQLite 文件。全量迁移另外保存在同一运行目录中的行情、点时档案、图谱和应用状态，以及运行目录外的 Redis、Redpanda、Qdrant 和券商模拟状态。

## macOS 分阶段部署

`make launchd-stage` 先构建前端。暂存脚本锁定依赖、安装候选版、检查发行版本及静态文件，并用 `plutil` 验证候选配置。可用 `--preflight-only` 只执行这些检查。实际切换前脚本读取旧服务配置、保存其 plist、等待原端口关闭，并持有完整引擎和独立组合进程的两把写入锁复制数据。数据库迁移和完整性检查在复制品上执行。

迁移通过后，原数据保存在部署目录 `rollback/<release>`，候选数据进入 `data`。原 plist 在 `rollback/<release>.plist`。候选启动后检查本地健康接口和 OpenAPI 版本。启动或检查失败时，候选数据保存在 `failed/<release>` 并恢复原数据和 launchd 任务。首次部署从工作区旧路径读取原数据时，该路径保留在原位置。部署进程或主机若在目录交换期间终止，优先从保留的两个数据目录及旧 plist 恢复。候选曾启动时，还要根据独立服务和券商模拟盘记录对账。

可以在独立目录生成候选版并验证安装，使用已有的前端构建产物。

```sh
make frontend
.venv/bin/python deploy/stage_macos.py --uv "$(command -v uv)" \
  --prefix "$(mktemp -d)" --port 18843 --label local.trump-alpha.engine.preflight-v021 \
  --standalone --preflight-only
```

## CI 与依赖

CI 在 Linux 的 Python 3.11 和 3.13 上使用锁文件运行测试、Redis Lua 集成测试、离线政策试演和组合回放，并检查 Python wheel 内的仪表盘、规则脚本和干运行样本。另一项作业使用 Python 3.11.5 解析并测试最低可用二进制直接依赖。Python 下限为 3.11.5，锁文件使用修复版 Soup Sieve。NumPy 是风险计算的运行依赖。交易所日历最低为 `exchange-calendars 4.13.1`，以覆盖 Pandas 3 的时区和时间分辨率变更。 [uv 解析策略](https://docs.astral.sh/uv/concepts/resolution/) · [交易所日历发布说明](https://github.com/gerrymanoim/exchange_calendars/releases/tag/4.13.1)

## Kuzu 后续迁移

当前图谱固定使用 Kuzu 0.11.3。其上游在 2025 年 10 月归档。候选 LadybugDB 延续低内存嵌入式 Cypher 模式，是后续替换评估对象。通过逻辑导出交换数据，保留原 Kuzu 文件供回退。 [Kuzu 发布说明](https://github.com/kuzudb/kuzu/releases/tag/v0.11.3) · [LadybugDB 迁移文档](https://docs.ladybugdb.com/migrate/)

1. 在隔离环境用 Kuzu 0.11.3 打开停写后的 `policy.kuzu` 副本。运行 `EXPORT DATABASE '/abs/path/to/export'`，记录运行版本、各文件 SHA-256 和业务主键计数。保留 Schema、Parquet 及导入语句。
2. 在独立进程用锁定版本的 LadybugDB 创建空目标库，运行 `IMPORT DATABASE '/abs/path/to/export'`。保持 128 MiB 图谱缓冲和双线程限制供对比。验证节点标签与主键、四类边的起讫主键、边属性、空值和 OGE 披露字段。
3. 在 `PolicyGraph` 的现有接口下实现候选适配层并双读测试，核对 `themes_for`、`exposures`、`two_hop`、`query` 及 `record_oge`。验证同一 OGE 事件重写语义、历史图谱可用时间，以及 OGE 仍进入披露研究，避免触发短线信号。使用现有图谱 API 验证 2 跳业务查询、仪表盘计数和重启后的结果。
4. 对同一批政策文档对比两个后端的结果、解析延迟和 M1 峰值内存。通过后停写、进行最后一次逻辑导入、验证和切换。切换窗口内保留旧二进制、旧数据与候选产生的增量，必要时回到旧后端并重新核对增量。

隔离演练已把 Kuzu 0.11.3 种子图谱及合成 OGE 披露逻辑导入 LadybugDB 0.23.1，双读比对通过 58 个节点、49 条边、28 条产业链查询结果与 1 条披露。部署所用后端仍为 Kuzu。

## 回放证据范围

回放通过 `execution_config` 和 `execution_config_sha256` 固定允许保存的执行参数。CLI 未显式覆盖的参数继承冻结配置。`market_coverage` 按行情源展示 SPY／QQQ 已归档买卖盘及 XNYS 盘中锚点的覆盖情况。线上档案为抽样盘面记录，历史回放需要当时的接收时间。报告保留缺失、迟到和撤回的数据状态。只有交易所时间的旧行情可用于研究比较。

## 项目许可

当前源码历史与 GitHub 元数据未发现项目级许可证。需要权利人确定项目授权及分发范围。仓库的可见性、第三方资源许可证和依赖许可证可各自核对。 [GitHub 许可说明](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository)
