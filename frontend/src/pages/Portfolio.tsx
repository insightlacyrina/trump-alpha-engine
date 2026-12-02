import { useState, type ReactNode } from 'react';
import { PortfolioChart, type ChartScheme, type ChartUnit, type PortfolioChartSeries } from '../charts';
import { CornerTickButton } from '../components/CornerTickButton';
import { Hero, Spark, ViewHeader } from '../components/layout';
import { RiskControl, type ControlUI } from '../components/RiskControl';
import { DeepHint, SafeAreaSubmenu, useHypertext, WikiLink } from '../interactive';
import { clock, missing, money, number, rate, snapshotTime, statusLabel, type Engine } from '../lib/data';
import { decisionId, symbolId } from '../lib/entities';
import type { Fill, Order, PortfolioAccount, Position } from '../types/api';

const schemes: ChartScheme[] = ['A', 'B', 'C', 'SPY'];
const units: [ChartUnit, string][] = [['indexed', '指数化 (100)'], ['cny', '人民币'], ['usd', '美元']];
const books = { positions: '持仓', orders: '委托', fills: '成交' } as const;
type Book = keyof typeof books;
const demoSchemes = {
  A: { name: '动量', cny: 11642.8, usd: 1608.12, ret: 0.1643, usdRet: 0.1823 },
  B: { name: '事件中性', cny: 10924.1, usd: 1508.86, ret: 0.0924, usdRet: 0.1104 },
  C: { name: '高弹性', cny: 12310.55, usd: 1700.36, ret: 0.2311, usdRet: 0.2491 },
  SPY: { name: 'SPY', cny: 10680, usd: 1475.14, ret: 0.068, usdRet: 0.086 },
};

const demoPositions = [
  ['XOM', '埃克森美孚', '31.4%', '+4.62%', '2,15 16,12 30,13 44,6 62,3', 'accent'],
  ['FCX', '自由港铜业', '24.8%', '+5.10%', '2,16 18,14 34,9 48,7 62,2', 'ink'],
  ['LMT', '洛克希德马丁', '22.0%', '+2.91%', '2,12 18,11 34,10 50,7 62,5', 'ink'],
  ['NVDA', '空头对冲', '-11.5%', '+1.84%', '2,4 18,6 34,10 50,13 62,15', 'mute'],
] as const;

function demoConclusion(scheme: ChartScheme) {
  switch (scheme) {
    case 'A': return <>纯投资贡献 <span className="num">+18.23%</span>，抵消 <WikiLink id="TERM-FX" term>汇率拖累</WikiLink> <span className="num">-1.80%</span> 后领先 SPY 9.6 个百分点</>;
    case 'B': return <>事件中性对冲将最大回撤压至 <span className="num">-1.90%</span>，纯投资贡献 <span className="num">+11.04%</span>，波动仅为动量方案的一半</>;
    case 'C': return <>日内弹性杠杆放大政策脉冲收益，纯投资贡献 <span className="num">+24.91%</span>，但第 3 周曾录得 <span className="num">-6.4%</span> 显著回撤</>;
    case 'SPY': return <>被动持有标普 500 基准同期录得 <span className="num">+6.80%</span>，当前主力策略均已产生显著超额 Alpha</>;
  }
}

function LedgerTable({ labels, rows, empty, demo = false }: {
  labels: string[]; rows: { key: string; cells: ReactNode[] }[]; empty: string; demo?: boolean;
}) {
  return <div className="table-scroll"><table className="data-table">
    <thead><tr>{labels.map((label, i) => <th key={label} scope="col" className={i > (demo ? 1 : 0) ? 'r' : undefined}>{label}</th>)}</tr></thead>
    <tbody>{rows.length ? rows.map(({ key, cells }) => <tr key={key}>{cells.map((cell, i) =>
      <td key={i} className={i > (demo ? 1 : 0) ? 'r num' : undefined}>{cell}</td>)}</tr>)
      : <tr><td colSpan={labels.length} className="table-empty">{empty}</td></tr>}</tbody>
  </table></div>;
}

