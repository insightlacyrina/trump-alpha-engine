# 校准、漂移与归因

这些命令只读取本地文件。报告通过标准输出返回，也可用 `--output` 写入一个新的文件。校准候选模型和杠杆建议需要人工审阅，命令不会改变执行参数。所有报告都要求显式的带时区 `--as-of`。

## 收集政策结果

每行记录一个独立的概率预测或其后续标注。保留原始 `prediction_id`、`model_version`、`score`、`predicted_at` 和可选 `available_at`。若需要修订结果，使用同一预测 ID 和新的 `observed_at` 追加一行。预测阶段可以省略 `outcome`、`observed_at` 和 `provenance`。

`policy_implemented_30d` 以预测后 30 个日历日为固定观察期。正例的 `provenance.kind` 为 `official_enactment`，记录官方文件的 `source_id`、`source_url` 及证实落地的 `event_at`。负例使用 `official_coverage`，覆盖截止时间 `verified_through` 至少到预测到期时刻。无法确认到期状态时，保留未知。政策的出台记录与对未来的意向表述应分别保存。

`trade_positive_net` 以固定 24 小时观察点为准，计算计入交易方向和已建模交易成本、融资成本的净模拟盈亏。正例表示盈亏大于零。用 `execution_ledger`、`source_id` 和 `verified_through` 记录结果依据。观察点缺少合格行情时，保留未知。

下行只演示 JSONL 格式，使用隔离的 fixture 模式。

```json
{"prediction_id":"demo-1","score":0.65,"target":"policy_implemented_30d","predicted_at":"2025-04-02T21:00:00Z","due_at":"2025-05-02T21:00:00Z","outcome":true,"observed_at":"2025-05-03T16:00:00Z","provenance":{"kind":"fixture","source_id":"synthetic-demo"},"mode":"offline_fixture","model_version":"demo-v1"}
```

真实前瞻记录使用 `forward`，历史重建使用 `offline_historical`，测试样本使用 `offline_fixture`。离线样本可以单独计算指标。校准拟合只使用前瞻样本。

```bash
.venv/bin/python -m app.cli research-calibrate .data/outcomes.jsonl \
  --as-of 2026-10-01T00:00:00Z --model-version policy-v1
```

报告包含 Brier、Log Loss、分箱和漂移窗口的样本数量。拟合至少相隔 7 天，训练集需要 100 条成熟样本且正负各至少 20 条。训练集使用切分时已经收到的标签，候选模型需要在后续两段验证样本中保持稳定。可用 `--previous` 传入已审阅的上一次校准模型或包含该模型的完整报告。杠杆建议的日内和隔夜上限分别为 4 倍和 2 倍。分箱用于比较每组的平均预测概率与实际发生率。[概率校准与评分](https://scikit-learn.org/stable/modules/calibration.html)

## 生成归因

直接读取本地 SQLite 账本，由命令使用各账户开户时的 USD/CNY 汇率。

```bash
.venv/bin/python -m app.cli research-attribute .data/portfolio.sqlite3 \
  --input-format ledger --period week --as-of 2026-10-01T00:00:00Z
```

使用 JSONL 时，`--input-format marks` 接受每行一个净值标记。至少提供 `at`、`equity_cny` 及 `--opening-fx`，多版本标记还应提供 `available_at`。可提供 `account_id`、`missing_symbols`、`fx_pnl_cny` 和累计费用字段 `commissions_usd`、`margin_interest_usd`、`borrow_fees_usd`、`forward_funding_usd`、`dividends_usd`。有完整成交参考价格的统计可添加 `--include-observed-slippage`，这会使用 `slippage_usd` 的增量。

对于已有独立归因证据的数据，`--input-format samples` 接受逐段 CNY 增量。字段为 `sample_id`、`at`、`available_at`、`total_pnl_cny`、`components`、`source`，可选 `account_id` 和 `methods`。各组件采用可加总的签名金额，费用为负，无法测定填写 `null`。应避免在两种组件中重复纳入同一损益。

日、周和月边界采用纽约时间，周从星期一开始。只观察到部分净值时，会同时报告已知子样本和未解释余额。用于区分信号、市场、入场时机和仓位大小的反事实数据缺失时，对应组件保留未知。
