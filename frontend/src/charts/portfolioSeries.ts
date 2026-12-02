export type ChartScheme = 'A' | 'B' | 'C' | 'SPY';
export type ChartUnit = 'indexed' | 'cny' | 'usd';

interface PortfolioPoint {
  at: string;
  nav_cny: string | number;
  nav_usd?: string | number;
}

export interface PortfolioChartSeries {
  accounts: Record<string, { points: readonly PortfolioPoint[]; name?: string } | undefined>;
  unit?: ChartUnit;
}

export const schemeKeys: ChartScheme[] = ['C', 'A', 'B', 'SPY'];
export const schemeName = (key: string) => key === 'SPY' ? 'SPY' : `方案 ${key}`;

interface Truss {
  key: string;
  name?: string;
  start: number;
  end: number;
}

export interface PortfolioGeometry {
  alpha: Array<number | null>;
  spy: Array<number | null>;
  investment: Array<number | null>;
  fx: Array<number | null>;
  trusses: Truss[];
  endLabel: string;
  spyLabel: string;
  demo: boolean;
}

const prototype = {
  A: {
    alpha: [0.6, 1.35, 1.85, 1.15, 2.75, 2.35, 3.15],
    investment: [0.78, 1.15, -0.58, 1.42, -0.44, 1.22],
    fx: [-0.28, 0.30, 0.36, -0.38, -0.25, 0.42],
    endLabel: '方案 A +16.4%',
    cny: '¥11,642.80',
  },
  B: {
    alpha: [0.6, 0.92, 1.18, 1.05, 1.48, 1.62, 1.88],
    investment: [0.42, 0.56, -0.18, 0.68, 0.24, 0.52],
    fx: [-0.26, 0.28, 0.32, -0.34, -0.22, 0.38],
    endLabel: '方案 B +9.2%',
    cny: '¥10,924.10',
  },
  C: {
    alpha: [0.6, 1.72, 2.45, 1.12, 3.20, 2.65, 3.72],
    investment: [1.18, 1.45, -1.05, 1.68, -0.62, 1.48],
    fx: [-0.30, 0.32, 0.38, -0.40, -0.26, 0.44],
    endLabel: '方案 C +23.1%',
    cny: '¥12,310.55',
  },
  SPY: {
    alpha: [0.6, 0.82, 1.05, 0.90, 1.35, 1.28, 1.62],
    investment: [0.30, 0.38, -0.24, 0.52, -0.15, 0.45],
    fx: [-0.28, 0.30, 0.34, -0.36, -0.24, 0.40],
    endLabel: 'SPY +6.8%',
    cny: '¥10,680.00',
  },
};

const prototypeTrusses: Truss[] = [
  { key: 'C', start: 1.85, end: 3.10 },
  { key: 'A', start: 1.35, end: 2.55 },
  { key: 'B', start: 2.05, end: 1.55 },
  { key: 'SPY', start: 0.90, end: 0.80 },
];

interface Mark {
  at: number;
  cny: number;
  usd: number | null;
}

function positive(value: string | number | undefined) {
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}

function marks(points: readonly PortfolioPoint[]): Mark[] {
  return points.flatMap(point => {
    const at = Date.parse(point.at);
    const cny = positive(point.nav_cny);
    if (!Number.isFinite(at) || cny == null) return [];
    return [{ at, cny, usd: positive(point.nav_usd) }];
  }).sort((a, b) => a.at - b.at);
}

const WEEK = 7 * 86400 * 1000;

function sample(history: Mark[], anchor: number) {
  let index = 0;
  let prior: Mark | null = null;
  return Array.from({ length: 7 }, (_, i) => {
    const close = anchor - (6 - i) * WEEK;
    while (index < history.length && history[index].at <= close) prior = history[index++];
    return prior;
  });
}

