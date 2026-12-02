import { useCallback, useMemo } from 'react';
import { ChartCanvas } from './ChartCanvas';
import {
  createAxonometricProjector, drawPolygon, drawPrism, emptyLabel, label, line, mono, sans,
  type Palette, type Projector, type Scene,
} from './axonometric';
import {
  portfolioGeometry, schemeName, type ChartUnit,
  type PortfolioChartSeries, type PortfolioGeometry,
} from './portfolioSeries';

function drawNegativePrism(
  ctx: CanvasRenderingContext2D, proj: Projector, p: Palette,
  x: number, y: number, size: number, value: number, wire: boolean,
) {
  const radius = size / 2;
  const t1 = proj(x + radius, y - radius, 0);
  const t2 = proj(x + radius, y + radius, 0);
  const t3 = proj(x - radius, y + radius, 0);
  const b0 = proj(x - radius, y - radius, value);
  const b1 = proj(x + radius, y - radius, value);
  const b2 = proj(x + radius, y + radius, value);
  const b3 = proj(x - radius, y + radius, value);
  const left = [t3, t2, b2, b3];
  const right = [t1, t2, b2, b1];
  const cap = [b0, b1, b2, b3];
  if (wire) {
    drawPolygon(ctx, cap, p['danger-soft'], p.danger, 1.2);
    drawPolygon(ctx, left, p['danger-soft'], p.danger, 1.15);
    drawPolygon(ctx, right, p['danger-soft'], p.danger, 1.15);
  } else {
    drawPolygon(ctx, left, p.danger, p.bg, 0.6);
    drawPolygon(ctx, right, p['arch-right'], p.bg, 0.6);
    drawPolygon(ctx, cap, p.danger, p.danger, 1);
  }
}

