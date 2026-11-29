import { useCallback, useMemo } from 'react';
import type { GraphPulseResponse } from '../types/api';
import { ChartCanvas } from './ChartCanvas';
import {
  createAxonometricProjector, drawPrism, faceBounds, label, line,
  emptyLabel, mono, sans,
  type Point2D, type PrismStyle, type Rectangle, type Scene, type SceneHit,
} from './axonometric';

interface PulseNode {
  id: string;
  label: string;
  x: number;
  y: number;
  dx: number;
  dy: number;
  height: number;
  style: PrismStyle;
  ring: 'center' | 'inner' | 'outer';
  parentId?: string;
}

const prototype: PulseNode[] = [
  { id: 'P-204', label: 'P-204 关税备忘录', x: 0, y: 0, dx: 0.62, dy: 0.62, height: 2.35, style: 'solid', ring: 'center' },
  { id: 'IND-METAL', label: '工业金属 +18.4%', x: 1.85, y: -0.95, dx: 0.72, dy: 0.72, height: 0.42, style: 'accent', ring: 'inner' },
  { id: 'IND-ENERGY', label: '本土能源', x: 1.55, y: 1.4, dx: 0.65, dy: 0.65, height: 0.32, style: 'solid', ring: 'inner' },
  { id: 'IND-SEMI', label: '半导体供应链', x: -1.75, y: -1.15, dx: 0.65, dy: 0.65, height: 0.34, style: 'wire', ring: 'inner' },
  { id: 'IND-RETAIL', label: '跨境零售', x: -1.65, y: 1.25, dx: 0.58, dy: 0.58, height: 0.26, style: 'wire', ring: 'inner' },
  { id: 'XOM', label: 'XOM +4.6%', x: 3.65, y: -1.85, dx: 0.56, dy: 0.56, height: 1.85, style: 'accent', ring: 'outer' },
  { id: 'FCX', label: 'FCX +5.1%', x: 3.1, y: 2.65, dx: 0.56, dy: 0.56, height: 2.05, style: 'solid', ring: 'outer' },
  { id: 'LMT', label: 'LMT +2.9%', x: -0.35, y: -4.05, dx: 0.52, dy: 0.52, height: 1.35, style: 'solid', ring: 'outer' },
  { id: 'NVDA', label: 'NVDA -3.2%', x: -3.55, y: -2.05, dx: 0.54, dy: 0.54, height: 1.55, style: 'wire', ring: 'outer' },
  { id: 'AMZN', label: 'AMZN -1.4%', x: -3.55, y: 2.85, dx: 0.50, dy: 0.50, height: 0.95, style: 'wire', ring: 'outer' },
];

function placement(ring: 'inner' | 'outer', i: number, count: number) {
  const presets = prototype.filter(node => node.ring === ring);
  if (count <= presets.length) return presets[i];
  const radius = ring === 'inner' ? 2.1 : 4.1;
  const angle = -0.45 + i * Math.PI * 2 / count;
  return { x: Math.cos(angle) * radius, y: Math.sin(angle) * radius };
}

function signed(value: number | null | undefined) {
  if (value == null || !Number.isFinite(value)) return '';
  return ` ${value > 0 ? '+' : ''}${value.toFixed(1)}%`;
}

function graphNodes(graph: GraphPulseResponse | null | undefined): PulseNode[] {
  const center = graph?.center_event;
  if (graph === undefined || (graph?.mode === 'demo' && center?.id === 'P-204')) return prototype;
  if (!graph || !center) return [];
  const nodes: PulseNode[] = [{ ...prototype[0], id: center.id, label: center.title }];
  const industries = graph.industries.slice(0, 8);
  const proposals = graph.proposals.slice(0, 10);

  industries.forEach((item, i) => {
    const { x, y } = placement('inner', i, industries.length);
    const dx = 0.52 + item.weight * 0.22;
    nodes.push({
      id: item.id, label: item.name + signed(item.exposure_delta_pct), ring: 'inner', parentId: center.id,
      x, y, dx, dy: dx, height: 0.18 + 0.26 * item.weight,
      style: item.direction === 'short' ? 'wire' : item.direction === 'long' && i === 0 ? 'accent' : 'solid',
    });
  });
  proposals.forEach((item, i) => {
    const { x, y } = placement('outer', i, proposals.length);
    const confidence = item.confidence ?? 0;
    const dx = 0.48 + confidence * 0.12;
    const exposure = Math.min(1, Math.abs(item.delta_pct ?? 0) / 5);
    nodes.push({
      id: item.id, label: item.ticker + signed(item.delta_pct), ring: 'outer', parentId: item.industry_id,
      x, y, dx, dy: dx, height: 0.68 + confidence * 1.1 + exposure * 0.36,
      style: item.direction === 'short' ? 'wire' : i === 0 ? 'accent' : 'solid',
    });
  });
  return nodes;
}

function overlaps(a: Rectangle, b: Rectangle) {
  return a.left < b.left + b.width && a.left + a.width > b.left &&
    a.top < b.top + b.height && a.top + a.height > b.top;
}

function fittedText(ctx: CanvasRenderingContext2D, text: string, maxWidth: number) {
  if (ctx.measureText(text).width <= maxWidth) return text;
  const glyphs = Array.from(text);
  while (glyphs.length && ctx.measureText(glyphs.join('') + '…').width > maxWidth) glyphs.pop();
  return glyphs.join('') + '…';
}

