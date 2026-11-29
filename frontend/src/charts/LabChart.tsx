import { useCallback, useMemo } from 'react';
import { ChartCanvas } from './ChartCanvas';
import {
  createAxonometricProjector, drawPolygon, drawPrism, emptyLabel, faceBounds, label, line, mono, sans,
  type PrismStyle, type Scene, type SceneHit,
} from './axonometric';

interface Experiment {
  id: string;
  label: string;
  winRate: number | null;
}

interface Bin {
  mean_probability: number | null;
  observed_rate: number | null;
  observed_rate_ci95?: readonly [number, number] | null;
}

export interface LabChartSeries {
  experiments?: readonly Experiment[];
  calibration?: readonly Bin[];
}

interface Podium {
  id: string;
  text: string;
  value: string;
  height: number;
  style: PrismStyle;
}

interface Pylon {
  x: number;
  height: number;
  style: PrismStyle;
  interval?: readonly [number, number] | null;
  annotation?: string;
}

function probability(value: number | null): value is number {
  return value != null && Number.isFinite(value) && value >= 0 && value <= 1;
}

const prototypePodiums: Podium[] = [
  { id: 'EXP-11', text: 'v1.1', value: '54.1%', height: 0.85, style: 'wire' },
  { id: 'EXP-12', text: 'v1.2', value: '59.8%', height: 1.25, style: 'wire' },
  { id: 'EXP-13', text: 'v1.3', value: '63.5%', height: 1.65, style: 'solid' },
  { id: 'EXP-14', text: 'v1.4', value: '68.2%', height: 2.25, style: 'accent' },
];

const prototypePylons: Pylon[] = [
  { x: 0.8, height: 0.45, style: 'solid' },
  { x: 1.8, height: 1.05, style: 'solid' },
  { x: 2.8, height: 1.78, style: 'accent' },
  { x: 3.8, height: 2.38, style: 'accent' },
  { x: 4.6, height: 2.82, style: 'accent', annotation: '高置信误差 1.9%' },
];

function getPodiums(series?: LabChartSeries | null): Podium[] {
  if (series === undefined) return prototypePodiums;
  const experiments = series?.experiments?.slice(-4) ?? [];
  return experiments.map(({ id, label: text, winRate }, i) => ({
    id, text,
    value: probability(winRate) ? `${(winRate * 100).toFixed(1)}%` : '—',
    height: probability(winRate) ? winRate * 2.9 : 0.10,
    style: !probability(winRate) || i < experiments.length - 2 ? 'wire' :
      i === experiments.length - 1 ? 'accent' : 'solid',
  }));
}

function getPylons(series?: LabChartSeries | null): Pylon[] {
  if (series === undefined) return prototypePylons;
  const bins = (series?.calibration ?? []).flatMap(bin => (
    probability(bin.mean_probability) && probability(bin.observed_rate) ? [{
      average: bin.mean_probability, observed: bin.observed_rate, interval: bin.observed_rate_ci95,
    }] : []
  )).sort((a, b) => a.average - b.average);
  return bins.map(({ average, observed, interval }, i) => ({
    x: average * 4.8,
    height: observed * 2.8 + 0.1,
    style: average >= 0.5 ? 'accent' : 'solid',
    interval,
    annotation: i === bins.length - 1 ? `误差 ${(Math.abs(average - observed) * 100).toFixed(1)} 个百分点` : undefined,
  }));
}

function shortLabel(text: string, length: number) {
  const glyphs = Array.from(text);
  return glyphs.length > length ? glyphs.slice(0, length - 1).join('') + '…' : text;
}