function drawPortfolio(scene: Scene, data: PortfolioGeometry | null, scheme: string) {
  if (!data) {
    emptyLabel(scene, '暂无净值曲线数据');
    return;
  }

  const { ctx, w, h, camera, palette: p } = scene;
  const proj = createAxonometricProjector(w * 0.44, h * 0.65, Math.min(w, 880, h * 2.5) * 0.052,
    -0.34, 0.44, camera.yaw, camera.pitch);
  const small = w < 620;
  const shaftSize = 0.38;
  const fxSize = 0.32;
  const attributionY = 1.15;
  const weekX = (i: number) => -4.2 + i * 1.3;
  const railX = (i: number) => -4.6 + i * 1.3;
  const secondPass: Array<() => void> = [];
  const gridBold = p['arch-grid-bold'];

  // Pass 1: the negative columns sit under the translucent plane.
  for (let i = 0; i < 6; i++) {
    const x = weekX(i);
    const iv = data.investment[i];
    const fv = data.fx[i];
    if (iv != null && iv < 0) drawNegativePrism(ctx, proj, p, x, attributionY, shaftSize, iv, false);
    if (fv != null && fv < 0) drawNegativePrism(ctx, proj, p, x + 0.44, attributionY, fxSize, fv, true);
  }

  // Pass 2: the zero plane and the uninterrupted 0.0% axis.
  ctx.save();
  ctx.globalAlpha = 0.72;
  drawPolygon(ctx, [proj(-5.2, -2, 0), proj(3.6, -2, 0), proj(3.6, 2.2, 0), proj(-5.2, 2.2, 0)],
    p['arch-plinth'], gridBold, 1.1);
  ctx.restore();
  const zL = proj(-4.9, attributionY, 0);
  const zR = proj(3.4, attributionY, 0);
  const microFont = `${small ? 9 : 11}px ${mono}`;
  const tickFont = `${small ? 10 : 12}px ${mono}`;
  line(ctx, zL, zR, p.ink, 1.1);
  secondPass.push(() => label(ctx, '0.0%', zL.x - 6, zL.y + 4, p.ink, microFont, 'right'));

  // Pass 3: the rear SPY benchmark rail.
  ctx.beginPath();
  let previousPoint = false;
  data.spy.forEach((z, i) => {
    if (z == null) {
      previousPoint = false;
      return;
    }
    const pt = proj(railX(i), -1.35, z);
    if (previousPoint) ctx.lineTo(pt.x, pt.y);
    else ctx.moveTo(pt.x, pt.y);
    previousPoint = true;
  });
  ctx.setLineDash([4, 4]);
  ctx.strokeStyle = p.mute;
  ctx.lineWidth = 1.3;
  ctx.stroke();
  ctx.setLineDash([]);
  if (data.spy.at(-1) != null && data.spyLabel) {
    const point = proj(railX(6), -1.35, data.spy.at(-1)!);
    secondPass.push(() => label(ctx, data.spyLabel, point.x + 8, point.y + 4, p.mute, tickFont, 'left', p.bg));
  }

  // Pass 4: the selected scheme's ribbon and the gap below its running peak.
  let peak = -Infinity;
  const peaks = data.alpha.map(value => value == null ? null : (peak = Math.max(peak, value)));
  for (let i = 0; i < data.alpha.length - 1; i++) {
    const za = data.alpha[i];
    const zb = data.alpha[i + 1];
    const highA = peaks[i];
    const highB = peaks[i + 1];
    if (za == null || zb == null || highA == null || highB == null) continue;
    const xa = railX(i);
    const xb = railX(i + 1);
    if (highA > za || highB > zb) {
      drawPolygon(ctx, [proj(xa, -0.35, highA), proj(xb, -0.35, highB), proj(xb, -0.35, zb), proj(xa, -0.35, za)],
        p['arch-canyon'], null);
    }
    drawPolygon(ctx, [proj(xa, -0.15, 0), proj(xb, -0.15, 0), proj(xb, -0.15, zb), proj(xa, -0.15, za)],
      p['accent-soft'], p['accent-line'], 0.8);
    drawPolygon(ctx, [proj(xa, -0.45, za), proj(xb, -0.45, zb), proj(xb, -0.15, zb), proj(xa, -0.15, za)],
      p['arch-accent-top'], p['arch-accent-left'], 1);
  }
  if (data.alpha.at(-1) != null && data.endLabel) {
    const point = proj(railX(6), -0.15, data.alpha.at(-1)!);
    secondPass.push(() => label(ctx, data.endLabel, point.x + 12, point.y - 12, p.accent,
      `500 ${small ? 10 : 12.5}px ${mono}`, 'right', p.bg));
  }

  // Pass 5: the positive solid investment and wireframe FX columns.
  for (let i = 0; i < 6; i++) {
    for (const [value, x, size, wire] of [
      [data.investment[i], weekX(i), shaftSize, false],
      [data.fx[i], weekX(i) + 0.44, fxSize, true],
    ] as const) {
      if (value == null || value === 0) continue;
      const top = value > 0
        ? drawPrism(ctx, proj, p, { x, y: attributionY, dx: size, dy: size, height: value, style: wire ? 'wire' : 'solid' }).top
        : proj(x, attributionY, value);
      if (!wire || !data.demo) {
        secondPass.push(() => label(ctx, value > 0 ? '+' : '−', top.x, top.y + (value > 0 ? -5 : 12),
          value > 0 ? p.ink : p.danger, microFont, 'center'));
      }
    }
    const point = proj(weekX(i) + 0.2, 2.55, 0);
    secondPass.push(() => label(ctx, `W${i + 1}`, point.x, point.y + 10, p.mute, tickFont, 'center'));
  }

  // Pass 6: the slope trusses share the selected scheme's accent.
  const left = proj(5.6, -1.2, 3.2);
  const right = proj(7.2, -1.2, 3.2);
  line(ctx, proj(5.6, -1.2, 0), left, gridBold, 1.2);
  line(ctx, proj(7.2, -1.2, 0), right, gridBold, 1.2);
  const trussFont = `${small ? 10 : 12}px ${sans}`;
  secondPass.push(() => {
    label(ctx, '上月', left.x, left.y - 10, p.mute, trussFont, 'center', p.bg);
    label(ctx, '本周', right.x, right.y - 10, p.mute, trussFont, 'center', p.bg);
  });

  const endpoints = data.trusses.map(truss => {
    const selected = truss.key === scheme;
    const color = selected ? p.accent : p.mute;
    const start = proj(5.6, -1.2, truss.start);
    const end = proj(7.2, -1.2, truss.end);
    line(ctx, start, end, color, selected ? 2.5 : 1.1);
    ctx.fillStyle = color;
    for (const pt of [start, end]) {
      ctx.beginPath();
      ctx.arc(pt.x, pt.y, selected ? 4 : 2.5, 0, Math.PI * 2);
      ctx.fill();
    }
    return { end, text: truss.name ?? schemeName(truss.key), color, selected };
  }).sort((a, b) => a.end.y - b.end.y);

  let previousLabelY = 0;
  for (const { end, text, color, selected } of endpoints) {
    const y = Math.max(end.y + 4, previousLabelY + (small ? 12 : 15));
    previousLabelY = y;
    const font = selected ? `500 ${small ? 10 : 12.5}px ${sans}` : trussFont;
    secondPass.push(() => label(ctx, text, end.x + 8, y, color, font, 'left', p.bg));
  }
  for (const paint of secondPass) paint();
}

interface Props {
  scheme: string;
  series?: PortfolioChartSeries | null;
  unit?: ChartUnit;
}

export function PortfolioChart({ scheme, series, unit }: Props) {
  const geometry = useMemo(() => portfolioGeometry(scheme, series, unit), [scheme, series, unit]);
  const draw = useCallback((scene: Scene) => drawPortfolio(scene, geometry, scheme), [geometry, scheme]);
  const name = series?.accounts[scheme]?.name ?? schemeName(scheme);
  return <ChartCanvas id="canvas-portfolio" title={`${name}与 SPY 的净值、回撤及双币归因`} draw={draw} />;
}
