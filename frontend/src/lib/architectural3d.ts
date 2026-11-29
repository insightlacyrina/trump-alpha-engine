export interface Point2D {
  x: number;
  y: number;
  depth: number;
}

export type PrismStyle = 'solid' | 'accent' | 'wire';

export function createAxonometricProjector(
  cx: number,
  cy: number,
  scale: number,
  baseYaw: number,
  basePitch: number,
  camYaw = 0,
  camPitch = 0
) {
  const yaw = baseYaw + camYaw;
  const pitch = basePitch + camPitch;
  const cosY = Math.cos(yaw);
  const sinY = Math.sin(yaw);
  const cosP = Math.cos(pitch);
  const sinP = Math.sin(pitch);

  return (x: number, y: number, z: number): Point2D => {
    const rx = x * cosY - y * sinY;
    const ry = x * sinY + y * cosY;
    return {
      x: cx + rx * scale,
      y: cy + (ry * sinP - z * cosP) * scale,
      depth: ry
    };
  };
}

export function drawPolygon(
  ctx: CanvasRenderingContext2D,
  pts: Point2D[],
  fill: string | null,
  stroke: string | null,
  lineWidth = 1
) {
  ctx.beginPath();
  ctx.moveTo(pts[0].x, pts[0].y);
  for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i].x, pts[i].y);
  ctx.closePath();
  if (fill) { ctx.fillStyle = fill; ctx.fill(); }
  if (stroke) { ctx.strokeStyle = stroke; ctx.lineWidth = lineWidth; ctx.stroke(); }
}
