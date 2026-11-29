import { useEffect, useId, useRef, useState } from 'react';
import { motion, useReducedMotion } from 'framer-motion';
import type { ControlAction } from '../lib/data';
import type { Controls } from '../types/api';
import { CornerTickButton } from './CornerTickButton';

export interface ControlUI {
  controls: Controls | null;
  pending: boolean;
  message: string;
  run: (action: ControlAction) => Promise<boolean>;
}

export function RiskControl({ action, control, description }: {
  action: 'cancel' | 'flatten';
  control: ControlUI;
  description: string;
}) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const title = useId();
  const reducedMotion = useReducedMotion();
  const disabled = !control.controls || control.pending || control.controls.flatten ||
    (action === 'cancel' && control.controls.cancel);
  const label = action === 'flatten' ? '一键平仓并暂停' : '风险熔断';

  useEffect(() => {
    if (!open) return;
    cancel.current?.focus();
    function outside(event: PointerEvent) {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    }
    function escape(event: KeyboardEvent) {
      if (event.key === 'Escape') {
        event.stopPropagation();
        setOpen(false);
        trigger.current?.focus();
      }
    }
    document.addEventListener('pointerdown', outside);
    document.addEventListener('keydown', escape, true);
    return () => {
      document.removeEventListener('pointerdown', outside);
      document.removeEventListener('keydown', escape, true);
    };
  }, [open]);

  return <div className="setting-risk" ref={root}>
    <button ref={trigger} className="breaker-btn" type="button" disabled={disabled}
      aria-haspopup="dialog" aria-expanded={open} onClick={() => setOpen(!open)}>{label}</button>
    {open && <motion.div className="popover" role="dialog" aria-labelledby={title}
      initial={reducedMotion ? false : { opacity: 0, scale: 0.95, y: -4 }}
      animate={{ opacity: 1, scale: 1, y: 0 }}
      transition={{ duration: 0.16, ease: [0.22, 1, 0.36, 1] }}>
      <h2 id={title}>{action === 'flatten' ? '确认平仓并暂停' : '确认执行风险熔断'}</h2>
      <div className="status-feedback">{description}</div>
      <div className="popover-actions">
        <CornerTickButton inputRef={cancel} className="icon-btn" onClick={() => {
          setOpen(false);
          trigger.current?.focus();
        }}>取消</CornerTickButton>
        <CornerTickButton className="icon-btn risk-confirm" disabled={disabled} onClick={async () => {
          if (await control.run(action)) setOpen(false);
        }}>{action === 'flatten' ? '确认平仓' : '全部撤单'}</CornerTickButton>
      </div>
    </motion.div>}
  </div>;
}
