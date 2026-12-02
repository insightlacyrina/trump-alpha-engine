const $ = (id) => document.getElementById(id);
const currency = (code) => new Intl.NumberFormat("zh-CN", {style: "currency", currency: code});
const cny = currency("CNY");
const usd = currency("USD");
const regular = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 2});
const precise = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 6});
const percent = new Intl.NumberFormat("zh-CN", {style: "percent", maximumFractionDigits: 2});
const localTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "America/New_York", month: "2-digit", day: "2-digit", hour: "2-digit",
  minute: "2-digit", second: "2-digit", hour12: false,
});
const pacificTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "America/Los_Angeles", month: "2-digit", day: "2-digit", hour: "2-digit",
  minute: "2-digit", hour12: false,
});
const chartTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "America/New_York", month: "2-digit", day: "2-digit", hour: "2-digit",
  minute: "2-digit", hour12: false,
});
const PLACEHOLDER = "—";
const COLOR = ["#bbe6a6", "#96c5dc", "#f2bf91", "#afb0cd"];
const state = {
  report: null, engine: null, account: "", chart: "nav_cny", book: "positions",
  token: "", dialog: null, pending: false, portfolioRequest: 0, snapshotAt: null,
};

const finite = (value) => value != null && value !== "" && Number.isFinite(Number(value));
const num = (value, formatter = regular) => {
  if (!finite(value)) return PLACEHOLDER;
  return formatter.format(Math.abs(Number(value)) < 1e-15 ? 0 : Number(value));
};
const timeLabel = (value, formatter = localTime) =>
  value && Number.isFinite(Date.parse(value)) ? formatter.format(new Date(value)) : PLACEHOLDER;
const diff = (end, start) => end && start && Date.parse(end) >= Date.parse(start)
  ? `${num((Date.parse(end) - Date.parse(start)) / 1000)} 秒` : PLACEHOLDER;
const shade = (value) => Number(value) > 1e-15 ? "number-positive" : Number(value) < -1e-15 ? "number-negative" : "";

function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (className) item.className = className;
  return item;
}

function metric(id, entries) {
  $(id).replaceChildren(...entries.map(([label, value, className]) => {
    const entry = node("div");
    entry.append(node("dt", label), node("dd", value, className));
    return entry;
  }));
}

function stateLabel(id, text, severity) {
  $(id).textContent = text;
  $(id).dataset.state = severity;
}

function link(url, text) {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return null;
    const element = node("a", text || parsed.hostname);
    element.href = parsed.href;
    element.target = "_blank";
    element.rel = "noopener noreferrer";
    return element;
  } catch {
    return null;
  }
}

function formatEnum(value) {
  const labels = {
    pending: "等待", done: "完成", filled: "已成交", canceled: "已撤单", rejected: "拒绝",
    expired: "过期", partially_filled: "部分成交", prepared: "待执行", submitted: "已提交",
    market: "市价", limit: "限价", stop: "止损", stop_limit: "止损限价",
    open_long: "开多", open_short: "开空", close: "平仓", hold: "观望",
    no_verified_execution_evidence: "缺少已核验的执行依据", portfolio_queue_expired: "超过事件时效",
    no_fresh_quote: "等待合格实时盘口", quote_stale: "盘口已过期", no_position: "无持仓",
    flatten_pending: "平仓仍在处理", portfolio_disabled: "模拟盘尚未启用",
  };
  return labels[value] || value || PLACEHOLDER;
}

function selected() {
  return state.report?.accounts?.find((account) => account.account_id === state.account);
}

function renderAccounts() {
  const accounts = state.report?.accounts || [];
  const selector = $("accounts");
  if (!accounts.some((account) => account.account_id === state.account)) {
    state.account = (accounts.find((account) => account.code === "A" && account.version === state.report.version)
      || accounts[0])?.account_id || "";
  }
  const options = accounts.map((account) => {
    const revision = account.version === state.report.version ? "" : ` · ${account.version}`;
    const option = node("option", `${account.code} · ${account.label}${revision}`);
    option.value = account.account_id;
    return option;
  });
  selector.replaceChildren(...(options.length ? options : [node("option", "等待账户")]));
  selector.disabled = !options.length;
  if (state.account) selector.value = state.account;
}

