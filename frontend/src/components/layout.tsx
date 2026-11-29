import type { ReactNode } from 'react';
import { DeepHint, useCursorSpotlight } from '../interactive';

export function ViewHeader({ title, children, className = '' }: {
  title: string; children?: ReactNode; className?: string;
}) {
  return <header className={`view-header ${className}`}><h1 className="view-title">{title}</h1>{children}</header>;
}

export function SectionHead({ title, meta }: { title: string; meta?: ReactNode }) {
  return <div className="sec-head"><h2>{title}</h2>{meta != null && <span className="sec-meta">{meta}</span>}</div>;
}

export function Hero({ hint, children, conclusion, kpis }: {
  hint: string; children: ReactNode; conclusion: ReactNode; kpis: [string, string][];
}) {
  return <DeepHint className="hero-stage" text={hint}>
    {children}
    <div className="hero-conclusion">
      <p className="hero-verb">{conclusion}</p>
      <div className="hero-kpi-group">
        {kpis.map(([label, value]) => <div className="kpi-item" key={label}>
          <div className="kpi-val">{value}</div><div className="kpi-label">{label}</div>
        </div>)}
      </div>
    </div>
  </DeepHint>;
}

export function StripBox({ label, value, detail }: { label: string; value: ReactNode; detail: ReactNode }) {
  return <div className="hairline-track"><div className="hairline-inner strip-box">
    <div className="strip-box-label">{label}</div>
    <div className="strip-box-val">{value}</div>
    <div className="strip-box-sub">{detail}</div>
  </div></div>;
}

export function Spotlight() {
  useCursorSpotlight();
  return null;
}

export function SignalRow({ stamp, children, detail }: {
  stamp: string; children: ReactNode; detail?: ReactNode;
}) {
  return <div className="signal-row">
    <div className="signal-time">{stamp}</div>
    <div className="signal-body">{children}</div>
    <div className="signal-spark">{detail}</div>
  </div>;
}

export function Spark({ points, tone = 'accent', width = 72 }: {
  points: string; tone?: 'accent' | 'ink' | 'mute'; width?: 64 | 72;
}) {
  const height = width === 64 ? 18 : 22;
  return <svg aria-hidden="true" viewBox={`0 0 ${width} ${height}`} width={width} height={height}>
    <polyline points={points} fill="none" stroke={`var(--${tone})`} strokeWidth={tone === 'accent' ? 1.5 : 1.4} />
  </svg>;
}
