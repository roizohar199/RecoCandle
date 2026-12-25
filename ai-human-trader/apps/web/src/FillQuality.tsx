import { useEffect, useState } from 'react';
import { learningText, type Language } from './learningText';

export interface FillQualityDetail {
  decision_at?: string | null;
  decision_price?: number | null;
  submit_at?: string | null;
  submit_price?: number | null;
  fills: { price: number; time: string }[];
  decision_to_submit_ms?: number | null;
  submit_to_fill_callback_ms?: number | null;
  decision_to_submit_ticks?: number | null;
  submit_to_fill_ticks?: number | null;
  decision_to_fill_ticks?: number | null;
  vs_replay_fill_ticks?: number | null;
  net_usd?: number | null;
  replay_net_usd?: number | null;
  net_delta_usd?: number | null;
  fees_reported?: boolean;
}

interface Group {
  setup: string;
  symbol: string;
  account: string | null;
  fills: number;
  decision_samples: number;
  submit_samples: number;
  paired_closed: number;
  decision_ticks: number | null;
  submit_ticks: number | null;
  vs_replay_fill_ticks: number | null;
  actual_net_usd: number | null;
  replay_net_usd: number | null;
}

interface Report { groups: Group[]; round_turn_fee_usd: number }

function number(value?: number | null, precision = 2) {
  return value == null ? '—' : value.toFixed(precision);
}

function money(value?: number | null) {
  return value == null ? '—' : new Intl.NumberFormat('en-US', {
    style: 'currency', currency: 'USD', signDisplay: 'exceptZero',
  }).format(value);
}

export function FillQualitySummary({ language, revision }: { language: Language; revision: number }) {
  const { t, setup } = learningText(language);
  const [expanded, setExpanded] = useState(false);
  const [report, setReport] = useState<Report | null>(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    if (!expanded) return;
    const controller = new AbortController();
    fetch('/api/lean/fill-quality', { cache: 'no-store', signal: controller.signal })
      .then(response => {
        if (!response.ok) throw new Error('Fill quality unavailable');
        return response.json() as Promise<Report>;
      })
      .then(value => { setReport(value); setError(false); })
      .catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [expanded, revision]);
  return <details className="lean-setup" onToggle={event => setExpanded(event.currentTarget.open)}>
    <summary>{t('NinjaTrader fill quality by setup', 'איכות מילוי ב־NinjaTrader לפי סטאפ')}</summary>
    {error ? <p role="status">{t('The report could not be loaded.', 'לא ניתן לטעון את הדוח.')}</p>
      : !report ? <p>{t('Loading fill data…', 'טוען נתוני מילוי…')}</p>
      : !report.groups.length ? <p>{t('No confirmed NinjaTrader bot fills in the journal.',
        'אין ביומן מילויים מאומתים של הבוט דרך NinjaTrader.')}</p>
      : <>
        <p>{t('Positive ticks indicate adverse execution. Actual and Replay use the same fee for each trade. Default estimate per contract:',
          'ערך חיובי בטיקים מציין ביצוע לרעת העסקה. הנטו בפועל וב־Replay משתמש באותה עמלה לכל עסקה. ברירת המחדל לחוזה היא')}
          {' '}<bdi>{money(report.round_turn_fee_usd).replace(/^\+/, '')}</bdi></p>
        <div className="table-scroll"><table>
          <thead><tr>
            <th>{t('Setup', 'סטאפ')}</th><th>{t('Contract and account', 'חוזה וחשבון')}</th>
            <th>{t('Entries', 'כניסות')}</th><th>{t('Decision → fill, ticks', 'החלטה עד מילוי, טיקים')}</th>
            <th>{t('Submit → fill, ticks', 'שליחה עד מילוי, טיקים')}</th>
            <th>{t('Versus Replay, ticks', 'מול Replay, טיקים')}</th><th>{t('Closed pairs', 'זוגות סגורים')}</th>
            <th>{t('Actual net', 'נטו בפועל')}</th><th>{t('Replay net', 'נטו Replay')}</th>
          </tr></thead>
          <tbody>{report.groups.map(group => <tr key={JSON.stringify([group.setup, group.symbol, group.account])}>
            <td>{group.setup === 'formula26' ? '2.6' : setup(group.setup)}</td>
            <td><bdi>{group.symbol}{group.account ? ` · ${group.account}` : ''}</bdi></td><td>{group.fills}</td>
            <td><bdi>{number(group.decision_ticks)} · {group.decision_samples}/{group.fills}</bdi></td>
            <td><bdi>{number(group.submit_ticks)} · {group.submit_samples}/{group.fills}</bdi></td>
            <td><bdi>{number(group.vs_replay_fill_ticks)}</bdi></td><td>{group.paired_closed}</td>
            <td><bdi>{money(group.actual_net_usd)}</bdi></td><td><bdi>{money(group.replay_net_usd)}</bdi></td>
          </tr>)}</tbody>
        </table></div>
      </>}
  </details>;
}

export function FillQualityEntry({ quality, language }: { quality: FillQualityDetail; language: Language }) {
  const { t } = learningText(language);
  const time = new Intl.DateTimeFormat(language === 'he' ? 'he-IL' : 'en-US', {
    hour: '2-digit', minute: '2-digit', second: '2-digit', fractionalSecondDigits: 3, timeZone: 'Asia/Jerusalem',
  });
  return <details>
    <summary>{t('NinjaTrader fill quality', 'איכות מילוי ב־NinjaTrader')}</summary>
    <div>{t('Decision', 'החלטה')} · <bdi>{quality.decision_at ? time.format(new Date(quality.decision_at)) : '—'}
      {' · '}{number(quality.decision_price)}</bdi></div>
    <div>{t('Order submitted', 'שליחת פקודה')} · <bdi>{quality.submit_at ? time.format(new Date(quality.submit_at)) : '—'}
      {' · '}{number(quality.submit_price)}</bdi></div>
    <div>{t('Fills, NinjaTrader clock', 'מילויים, לפי השעון של NinjaTrader')}</div>
    <ul>{quality.fills.map((fill, index) => <li key={index}><bdi>{fill.time} · {number(fill.price)}</bdi></li>)}</ul>
    <div>{t('Decision to fill, ticks', 'החלטה עד מילוי, טיקים')} · <bdi>{number(quality.decision_to_fill_ticks)}</bdi>
      {' · '}{t('Submit to fill, ticks', 'שליחה עד מילוי, טיקים')} · <bdi>{number(quality.submit_to_fill_ticks)}</bdi></div>
    <div>{t('Decision to submit, ms', 'החלטה עד שליחה, מילישניות')} · <bdi>{number(quality.decision_to_submit_ms, 1)}</bdi>
      {' · '}{t('Submit to first fill notification, ms', 'שליחה עד הודעת מילוי ראשונה, מילישניות')}
      {' · '}<bdi>{number(quality.submit_to_fill_callback_ms, 1)}</bdi></div>
    <div>{quality.fees_reported ? t('Net with reported fees', 'נטו עם עמלה שדווחה') :
      t('Net with estimated fees', 'נטו עם עמלה משוערת')} · <bdi>{money(quality.net_usd)}</bdi>
      {' · Replay · '}<bdi>{money(quality.replay_net_usd)}</bdi></div>
  </details>;
}