function renderValuation() {
  const account = selected();
  const latest = account?.mark;
  const unpriced = latest?.missing_symbols || [];
  const mark = unpriced.length ? null : latest;
  const fx = state.report?.fx;
  const risk = state.report?.execution?.[account?.code]?.risk?.[account?.account_id];
  const closeTime = risk?.regular_close && Date.parse(risk.regular_close);
  const seconds = closeTime ? Math.max(0, Math.round((closeTime - Date.now()) / 1000)) : null;
  const countdown = seconds == null ? PLACEHOLDER : `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`;
  $("account-meta").textContent = account
    ? `${account.label} · 版本 ${account.version}` : "等待汇率与模拟账户启用";
  $("equity-cny").textContent = num(account?.nav_cny, cny);
  $("equity-usd").textContent = num(account?.nav_usd, usd);
  $("mark-status").textContent = account?.as_of
    ? `${timeLabel(account.as_of)} ET` : "等待完整估值";
  metric("pnl-metrics", [
    ["累计回报", num(account?.return_cny, percent), shade(account?.return_cny)],
    ["今日回报", num(account?.today_return, percent), shade(account?.today_return)],
    ["证券损益", num(mark?.securities_pnl_cny, cny), shade(mark?.securities_pnl_cny)],
    ["汇率损益", num(mark?.fx_pnl_cny, cny), shade(mark?.fx_pnl_cny)],
  ]);
  const fxSource = link(fx?.source_url || account?.initial_fx_source, fx?.source || "汇率来源");
  $("valuation-meta").replaceChildren(
    node("span", `初始本金 ${num(account?.initial_cny ?? 10000, cny)}`),
    ...(account ? [node("span", `折合 ${num(account.initial_usd, usd)} · 初始 USD/CNY ${num(account.initial_fx, precise)}`)] : []),
    ...(fx ? [node("span", `USD/CNY ${num(fx.rate, precise)} · ${fx.observed_date}`)] : []),
    ...(fxSource ? [fxSource] : []),
  );
  const leverage = finite(mark?.equity_usd) && Number(mark.equity_usd) > 0
    ? Number(mark.gross_exposure_usd) / Number(mark.equity_usd) : null;
  metric("risk-metrics", [
    ["可用现金", num(mark?.cash_available_usd, usd)],
    ["当前购买力", num(mark?.buying_power_usd, usd)],
    ["日内购买力估算", num(risk?.intraday_buying_power_usd, usd)],
    ["隔夜购买力估算", num(risk?.overnight_buying_power_usd, usd)],
    ["距离常规收盘", countdown],
    ["总敞口", num(mark?.gross_exposure_usd, usd)],
    ["净敞口", num(mark?.net_exposure_usd, usd)],
    ["已用保证金", num(mark?.margin_used_usd, usd)],
    ["维持保证金", num(mark?.maintenance_required_usd, usd)],
    ["维持保证金使用率", num(risk?.maintenance_utilization, percent)],
    ["保证金余量", num(mark?.margin_excess_usd, usd)],
    ["融资余额", num(mark?.margin_loan_usd, usd)],
    ["预留委托资金", num(mark?.reserved_usd, usd)],
    ["受限卖空款", num(mark?.restricted_short_proceeds_usd, usd)],
    ["有效杠杆", leverage == null ? PLACEHOLDER : `${num(leverage)}×`],
    ["最大回撤", num(account?.max_drawdown, percent)],
  ]);
  const costs = account?.costs;
  metric("cost-metrics", [
    ["已实现损益", num(mark?.realized_pnl_usd, usd), shade(mark?.realized_pnl_usd)],
    ["浮动损益", num(mark?.unrealized_pnl_usd, usd), shade(mark?.unrealized_pnl_usd)],
    ["滑点", num(costs?.slippage_usd, usd)],
    ["佣金", num(costs?.commissions_usd, usd)],
    ["融资利息", num(costs?.margin_interest_usd, usd)],
    ["借券费", num(costs?.borrow_fees_usd, usd)],
    ...(finite(costs?.forward_funding_usd) && Number(costs.forward_funding_usd) !== 0
      ? [["合成远期资金费", num(costs.forward_funding_usd, usd)]] : []),
  ]);
  const accountRisk = (state.report?.risk_events || []).find((item) => item.account_id === account?.account_id);
  $("missing-marks").textContent = unpriced.length ? `等待最新估值 · ${unpriced.join("、")}`
    : accountRisk ? `最近风控记录 · ${formatEnum(accountRisk.details?.reason)} · ${timeLabel(accountRisk.at)} ET` : "";
}

