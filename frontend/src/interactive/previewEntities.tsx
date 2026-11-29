import { WikiLink } from './Hypertext';
import type { EntityMap } from './Hypertext';

const experiments: Record<string, EntityMap[string]> = {};
for (const [id, version, rate] of [
  ['EXP-11', 'v1.1', '54.1%'],
  ['EXP-12', 'v1.2', '59.8%'],
  ['EXP-13', 'v1.3', '63.5%'],
]) {
  experiments[id] = {
    title: `实验 ${version}`,
    type: 'experiment',
    breadcrumb: `实验室 / 谱系 / ${version}`,
    description: `实验 ${version} 的胜率记录。`,
    metrics: [{ label: '胜率', value: rate }],
    backlinks: ['EXP-14'],
  };
}

export const previewEntities: EntityMap = {
  ...experiments,
  'P-204': {
    title: '关税备忘录 #204',
    type: 'policy',
    breadcrumb: '政策传导 / 贸易 / P-204',
    description: '针对工业金属与特定半导体环节的关税评估备忘录，Kuzu 识别 4 条高权重行业传导路径。',
    metrics: [
      { label: '置信度', value: '0.86' },
      { label: '关联标的', value: '5' },
      { label: '净敞口', value: '+18.4%' },
    ],
    body: (
      <>
        <p>经本地 FinBERT 与 Gemini 4 Hydrogen 分层研判后，直接生成 <WikiLink id="XOM">XOM</WikiLink> 与 <WikiLink id="FCX">FCX</WikiLink> 多头提案，并对 <WikiLink id="NVDA">NVDA</WikiLink> 触发空头对冲。</p>
        <p>由 <WikiLink id="SCHEME-A">方案 A-动量</WikiLink> 承接，模型基线 <WikiLink id="EXP-14">实验 v1.4</WikiLink>。</p>
      </>
    ),
    backlinks: ['XOM', 'FCX', 'NVDA', 'SCHEME-A'],
  },
  'NVDA': {
    title: 'NVDA · 英伟达',
    type: 'ticker',
    breadcrumb: '组合 / 对冲 / NVDA',
    description: '当前持有 -11.5% 战术空头对冲头寸，缓冲出口管制波动。',
    metrics: [
      { label: '仓位', value: '-11.5%' },
      { label: '对冲收益', value: '+1.84%' },
      { label: '30D 波动', value: '38.2%' },
    ],
    body: (
      <>
        <p>由 <WikiLink id="P-204">关税备忘录 #204</WikiLink> 与 <WikiLink id="EXP-14">实验 v1.4</WikiLink> 高波动过滤触发，归属 <WikiLink id="SCHEME-A">方案 A-动量</WikiLink>。</p>
      </>
    ),
    backlinks: ['P-204', 'SCHEME-A', 'EXP-14'],
  },
  'XOM': {
    title: 'XOM · 埃克森美孚',
    type: 'ticker',
    breadcrumb: '组合 / 持仓 / XOM',
    description: '本土能源核心多头持仓，占组合净值 31.4%。',
    metrics: [
      { label: '仓位', value: '31.4%' },
      { label: '收益', value: '+4.62%' },
      { label: 'Kuzu 权重', value: '0.88' },
    ],
    body: (
      <>
        <p>受 <WikiLink id="P-204">关税备忘录 #204</WikiLink> 驱动，由 <WikiLink id="SCHEME-A">方案 A-动量</WikiLink> 分两笔建仓。</p>
      </>
    ),
    backlinks: ['P-204', 'SCHEME-A', 'EXP-14'],
  },
  'FCX': {
    title: 'FCX · 自由港铜业',
    type: 'ticker',
    breadcrumb: '组合 / 持仓 / FCX',
    description: '工业金属主题多头，收益 +5.10%。',
    metrics: [
      { label: '仓位', value: '24.8%' },
      { label: '收益', value: '+5.10%' },
      { label: '来源', value: 'P-204' },
    ],
    body: (
      <>
        <p>由 <WikiLink id="P-204">关税备忘录 #204</WikiLink> 驱动，归属 <WikiLink id="SCHEME-A">方案 A-动量</WikiLink>。</p>
      </>
    ),
    backlinks: ['P-204', 'SCHEME-A'],
  },
  'LMT': {
    title: 'LMT · 洛克希德马丁',
    type: 'ticker',
    breadcrumb: '组合 / 持仓 / LMT',
    description: '国防预算主题多头，仓位 22.0%。',
    metrics: [
      { label: '仓位', value: '22.0%' },
      { label: '收益', value: '+2.91%' },
      { label: '评分', value: '0.81' },
    ],
    body: (
      <>
        <p>遵循 <WikiLink id="EXP-14">实验 v1.4</WikiLink> 阶梯建仓规则。</p>
      </>
    ),
    backlinks: ['SCHEME-A', 'EXP-14'],
  },
  'SCHEME-A': {
    title: '方案 A · 动量增强',
    type: 'scheme',
    breadcrumb: '组合 / 方案 / A',
    description: '隔夜 2.0x / 日内 4.0x 弹性风控主力方案，当前净值 ¥11,642.80。',
    metrics: [
      { label: '总回报', value: '+16.43%' },
      { label: '纯 Alpha', value: '+18.23%' },
      { label: '最大回撤', value: '-4.10%' },
    ],
    body: (
      <>
        <p>持仓集中于 <WikiLink id="XOM">XOM</WikiLink>、<WikiLink id="FCX">FCX</WikiLink> 与 <WikiLink id="LMT">LMT</WikiLink>，并以 <WikiLink id="NVDA">NVDA</WikiLink> 对冲，由 <WikiLink id="EXP-14">实验 v1.4</WikiLink> 驱动。</p>
      </>
    ),
    backlinks: ['P-204', 'XOM', 'NVDA', 'EXP-14'],
  },
  'EXP-14': {
    title: '实验 v1.4 · 校准优化',
    type: 'experiment',
    breadcrumb: '实验室 / 谱系 / v1.4',
    description: '高波动过滤 + 温度缩放校准，Brier 降至 0.118。',
    metrics: [
      { label: 'Brier', value: '0.118' },
      { label: '胜率', value: '68.2%' },
      { label: '样本', value: '184' },
    ],
    body: (
      <>
        <p>已绑定 <WikiLink id="SCHEME-A">方案 A-动量</WikiLink>；在 <WikiLink id="P-204">关税备忘录 #204</WikiLink> 等高置信事件中误差仅 1.9%。</p>
      </>
    ),
    backlinks: ['SCHEME-A', 'P-204', 'NVDA'],
  },
  'TERM-BRIER': {
    title: 'Brier Score',
    type: 'glossary',
    breadcrumb: '术语 / Brier Score',
    description: '预测概率与真实结果的均方误差，越近 0 越精准。',
    metrics: [
      { label: '理想值', value: '0.000' },
      { label: 'v1.4', value: '0.118' },
      { label: '随机', value: '0.250' },
    ],
    body: (
      <>
        <p>衡量概率校准可靠度，抑制过度自信下注。</p>
      </>
    ),
    backlinks: ['EXP-14'],
  },
  'TERM-FX': {
    title: '双币汇率归因',
    type: 'glossary',
    breadcrumb: '术语 / FX 归因',
    description: '将人民币起始资金盈亏拆解为纯投资损益与 CNY/USD 汇率损益。',
    metrics: [
      { label: '投资', value: '+18.23%' },
      { label: '汇率', value: '-1.80%' },
      { label: '合计', value: '+16.43%' },
    ],
    body: (
      <>
        <p>防止将美元波动误判为策略 Alpha。</p>
      </>
    ),
    backlinks: ['SCHEME-A'],
  },

  'IND-METAL': {
    title: '工业金属',
    type: 'industry',
    breadcrumb: '政策传导 / 行业敞口 / 工业金属',
    description: '关税备忘录 #204 触发本土矿产替代逻辑。',
    metrics: [{ label: '敞口变化', value: '+18.4%' }],
    backlinks: ['P-204', 'FCX'],
  },
  'IND-ENERGY': {
    title: '本土能源',
    type: 'industry',
    breadcrumb: '政策传导 / 行业敞口 / 本土能源',
    description: '本土能源是关税备忘录 #204 的关联行业。',
    backlinks: ['P-204', 'XOM'],
  },
  'IND-SEMI': {
    title: '半导体供应链',
    type: 'industry',
    breadcrumb: '政策传导 / 行业敞口 / 半导体供应链',
    description: '关注出口管制对半导体供应链的影响。',
    backlinks: ['P-204', 'NVDA'],
  },
  'IND-RETAIL': {
    title: '跨境零售',
    type: 'industry',
    breadcrumb: '政策传导 / 行业敞口 / 跨境零售',
    description: '跨境零售是政策传导星轨中的对冲方向。',
    backlinks: ['P-204', 'AMZN'],
  },
  AMZN: {
    title: 'AMZN · 亚马逊',
    type: 'ticker',
    breadcrumb: '政策传导 / 对冲 / AMZN',
    description: '在政策传导星轨中标记为空头对冲。',
    metrics: [{ label: '星轨读数', value: '−1.4%' }],
    backlinks: ['P-204', 'IND-RETAIL'],
  },
};
