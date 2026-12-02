import type { ReactNode } from 'react';
import { ViewHeader } from '../components/layout';
import { RiskControl, type ControlUI } from '../components/RiskControl';
import { DeepHint } from '../interactive';
import { clock, missing, number, percent, quotaLabel, type Engine } from '../lib/data';

function SettingRow({ label, detail, children }: {
  label: ReactNode; detail?: ReactNode; children: ReactNode;
}) {
  return <div className="setting-row">
    <div><div className="setting-name">{label}</div>{detail != null && <div className="setting-dyn">{detail}</div>}</div>
    {children}
  </div>;
}

export function Settings({ engine, demo, token, setToken, control }: {
  engine: Engine; demo: boolean; token: string; setToken: (value: string) => void; control: ControlUI;
}) {
  const { settings, portfolio, graph, dashboard, health } = engine;
  const quota = quotaLabel(dashboard, demo);
  const feed = portfolio?.feed;
  const graphStats = settings?.graph;
  const busName = settings?.bus_backend === 'sqlite' ? 'SQLite' : 'Redpanda';
  const leverage = settings?.risk;
  const busStatus = !health ? missing : health.status === 'ready' ? '在线' : '降级';
  const brokerStatus = feed ? feed.connected ? '已连接' : '待连接' : missing;
  const tokenPlaceholder = demo ? '••••••••••••••••' : settings?.control_token_required ? '需要令牌' : undefined;

  return <section className="view" id="view-settings"><div className="settings-wrap">
    <ViewHeader title="设置与风控" className="settings-heading" />
    <DeepHint className="settings-group" text="Bearer 令牌仅保存在浏览器当前会话内存，刷新或关闭标签后需重新注入">
      <h2>鉴权与推理配额</h2>
      <SettingRow label={<label htmlFor="control-token">{demo ? '控制操作' : '组合读取与控制'} Bearer 令牌</label>}>
        <input id="control-token" className="token-input" type="password" value={token}
          placeholder={tokenPlaceholder} autoComplete="off" spellCheck={false}
          onChange={event => setToken(event.currentTarget.value)} />
      </SettingRow>
      <SettingRow label={demo ? 'Gemini 4 Hydrogen' : dashboard?.quota.model ?? 'Gemini 4 Hydrogen'}
        detail={quota.pct == null ? dashboard?.quota.configured === false ? '云端推理未启用' : missing : `剩余 ${percent(quota.pct)}`}>
        <span className="num setting-ink">{quota.usage}</span>
      </SettingRow>
    </DeepHint>

    <div className="settings-group">
      <h2>引擎流水线心跳</h2>
      <SettingRow label={<>{busName} · <code>trade.proposals</code></>}
        detail={demo ? '142 ms · 0 lag' : graph?.kpis.sync_latency_ms == null ? missing : `${number(graph.kpis.sync_latency_ms)} ms`}>
        <span className="num setting-status">{demo ? '在线' : busStatus}</span>
      </SettingRow>
      <SettingRow label="Kuzu 敞口图谱"
        detail={demo ? '412 nodes · 1,890 edges' : graphStats?.nodes == null ? missing : `${number(graphStats.nodes)} nodes · ${number(graphStats.edges)} edges`}>
        <span className="num setting-status">{demo || graphStats?.status === 'ready' ? '就绪' : graphStats ? '未启用' : missing}</span>
      </SettingRow>
      <SettingRow label="BrokerAdapter (Alpaca / Shadow)"
        detail={demo ? 'WebSocket · Extended Hours' : feed?.feed ? `${feed.feed.toUpperCase()} · ${clock(feed.last_message_at)} ET` : missing}>
        <span className="num setting-status">{demo ? '已连接' : brokerStatus}</span>
      </SettingRow>
    </div>

    <DeepHint className="settings-group" text="紧急熔断将向模拟执行引擎提交撤单、平仓并暂停开仓请求">
      <h2>弹性风控与熔断</h2>
      <SettingRow label="隔夜 / 日内杠杆上限">
        <span className="num setting-ink">{demo ? '2.0x / 4.0x' : leverage ?
          `${number(leverage.overnight_leverage, 1)}x / ${number(leverage.intraday_leverage, 1)}x` : missing}</span>
      </SettingRow>
      <SettingRow label="紧急熔断">
        <RiskControl action="flatten" control={control} description={demo
          ? '预览操作 · 撤单、平仓并暂停开仓'
          : '撤销所有模拟方案的在途委托，提交平仓请求并暂停开仓。'} />
      </SettingRow>
      {control.message && <p className="status-feedback" role="status">{control.message}</p>}
    </DeepHint>
  </div></section>;
}