function table(id, rows, count, empty, highlighted = () => false) {
  const body = $(id);
  if (!rows.length) {
    const row = node("tr");
    const cell = node("td", empty, "empty");
    cell.colSpan = count;
    row.append(cell);
    body.replaceChildren(row);
    return;
  }
  body.replaceChildren(...rows.map((columns, index) => {
    const row = node("tr", null, highlighted(index) ? "selected" : undefined);
    row.append(...columns.map((column) => Array.isArray(column) ? node("td", ...column) : node("td", column)));
    return row;
  }));
}

function renderBenchmarks() {
  const comparisons = state.report?.accounts || [];
  const rows = comparisons.map((item) => [
    `${item.code} · ${item.label}${item.version === state.report.version ? "" : ` · ${item.version}`}`,
    num(item.nav_cny, cny), [num(item.return_cny, percent), shade(item.return_cny)],
    [num(item.today_return, percent), shade(item.today_return)],
    [num(item.alpha_cny, percent), shade(item.alpha_cny)], num(item.max_drawdown, percent),
    num(item.sharpe), num(item.sortino), num(item.win_rate, percent), num(item.payoff_ratio),
    `${num(item.average_leverage)} / ${num(item.peak_leverage)}×`, num(item.fills),
  ]);
  table("benchmark-rows", rows, 12, "等待各策略账户启用", (i) => comparisons[i].account_id === state.account);
}

const books = {
  positions: {
    headings: ["标的", "数量", "平均成本", "已实现损益", "行业"],
    empty: "当前方案暂无持仓",
    row: (p) => [p.symbol, num(p.quantity, precise), num(p.average_cost, usd),
      [num(p.realized_pnl, usd), shade(p.realized_pnl)], p.sector || PLACEHOLDER],
  },
  orders: {
    headings: ["标的", "状态", "类型", "委托数量", "已成交", "限价", "止损触发", "提交时间 ET", "原因"],
    empty: "当前方案暂无委托",
    row: (o) => [o.symbol, formatEnum(o.status), formatEnum(o.order_type), num(o.quantity, precise),
      num(o.filled_quantity, precise), num(o.limit_price, usd), num(o.stop_price, usd),
      timeLabel(o.submitted_at), formatEnum(o.status_reason || o.reason)],
  },
  fills: {
    headings: ["标的", "数量", "价格", "滑点", "佣金", "已实现损益", "成交时间 ET"],
    empty: "当前方案暂无成交",
    row: (f) => [f.symbol, num(f.quantity, precise), num(f.price, usd), num(f.slippage_usd, usd),
      num(f.commission, usd), [num(f.realized_pnl_usd, usd), shade(f.realized_pnl_usd)], timeLabel(f.at)],
  },
};

function renderBook() {
  const book = books[state.book];
  const headings = node("tr");
  headings.append(...book.headings.map((title) => {
    const element = node("th", title);
    element.scope = "col";
    return element;
  }));
  $("book-columns").replaceChildren(headings);
  const items = state.report?.[state.book] || [];
  table("book-rows", items.filter((item) => item.account_id === state.account).map(book.row),
    book.headings.length, book.empty);
}