function drawLab(scene: Scene, podiums: Podium[], pylons: Pylon[]): SceneHit[] {
  if (!podiums.length && !pylons.length) {
    emptyLabel(scene, '暂无前向实验或概率校准数据');
    return [];
  }

  const { ctx, w, h, camera, palette: p } = scene;
  const proj = createAxonometricProjector(
    w * 0.48, h * 0.65, Math.min(w, 860, h * 2.5) * 0.064, -0.42, 0.48, camera.yaw, camera.pitch,
  );
  const secondPass: Array<() => void> = [];
  const hits: SceneHit[] = [];
  const font = `${w < 640 ? 10 : 12}px ${mono}`;

  podiums.forEach((podium, i) => {
    const x = -5.4 + i * 1.05;
    const { top, faces } = drawPrism(ctx, proj, p, { x, y: 0.4, dx: 0.68, dy: 0.68, height: podium.height, style: podium.style });
    const bottom = proj(x, 1.35, 0);
    const color = podium.style === 'accent' ? p.accent : p.mute;
    hits.push({ id: podium.id, faces, bounds: faceBounds(faces) });
    secondPass.push(() => {
      const topBox = label(ctx, podium.value, top.x, top.y - 16, color, font, 'center', p.bg);
      const stagger = w < 640 && i % 2 === 1 ? 12 : 0;
      const baseBox = label(ctx, shortLabel(podium.text, w < 560 ? 5 : 9), bottom.x, bottom.y + 8 + stagger, color, font, 'center', p.bg);
      hits.push({ id: podium.id, bounds: topBox }, { id: podium.id, bounds: baseBox });
    });
  });

  drawPolygon(ctx, [proj(-0.4, -1.6, 0), proj(5.2, -1.6, 0), proj(5.2, 1.6, 0), proj(-0.4, 1.6, 0)],
    p['arch-plinth'], p['arch-grid'], 1);
  drawPolygon(ctx, [proj(0, -1.1, 0.1), proj(4.8, -1.1, 2.9), proj(4.8, 1.1, 2.9), proj(0, 1.1, 0.1)],
    p['arch-canyon'], p['arch-grid-bold'], 1);
  ctx.setLineDash([4, 4]);
  line(ctx, proj(0, 0, 0.1), proj(4.8, 0, 2.9), p.mute, 1.3);
  ctx.setLineDash([]);

  const pylonWidth = Math.min(0.44, 3.8 / Math.max(1, pylons.length));
  pylons.forEach(({ x, height, style, interval, annotation }) => {
    const { top } = drawPrism(ctx, proj, p, { x, y: 0, dx: pylonWidth, dy: 0.44, height, style });
    if (interval && probability(interval[0]) && probability(interval[1])) {
      const low = proj(x, -0.28, interval[0] * 2.8 + 0.1);
      const high = proj(x, -0.28, interval[1] * 2.8 + 0.1);
      line(ctx, low, high, p['hair-strong'], 1);
      for (const point of [low, high]) {
        line(ctx, { ...point, x: point.x - 3 }, { ...point, x: point.x + 3 }, p['hair-strong'], 1);
      }
    }
    if (annotation) {
      secondPass.push(() => {
        line(ctx, { ...top, y: top.y - 4 }, { ...top, y: top.y - 22 }, p.accent, 1);
        label(ctx, annotation, top.x - 4, top.y - 26, p.accent, `500 ${w < 640 ? 10 : 12.5}px ${sans}`, 'right', p.bg);
      });
    }
  });

  const emptyFont = `${w < 640 ? 11 : 13}px ${sans}`;
  if (!podiums.length) secondPass.push(() => label(ctx, '暂无实验胜率数据', w * 0.28, h * 0.58, p.mute, emptyFont, 'center'));
  if (!pylons.length) secondPass.push(() => label(ctx, '暂无概率校准数据', w * 0.64, h * 0.53, p.mute, emptyFont, 'center', p.bg));
  for (const paint of secondPass) paint();
  return hits;
}

export function LabChart({ series, onOpen }: { series?: LabChartSeries | null; onOpen?: (id: string) => void }) {
  const podiums = useMemo(() => getPodiums(series), [series]);
  const pylons = useMemo(() => getPylons(series), [series]);
  const actions = useMemo(() => podiums.map(({ id, text, value }) => ({ id, label: `${text} ${value}` })), [podiums]);
  const draw = useCallback((scene: Scene) => drawLab(scene, podiums, pylons), [podiums, pylons]);
  return <ChartCanvas id="canvas-lab" title="实验版本的胜率台阶与概率校准柱" draw={draw} actions={actions} onOpen={onOpen} />;
}
