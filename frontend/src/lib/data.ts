import { useCallback, useEffect, useRef, useState } from 'react';
import type { Controls, Dashboard, GraphPulseResponse, Health, Numeric, Portfolio, Research, SettingsStatus } from '../types/api';

export const missing = '—';
export const number = (value: Numeric | null | undefined, digits = 0) =>
  value == null ? missing : new Intl.NumberFormat('zh-CN', {
    minimumFractionDigits: digits, maximumFractionDigits: digits,
  }).format(Number(value));
export const percent = (value: Numeric | null | undefined, digits = 1, plus = false) => {
  if (value == null) return missing;
  return `${plus && Number(value) > 0 ? '+' : ''}${number(value, digits)}%`;
};
export const rate = (value: Numeric | null | undefined, digits = 1, plus = false) =>
  percent(value == null ? null : Number(value) * 100, digits, plus);
export const money = (value: Numeric | null | undefined, currency: 'CNY' | 'USD') =>
  value == null ? missing : `${currency === 'CNY' ? '¥' : '$'}${number(value, 2)}`;

export function clock(value: string | null | undefined) {
  const at = value ? new Date(value) : null;
  return !at || Number.isNaN(+at) ? missing : new Intl.DateTimeFormat('zh-CN', {
    hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone: 'America/New_York',
  }).format(at);
}

export function snapshotTime(value: string | null) {
  const at = value ? new Date(value) : null;
  return !at || Number.isNaN(+at) ? missing : new Intl.DateTimeFormat('zh-CN', {
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit',
    hourCycle: 'h23', timeZone: 'America/New_York',
  }).format(at);
}

const statusLabels: Record<string, string> = {
  pending: '在途', partially_filled: '部分成交', filled: '已成交', canceled: '已撤单',
  rejected: '已拒绝', expired: '已过期', market: '市价', limit: '限价', stop: '止损',
  stop_limit: '限价止损', buy: '买入', sell: '卖出', short: '做空', cover: '回补',
  proposed: '提议', approved: '通过', skipped: '跳过', active: '激活', candidate: '候选',
};
export const statusLabel = (value: string) => statusLabels[value] ?? value;

export function quotaLabel(dashboard: Dashboard | null, demo: boolean) {
  if (demo) return { pct: 84, usage: '840 / 1,000 req' };
  const remaining = dashboard?.quota.rpd_remaining;
  const allocated = Object.values(dashboard?.quota.buckets_allocated ?? {}).reduce((a, b) => a + b, 0);
  return {
    pct: remaining != null && allocated > 0 ? 100 * remaining / allocated : null,
    usage: remaining != null && allocated > 0 ? `${number(remaining)} / ${number(allocated)} req` : missing,
  };
}

export interface Engine {
  graph: GraphPulseResponse | null;
  dashboard: Dashboard | null;
  portfolio: Portfolio | null;
  research: Research | null;
  settings: SettingsStatus | null;
  health: Health | null;
  loaded: boolean;
  portfolioSync: {
    status: 'loading' | 'ready' | 'stale' | 'disabled' | 'unauthorized' | 'error';
    asOf: string | null;
  };
}

const empty: Engine = {
  graph: null, dashboard: null, portfolio: null, research: null, settings: null, health: null, loaded: false,
  portfolioSync: { status: 'loading', asOf: null },
};
const endpoints = {
  graph: '/api/graph/pulse',
  dashboard: '/api/dashboard',
  portfolio: '/api/portfolio',
  research: '/api/research',
  settings: '/api/settings/status',
  health: '/api/health',
} as const;

async function get<K extends keyof typeof endpoints>(key: K, signal: AbortSignal, token = ''): Promise<Engine[K]> {
  const response = await fetch(endpoints[key], {
    cache: 'no-store', signal, headers: token ? { Authorization: `Bearer ${token}` } : {},
  });
  if (response.status === 404 && key !== 'portfolio') return null;
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const data = await response.json();
  if (key === 'portfolio' && (!data || !Array.isArray(data.accounts) || !Array.isArray(data.positions)
    || !Array.isArray(data.orders) || !Array.isArray(data.fills) || !Array.isArray(data.decisions) || !data.controls)) {
    throw new Error('Invalid portfolio response');
  }
  return data;
}