function plot() {
  const canvas = $("equity-chart");
  const context = canvas.getContext("2d");
  const displayedWidth = canvas.clientWidth, displayedHeight = canvas.clientHeight;
  if (!context || !displayedWidth || !displayedHeight) return;
  const scale = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = Math.round(displayedWidth * scale);
  canvas.height = Math.round(displayedHeight * scale);
  context.scale(scale, scale);

  const account = selected();
  const benchmarks = state.report?.accounts?.filter((item) =>
    ["D", "E", "F"].includes(item.code) && item.version === account?.version && item !== account) || [];
  const current = account ? [account, ...benchmarks] : [];
  const lines = current.map((item, index) => ({
    title: item.label, color: COLOR[index],
    points: Object.values(item.curve || {}).map((mark) => ({
      x: Date.parse(mark.at), y: finite(mark[state.chart]) ? Number(mark[state.chart]) : NaN,
    })).filter((point) => Number.isFinite(point.x) && Number.isFinite(point.y)),
  })).filter((series) => series.points.length);
  const points = lines.flatMap((series) => series.points);
  const drawdown = state.chart === "drawdown";
  const left = displayedWidth < 400 ? 64 : 80, right = displayedWidth - 12;
  const top = 12, bottom = displayedHeight - 24;
  const numeric = drawdown ? percent : cny;
  const reference = drawdown ? 0 : Number(account?.initial_cny ?? 10000);
  const xMin = points.length ? Math.min(...points.map((p) => p.x)) : Date.now();
  const xMax = points.length ? Math.max(...points.map((p) => p.x)) : xMin;
  const allYs = [reference, ...points.map((p) => p.y)];
  const yMin = Math.min(...allYs), yMax = Math.max(...allYs);
  const span = Math.max(yMax - yMin, drawdown ? .01 : 25);
  const low = yMin - span * .15, high = drawdown ? Math.max(0, yMax) + span * .06 : yMax + span * .15;
  const paddedHigh = Math.max(high, low + span);
  const X = (value) => xMax > xMin ? left + (value - xMin) / (xMax - xMin) * (right - left) : (left + right) / 2;
  const Y = (value) => bottom - (value - low) / (paddedHigh - low) * (bottom - top);

  context.font = "11px ui-monospace, monospace";
  context.textBaseline = "middle";
  context.textAlign = "right";
  for (let i = 0; i < 5; i += 1) {
    const value = paddedHigh - i * (paddedHigh - low) / 4;
    const y = Y(value);
    context.strokeStyle = "#303c35";
    context.beginPath();
    context.moveTo(left, y);
    context.lineTo(right, y);
    context.stroke();
    context.fillStyle = "#a4b2a8";
    context.fillText(numeric.format(value), left - 8, y);
  }
  for (const series of lines) {
    context.strokeStyle = context.fillStyle = series.color;
    context.lineWidth = 1.5;
    context.beginPath();
    series.points.forEach((point, index) => {
      if (index) context.lineTo(X(point.x), Y(point.y));
      else context.moveTo(X(point.x), Y(point.y));
    });
    context.stroke();
    const last = series.points.at(-1);
    context.beginPath();
    context.arc(X(last.x), Y(last.y), 2.6, 0, 2 * Math.PI);
    context.fill();
  }
  if (points.length) {
    context.fillStyle = "#a4b2a8";
    context.textAlign = "left";
    context.fillText(chartTime.format(new Date(xMin)), left, bottom + 14);
    if (xMax > xMin && right - left >= 170) {
      context.textAlign = "right";
      context.fillText(chartTime.format(new Date(xMax)), right, bottom + 14);
    }
  }
  $("chart-empty").hidden = Boolean(points.length);
  $("legend").replaceChildren(...lines.map((series) => {
    const indicator = node("span");
    indicator.style.setProperty("--line-color", series.color);
    indicator.append(node("i"), document.createTextNode(series.title));
    return indicator;
  }));
  $("chart-description").textContent = points.length
    ? `纽约时间 · ${drawdown ? "各方案相对历史峰值" : "各方案人民币净值"} · ${points.length} 个估值点`
    : "首笔完整估值入库后显示走势。";
}

function externalLinks(urls) {
  const paragraph = node("p");
  for (const url of urls || []) {
    const source = link(url);
    if (!source) continue;
    if (paragraph.childNodes.length) paragraph.append(" · ");
    paragraph.append(source);
  }
  return paragraph;
}

function details(id, items, identity, render, empty) {
  const container = $(id);
  const digest = JSON.stringify(items);
  if (container.dataset.digest === digest) return;
  container.dataset.digest = digest;
  const expanded = new Set([...container.querySelectorAll("details[open]")].map((item) => item.dataset.key));
  container.replaceChildren(...(items.length ? items.map((item) => {
    const record = render(item);
    const key = identity(item);
    record.dataset.key = key;
    record.open = expanded.has(key);
    return record;
  }) : [node("p", empty, "muted")]));
}

