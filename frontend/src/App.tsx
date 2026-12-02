import { useEffect, useLayoutEffect, useMemo, useRef, useState, type MouseEvent } from 'react';
import { ThemeMorphToggle } from './components/ThemeMorphToggle';
import { Spotlight } from './components/layout';
import type { ControlUI } from './components/RiskControl';
import { HypertextDock, HypertextProvider, previewEntities, useHypertext } from './interactive';
import { Lab } from './pages/Lab';
import { Portfolio } from './pages/Portfolio';
import { Pulse } from './pages/Pulse';
import { Settings } from './pages/Settings';
import { percent, quotaLabel, sendControl, useEngine, type ControlAction } from './lib/data';
import { engineEntities } from './lib/entities';
import type { Controls } from './types/api';

const routes = {
  '/': '政策传导中枢',
  '/portfolio': '组合与双币归因',
  '/lab': '证据链与实验室',
  '/settings': '设置与风控',
} as const;
type Route = keyof typeof routes;
type Theme = 'paper' | 'obsidian';

function locationRoute(): Route {
  const path = location.pathname.replace(/\/$/, '') || '/';
  return Object.hasOwn(routes, path) ? path as Route : '/';
}

function initialTheme(): Theme {
  try {
    return localStorage.getItem('alpha-theme') === 'obsidian' ? 'obsidian' : 'paper';
  } catch {
    return 'paper';
  }
}

function Workspace({ demo, runtime, token, setToken }: {
  demo: boolean; runtime: ReturnType<typeof useEngine>; token: string; setToken: (value: string) => void;
}) {
  const { engine, setControls } = runtime;
  const { clear, stackSize, workspaceStyle } = useHypertext();
  const [route, setRoute] = useState(locationRoute);
  const [theme, setTheme] = useState(initialTheme);
  const [demoControls, setDemoControls] = useState<Controls>({ paused: false, cancel: false, flatten: false });
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState('');
  const busy = useRef(false);
  const controls = demo ? demoControls : engine.portfolio?.controls ?? null;
  const quota = quotaLabel(engine.dashboard, demo);
  const portfolioStatus = { loading: '连接中', disabled: '未启用', unauthorized: '待鉴权', error: '连接中断', stale: '数据滞后', ready: null };
  const status = demo ? '预览' : (route === '/portfolio' && portfolioStatus[engine.portfolioSync.status]) ||
    (engine.health?.status === 'ready' ? '实时'
    : engine.health?.status === 'degraded' ? '降级' : engine.loaded ? '离线' : '连接中');

  const href = (path: Route) => `${path}${demo ? '?demo=1' : ''}`;
  function navigate(path: Route, event: MouseEvent<HTMLAnchorElement>) {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
    event.preventDefault();
    if (path === route) return;
    history.pushState(null, '', href(path));
    setRoute(path);
    window.scrollTo(0, 0);
  }

  useEffect(() => {
    const pop = () => setRoute(locationRoute());
    window.addEventListener('popstate', pop);
    return () => window.removeEventListener('popstate', pop);
  }, []);

  useEffect(() => {
    clear();
    setMessage('');
    document.title = `${routes[route]} · Trump Alpha Engine`;
  }, [route, clear]);

  useLayoutEffect(() => {
    document.documentElement.dataset.theme = theme;
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', theme === 'paper' ? '#F5F4ED' : '#0F1011');
    try { localStorage.setItem('alpha-theme', theme); } catch { /* theme remains active in this tab */ }
  }, [theme]);

  async function run(action: ControlAction) {
    if (busy.current || !controls || controls.flatten) return false;
    if (demo) {
      setDemoControls({
        paused: action !== 'resume',
        cancel: action === 'cancel' || demoControls.cancel,
        flatten: action === 'flatten',
      });
      setMessage(action === 'flatten' ? '已确认预览平仓' : action === 'cancel' ? '已确认预览撤单' : '');
      return true;
    }
    busy.current = true;
    setPending(true);
    setMessage('');
    try {
      const next = await sendControl(action, token.trim());
      setControls(next);
      setMessage({ pause: '已暂停开仓', resume: '已恢复开仓', cancel: '已提交撤单请求', flatten: '已提交平仓请求' }[action]);
      return true;
    } catch (error) {
      setMessage(error instanceof Error ? error.message : '无法连接引擎。');
      return false;
    } finally {
      busy.current = false;
      setPending(false);
    }
  }

  const control: ControlUI = { controls, pending, message, run };
  return <>
    <header className="topbar">
      <a className="brand" href={href('/')} onClick={event => navigate('/', event)}>
        <span className="brand-dot" aria-hidden="true" /><span>TRUMP ALPHA ENGINE</span>
      </a>
      <nav className="nav-links" aria-label="主视图导航">
        {(Object.entries(routes) as [Route, string][]).map(([path, label]) =>
          <a className="corner-tick-btn nav-btn" key={path} href={href(path)}
            aria-current={route === path ? 'page' : undefined} onClick={event => navigate(path, event)}>{label}</a>)}
      </nav>
      <div className="topbar-right">
        <a className="corner-tick-btn status-pill" href={href('/settings')} onClick={event => navigate('/settings', event)}>
          <span className="status-dot" data-offline={!demo && status !== '实时'} aria-hidden="true" />
          <span className="num">API {quota.pct == null ? '' : `${percent(quota.pct, 0)} · `}{status}</span>
        </a>
        <ThemeMorphToggle theme={theme} onToggle={() => setTheme(theme === 'paper' ? 'obsidian' : 'paper')} />
      </div>
    </header>
    <main className="workspace" data-has-dock={stackSize > 0} style={workspaceStyle}>
      {route === '/' && <Pulse engine={engine} demo={demo} />}
      {route === '/portfolio' && <Portfolio engine={engine} demo={demo} control={control} />}
      {route === '/lab' && <Lab engine={engine} demo={demo} />}
      {route === '/settings' && <Settings engine={engine} demo={demo} token={token} setToken={setToken} control={control} />}
    </main>
    <HypertextDock />
    <Spotlight />
  </>;
}

export function App() {
  const demo = new URLSearchParams(location.search).get('demo') === '1';
  const [token, setToken] = useState('');
  const runtime = useEngine(demo, token.trim());
  const entities = useMemo(() => demo ? previewEntities : engineEntities(runtime.engine), [demo, runtime.engine]);
  return <HypertextProvider entities={entities}><Workspace demo={demo} runtime={runtime} token={token} setToken={setToken} /></HypertextProvider>;
}