function samplesToReturns(points: Array<Mark | null>, field: 'cny' | 'usd') {
  const opening = points.find(point => point?.[field] != null)?.[field];
  return points.map(point => {
    const value = point?.[field];
    return opening && value ? value / opening - 1 : null;
  });
}

const fmtCny = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'CNY', currencyDisplay: 'narrowSymbol' });
const fmtUsd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const fmtIndex = new Intl.NumberFormat('en-US', { maximumFractionDigits: 1, minimumFractionDigits: 1 });

function positionLabel(name: string, unit: ChartUnit, point: Mark | null, value: number | null) {
  if (!point || value == null) return '';
  const last = unit === 'cny' ? fmtCny.format(point.cny) :
    unit === 'usd' && point.usd ? fmtUsd.format(point.usd) : fmtIndex.format((1 + value) * 100);
  return `${name} ${last}`;
}

export function portfolioGeometry(scheme: string, series?: PortfolioChartSeries | null, defaultUnit: ChartUnit = 'indexed'): PortfolioGeometry | null {
  const unit = series?.unit ?? defaultUnit;
  if (series === undefined) {
    const selected = schemeKeys.find(key => key === scheme) ?? 'A';
    const reference = prototype[selected];
    const demoLabel = (key: ChartScheme) => unit === 'cny' ?
      `${schemeName(key)} ${prototype[key].cny}` :
      unit === 'usd' ? schemeName(key) : prototype[key].endLabel;
    return {
      ...reference, endLabel: demoLabel(selected), spyLabel: demoLabel('SPY'),
      spy: prototype.SPY.alpha, trusses: prototypeTrusses, demo: true,
    };
  }
  if (!series) return null;

  const keys = [...new Set([...schemeKeys, scheme])];
  const histories = Object.fromEntries(keys.map(key => [key, marks(series.accounts[key]?.points ?? [])]));
  if (histories[scheme].length < 2) return null;
  const anchor = Math.max(...keys.map(key => histories[key].at(-1)?.at ?? 0));
  const field = unit === 'usd' ? 'usd' : 'cny';
  const sampled = Object.fromEntries(keys.map(key => [key, sample(histories[key], anchor)]));
  const returns = Object.fromEntries(keys.map(key => [key, samplesToReturns(sampled[key], field)]));
  const values = keys.flatMap(key => returns[key]).filter((value): value is number => value != null);
  if (!values.length || !returns[scheme].some(value => value != null)) return null;

  const low = Math.min(0, ...values);
  const high = Math.max(0, ...values);
  const scale = 2.45 / Math.max(0.025, high - low);
  const z = (value: number | null) => value == null ? null : 0.5 + (value - low) * scale;
  const attribution = sampled[scheme].slice(1).map((close, i) => {
    const open = sampled[scheme][i];
    if (!open || !close || open.at === close.at || !open.usd || !close.usd) return null;
    const investment = close.usd / open.usd - 1;
    return { investment, fx: close.cny / open.cny - 1 - investment };
  });
  const attributionScale = 1.5 / Math.max(0.012, ...attribution.flatMap(pair => (
    pair ? [Math.abs(pair.investment), Math.abs(pair.fx)] : []
  )));
  const trusses = keys.flatMap(key => {
    const start = z(returns[key][1]);
    const end = z(returns[key][6]);
    return start == null || end == null ? [] : [{ key, name: series.accounts[key]?.name, start, end }];
  });

  return {
    alpha: returns[scheme].map(z), spy: returns.SPY.map(z),
    investment: attribution.map(pair => pair ? pair.investment * attributionScale : null),
    fx: attribution.map(pair => pair ? pair.fx * attributionScale : null),
    trusses,
    endLabel: positionLabel(series.accounts[scheme]?.name ?? schemeName(scheme), unit, sampled[scheme][6], returns[scheme][6]),
    spyLabel: positionLabel('SPY', unit, sampled.SPY[6], returns.SPY[6]),
    demo: false,
  };
}