function renderEvents() {
  const events = state.report?.events || [];
  const decisions = (state.report?.decisions || []).filter((item) => item.account_id === state.account);
  $("event-count").textContent = `${events.length} 条`;
  $("decision-count").textContent = `${decisions.length} 条`;
  details("event-records", events, (item) => item.event_id, (item) => {
    const record = node("details");
    record.append(node("summary", item.title), node("p",
      `发布 ${timeLabel(item.published_at)} · 采集 ${timeLabel(item.first_seen_at)} · ${formatEnum(item.state)}`));
    if (item.reason) record.append(node("p", formatEnum(item.reason)));
    record.append(externalLinks(item.source_urls));
    return record;
  }, "暂无入队事件");
  details("decision-records", decisions, (item) => item.id, (item) => {
    const record = node("details");
    const heading = node("summary");
    heading.append(node("span", item.symbol, "selection"),
      `${formatEnum(item.action)} · ${formatEnum(item.status)} · ${timeLabel(item.decided_at)}`);
    record.append(heading);
    record.append(node("p", item.decision_reason || formatEnum(item.detail)),
      node("p", `置信度 ${num(item.confidence, percent)} · 催化强度 ${num(item.catalyst_strength, percent)} · 持有周期 ${item.expected_horizon || PLACEHOLDER}`),
      node("p", `采集至解析 ${diff(item.parsed_at, item.first_seen_at)} · 解析至推理 ${diff(item.inferred_at, item.parsed_at)}`),
      node("p", `推理至决策 ${diff(item.decided_at, item.inferred_at)} · 决策至成交 ${diff(item.filled_at, item.decided_at)}`));
    for (const [label, key] of [["入场", "entry_conditions"], ["退出", "exit_conditions"], ["失效", "invalidation_conditions"]]) {
      if (item[key]?.length) record.append(node("p", `${label} · ${item[key].join("；")}`));
    }
    record.append(externalLinks(item.source_urls));
    return record;
  }, "当前方案暂无决策");
}

function renderControls() {
  const controls = state.report?.controls;
  const available = Boolean(controls) && state.report?.configured !== false && !state.pending;
  const paused = Boolean(controls?.paused);
  const flatten = controls?.flatten;
  const cancel = controls?.cancel;
  $("pause").hidden = paused;
  $("resume").hidden = !paused;
  $("pause").disabled = !available;
  $("resume").disabled = !available || flatten;
  $("cancel").disabled = !available || cancel || flatten;
  $("flatten").disabled = !available || flatten;
  const text = !controls ? "等待状态" : flatten ? "正在平仓" : cancel ? "正在撤单" : paused ? "已暂停开仓" : "允许开仓";
  stateLabel("run-status", text, !controls ? "idle" : paused ? "warning" : "good");
}

function renderHealth() {
  const report = state.report || {};
  const feed = report.feed || {};
  const engine = state.engine || {};
  const quota = report.quota || engine.quota || {};
  const pipeline = report.pipeline || engine.pipeline || {};
  $("version").textContent = report.version ? `策略版本 ${report.version}` : "";
  const subscribed = feed.subscribed?.length ?? 0;
  const quotaValue = (name) => num(quota[name]);
  metric("runtime-metrics", [
    ["行情连接", feed.feed ? `${feed.feed.toUpperCase()} · ${feed.connected ? "已接通" : "待连接"}` : PLACEHOLDER],
    ["盘口订阅", feed.wanted ? `${subscribed} / ${feed.wanted.length}` : PLACEHOLDER],
    ["最后收到数据 ET", timeLabel(feed.last_message_at)],
    ["事件至成交平均", finite(report.fill_latency_seconds) ? `${num(report.fill_latency_seconds)} 秒` : PLACEHOLDER],
    ["流水线 P95", finite(pipeline.p95_latency_seconds) ? `${num(pipeline.p95_latency_seconds)} 秒` : PLACEHOLDER],
    ["RPM 剩余", quotaValue("rpm_remaining")], ["TPM 剩余", quotaValue("tpm_remaining")],
    ["RPD 剩余", quotaValue("rpd_remaining")], ["推理模型", quota.model || PLACEHOLDER],
    ["额度重置 PT", timeLabel(quota.reset_at, pacificTime)],
  ]);
  const notes = [
    ...Object.entries(report.health || {}).map(([key, value]) => `${key} · ${value}`),
    ...Object.entries(engine.problems || {}).map(([key, value]) => `${key} · ${value}`),
    feed.last_error, feed.snapshot_error,
    feed.overflow?.length ? `超出订阅上限 · ${feed.overflow.join("、")}` : null,
  ].filter(Boolean);
  $("runtime-issues").replaceChildren(...notes.map((note) => node("p", note)));
}

