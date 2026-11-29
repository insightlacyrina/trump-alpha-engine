import { useLayoutEffect, useRef, type MouseEvent } from 'react';
import { hitAt, readPalette, type Scene, type SceneAction, type SceneHit } from './axonometric';
import './charts.css';

interface Props {
  id: string;
  title: string;
  draw: (scene: Scene) => SceneHit[] | void;
  actions?: SceneAction[];
  onOpen?: (id: string) => void;
}

export function ChartCanvas({ id, title, draw, actions, onOpen }: Props) {
  const ref = useRef<HTMLCanvasElement>(null);
  const actionButtons = useRef<HTMLDivElement>(null);
  const hits = useRef<SceneHit[]>([]);
  const renderer = useRef(draw);
  const sync = useRef<() => void>();

  useLayoutEffect(() => {
    const canvas = ref.current;
    const ctx = canvas?.getContext('2d');
    if (!canvas || !ctx) return;

    const camera = { yaw: 0, pitch: 0 };
    const target = { yaw: 0, pitch: 0 };
    let palette = readPalette(canvas);
    let frame = 0;

    const paint = () => {
      const { width: w, height: h } = canvas.getBoundingClientRect();
      if (!w || !h) return;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const width = Math.round(w * dpr);
      const height = Math.round(h * dpr);
      if (canvas.width !== width || canvas.height !== height) {
        canvas.width = width;
        canvas.height = height;
      }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);
      hits.current = renderer.current({ ctx, w, h, camera, palette }) ?? [];
      const left = canvas.offsetLeft;
      const top = canvas.offsetTop;
      const shapeBounds = new Map(hits.current.filter(hit => hit.faces).map(hit => [hit.id, hit.bounds]));
      for (const button of actionButtons.current?.querySelectorAll('button') ?? []) {
        const box = shapeBounds.get(button.dataset.actionId ?? '');
        if (box) {
          button.style.left = `${left + box.left}px`;
          button.style.top = `${top + box.top}px`;
          button.style.width = `${box.width}px`;
          button.style.height = `${box.height}px`;
        }
      }
    };
    sync.current = paint;

    const tick = () => {
      frame = 0;
      camera.yaw += (target.yaw - camera.yaw) * 0.12;
      camera.pitch += (target.pitch - camera.pitch) * 0.12;
      paint();
      if (Math.abs(target.yaw - camera.yaw) > 0.001 || Math.abs(target.pitch - camera.pitch) > 0.001) {
        frame = requestAnimationFrame(tick);
      }
    };

    const motion = window.matchMedia('(prefers-reduced-motion: reduce)');
    const pointer = (event: PointerEvent) => {
      if (motion.matches || event.pointerType === 'touch') return;
      target.yaw = (event.clientX / window.innerWidth - 0.5) * 0.20;
      target.pitch = (event.clientY / window.innerHeight - 0.5) * 0.09;
      if (!frame) frame = requestAnimationFrame(tick);
    };
    const resetCamera = () => {
      target.yaw = 0;
      target.pitch = 0;
      if (motion.matches) {
        camera.yaw = 0;
        camera.pitch = 0;
        paint();
      } else if (!frame) {
        frame = requestAnimationFrame(tick);
      }
    };

    const resize = new ResizeObserver(paint);
    resize.observe(canvas);

    const colorChange = new MutationObserver(() => {
      palette = readPalette(canvas);
      paint();
    });
    colorChange.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    document.addEventListener('pointermove', pointer, { passive: true });
    document.documentElement.addEventListener('pointerleave', resetCamera);
    motion.addEventListener('change', resetCamera);
    document.fonts.addEventListener('loadingdone', paint);
    paint();

    return () => {
      cancelAnimationFrame(frame);
      sync.current = undefined;
      resize.disconnect();
      colorChange.disconnect();
      document.removeEventListener('pointermove', pointer);
      document.documentElement.removeEventListener('pointerleave', resetCamera);
      motion.removeEventListener('change', resetCamera);
      document.fonts.removeEventListener('loadingdone', paint);
    };
  }, []);

  useLayoutEffect(() => {
    renderer.current = draw;
    sync.current?.();
  }, [draw, actions]);

  function openFromCanvas(event: MouseEvent<HTMLCanvasElement>) {
    const { left, top } = event.currentTarget.getBoundingClientRect();
    const hit = hitAt(hits.current, event.clientX - left, event.clientY - top);
    if (hit) onOpen?.(hit.id);
  }

  return (
    <div className="arch-canvas-wrap">
      <canvas className="arch-3d" id={id} ref={ref} role="img" aria-label={title} onClick={onOpen ? openFromCanvas : undefined} />
      {onOpen && actions?.length ? (
        <div className="arch-canvas-actions" ref={actionButtons}>
          {actions.map(action => (
            <button
              key={action.id}
              className="arch-canvas-action"
              type="button"
              aria-label={action.label}
              data-action-id={action.id}
              onClick={() => onOpen(action.id)}
            />
          ))}
        </div>
      ) : null}
    </div>
  );
}