function DemoLedger({ book, canceled }: { book: Book; canceled: boolean }) {
  if (book === 'orders') {
    return <LedgerTable labels={['标的', '类型', '委托数量', '状态', '提交（ET）']} empty="暂无委托" rows={[
      { key: 'FCX', cells: [<WikiLink id="FCX">FCX</WikiLink>, '限价', '3', canceled ? '已撤单' : '在途', '21:42'] },
      { key: 'XOM', cells: [<WikiLink id="XOM">XOM</WikiLink>, '限价', '2', canceled ? '已撤单' : '在途', '21:43'] },
    ]} />;
  }
  if (book === 'fills') {
    return <LedgerTable labels={['标的', '数量', '价格', '成交（ET）']} empty="暂无成交" rows={[
      { key: 'LMT', cells: [<WikiLink id="LMT">LMT</WikiLink>, '2', '$504.53', '18:04'] },
      { key: 'NVDA', cells: [<WikiLink id="NVDA">NVDA</WikiLink>, '−1', '$172.12', '20:15'] },
    ]} />;
  }
  return <LedgerTable labels={['标的', '触发政策', '仓位', '未实现损益', '30D', '实验']}
    empty="暂无持仓" demo rows={demoPositions.map(([symbol, name, weight, pnl, spark, tone]) => ({
      key: symbol, cells: [
        <WikiLink id={symbol}>{symbol} · {name}</WikiLink>,
        symbol === 'XOM' || symbol === 'FCX' ? <WikiLink id="P-204">关税备忘录 #204</WikiLink> :
          symbol === 'LMT' ? '国防预算增补案' : '出口管制收紧',
        weight, pnl, <Spark points={spark} tone={tone} width={64} />, <WikiLink id="EXP-14">v1.4</WikiLink>,
      ],
    }))} />;
}

function LiveLedger({ book, positions, orders, fills, engine }: {
  book: Book; positions: Position[]; orders: Order[]; fills: Fill[]; engine: Engine;
}) {
  const { openEntity } = useHypertext();
  function symbol(ticker: string, accountId: string) {
    const decisions = engine.portfolio?.decisions.filter(item => item.symbol === ticker && item.account_id === accountId).slice(0, 3) ?? [];
    if (!decisions.length) return <WikiLink id={symbolId(ticker)}>{ticker}</WikiLink>;
    return <span className="ledger-symbol">
      <WikiLink id={symbolId(ticker)}>{ticker}</WikiLink>
      <SafeAreaSubmenu triggerLabel={`${ticker} 相关决策`} triggerContent="⋯">
        {decisions.map(item => <CornerTickButton role="menuitem" key={item.id}
          onClick={() => openEntity(decisionId(item.id))}>{statusLabel(item.action)} · {clock(item.decided_at)}</CornerTickButton>)}
      </SafeAreaSubmenu>
    </span>;
  }
  if (book === 'orders') return <LedgerTable labels={['标的', '状态', '类型', '委托数量', '已成交', '限价', '提交（ET）']}
    empty="当前方案暂无委托" rows={orders.map(item => ({ key: item.order_id, cells: [
      symbol(item.symbol, item.account_id), statusLabel(item.status), statusLabel(item.order_type),
      number(item.quantity, 4), number(item.filled_quantity, 4), money(item.limit_price, 'USD'), clock(item.submitted_at),
    ] }))} />;
  if (book === 'fills') return <LedgerTable labels={['标的', '数量', '成交价', '佣金', '已实现损益', '成交（ET）']}
    empty="当前方案暂无成交" rows={fills.map(item => ({ key: item.fill_id, cells: [
      symbol(item.symbol, item.account_id), number(item.quantity, 4), money(item.price, 'USD'),
      money(item.commission, 'USD'), money(item.realized_pnl_usd, 'USD'), clock(item.at),
    ] }))} />;
  return <LedgerTable labels={['标的', '数量', '平均成本', '已实现损益', '行业']} empty="当前方案暂无持仓"
    rows={positions.map(item => ({ key: item.symbol, cells: [
      symbol(item.symbol, item.account_id), number(item.quantity, 4), money(item.average_cost, 'USD'),
      money(item.realized_pnl, 'USD'), item.sector || missing,
    ] }))} />;
}

