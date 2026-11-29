import { LabChart, type LabChartSeries } from '../charts';
import { Hero, SectionHead, SignalRow, ViewHeader } from '../components/layout';
import { useHypertext, WikiLink } from '../interactive';
import { clock, missing, number, rate, statusLabel, type Engine } from '../lib/data';
import { decisionId, experimentId, symbolId } from '../lib/entities';

const demoVersions = [
  { version: 'v1.4', brier: '0.118', winRate: '68.2%', stage: '激活' },
  { version: 'v1.3', brier: '0.139', winRate: '63.5%', stage: '对照' },
  { version: 'v1.2', brier: '0.155', winRate: '59.8%', stage: '归档' },
];

function DemoEvidence() {
  return <>
    <SignalRow stamp="#E-902" detail={<span className="delta-pos">命中</span>}>
      <WikiLink id="P-204">关税备忘录 #204</WikiLink> → Kuzu 权重 <span className="num">0.88</span> → 做多 <WikiLink id="XOM">XOM</WikiLink> 与 <WikiLink id="FCX">FCX</WikiLink>，5 日超额 <span className="num">+4.8%</span>。
    </SignalRow>
    <SignalRow stamp="#E-897" detail={<span className="delta-pos">命中</span>}>
      半导体出口口径微调 → FinBERT <span className="num">-0.72</span> → 对 <WikiLink id="NVDA">NVDA</WikiLink> 发起空头对冲，回撤收窄 <span className="num">1.8%</span>。
    </SignalRow>
  </>;
}

export function Lab({ engine, demo }: { engine: Engine; demo: boolean }) {
  const { openEntity } = useHypertext();
  const research = engine.research;
  const calibration = research?.calibration;
  const champion = research?.registry.champion?.version;
  const versions = research?.registry.candidates ?? [];
  const decisions = engine.portfolio?.decisions ?? [];
  const experiments = versions.map(item => ({
    id: experimentId(item.version), label: item.version,
    winRate: calibration?.model_version === item.version && calibration.mature ? calibration.positives / calibration.mature : null,
  }));
  const chartSeries: LabChartSeries | null = calibration || experiments.length
    ? { experiments, calibration: calibration?.bins }
    : null;

  return <section className="view" id="view-lab">
    <ViewHeader title="证据链与量化实验室">
      <div className="sec-meta">{demo ? <WikiLink id="EXP-14">实验 v1.4</WikiLink>
        : champion && <WikiLink id={experimentId(champion)}>实验 {champion}</WikiLink>}
        {demo || champion ? ' · ' : ''}样本 <span className="num">{demo ? 184 : number(calibration?.mature)}</span></div>
    </ViewHeader>
    <Hero hint="左侧 3D 台阶呈现可用的版本验证结果；右侧 3D 校准方柱锚定理想对角平面，偏离越少说明预测概率越可信"
      conclusion={demo ? <><WikiLink id="EXP-14">实验 v1.4</WikiLink> 在高置信区间消除过拟合，Brier Score 较 v1.2 降低 24%</>
        : calibration ? <>样本校准 · <WikiLink id="TERM-BRIER" term>Brier Score</WikiLink> {number(calibration.brier_score, 3)}</>
          : '等待前向校准结果'}
      kpis={[
        ['Brier Score', demo ? '0.118' : number(calibration?.brier_score, 3)],
        ['验证样本', demo ? '184' : number(calibration?.mature)],
      ]}>
      <LabChart series={demo ? undefined : chartSeries} onOpen={openEntity} />
    </Hero>
    <div className="asym-grid">
      <div>
        <SectionHead title="因果证据链" meta={demo ? '2 / 184' : `${decisions.length} 条`} />
        {demo ? <DemoEvidence /> : decisions.length ? decisions.slice(0, 8).map(item =>
          <SignalRow key={item.id} stamp={clock(item.decided_at)} detail={<span className="delta-pos">{statusLabel(item.status)}</span>}>
            <WikiLink id={decisionId(item.id)}>{statusLabel(item.action)}</WikiLink>{' '}
            <WikiLink id={symbolId(item.symbol)}>{item.symbol}</WikiLink>
            {' · '}{item.decision_reason || item.detail || rate(item.confidence)}
          </SignalRow>) : <p className="empty-copy">暂无模拟盘决策记录</p>}
      </div>
      <div>
        <SectionHead title="策略版本" meta={demo ? 'v1.4 ACTIVE' : champion && `${champion} ACTIVE`} />
        <div className="table-scroll"><table className="data-table">
          <thead><tr><th scope="col">版本</th><th scope="col" className="r">Brier</th><th scope="col" className="r">{demo ? '胜率' : '阳性率'}</th><th scope="col" className="r">状态</th></tr></thead>
          <tbody>
            {demo ? demoVersions.map(item => <tr key={item.version}>
              <td>{item.version === 'v1.4' ? <WikiLink id="EXP-14">{item.version}</WikiLink> : item.version}</td>
              <td className="r num">{item.brier}</td><td className="r num">{item.winRate}</td><td className="r">{item.stage}</td>
            </tr>) : versions.length ? [...versions].reverse().map(item => <tr key={item.version}>
              <td><WikiLink id={experimentId(item.version)}>{item.version}</WikiLink></td>
              <td className="r num">{calibration?.model_version === item.version ? number(calibration.brier_score, 3) : missing}</td>
              <td className="r num">{rate(experiments.find(entry => entry.id === experimentId(item.version))?.winRate)}</td>
              <td className="r">{item.version === champion ? '激活' : statusLabel(item.stage)}</td>
            </tr>) : <tr><td colSpan={4} className="table-empty">暂无注册策略</td></tr>}
          </tbody>
        </table></div>
      </div>
    </div>
  </section>;
}
