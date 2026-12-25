import { useEffect, useState } from 'react';
import { ArrowLeft, History } from 'lucide-react';
import { number, timestamp, usd, useTranslation } from './i18n';
import type { Stats, TradeDetail, TradeEvent } from './model';
import { api } from './store';

export function TradeReview({ refreshKey }: { refreshKey: string }) {
  const [trades, setTrades] = useState<TradeEvent[]>([]);
  const [stats, setStats] = useState<Stats | null>(null);
  const [detail, setDetail] = useState<TradeDetail | null>(null);
  const [error, setError] = useState('');
  const [segment, setSegment] = useState('side');
  const t = useTranslation();
  useEffect(() => {
    let active = true;
    Promise.all([api<TradeEvent[]>('/journal?kind=trade&limit=50'), api<Stats>('/analytics')])
      .then(([events, analytics]) => { if (active) { setTrades(events); setStats(analytics); } })
      .catch((failure: Error) => { if (active) setError(failure.message); });
    return () => { active = false; };
  }, [refreshKey]);
  async function select(id: string) {
    try { setDetail(await api<TradeDetail>('/trade/' + id)); }
    catch (failure) { setError((failure as Error).message); }
  }
  async function older() {
    try {
      const cursor = trades.at(-1)?.sequence;
      if (cursor) setTrades([...trades, ...await api<TradeEvent[]>('/journal?kind=trade&limit=50&before=' + cursor)]);
    } catch (failure) { setError((failure as Error).message); }
  }
  return <div className="review-page">
    <div className="section-heading"><div><h1>{t('Trade review', 'תחקור עסקאות')}</h1>
      <p>{t('Paper performance and archived decision evidence.', 'ביצועים מדומים וראיות מהחלטות שמורות.')}</p></div></div>
    {error && <div role="alert" className="notice error">{error}</div>}
    {detail ? <>
      <button className="btn secondary" onClick={() => setDetail(null)}><ArrowLeft size={16} />{t('All trades', 'כל העסקאות')}</button>
      <section className="panel form-panel">
        <h2>{detail.trade.instrument} {detail.trade.contract_expiry} · {detail.trade.side} · {usd(detail.trade.pnl)}</h2>
        <dl className="detail-data">
          <div><dt>{t('Entry', 'כניסה')}</dt><dd>{number(detail.trade.entry_price)} · {timestamp(detail.trade.entry_at)}</dd></div>
          <div><dt>{t('Exit', 'יציאה')}</dt><dd>{number(detail.trade.exit_price)} · {timestamp(detail.trade.exit_at)}</dd></div>
          <div><dt>{t('Exit reason', 'סיבת יציאה')}</dt><dd>{detail.trade.exit_reason}</dd></div>
          <div><dt>MAE / MFE</dt><dd>{number(detail.trade.mae_ticks)} / {number(detail.trade.mfe_ticks)}</dd></div>
          <div><dt>{t('Commission', 'עמלה')}</dt><dd>{usd(detail.trade.commissions)}</dd></div>
          <div><dt>{t('Model / prompt', 'מודל / פרומפט')}</dt><dd>{detail.trade.model} / {detail.trade.prompt}</dd></div>
        </dl>
        <p>{detail.decision?.proposal.decision_reason}</p>
        <details><summary>{t('Captured context (JSON)', 'הקשר שמור (JSON)')}</summary>
          <pre dir="ltr">{JSON.stringify(detail.decision?.input_context, null, 2)}</pre></details>
      </section>
      {([['Entry', 'כניסה', detail.trade.entry_images], ['Exit', 'יציאה', detail.trade.exit_images]] as const)
        .map(([en, he, names]) => <section className="panel form-panel" key={en}><h2>{t(en, he)}</h2>
          <div className="evidence-grid">{names.map((name) => <img key={name} src={'/api/evidence/' + name}
            alt={t('Archived chart', 'גרף שמור') + ' ' + name.split('-').at(-1)} />)}</div></section>)}
    </> : <>
      <section className="stats-strip panel">
        {[
          [t('Trades', 'עסקאות'), stats?.total_trades ?? '—'], [t('Net profit', 'רווח נקי'), usd(stats?.net_profit)],
          [t('Win rate', 'שיעור הצלחה'), stats?.win_rate != null ? (100 * stats.win_rate).toFixed(1) + '%' : '—'],
          [t('Profit factor', 'מקדם רווח'), number(stats?.profit_factor)],
          [t('Expectancy', 'תוחלת'), usd(stats?.expectancy)],
          [t('Max drawdown', 'נסיגה מרבית'), usd(stats?.maximum_drawdown)],
          ['Sharpe', number(stats?.sharpe)], ['Sortino', number(stats?.sortino)],
        ].map(([name, value]) => <div key={name}><span>{name}</span><strong>{value}</strong></div>)}
      </section>
      {stats && Object.keys(stats.segments).length > 0 && <section className="panel form-panel">
        <h2>{t('Performance by segment', 'ביצועים לפי פילוח')}</h2>
        <select aria-label={t('Segment', 'פילוח')} value={segment} onChange={(e) => setSegment(e.target.value)}>
          {Object.keys(stats.segments).map((key) => <option key={key}>{key}</option>)}
        </select>
        <div className="table-scroll"><table><thead><tr><th>{t('Group', 'קבוצה')}</th><th>{t('Trades', 'עסקאות')}</th>
          <th>{t('Net', 'נטו')}</th><th>{t('Average', 'ממוצע')}</th></tr></thead><tbody>
          {stats.segments[segment]?.map((row) => <tr key={row[segment]}><td>{row[segment]}</td>
            <td>{row.count}</td><td>{usd(Number(row.sum))}</td><td>{usd(Number(row.mean))}</td></tr>)}
        </tbody></table></div>
      </section>}
      <section className="panel form-panel"><h2>{t('Closed trades', 'עסקאות סגורות')}</h2>
        {trades.length === 0 ? <div className="inline-empty"><History size={24} />{t('No closed trades yet.', 'אין עדיין עסקאות סגורות.')}</div>
        : <div className="table-scroll"><table><thead><tr>
          {[t('Contract', 'חוזה'), t('Side', 'כיוון'), t('Entry / Exit', 'כניסה / יציאה'),
            t('Source', 'מקור'), t('Net P&L', 'רווח והפסד'), t('Evidence', 'ראיות')].map((label) => <th key={label}>{label}</th>)}
        </tr></thead><tbody>{trades.map(({ data: { trade, source } }) => <tr key={trade.id}>
          <td>{trade.instrument} {trade.contract_expiry}</td><td>{trade.side}</td>
          <td>{number(trade.entry_price)} / {number(trade.exit_price)}</td><td>{source}</td>
          <td className={trade.pnl < 0 ? 'negative' : 'positive'}>{usd(trade.pnl)}</td>
          <td><button className="btn secondary" onClick={() => void select(trade.id)}>{t('Open', 'פתיחה')}</button></td>
        </tr>)}</tbody></table></div>}
        {trades.length >= 50 && <button className="btn secondary" onClick={() => void older()}>{t('Load older', 'טעינת עסקאות נוספות')}</button>}
      </section>
      {stats?.history_limit_reached && <div className="notice">{t('Analytics cover the latest 10,000 trades.',
        'הניתוח מתייחס ל־10,000 העסקאות האחרונות.')}</div>}
    </>}
  </div>;
}