export function Portfolio({ engine, demo, control }: { engine: Engine; demo: boolean; control: ControlUI }) {
  const [scheme, setScheme] = useState<ChartScheme>('A');
  const [selection, setSelection] = useState('');
  const [unit, setUnit] = useState<ChartUnit>('indexed');
  const [book, setBook] = useState<Book>('positions');
  const portfolio = engine.portfolio;
  const available = portfolio?.accounts ?? [];
  const isActive = (account: PortfolioAccount) => account.active ?? account.version === portfolio?.version;
  const active = available.filter(isActive);
  const accounts = Object.fromEntries(active.map(account => [account.code, account])) as Record<string, PortfolioAccount | undefined>;
  const account = available.find(entry => entry.account_id === selection)
    ?? accounts[scheme === 'SPY' ? 'D' : scheme] ?? active[0] ?? available[0];
  const selectedScheme = schemes.find(key => accounts[key === 'SPY' ? 'D' : key]?.account_id === account?.account_id);
  const chartKey = demo ? scheme : selectedScheme ?? account?.account_id ?? scheme;
  const positions = portfolio?.positions.filter(item => item.account_id === account?.account_id) ?? [];
  const orders = portfolio?.orders.filter(item => item.account_id === account?.account_id) ?? [];
  const fills = portfolio?.fills.filter(item => item.account_id === account?.account_id) ?? [];
  const allWorking = portfolio?.orders.filter(item => ['pending', 'partially_filled'].includes(item.status)).length ?? 0;
  const chartSeries: PortfolioChartSeries | null = account ? {
    accounts: Object.fromEntries([...schemes.flatMap(key => {
      const entry = accounts[key === 'SPY' ? 'D' : key];
      if (!entry || (key === 'SPY' && !entry.fills)) return [];
      const points = key === 'SPY' && entry.benchmark_invested_at
        ? entry.curve.filter(point => Date.parse(point.at) >= Date.parse(entry.benchmark_invested_at!)) : entry.curve;
      return [[key, { points }]];
    }), ...(selectedScheme ? [] : [[chartKey, { points: account.curve, name: `方案 ${account.code}` }]])]), unit,
  } : null;
  const counts = demo ? { positions: 4, orders: 2, fills: 28 } :
    { positions: positions.length, orders: orders.length, fills: account?.fills ?? fills.length };
  const demoValues = demoSchemes[scheme];
  const usdRet = account?.as_of && Number(account.initial_usd) > 0 ? Number(account.nav_usd) / Number(account.initial_usd) - 1 : null;
  const delta = usdRet != null && account?.return_cny != null ? Number(account.return_cny) - usdRet : null;
  const conclusion = demo ? demoConclusion(scheme) : account?.code === 'D' && !account.fills ? '等待 SPY 基准成交'
    : !account?.as_of ? '等待模拟盘估值' : usdRet != null ?
    <>纯投资贡献 <span className="num">{rate(usdRet, 2, true)}</span>，<WikiLink id="TERM-FX" term>汇率及折算贡献</WikiLink> <span className="num">{rate(delta, 2, true)}</span></>
    : '等待双币归因数据';
  const paused = control.controls?.paused === true;
  const pauseCaption = !control.controls ? '未启用' : control.controls.flatten ? '平仓中'
    : control.controls.cancel ? '撤单中' : paused ? '已暂停' : '运行中';
  const { status, asOf } = engine.portfolioSync;
  const syncNotice = {
    loading: '正在连接模拟盘。', ready: '', disabled: '模拟盘未启用。',
    unauthorized: '无法读取组合。请在「设置与风控」检查 Bearer 令牌。',
    error: asOf ? `组合连接中断 · 显示 ${snapshotTime(asOf)} ET 的最后快照。` : '暂时无法读取组合数据。',
    stale: asOf ? `组合数据滞后 · 执行引擎最后更新于 ${snapshotTime(asOf)} ET。` : '模拟盘正在等待首次更新。',
  }[status];

  return <section className="view" id="view-portfolio">
    <ViewHeader title="资产组合与双币归因">
      <DeepHint className="risk-zone" hintClassName="risk-hint" text="撤单和平仓影响所有模拟方案，执行前需再次确认">
        <CornerTickButton className="toggle-pill" active={paused} disabled={!control.controls || control.pending || control.controls.flatten}
          onClick={() => void control.run(paused ? 'resume' : 'pause')}>
          <span className="status-dot" data-paused={paused} data-offline={!control.controls} aria-hidden="true" />
          自动开仓：{pauseCaption}
        </CornerTickButton>
        <RiskControl action="cancel" control={control} description={demo ? '当前持仓 4 笔 · 在途挂单 2 笔'
          : `全部方案 · 当前持仓 ${portfolio?.positions.length ?? 0} 笔 · 最近在途挂单 ${allWorking} 笔 · 撤单后暂停开仓`} />
      </DeepHint>
    </ViewHeader>
    {control.message && <p className="status-feedback" role="status">{control.message}</p>}
    {!demo && syncNotice && <p className="status-feedback" role="status">{syncNotice}</p>}
    <div className="control-bar">
      <div className="segmented" role="group" aria-label="模拟方案直选">
        {schemes.map(key => <CornerTickButton key={key} className="seg-btn" active={(demo ? scheme : selectedScheme) === key}
          disabled={!demo && !accounts[key === 'SPY' ? 'D' : key]} onClick={() => { setScheme(key); setSelection(''); }}>
          {key === 'SPY' ? '基准 · SPY' : `方案 ${key}${demo ? ' · ' + demoSchemes[key].name : accounts[key]?.label ? ' · ' + accounts[key]?.label : ''}`}
        </CornerTickButton>)}
        {!demo && available.length > 0 && <select aria-label="选择模拟账户" className="portfolio-account-select"
          value={account?.account_id} onChange={event => setSelection(event.currentTarget.value)}>
          {available.map(entry => <option key={entry.account_id} value={entry.account_id}>
            {entry.code} · {entry.label}{isActive(entry) ? '' : ` · ${entry.account_version ?? entry.version}`}
          </option>)}
        </select>}
      </div>
      <div className="segmented" role="group" aria-label="归因口径">
        {units.map(([key, label]) => <CornerTickButton key={key} className="seg-btn" active={unit === key} onClick={() => setUnit(key)}>{label}</CornerTickButton>)}
      </div>
    </div>
    <Hero hint="半透明水平面为零轴基准面。实心柱代表投资贡献，线框柱代表汇率贡献；下沉柱及朱红刻线代表负值。"
      conclusion={conclusion} kpis={[
        [unit === 'usd' ? '美元净资产' : '人民币净资产',
          unit === 'usd' ? money(demo ? demoValues.usd : account?.nav_usd, 'USD') : money(demo ? demoValues.cny : account?.nav_cny, 'CNY')],
        ['累计回报', rate(unit === 'usd' ? demo ? demoValues.usdRet : usdRet : demo ? demoValues.ret : account?.return_cny, 2, true)],
      ]}>
      <PortfolioChart key={demo ? 'demo' : 'live'} scheme={chartKey} series={demo ? undefined : chartSeries} unit={unit} />
    </Hero>
    <div className="sec-head">
      <div className="segmented" role="group" aria-label="账本切换">
        {(Object.entries(books) as [Book, string][]).map(([key, value]) => <CornerTickButton key={key}
          className="seg-btn" active={book === key} onClick={() => setBook(key)}>{value} ({counts[key]})</CornerTickButton>)}
      </div>
      <span className="sec-meta num portfolio-net">{money(demo ? demoValues.usd : account?.nav_usd, 'USD')} USD</span>
    </div>
    {demo ? <DemoLedger book={book} canceled={control.controls?.cancel ?? false} />
      : <LiveLedger book={book} positions={positions} orders={orders} fills={fills} engine={engine} />}
  </section>;
}