export function useEngine(demo: boolean, token: string) {
  const [engine, setEngine] = useState<Engine>(empty);
  const controlVersion = useRef(0);
  const requestToken = useRef(token);
  const setControls = useCallback((controls: Controls) => {
    controlVersion.current++;
    setEngine(previous => previous.portfolio
      ? { ...previous, portfolio: { ...previous.portfolio, controls } }
      : previous);
  }, []);

  useEffect(() => {
    if (demo) return;
    if (requestToken.current !== token) {
      requestToken.current = token;
      setEngine(previous => ({ ...previous, portfolio: null, portfolioSync: empty.portfolioSync }));
    }
    const owner = new AbortController();
    let next: ReturnType<typeof setTimeout>;
    async function refresh() {
      const signal = AbortSignal.any([owner.signal, AbortSignal.timeout(8000)]);
      const version = controlVersion.current;
      const settings = await get('settings', signal).catch(() => undefined);
      if (owner.signal.aborted) return;
      const [graph, dashboard, portfolio, research, health] = await Promise.allSettled([
        get('graph', signal),
        settings?.mode === 'portfolio_only' ? null : get('dashboard', signal),
        settings?.portfolio_enabled === false ? null : get('portfolio', signal, token),
        get('research', signal), get('health', signal),
      ]);
      if (owner.signal.aborted) return;
      setEngine(previous => {
        const denial = portfolio.status === 'rejected' && ['HTTP 401', 'HTTP 403'].includes(portfolio.reason?.message);
        const snapshot = portfolio.status === 'fulfilled' ? portfolio.value : null;
        const asOf = snapshot?.as_of ?? new Date().toISOString();
        const stale = snapshot?.last_execution_at === null || (snapshot?.last_execution_at &&
          Date.parse(asOf) - Date.parse(snapshot.last_execution_at) > 20_000);
        const portfolioSync: Engine['portfolioSync'] = snapshot ?
          { status: stale ? 'stale' : 'ready', asOf: stale ? snapshot.last_execution_at ?? null : asOf }
          : denial ? { status: 'unauthorized', asOf: null }
          : settings?.portfolio_enabled === false ? { status: 'disabled', asOf: null }
          : { status: 'error', asOf: previous.portfolioSync.asOf };
        return {
          graph: graph.status === 'fulfilled' && graph.value?.mode !== 'demo' ? graph.value : previous.graph,
          dashboard: dashboard.status === 'fulfilled' ? dashboard.value : previous.dashboard,
          portfolio: denial || portfolioSync.status === 'disabled' ? null : snapshot ? {
            ...snapshot,
            controls: version === controlVersion.current ? snapshot.controls : previous.portfolio?.controls ?? snapshot.controls,
          } : previous.portfolio,
          portfolioSync,
          research: research.status === 'fulfilled' ? research.value : previous.research,
          settings: settings === undefined ? previous.settings : settings,
          health: health.status === 'fulfilled' ? health.value : null,
          loaded: true,
        };
      });
      next = setTimeout(refresh, 5000);
    }
    void refresh();
    return () => {
      owner.abort();
      clearTimeout(next);
    };
  }, [demo, token]);

  return { engine, setControls };
}

export type ControlAction = 'pause' | 'resume' | 'cancel' | 'flatten';

export async function sendControl(action: ControlAction, token: string): Promise<Controls> {
  const response = await fetch(`/api/portfolio/control/${action}`, {
    method: 'POST',
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    signal: AbortSignal.timeout(8000),
  });
  if (response.status === 401) throw new Error('请在「设置与风控」中填写有效令牌。');
  if (response.status === 403) throw new Error('当前连接无权执行控制操作。');
  if (response.status === 409) throw new Error('当前引擎状态暂不允许此操作。');
  if (!response.ok) throw new Error(`请求失败（HTTP ${response.status}）。`);
  return response.json();
}