function labelPosition(
  preferredX: number, preferredY: number, width: number,
  chartWidth: number, chartHeight: number, occupied: Rectangle[],
): Rectangle {
  const candidates = [
    [0, 0], [-12, 0], [12, 0], [0, -13], [0, 13], [-22, -6], [22, -6],
    [-22, 6], [22, 6], [-12, -20], [12, -20], [-12, 20], [12, 20],
    [-34, 0], [34, 0], [0, -27], [0, 27], [-26, -24], [26, -24], [-26, 24], [26, 24],
    [-46, -6], [46, -6], [-46, 6], [46, 6], [0, -42], [0, 42],
  ].map(([dx, dy]) => ({
    left: Math.max(2, Math.min(chartWidth - width - 2, preferredX - width / 2 + dx)),
    top: Math.max(2, Math.min(chartHeight - 17, preferredY - 11 + dy)),
    width, height: 15,
  }));
  const free = candidates.find(candidate => !occupied.some(rect => overlaps(rect, candidate)));
  if (free) return free;

  const fallback = { ...candidates[0] };
  while (fallback.top >= 18 && occupied.some(rect => overlaps(rect, fallback))) fallback.top -= 16;
  while (fallback.top + 31 <= chartHeight && occupied.some(rect => overlaps(rect, fallback))) fallback.top += 16;
  return fallback;
}

function drawPulse(scene: Scene, nodes: PulseNode[]): SceneHit[] {
  const { ctx, w, h, camera, palette: p } = scene;
  const proj = createAxonometricProjector(
    w * 0.5, h * 0.65, Math.min(w, 860, h * 2.5) * 0.059, -0.58, 0.52, camera.yaw, camera.pitch,
  );

  for (let g = -5; g <= 5; g++) {
    ctx.globalAlpha = g === 0 ? 0.6 : 0.35;
    const color = g === 0 ? p['arch-grid-bold'] : p['arch-grid'];
    line(ctx, proj(g, -5, 0), proj(g, 5, 0), color, 1);
    line(ctx, proj(-5, g, 0), proj(5, g, 0), color, 1);
  }
  ctx.globalAlpha = 1;

  [2.1, 4.1].forEach((radius, index) => {
    ctx.beginPath();
    for (let i = 0; i <= 72; i++) {
      const angle = (i / 72) * Math.PI * 2;
      const pt = proj(Math.cos(angle) * radius, Math.sin(angle) * radius, 0);
      if (i === 0) ctx.moveTo(pt.x, pt.y);
      else ctx.lineTo(pt.x, pt.y);
    }
    ctx.setLineDash(index === 0 ? [3, 4] : [2, 3]);
    ctx.strokeStyle = p['arch-grid-bold'];
    ctx.lineWidth = index === 0 ? 1 : 1.2;
    ctx.stroke();
    ctx.setLineDash([]);
  });

  if (!nodes.length) {
    emptyLabel(scene, '暂无政策传导数据');
    return [];
  }

  const nodesById = new Map(nodes.map(node => [node.id, node]));
  const center = proj(0, 0, 0.22);
  for (const node of nodes) {
    const parent = node.parentId ? nodesById.get(node.parentId) : undefined;
    if (!parent && node.ring !== 'outer') continue;
    const accent = node.style === 'accent';
    const origin = parent ? proj(parent.x, parent.y, 0.22) : center;
    line(ctx, origin, proj(node.x, node.y, 0.08), accent ? p.accent : p['arch-grid-bold'], accent ? 1.6 : 1);
  }

  const paintOrder = nodes.slice().sort((a, b) => proj(a.x, a.y, 0).depth - proj(b.x, b.y, 0).depth);
  const labels = paintOrder.map(node => ({ node, ...drawPrism(ctx, proj, p, node) }));
  const hits: SceneHit[] = labels.map(({ node, faces }) => ({ id: node.id, faces, bounds: faceBounds(faces) }));

  // Plot all pins before their text so crossing leaders cannot cover any label.
  const occupied: Rectangle[] = [];
  const annotations = labels.map(({ node, top }) => {
    const inner = node.ring === 'inner';
    const font = w >= 640 ? (inner ? `12px ${sans}` : `500 12.5px ${mono}`) : `500 10px ${inner ? sans : mono}`;
    ctx.font = font;
    const value = fittedText(ctx, node.label, Math.min(240, w * (inner ? 0.34 : 0.45)));
    const width = ctx.measureText(value).width + 8;
    const pin = node.ring === 'center' ? 16 : inner ? 12 : 14;
    const bounds = labelPosition(top.x, top.y - pin - 5, width, w, h, occupied);
    occupied.push(bounds);
    const x = bounds.left + width / 2;
    const y = bounds.top + 11;
    const color = node.style === 'accent' ? p.accent : inner ? p.mute : p.ink;
    const pinEnd: Point2D = { ...top, x, y: y + 5 };
    line(ctx, { ...top, y: top.y - 3 }, pinEnd, node.style === 'accent' ? p.accent : p['hair-strong'], 1);
    return { node, value, x, y, color, font, bounds };
  });
  for (const { node, value, x, y, color, font, bounds } of annotations) {
    label(ctx, value, x, y, color, font, 'center', p.bg);
    hits.push({ id: node.id, bounds });
  }
  return hits;
}

interface Props {
  graph?: GraphPulseResponse | null;
  onOpen: (id: string) => void;
}

export function PulseChart({ graph, onOpen }: Props) {
  const nodes = useMemo(() => graphNodes(graph), [graph]);
  const actions = useMemo(() => nodes.map(({ id, label }) => ({ id, label })), [nodes]);
  const draw = useCallback((scene: Scene) => drawPulse(scene, nodes), [nodes]);
  return <ChartCanvas id="canvas-pulse" title="政策事件、行业敞口与标的提案的三维拓扑"
    draw={draw} actions={actions} onOpen={onOpen} />;
}
