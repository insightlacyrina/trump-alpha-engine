import {
  createContext, useCallback, useContext, useEffect, useLayoutEffect,
  useRef, useState,
} from 'react';
import type { CSSProperties, ReactNode } from 'react';
import { motion, useReducedMotion } from 'framer-motion';
import { CornerTickButton } from '../components/CornerTickButton';
import { useHypertextStack } from '../hooks/useHypertextStack';
import './interactive.css';

export interface Entity {
  title: string;
  type: string;
  breadcrumb: string;
  description: string;
  metrics?: { label: string; value: string }[];
  body?: ReactNode;
  backlinks?: string[];
  sourceUrl?: string;
}

export type EntityMap = Readonly<Record<string, Entity>>;
type Preview = { id: string; anchor: HTMLElement };

const StackContext = createContext<{
  entities: EntityMap;
  stack: string[];
  clear: () => void;
  openEntity: (id: string, fromIndex?: number, trigger?: HTMLElement) => void;
  closeIndex: (index: number) => void;
  focusIndex: (index: number) => void;
  hasEntity: (id: string) => boolean;
  workspaceStyle: CSSProperties | undefined;
  preview: Preview | null;
  startPreview: (id: string, anchor: HTMLElement) => void;
  endPreview: (anchor?: HTMLElement) => void;
} | null>(null);

export function HypertextProvider({ children, entities }: { children: ReactNode; entities: EntityMap }) {
  const { stack, openId, focusIndex, closeIndex: removeIndex, clear: resetStack } = useHypertextStack();
  const [preview, setPreview] = useState<Preview | null>(null);
  const timeout = useRef<number>();
  const pending = useRef<Preview | null>(null);
  const previewWasVisible = useRef(false);
  const lastHidden = useRef(-Infinity);
  const originalTrigger = useRef<HTMLElement | null>(null);

  const endPreview = useCallback((anchor?: HTMLElement) => {
    if (anchor && pending.current?.anchor !== anchor) return;
    window.clearTimeout(timeout.current);
    pending.current = null;
    if (previewWasVisible.current) lastHidden.current = performance.now();
    previewWasVisible.current = false;
    setPreview(null);
  }, []);

  const hasEntity = useCallback((id: string) => Object.hasOwn(entities, id), [entities]);

  const startPreview = useCallback((id: string, anchor: HTMLElement) => {
    if (!hasEntity(id) || pending.current?.anchor === anchor) return;
    endPreview();
    const next = { id, anchor };
    pending.current = next;
    const reveal = () => {
      if (!anchor.isConnected || pending.current !== next) return;
      previewWasVisible.current = true;
      setPreview(next);
    };
    if (performance.now() - lastHidden.current < 300) reveal();
    else timeout.current = window.setTimeout(reveal, 500);
  }, [endPreview, hasEntity]);

  const clear = useCallback(() => {
    endPreview();
    resetStack();
    originalTrigger.current = null;
  }, [endPreview, resetStack]);

  const openEntity = useCallback((id: string, fromIndex = -1, trigger?: HTMLElement) => {
    if (!hasEntity(id)) return;
    endPreview();
    if (fromIndex < 0 && !stack.includes(id)) {
      const focused = document.activeElement;
      originalTrigger.current = trigger ?? (focused instanceof HTMLElement && focused !== document.body ? focused : null);
    }
    openId(id, fromIndex);
  }, [endPreview, hasEntity, openId, stack]);

  const closeIndex = useCallback((index: number) => {
    endPreview();
    removeIndex(index);
    if (stack.length === 1) {
      const trigger = originalTrigger.current;
      originalTrigger.current = null;
      if (trigger?.isConnected) requestAnimationFrame(() => trigger.focus({ preventScroll: true }));
    }
  }, [endPreview, removeIndex, stack.length]);

  useEffect(() => {
    if (stack.some((id) => !hasEntity(id))) clear();
  }, [clear, hasEntity, stack]);

  useEffect(() => {
    const dismissPreview = () => endPreview();
    window.addEventListener('scroll', dismissPreview, true);
    window.addEventListener('resize', dismissPreview);
    return () => {
      window.clearTimeout(timeout.current);
      window.removeEventListener('scroll', dismissPreview, true);
      window.removeEventListener('resize', dismissPreview);
    };
  }, [endPreview]);

  useEffect(() => {
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return;
      if (previewWasVisible.current) {
        endPreview();
        event.preventDefault();
      } else if (stack.length) {
        closeIndex(stack.length - 1);
        event.preventDefault();
      } else endPreview();
    };
    window.addEventListener('keydown', escape);
    return () => window.removeEventListener('keydown', escape);
  }, [closeIndex, endPreview, stack.length]);

  const workspaceStyle = stack.length ? {
    '--dock-width': `min(calc(min(460px, 44vw) + ${(stack.length - 1) * 42}px), 65vw)`,
  } as CSSProperties : undefined;

  return (
    <StackContext.Provider value={{
      entities, stack, clear, openEntity, closeIndex, focusIndex, hasEntity,
      workspaceStyle, preview, startPreview, endPreview,
    }}>
      {children}
    </StackContext.Provider>
  );
}