function render() {
  renderAccounts();
  renderValuation();
  renderControls();
  renderBenchmarks();
  renderBook();
  renderEvents();
  renderHealth();
  plot();
}

function accept(raw) {
  const report = raw?.portfolio || raw;
  if (!report || !Array.isArray(report.accounts)) throw Error("invalid_portfolio");
  state.report = report;
  if (raw.portfolio) state.engine = {...state.engine, quota: raw.quota, pipeline: raw.pipeline};
  state.snapshotAt = report.as_of || new Date().toISOString();
  render();
}

async function fetchPortfolio() {
  const request = ++state.portfolioRequest;
  try {
    const headers = state.token ? {Authorization: `Bearer ${state.token}`} : {};
    const response = await fetch("/api/portfolio", {cache: "no-store", headers, signal: AbortSignal.timeout(4500)});
    if (!response.ok) throw Error(String(response.status));
    const report = await response.json();
    if (request !== state.portfolioRequest) return;
    accept(report);
    const executed = state.report.last_execution_at;
    if (executed === null) stateLabel("connection", "等待首次更新", "warning");
    else if (Date.parse(state.snapshotAt) - Date.parse(executed) > 20000) {
      stateLabel("connection", `数据滞后 · ${timeLabel(executed)} ET`, "warning");
    } else stateLabel("connection", "定时刷新", "good");
  } catch (error) {
    if (request !== state.portfolioRequest) return;
    if (error.message === "401" || error.message === "403") {
      state.report = null;
      state.snapshotAt = null;
      render();
      stateLabel("connection", "检查控制令牌", "warning");
    } else {
      const status = state.snapshotAt ? `连接中断 · ${timeLabel(state.snapshotAt)} ET 快照`
        : error.message === "404" ? "模拟盘尚未启用" : "暂时无法读取组合";
      stateLabel("connection", status, "warning");
    }
  }
}

async function fetchEngine() {
  try {
    const response = await fetch("/api/dashboard", {cache: "no-store"});
    if (!response.ok) return;
    state.engine = await response.json();
    renderHealth();
  } catch {
    // Portfolio data remain visible during an optional diagnostics interruption.
  }
}

function drawCalibration(bins) {
  const canvas = $("calibration-chart");
  const width = canvas.clientWidth;
  const height = 160;
  if (!width) return;
  const pixelRatio = window.devicePixelRatio || 1;
  canvas.width = width * pixelRatio;
  canvas.height = height * pixelRatio;
  const context = canvas.getContext("2d");
  context.scale(pixelRatio, pixelRatio);
  const x = (value) => 20 + (width - 40) * value;
  const y = (value) => height - 20 - (height - 40) * value;
  context.strokeStyle = "#687e7a";
  context.setLineDash([4, 5]);
  context.beginPath();
  context.moveTo(x(0), y(0));
  context.lineTo(x(1), y(1));
  context.stroke();
  context.fillStyle = COLOR[0];
  for (const bin of bins) {
    context.beginPath();
    context.arc(x(bin.mean_probability), y(bin.observed_rate), Math.min(8, 2 + Math.sqrt(bin.count)), 0, Math.PI * 2);
    context.fill();
  }
}

async function fetchResearch() {
  try {
    const response = await fetch("/api/research", {cache: "no-store"});
    if (!response.ok) return;
    const report = await response.json();
    const calibration = report.calibration;
    const bins = (calibration?.bins || []).filter((bin) => finite(bin.mean_probability) && finite(bin.observed_rate));
    $("calibration-figure").hidden = !bins.length;
    $("calibration-status").textContent = calibration
      ? `已成熟 ${calibration.mature} 条 · 待观察 ${calibration.pending} 条 · ${report.drift?.status || "等待漂移评估"}`
      : "等待符合截止时间的真实标签。";
    metric("research-calibration", [["Brier 分数", num(calibration?.brier_score, precise)],
      ["对数损失", num(calibration?.log_loss, precise)]]);
    if (bins.length) drawCalibration(bins);
    const modes = {historical_point_in_time: "时点历史回测", historical_modern_llm: "现代模型历史重放",
      offline_fixture: "离线夹具"};
    const regimes = {insufficient_quotes: "有效报价不足", rising: "上涨", falling: "下跌", range_bound: "震荡"};
    metric("research-metrics", [["市场状态", regimes[report.market?.regime] || PLACEHOLDER],
      ["自适应版本", report.registry?.champion?.version || "基准参数"],
      ["候选版本", num(report.registry?.candidates?.length)],
      ["已报告 Token", num(report.inference?.reported_total_tokens)],
      ["推理延迟 P95", finite(report.inference?.p95_latency_ms) ? `${num(report.inference.p95_latency_ms)} ms` : PLACEHOLDER],
      ["云端增量 Alpha", "等待匹配前瞻样本"]]);
    const experiments = (report.experiments || []).map((item) =>
      node("p", `${modes[item.mode]} · ${item.data_version || PLACEHOLDER}`, "muted"));
    $("research-experiments").replaceChildren(...experiments);
  } catch {
    $("calibration-status").textContent = "暂时无法读取研究状态。";
  }
}

