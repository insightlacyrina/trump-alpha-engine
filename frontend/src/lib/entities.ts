import type { Entity } from '../interactive';
import type { Engine } from './data';
import { clock, number, percent, rate, statusLabel } from './data';

export const experimentId = (version: string) => `experiment:${version}`;
export const symbolId = (symbol: string) => `ticker:${symbol}`;
export const decisionId = (id: string) => `decision:${id}`;

export function engineEntities({ graph, dashboard, portfolio, research }: Engine) {
  const entities: Record<string, Entity> = {
    'TERM-FX': {
      title: '双币归因', type: '术语', breadcrumb: '组合与双币归因',
      description: '人民币估值由美元资产收益与人民币兑美元的折算共同决定。',
      metrics: [],
    },
    'TERM-BRIER': {
      title: 'Brier Score', type: '术语', breadcrumb: '证据链与实验室',
      description: '预测概率与二元结果之差的均方，分数越低表示概率预测越准确。',
      metrics: [],
    },
  };
  for (const event of dashboard?.recent ?? []) {
    entities[event.id] = {
      title: event.title, type: '政策', breadcrumb: '近期信号流',
      description: event.strategy?.summary ?? event.verification?.summary ?? event.title, sourceUrl: event.url,
      metrics: [{ label: '优先级', value: event.priority }, { label: '发布（ET）', value: clock(event.published_at) }],
    };
  }
  const policy = graph?.center_event;
  if (policy && graph) {
    entities[policy.id] = {
      title: policy.title, type: '政策', breadcrumb: '政策传导中枢', description: policy.summary,
      sourceUrl: policy.source_url ?? undefined,
      metrics: [{ label: '政策实施概率', value: rate(policy.confidence) }, { label: '行业', value: number(graph.industries.length) }],
      backlinks: graph.industries.map(item => item.id),
    };
    for (const industry of graph.industries) {
      entities[industry.id] = {
        title: industry.name, type: '行业', breadcrumb: '政策传导 / 行业敞口',
        description: industry.name,
        metrics: [{ label: 'Kuzu 权重', value: number(industry.weight, 2) }, {
          label: '敞口变化', value: percent(industry.exposure_delta_pct, 1, true),
        }],
        backlinks: [policy.id, ...graph.proposals.filter(p => p.industry_id === industry.id).map(p => p.id)],
      };
    }
    for (const proposal of graph.proposals) {
      entities[proposal.id] = {
        title: proposal.ticker, type: '提案', breadcrumb: '政策传导 / 模拟提案',
        description: proposal.direction === 'long' ? '多头提案' : '空头对冲',
        metrics: [{ label: '15 分钟涨跌', value: percent(proposal.delta_pct, 1, true) }, {
          label: '政策实施概率', value: rate(proposal.confidence),
        }],
        backlinks: [policy.id, proposal.industry_id],
      };
    }
  }
  for (const item of [...portfolio?.positions ?? [], ...portfolio?.orders ?? [], ...portfolio?.fills ?? []]) {
    entities[symbolId(item.symbol)] ??= {
      title: item.symbol, type: '标的', breadcrumb: '组合与双币归因',
      description: item.symbol,
      backlinks: graph?.proposals.filter(proposal => proposal.ticker === item.symbol).map(proposal => proposal.id),
    };
  }
  for (const item of portfolio?.decisions ?? []) {
    entities[symbolId(item.symbol)] ??= { title: item.symbol, type: '标的', breadcrumb: '模拟盘决策', description: item.symbol };
    entities[decisionId(item.id)] = {
      title: `${item.symbol} · ${statusLabel(item.action)}`, type: '模拟盘决策', breadcrumb: '因果证据链',
      description: item.decision_reason || item.detail || statusLabel(item.status),
      sourceUrl: item.source_urls?.[0],
      metrics: [{ label: '状态', value: statusLabel(item.status) }, { label: '置信度', value: rate(item.confidence) }],
      backlinks: [item.event_id, symbolId(item.symbol)],
    };
  }
  for (const item of research?.registry.candidates ?? []) {
    entities[experimentId(item.version)] = {
      title: item.version, type: '策略版本', breadcrumb: '证据链与实验室',
      description: statusLabel(item.stage),
    };
  }
  const champion = research?.registry.champion;
  if (champion) {
    entities[experimentId(champion.version)] = {
      title: champion.version, type: '策略版本', breadcrumb: '证据链与实验室', description: champion.description || '当前激活版本',
      backlinks: ['TERM-BRIER'],
    };
  }
  return entities;
}