function useStack() {
  const context = useContext(StackContext);
  if (!context) throw new Error('HypertextProvider is required');
  return context;
}

export function useHypertext() {
  const { stack, openEntity, clear, hasEntity, workspaceStyle } = useStack();
  return { openEntity, clear, hasEntity, workspaceStyle, stackSize: stack.length };
}

const PaneIndexContext = createContext(-1);

export function WikiLink({ id, children, term, className = '' }: {
  id: string;
  children?: ReactNode;
  term?: boolean;
  className?: string;
}) {
  const { entities, openEntity, preview, startPreview, endPreview, hasEntity } = useStack();
  const paneIndex = useContext(PaneIndexContext);
  const button = useRef<HTMLButtonElement>(null);
  if (!hasEntity(id)) return <span className={className || undefined}>{children ?? id}</span>;

  const entity = entities[id];
  const kind = term || ['术语', 'glossary'].includes(entity.type.toLowerCase()) ? 'wiki-term' : 'wiki-entity';

  return (
    <button
      ref={button}
      className={`${kind} ${className}`.trim()}
      type="button"
      data-entity={id}
      aria-describedby={preview?.anchor === button.current ? 'entity-preview' : undefined}
      onPointerEnter={(event) => {
        if (event.pointerType === 'mouse' || event.pointerType === 'pen') startPreview(id, event.currentTarget);
      }}
      onPointerLeave={(event) => endPreview(event.currentTarget)}
      onFocus={(event) => {
        if (event.currentTarget.matches(':focus-visible')) startPreview(id, event.currentTarget);
      }}
      onBlur={(event) => endPreview(event.currentTarget)}
      onClick={(event) => openEntity(id, paneIndex, event.currentTarget)}
    >
      {children ?? entity.title}
    </button>
  );
}

function Metrics({ metrics, className }: {
  metrics: NonNullable<Entity['metrics']>;
  className: string;
}) {
  if (!metrics.length) return null;
  return (
    <div className={className}>
      {metrics.map(({ label, value }) => (
        <div key={label}>
          <div className="hm-val">{value}</div>
          <div className="hm-lbl">{label}</div>
        </div>
      ))}
    </div>
  );
}

function HoverCard({ entity, anchor }: { entity: Entity; anchor: HTMLElement }) {
  const cardRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const card = cardRef.current;
    if (!card) return;
    const rect = anchor.getBoundingClientRect();
    const margin = 12;
    const left = Math.max(margin, Math.min(window.innerWidth - card.offsetWidth - margin, rect.left));
    let top = rect.bottom + 8;
    if (top + card.offsetHeight > window.innerHeight - margin) top = rect.top - card.offsetHeight - 8;
    card.style.left = `${left}px`;
    card.style.top = `${Math.max(margin, top)}px`;
  }, [anchor, entity]);

  return (
    <div className="hover-card" id="entity-preview" ref={cardRef} role="tooltip">
      <div className="hover-card-head">
        <span className="hover-card-title">{entity.title}</span>
        <span className="hover-card-type">{entity.type}</span>
      </div>
      <div className="hover-card-description">{entity.description}</div>
      <Metrics metrics={entity.metrics ?? []} className="hover-card-metrics" />
    </div>
  );
}

