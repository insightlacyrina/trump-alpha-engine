import { PulseChart } from '../charts';
import { Hero, SectionHead, SignalRow, Spark, StripBox, ViewHeader } from '../components/layout';
import { DeepHint, useHypertext, WikiLink } from '../interactive';
import { clock, missing, number, percent, quotaLabel, type Engine } from '../lib/data';
import { experimentId } from '../lib/entities';

function DemoSignals() {
  return <>
    <SignalRow stamp="21:42" detail={<><Spark points="2,18 16,15 30,16 44,9 58,7 70,3" /><span className="delta-pos">+5.1%</span></>}>
      <WikiLink id="P-204">关税备忘录 #204</WikiLink> 触发本土矿产替代逻辑，生成 <WikiLink id="FCX">FCX</WikiLink> 与 <WikiLink id="XOM">XOM</WikiLink> 多头提案，交由 <WikiLink id="SCHEME-A">方案 A-动量</WikiLink> 执行。
    </SignalRow>
    <SignalRow stamp="20:15" detail={<><Spark points="2,6 18,8 32,12 48,10 60,17 70,19" tone="mute" /><span className="delta-neg">-3.2%</span></>}>
      出口管制口径收紧，<WikiLink id="NVDA">NVDA</WikiLink> 短期波动率跃升；<WikiLink id="EXP-14">实验 v1.4</WikiLink> 建议通过空头对冲降低半导体净敞口。
    </SignalRow>
    <SignalRow stamp="18:04" detail={<><Spark points="2,16 18,14 34,11 50,12 62,6 70,5" tone="ink" /><span className="delta-pos">+2.9%</span></>}>
      国防预算增补案进入委员会审议，<WikiLink id="LMT">LMT</WikiLink> 证据链评分升至 <span className="num">0.81</span>，触发 <WikiLink id="SCHEME-A">方案 A-动量</WikiLink> 阶梯加仓。
    </SignalRow>
  </>;
}

function DemoReview() {
  return <>
    <p className="review-copy">今日盘中政策脉冲高度集中于贸易与能源两条主线。受 <WikiLink id="P-204">关税备忘录 #204</WikiLink> 驱动，资源品与本土油气表现显著跑赢纳指基准；<WikiLink id="SCHEME-A">方案 A-动量</WikiLink> 在盘中果断削减 <WikiLink id="NVDA">NVDA</WikiLink> 敞口，单日贡献 <WikiLink id="TERM-FX" term>纯投资 Alpha</WikiLink> <span className="num">+1.42%</span>。</p>
    <p className="review-note">离岸人民币今日小幅走强，使人民币口径净值折算承受约 <span className="num">-0.24%</span> 汇率拖累。</p>
  </>;
}

export function Pulse({ engine, demo }: { engine: Engine; demo: boolean }) {
  const { openEntity } = useHypertext();
  const { graph, dashboard, research } = engine;
  const center = graph?.center_event;
  const kpis = graph?.kpis;
  const quota = quotaLabel(dashboard, demo);
  const champion = research?.registry.champion?.version;
  const activeExperiment = demo ? 'EXP-14' : champion ? experimentId(champion) : null;
  const review = dashboard?.review;
  const recent = dashboard?.recent.slice(0, 5) ?? [];
  const signalLatency = demo ? '142 ms' : kpis?.sync_latency_ms == null ? missing : `${number(kpis.sync_latency_ms)} ms`;
  const conclusion = demo
    ? <>关税预期升温，工业金属与本土能源敞口已由 <WikiLink id="SCHEME-A">方案 A-动量</WikiLink> 上调至 +18.4%</>
    : center ? <WikiLink id={center.id}>{center.title}</WikiLink> : engine.loaded ? '暂无可展示的政策事件' : '正在同步政策脉冲';

  return <section className="view" id="view-pulse">
    <ViewHeader title="政策传导与信号中枢">
      <div className="sec-meta">{signalLatency} · 活跃提案 {demo ? 11 : number(kpis?.active_proposals_count)}</div>
    </ViewHeader>
    <Hero hint="实心建筑棱柱 = 多头提案（高度对应置信度与敞口）· 线框骨架 = 空头对冲 · 单击任意体块展开因果抽屉"
      conclusion={conclusion} kpis={[
        ['信号触发率', demo ? '22.4%' : percent(kpis?.trigger_rate_pct)],
        [demo ? '30 笔胜率' : '30 日胜率', demo ? '68.2%' : percent(kpis?.win_rate_30d_pct)],
      ]}>
      <PulseChart graph={demo ? undefined : graph} onOpen={openEntity} />
    </Hero>

    <div className="summary-strip">
      <StripBox label="主导政策"
        value={demo ? <WikiLink id="P-204">关税备忘录 #204</WikiLink> : center ? <WikiLink id={center.id}>{center.title}</WikiLink> : missing}
        detail={demo ? '4 行业 · 0.86' : center ? `${graph?.industries.length ?? 0} 行业 · ${number(center.confidence, 2)}` : missing} />
      <StripBox label="推理配额" value={percent(quota.pct)} detail={quota.usage} />
      <StripBox label="激活基线"
        value={activeExperiment ? <WikiLink id={activeExperiment}>实验 {demo ? 'v1.4' : champion}</WikiLink> : missing}
        detail={<><WikiLink id="TERM-BRIER" term>Brier</WikiLink> {demo ? '0.118' : number(research?.calibration?.brier_score, 3)}</>} />
    </div>

    <div className="asym-grid">
      <DeepHint text="下划线实体支持悬停预览、单击侧边展开及多级书脊堆叠">
        <SectionHead title="近期信号流" meta={demo ? 'LIVE' : `${recent.length} 条`} />
        {demo ? <DemoSignals /> : recent.length ? recent.map(event => <SignalRow key={event.id}
          stamp={clock(event.published_at)} detail={<span className="delta-pos">{event.priority}</span>}>
          <WikiLink id={event.id}>{event.title}</WikiLink>
          {event.strategy?.summary || event.verification?.summary ? ` · ${event.strategy?.summary ?? event.verification?.summary}` : ''}
        </SignalRow>) : <p className="empty-copy">暂无近期信号</p>}
      </DeepHint>
      <div>
        <SectionHead title="收盘复盘" meta={demo ? '2026-11-29' : review?.session} />
        {demo ? <DemoReview /> : review ? <>
          <p className="review-copy">{review.review.summary}</p>
          {[...review.review.corrections, ...review.review.unresolved].map((paragraph, index) =>
            <p className="review-note" key={index}>{paragraph}</p>)}
        </> : <p className="empty-copy">暂无收盘复盘</p>}
      </div>
    </div>
  </section>;
}
