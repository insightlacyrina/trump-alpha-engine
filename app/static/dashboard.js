const $ = (id) => document.getElementById(id);
const number = (n) => n == null ? "—" : new Intl.NumberFormat("zh-CN").format(n);
const percent = (n) => n == null ? "—" : `${(n * 100).toFixed(1)}%`;
const el = (name, text, cls) => {
  const node = document.createElement(name);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
};
const metrics = (id, values) => {
  $(id).replaceChildren(...values.map(([name, value]) => {
    const div = el("div", null, "metric");
    div.append(el("strong", value), el("small", name));
    return div;
  }));
};

function renderQuota(data) {
  const q = data.quota;
  $("quota-model").textContent = q.model;
  metrics("quota", [["RPM 剩余", number(q.rpm_remaining)], ["TPM 剩余", number(q.tpm_remaining)], ["RPD 剩余", number(q.rpd_remaining)]]);
  $("quota-meta").textContent = q.configured
    ? q.reset_at ? `本地额度账本 · 重置 ${q.reset_at} · ${q.bucket}` : "额度账本暂不可用"
    : "云端未启用 · 本地处理";
}

function renderPipeline(data) {
  const p = data.pipeline;
  const pending = (p.counts.raw || 0) + (p.counts.screened || 0) + (p.counts.analysis || 0);
  $("market").textContent = data.market_data;
  metrics("pipeline", [["待处理", number(pending)], ["已处理", number(p.counts.done || 0)],
    ["P95 延迟", p.p95_latency_seconds == null ? "—" : `${p.p95_latency_seconds}s`]]);
  const failures = Object.keys(data.problems);
  $("issues").textContent = failures.length
    ? `需要检查 · ${failures.join(" / ")}` : `待送达 ${p.outbox_pending} · 失败 ${p.counts.failed || 0} · 无效消息 ${p.dead_letters}`;
  $("issues").classList.toggle("warn", failures.length > 0);
}

function renderPaper(perf, paper) {
  const perHorizon = perf.by_horizon || perf.horizons || {};
  $("paper-meta").textContent = `${number(perf.signals ?? perf.signal_count ?? paper.signals.length)} 条策略表达`;
  $("paper").replaceChildren(...["1h", "1d", "5d"].map((key) => {
    const h = perHorizon[key] || {};
    const row = el("tr");
    const values = [key, number(h.n ?? h.count ?? 0), percent(h.win_rate),
      h.payoff_ratio == null ? "—" : h.payoff_ratio.toFixed(2), percent(h.max_drawdown)];
    row.append(...values.map((v) => el("td", v)));
    return row;
  }));
  const details = el("details");
  details.append(el("summary", "近期模拟记录"), ...paper.signals.slice(0, 12).map((s) =>
    el("p", `${s.ticker} · ${s.direction} · ${s.horizon} · ${s.issued_at} · ${s.status ?? "等待回填"}`)));
  $("paper-signals").replaceChildren(...(paper.signals.length ? [details] : []));
}

function signalRow(row) {
  const item = el("details");
  const header = el("summary");
  header.append(el("span", row.priority, "tag"), el("span", row.title));
  item.append(header, el("p", [row.backend, row.reason].filter(Boolean).join(" · "), "fine"));
  if (row.strategy) {
    const s = row.strategy;
    item.append(el("p", s.summary), el("p", `修辞概率 ${percent(s.rhetoric_probability)} · 落地概率 ${percent(s.implementation_probability)}`),
      el("p", "多方 · " + s.bull_case), el("p", "空方 · " + s.bear_case));
    for (const trade of s.trades) {
      const check = row.quant?.signals?.find((s) => s.ticker === trade.ticker);
      const scores = Object.entries(check?.historical_car || {})
        .filter(([, stats]) => stats.n).map(([key, stats]) => `${key} ${percent(stats.average_car)}`);
      item.append(el("p", `${trade.ticker} · ${trade.direction} · ${trade.horizon} · 止损 ${trade.stop_loss_pct}%`),
        el("p", "失效条件 · " + trade.invalidation), el("p", "历史 CAR · " + (scores.join(" · ") || "样本不足")));
    }
    if (row.quant?.flags?.length) item.append(el("p", row.quant.flags.join(" · "), "warn"));
  } else if (row.verification) {
    item.append(el("p", row.verification.status + " · " + row.verification.summary));
  }
  if (row.url && /^https?:\/\//i.test(row.url)) {
    const source = el("a", "事件原文");
    source.href = row.url;
    source.target = "_blank";
    source.rel = "noopener noreferrer";
    const p = el("p");
    p.append(source);
    item.append(p);
  }
  return item;
}

async function refresh() {
  try {
    const [dashboard, paper] = await Promise.all(["/api/dashboard", "/api/paper?limit=12"].map(async (path) => {
      const response = await fetch(path, {cache: "no-store"});
      if (!response.ok) throw Error(response.status);
      return response.json();
    }));
    renderQuota(dashboard);
    renderPipeline(dashboard);
    renderPaper(dashboard.performance, paper);
    const open = new Set(Array.from($("events").querySelectorAll("details[open]"), (node) => node.dataset.id));
    $("events").replaceChildren(...(dashboard.recent.length ? dashboard.recent.map((row) => {
      const node = signalRow(row);
      node.dataset.id = row.id;
      node.open = open.has(row.id);
      return node;
    }) : [el("p", "暂无 P0 或 P1 信号。")]));
    $("signal-meta").textContent = `${dashboard.recent.length} 条`;
    if (dashboard.review) {
      $("review").hidden = false;
      $("review-date").textContent = dashboard.review.session;
      const r = dashboard.review.review;
      $("review-body").replaceChildren(...[r.summary, ...r.corrections, ...r.unresolved].map((p) => el("p", p)));
    }
    $("sync").textContent = "已刷新 " + new Date().toLocaleTimeString("zh-CN", {hour12: false});
  } catch {
    $("sync").textContent = "连接暂不可用";
  }
  setTimeout(refresh, 5000);
}
refresh();