function webSource(url: string | undefined) {
  if (!url) return undefined;
  try {
    const parsed = new URL(url);
    if (parsed.protocol === 'https:' || parsed.protocol === 'http:') return parsed.href;
  } catch {
    return undefined;
  }
}

export function HypertextDock() {
  const { stack, preview, entities, focusIndex, closeIndex, hasEntity, workspaceStyle } = useStack();
  const reducedMotion = useReducedMotion();
  const [headerHeight, setHeaderHeight] = useState(54);
  const historyRef = useRef<HTMLDivElement>(null);
  const titleRef = useRef<HTMLHeadingElement>(null);
  const activeIndex = stack.length - 1;
  const activeId = stack[activeIndex];
  const active = entities[activeId];
  const previewEntity = preview && entities[preview.id];
  const backlinks = active?.backlinks?.filter(hasEntity);
  const source = webSource(active?.sourceUrl);

  useLayoutEffect(() => {
    const header = document.querySelector<HTMLElement>('.topbar');
    if (!header) return;
    const syncHeight = () => setHeaderHeight(header.getBoundingClientRect().height);
    syncHeight();
    const observer = new ResizeObserver(syncHeight);
    observer.observe(header);
    return () => observer.disconnect();
  }, []);

  useLayoutEffect(() => {
    if (activeId) titleRef.current?.focus({ preventScroll: true });
    const history = historyRef.current;
    if (history) history.scrollLeft = history.scrollWidth;
  }, [activeId, activeIndex]);

  return (
    <>
      {preview && previewEntity && <HoverCard key={preview.id} entity={previewEntity} anchor={preview.anchor} />}
      {active && (
        <aside className="shuttle-dock" aria-label="实体穿梭面板" style={{ ...workspaceStyle, top: headerHeight }}>
          {activeIndex > 0 && (
            <div className="shuttle-history" ref={historyRef}>
              {stack.slice(0, activeIndex).map((id, index) => (
                <button key={id} type="button" className="shuttle-pane spine" onClick={() => focusIndex(index)}>
                  <span className="spine-label">{entities[id]?.title ?? id}</span>
                </button>
              ))}
            </div>
          )}
          <motion.section
            className="shuttle-pane expanded"
            aria-labelledby="shuttle-title"
            key={activeId}
            initial={reducedMotion ? false : { x: 12, opacity: 0.72 }}
            animate={{ x: 0, opacity: 1 }}
            transition={{ duration: 0.22, ease: [0.2, 0.9, 0.25, 1] }}
          >
            <div className="pane-top">
              <span className="breadcrumb" title={active.breadcrumb}>{active.breadcrumb}</span>
              <CornerTickButton className="icon-btn" onClick={() => closeIndex(activeIndex)}>关闭</CornerTickButton>
            </div>
            <div className="pane-body">
              <h3 className="pane-title" id="shuttle-title" ref={titleRef} tabIndex={-1}>{active.title}</h3>
              <p className="pane-sub">{active.description}</p>
              <Metrics metrics={active.metrics ?? []} className="pane-metrics" />
              <PaneIndexContext.Provider value={activeIndex}>
                {active.body && <div className="pane-content">{active.body}</div>}
                {source && <a className="wiki-entity pane-source" href={source} target="_blank" rel="noreferrer">查看来源</a>}
                {!!backlinks?.length && (
                  <div className="backlinks-box">
                    <div className="pane-sec-title">反向引用</div>
                    <div className="pane-backlinks">
                      {backlinks.map((id) => <WikiLink key={id} id={id} />)}
                    </div>
                  </div>
                )}
              </PaneIndexContext.Provider>
            </div>
          </motion.section>
        </aside>
      )}
    </>
  );
}