const prompts = {
  cancel: ["撤除挂单", "撤单会暂停开仓。已持有头寸仍由模拟盘管理。", "确认撤单"],
  flatten: ["平仓", "暂停开仓、撤除挂单，并在可成交时关闭模拟持仓。", "确认平仓"],
  token: ["设置控制令牌", "令牌仅在当前页面内存中保留，刷新页面后清除。", "使用令牌"],
};

function openDialog(action) {
  if ($("control-dialog").open) return;
  const [title, description, confirmation] = prompts[action];
  state.dialog = action;
  $("dialog-title").textContent = title;
  $("dialog-description").textContent = description;
  $("dialog-accept").textContent = confirmation;
  $("token-field").hidden = action !== "token";
  $("token").value = "";
  $("control-dialog").returnValue = "cancel";
  $("control-dialog").showModal();
  if (action === "token") $("token").focus();
}

async function control(action) {
  if (state.pending) return;
  state.pending = true;
  $("controls-feedback").textContent = "正在请求";
  renderControls();
  try {
    const headers = state.token ? {Authorization: `Bearer ${state.token}`} : {};
    const response = await fetch(`/api/portfolio/control/${action}`, {method: "POST", headers});
    if (!response.ok) {
      if (response.status === 401 || response.status === 403) throw Error("请设置有效的控制令牌");
      const error = await response.json().catch(() => ({}));
      throw Error(typeof error.detail === "string" ? formatEnum(error.detail) : "控制请求未完成");
    }
    const responseState = await response.json();
    if (state.report && "paused" in (responseState.controls || responseState)) {
      state.report.controls = responseState.controls || responseState;
    }
    $("controls-feedback").textContent = "请求已接受";
    await fetchPortfolio();
  } catch (error) {
    $("controls-feedback").textContent = error.message;
  } finally {
    state.pending = false;
    renderControls();
  }
}

$("accounts").addEventListener("change", (event) => {
  state.account = event.target.value;
  render();
});
for (const [dataset, property, display] of [["chart", "chart", plot], ["book", "book", renderBook]]) {
  const buttons = [...document.querySelectorAll(`button[data-${dataset}]`)];
  for (const button of buttons) button.onclick = () => {
    state[property] = button.dataset[dataset];
    buttons.forEach((item) => item.setAttribute("aria-pressed", String(item === button)));
    display();
  };
}
for (const action of ["pause", "resume", "cancel", "flatten"]) {
  $(action).onclick = () => prompts[action] ? openDialog(action) : control(action);
}
$("token-button").onclick = () => openDialog("token");
$("control-dialog").addEventListener("close", () => {
  const action = state.dialog;
  state.dialog = null;
  if ($("control-dialog").returnValue === "accept") {
    if (action === "token") {
      const token = $("token").value.trim();
      if (token !== state.token) {
        state.token = token;
        state.report = null;
        state.snapshotAt = null;
        render();
        fetchPortfolio();
      }
      $("controls-feedback").textContent = state.token ? "已设置本页令牌" : "已清除本页令牌";
    } else if (action) control(action);
  }
  $("token").value = "";
});
new ResizeObserver(plot).observe($("equity-chart"));
render();
fetchPortfolio();
fetchEngine();
fetchResearch();
setInterval(fetchPortfolio, 5000);
setInterval(() => {
  fetchEngine();
  fetchResearch();
}, 15000);
