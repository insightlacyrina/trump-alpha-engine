import {
  createAxonometricProjector,
  drawPolygon,
  type Point2D,
  type PrismStyle,
} from '../lib/architectural3d';

export { createAxonometricProjector, drawPolygon };
export type { Point2D, PrismStyle };
export type Projector = ReturnType<typeof createAxonometricProjector>;

export interface Camera {
  yaw: number;
  pitch: number;
}

const colors = [
  'bg', 'ink', 'mute', 'accent', 'accent-soft', 'accent-line', 'danger',
  'danger-soft', 'hair-strong', 'arch-grid', 'arch-grid-bold', 'arch-plinth',
  'arch-top', 'arch-left', 'arch-right', 'arch-accent-top', 'arch-accent-left',
  'arch-accent-right', 'arch-wire', 'arch-wire-fill', 'arch-shadow', 'arch-canyon',
] as const;
export type Palette = Record<typeof colors[number], string>;

export function readPalette(canvas: HTMLCanvasElement) {
  const style = getComputedStyle(canvas);
  return Object.fromEntries(colors.map(key => [key, style.getPropertyValue('--' + key).trim()])) as Palette;
}

export interface Scene {
  ctx: CanvasRenderingContext2D;
  w: number;
  h: number;
  camera: Camera;
  palette: Palette;
}

export interface Rectangle {
  left: number;
  top: number;
  width: number;
  height: number;
}

export interface SceneHit {
  id: string;
  bounds: Rectangle;
  faces?: Point2D[][];
}

export interface SceneAction {
  id: string;
  label: string;
}

export const mono = '"JetBrains Mono", "Noto Sans SC", monospace';
export const sans = 'Inter, "Noto Sans SC", sans-serif';

export function line(
  ctx: CanvasRenderingContext2D, a: Point2D, b: Point2D, color: string, width: number,
) {
  ctx.beginPath();
  ctx.moveTo(a.x, a.y);
  ctx.lineTo(b.x, b.y);
  ctx.strokeStyle = color;
  ctx.lineWidth = width;
  ctx.stroke();
}

export function label(
  ctx: CanvasRenderingContext2D,
  value: string,
  x: number,
  y: number,
  color: string,
  font: string,
  align: CanvasTextAlign,
  background?: string,
): Rectangle {
  ctx.font = font;
  ctx.textAlign = align;
  const width = ctx.measureText(value).width;
  const left = x - (align === 'center' ? width / 2 : align === 'right' ? width : 0);
  const box = { left: left - 4, top: y - 11, width: width + 8, height: 15 };
  if (background) {
    ctx.fillStyle = background;
    ctx.fillRect(box.left, box.top, box.width, box.height);
  }
  ctx.fillStyle = color;
  ctx.fillText(value, x, y);
  return box;
}

interface Prism {
  x: number;
  y: number;
  dx: number;
  dy: number;
  height: number;
  style: PrismStyle;
}

export function drawPrism(ctx: CanvasRenderingContext2D, proj: Projector, p: Palette, shape: Prism) {
  const { x, y, dx, dy, height, style } = shape;
  const hx = dx / 2;
  const hy = dy / 2;
  const b0 = proj(x - hx, y - hy, 0);
  const b1 = proj(x + hx, y - hy, 0);
  const b2 = proj(x + hx, y + hy, 0);
  const b3 = proj(x - hx, y + hy, 0);
  const t0 = proj(x - hx, y - hy, height);
  const t1 = proj(x + hx, y - hy, height);
  const t2 = proj(x + hx, y + hy, height);
  const t3 = proj(x - hx, y + hy, height);

  const shadow = Math.max(0.18, height * 0.28);
  if (height > 0) {
    drawPolygon(ctx, [
      proj(x - hx + shadow, y - hy + shadow * 0.6, 0),
      proj(x + hx + shadow, y - hy + shadow * 0.6, 0),
      proj(x + hx + shadow, y + hy + shadow * 0.6, 0),
      proj(x - hx + shadow, y + hy + shadow * 0.6, 0),
    ], p['arch-shadow'], null);
  }

  const left = [b3, b2, t2, t3];
  const right = [b1, b2, t2, t1];
  const cap = [t0, t1, t2, t3];
  if (style === 'wire') {
    drawPolygon(ctx, [b0, b1, b2, b3], p['arch-wire-fill'], p['arch-wire'], 1);
    drawPolygon(ctx, left, p['arch-wire-fill'], p['arch-wire'], 1.1);
    drawPolygon(ctx, right, p['arch-wire-fill'], p['arch-wire'], 1.1);
    drawPolygon(ctx, cap, p['arch-wire-fill'], p['arch-wire'], 1.25);
    line(ctx, b0, t0, p['arch-grid-bold'], 0.8);
  } else {
    const prefix = style === 'accent' ? 'arch-accent' : 'arch';
    drawPolygon(ctx, left, p[`${prefix}-left`], p.bg, 0.6);
    drawPolygon(ctx, right, p[`${prefix}-right`], p.bg, 0.6);
    drawPolygon(ctx, cap, p[`${prefix}-top`], p.bg, 0.6);
  }
  return { top: proj(x, y, height), faces: [left, right, cap] };
}

export function faceBounds(faces: Point2D[][]): Rectangle {
  const points = faces.flat();
  const xs = points.map(p => p.x);
  const ys = points.map(p => p.y);
  const left = Math.min(...xs);
  const top = Math.min(...ys);
  return { left, top, width: Math.max(...xs) - left, height: Math.max(...ys) - top };
}

function containsFace(face: Point2D[], x: number, y: number) {
  let negative = false;
  let positive = false;
  for (let i = 0; i < face.length; i++) {
    const start = face[i];
    const end = face[(i + 1) % face.length];
    const test = (x - start.x) * (end.y - start.y) - (y - start.y) * (end.x - start.x);
    negative ||= test < 0;
    positive ||= test > 0;
    if (negative && positive) return false;
  }
  return true;
}

export function hitAt(hits: SceneHit[], x: number, y: number) {
  return hits.slice().reverse().find(({ bounds, faces }) => (
    x >= bounds.left && x <= bounds.left + bounds.width &&
    y >= bounds.top && y <= bounds.top + bounds.height &&
    (!faces || faces.some(face => containsFace(face, x, y)))
  ));
}

export function emptyLabel({ ctx, w, h, palette }: Scene, text: string) {
  label(ctx, text, w * 0.5, h * 0.5, palette.mute, `13px ${sans}`, 'center');
}
