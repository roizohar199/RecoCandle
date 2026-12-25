import { useEffect, useRef, useState } from 'react';
import type { FormEvent, ReactNode } from 'react';
import {
  Activity, ArrowDownToLine, AudioLines, CandlestickChart, ChartNoAxesCombined, CircleStop,
  Clock3, Cpu, Crosshair, FileUp, History, Layers, LockKeyhole, LogOut, Pause, Play, Radio,
  RotateCcw, ScanLine, Settings2, Shield, Siren, Square, Terminal, X,
} from 'lucide-react';
import { Chart, ChartAttribution } from './Chart';
import { Configuration } from './Configuration';
import { TradeReview } from './TradeReview';
import { number, readable, timestamp, usd, useTranslation } from './i18n';
import type { Frame, Snapshot, Stats } from './model';
import { api, connect, json, useDesk } from './store';

type Tab = 'desk' | 'review' | 'settings';
type Speed = '1x' | '2x' | '5x' | '10x' | 'max';

function Brand() {
  return <div className="brand"><span className="brand-icon"><CandlestickChart size={22} strokeWidth={2.2} /></span>
    <div><strong>AI HUMAN TRADER</strong><span>NASDAQ FUTURES WORKSTATION</span></div></div>;
}

function Login() {
  const [token, setToken] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const t = useTranslation();
  async function authenticate(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    try {
      await api('/session', json('POST', { token }));
      const snapshot = await api<Snapshot>('/state');
      useDesk.setState({ snapshot, auth: 'signed-in' });
    } catch (failure) { setError((failure as Error).message); }
    finally { setBusy(false); }
  }
  return <div className="login-page"><Brand />
    <form className="panel login-panel" onSubmit={authenticate}>
      <div className="login-symbol"><LockKeyhole size={24} /></div>
      <h1>{t('Unlock workstation', 'פתיחת סביבת העבודה')}</h1>
      <p>{t('Use the local access token generated during installation.', 'הזינו את אסימון הגישה המקומי שנוצר בהתקנה.')}</p>
      <label>{t('Access token', 'אסימון גישה')}<input type="password" value={token} onChange={(e) => setToken(e.target.value)}
        required autoComplete="current-password" dir="ltr" /></label>
      {error && <div role="alert" className="negative">{error}</div>}
      <button className="btn primary" disabled={busy}>{t('Open workstation', 'כניסה לסביבת העבודה')}</button>
    </form>
  </div>;
}

function PanelTitle({ icon, title, aside }: { icon: ReactNode; title: string; aside?: ReactNode }) {
  return <div className="panel-heading"><h2>{icon}{title}</h2>{aside}</div>;
}

function Stat({ label, value, sub, tone }: { label: string; value: ReactNode; sub?: ReactNode; tone?: string }) {
  return <div className="stat"><span>{label}</span><strong className={tone} dir="ltr">{value}</strong>{sub && <small>{sub}</small>}</div>;
}

function ReplayDialog({ onClose, done }: { onClose: () => void; done: (next: Snapshot) => void }) {
  const [speed, setSpeed] = useState<Speed>('max');
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    return () => element?.close();
  }, []);
  const [file, setFile] = useState<File | null>(null);
  const [analyze, setAnalyze] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const t = useTranslation();
  async function start(demo: boolean) {
    if (!demo && !file) return;
    setBusy(true);
    try {
      const path = demo ? '/replay/demo?speed=' + speed : '/replay/csv?speed=' + speed + '&analyze=' + analyze;
      done(await api<Snapshot>(path, { method: 'POST', body: demo ? undefined : file }));
    } catch (failure) { setError((failure as Error).message); }
    finally { setBusy(false); }
  }
  return <dialog ref={dialog} className="replay-dialog" aria-labelledby="replay-title"
    onCancel={(event) => { event.preventDefault(); onClose(); }}>
    <div className="panel-heading"><h2 id="replay-title"><History size={18} />{t('Start market replay', 'הפעלת Market Replay')}</h2>
      <button className="icon-btn" onClick={onClose} aria-label={t('Close', 'סגירה')}><X size={18} /></button></div>
    <div className="dialog-body">
      <label>{t('Playback speed', 'מהירות ניגון')}<select value={speed} onChange={(e) => setSpeed(e.target.value as Speed)}>
        <option>1x</option><option>2x</option><option>5x</option><option>10x</option><option value="max">{t('Maximum', 'מקסימלית')}</option>
      </select></label>
      <label className="upload"><FileUp size={20} /><span>{t('Authorized historical tick CSV', 'קובץ CSV מורשה של טיקים היסטוריים')}</span>
        <input aria-label={t('Tick CSV', 'קובץ טיקים')} type="file" accept=".csv,text/csv" onChange={(e) => setFile(e.target.files?.[0] ?? null)} /></label>
      <label className="check-label"><input type="checkbox" checked={analyze} onChange={(e) => setAnalyze(e.target.checked)} />
        {t('Run OpenAI analysis on the uploaded data', 'הפעלת ניתוח OpenAI על הנתונים שהועלו')}</label>
      {error && <span className="negative" role="alert">{error}</span>}
      <div className="dialog-actions">
        <button className="btn secondary" disabled={busy} onClick={() => void start(true)}>
          <Play size={15} />{t('Synthetic preview', 'תצוגת נתונים סינתטיים')}</button>
        <button className="btn primary" disabled={busy || !file} onClick={() => void start(false)}>
          <History size={15} />{t('Play CSV', 'ניגון CSV')}</button>
      </div>
    </div>
  </dialog>;
}

function Workstation({ snapshot, openReplay }: { snapshot: Snapshot; openReplay: () => void }) {
  const t = useTranslation();
  const config = snapshot.configuration;
  const [frame, setFrame] = useState<Frame>('1m');
  const [grid, setGrid] = useState(false);
  const [showVwap, setVwap] = useState(true);
  const [showLevels, setLevels] = useState(false);
  const [pending, setPending] = useState('');
  const [message, setMessage] = useState('');
  const [stats, setStats] = useState<Stats | null>(null);
  const chartFrame = config.timeframes.includes(frame) ? frame : config.timeframes[0];
  const tradeEvent = snapshot.journal.findLast((event) => event.kind === 'trade')?.id;
  const run = snapshot.run_id;
  useEffect(() => {
    let active = true;
    void api<Stats>('/analytics').then((value) => { if (active) setStats(value); }).catch(() => {});
    return () => { active = false; };
  }, [tradeEvent, run]);
  const decision = snapshot.decision;
  const quote = snapshot.tick;
  const candles = snapshot.charts[chartFrame] ?? [];
  const lot = snapshot.position[0];
  const feature = snapshot.features[chartFrame];
  const daily = snapshot.unrealized === null ? null : snapshot.realized + snapshot.unrealized;
  const sourceName = snapshot.source ?? t('No data source', 'אין מקור נתונים');
  const noNewEntries = snapshot.state === 'EMERGENCY_STOP' || snapshot.state === 'EXIT_PENDING';
  const crossDemo = snapshot.cross_demo;
  const crossRun = crossDemo?.run;
  async function control(command: string) {
    setPending(command);
    setMessage('');
    try { useDesk.setState({ snapshot: await api<Snapshot>('/control', json('POST', { command })) }); }
    catch (error) { setMessage((error as Error).message); }
    finally { setPending(''); }
  }
  function button(label: string, command: string, icon: ReactNode, style = 'secondary', disabled = false) {
    return <button type="button" className={'btn ' + style} disabled={!!pending || disabled}
      onClick={() => void control(command)}>{icon}{label}</button>;
  }
  const quotes = [
    [t('Bid', 'ביקוש'), number(quote?.bid)],
    [t('Ask', 'היצע'), number(quote?.ask)],
    [t('Spread', 'מרווח'), quote?.ask != null && quote.bid != null ?
      number((quote.ask - quote.bid) / snapshot.contract.tick_size, 0) + ' t' : '—'],
    ['VWAP', number(snapshot.levels.vwap)], ['ATR', number(feature?.atr)], ['POC', number(snapshot.levels.poc)],
  ];
  return <>
    <div className="section-heading desk-heading">
      <div><div className="app-eyebrow"><Radio size={14} />{t('TRADING WORKSPACE', 'סביבת מסחר')}</div>
        <h1>{t('Market desk', 'מסוף מסחר')}</h1>
        <p>{t('Multi-timeframe observation and execution monitoring.', 'תצפית רב־טווחית ומעקב אחר ביצוע עסקאות.')}</p></div>
      <div className="workspace-actions">
        <button className="btn secondary" disabled={!!run || snapshot.running || !!lot || !!snapshot.pending_quantity}
          onClick={openReplay}><History size={16} />{t('Start replay', 'הפעלת Replay')}</button>
        {run && button(t('Close replay', 'סגירת Replay'), 'close_replay', <X size={15} />, 'secondary', !!lot)}
        {snapshot.state === 'PAUSED'
          ? button(t('Resume bot', 'חידוש פעילות'), 'resume', <Play size={15} />, 'primary')
          : button(t('Start bot', 'הפעלת הבוט'), 'start', <Play size={15} />, 'primary',
            snapshot.running || noNewEntries || !!crossDemo?.busy || (!!run && snapshot.replay[0] === snapshot.replay[1]))}
      </div>
    </div>
    <div className="stats-strip panel desk-stats">
      <Stat label={t('Last price', 'מחיר אחרון')} value={number(quote?.last)}
        sub={config.instrument + ' · ' + config.contract_expiry} />
      <Stat label={t('Daily P&L', 'רווח והפסד יומי')} value={usd(daily)} tone={daily != null && daily < 0 ? 'negative' : 'positive'}
        sub={t('Realized ', 'ממומש ') + usd(snapshot.realized)} />
      <Stat label={t('Trades today', 'עסקאות היום')} value={snapshot.trades_today}
        sub={t('Daily limit ', 'מגבלה יומית ') + config.max_trades} />
      <Stat label={t('Win rate', 'שיעור הצלחה')} value={stats?.win_rate != null ? number(stats.win_rate * 100, 1) + '%' : '—'}
        sub={t('Profit factor ', 'מקדם רווח ') + number(stats?.profit_factor)} />
      <Stat label={t('AI session cost', 'עלות AI לסשן')} value={usd(snapshot.ai_cost)}
        sub={t('Budget ', 'תקציב ') + usd(config.max_ai_cost)} />
      <Stat label={t('AI latency', 'זמן תגובת AI')} value={snapshot.latencies.ai_ms == null ? '—' : number(snapshot.latencies.ai_ms, 0) + ' ms'}
        sub={t('Snapshot ', 'צילום ') + (snapshot.latencies.snapshot_ms == null ? '—' : number(snapshot.latencies.snapshot_ms, 0) + ' ms')} />
    </div>
    {run && <div className="notice replay-notice" role="status"><Clock3 size={16} /><strong>{sourceName}</strong>
      <progress value={snapshot.replay[0]} max={snapshot.replay[1] || 1} />
      <span dir="ltr">{snapshot.replay[0].toLocaleString()} / {snapshot.replay[1].toLocaleString()}</span>
      <span dir="ltr">{timestamp(quote?.timestamp)} UTC</span></div>}
    <div className="desk-grid">
      <div className="primary-column">
        <section className="panel market-panel" aria-label={t('Market charts', 'גרפי שוק')}>
          <PanelTitle icon={<CandlestickChart size={19} />} title={t('Market structure', 'מבנה השוק')}
            aside={<span className="muted source" title={sourceName}><span className={'status-dot ' + (quote ? 'is-green' : '')} />{sourceName}</span>} />
          <div className="chart-toolbar">
            <div className="quote-title"><strong>{config.instrument}</strong><span>{config.contract_expiry}</span></div>
            <div className="segmented" aria-label={t('Timeframe', 'טווח זמן')}>
              {config.timeframes.map((value) => <button type="button" key={value}
                className={value === chartFrame && !grid ? 'selected' : ''} onClick={() => { setFrame(value); setGrid(false); }}>{value}</button>)}
            </div>
            <div className="chart-options">
              <button type="button" className={'text-toggle ' + (showVwap ? 'selected' : '')} onClick={() => setVwap(!showVwap)}>VWAP</button>
              <button type="button" className={'text-toggle ' + (showLevels ? 'selected' : '')} onClick={() => setLevels(!showLevels)}>{t('Levels', 'רמות')}</button>
              <button type="button" aria-label={t('All timeframes', 'כל הטווחים')} title={t('All timeframes', 'כל הטווחים')}
                className={'icon-btn ' + (grid ? 'selected' : '')} onClick={() => setGrid(!grid)}><Layers size={18} /></button>
            </div>
          </div>
          {grid ? <div className="chart-grid">{config.timeframes.map((value) => <div key={value}>
            <button className="subchart-title" onClick={() => { setFrame(value); setGrid(false); }}>{value}</button>
            <Chart compact candles={snapshot.charts[value]} levels={snapshot.levels} position={snapshot.position}
              showVwap={showVwap} showLevels={showLevels} /></div>)}</div> :
            <Chart key={chartFrame} candles={candles} levels={snapshot.levels} position={snapshot.position}
              showVwap={showVwap} showLevels={showLevels} />}
          <div className="quote-strip">{quotes.map(([label, value]) => <div key={label}><span>{label}</span><b dir="ltr">{value}</b></div>)}</div>
          <details className="levels-panel"><summary>{t('Session levels & volume profile', 'רמות סשן ופרופיל נפח')}</summary>
            <div className="quote-strip levels-strip">
              {[
                [t('Session high', 'גבוה סשן'), snapshot.levels.session_high],
                [t('Session low', 'נמוך סשן'), snapshot.levels.session_low],
                [t('Previous high', 'גבוה קודם'), snapshot.levels.previous_day_high],
                [t('Previous low', 'נמוך קודם'), snapshot.levels.previous_day_low],
                [t('Support', 'תמיכה'), feature?.support], [t('Resistance', 'התנגדות'), feature?.resistance],
                ['VAH', snapshot.levels.vah], ['VAL', snapshot.levels.val],
                ['OR High', snapshot.levels.opening_range?.[0]], ['OR Low', snapshot.levels.opening_range?.[1]],
              ].map(([label, value]) => <div key={label}><span>{label}</span><b>{number(value as number | undefined)}</b></div>)}
            </div>
            <div className="profile-grid">{snapshot.levels.profile?.slice(0, 10).map(([price, volume]) =>
              <div key={price}><b>{number(price)}</b><meter min={0} max={snapshot.levels.profile?.[0]?.[1] ?? 1}
                value={volume} /><span>{volume}</span></div>)}</div>
          </details>
        </section>
        <section className="panel execution-panel">
          <PanelTitle icon={<Shield size={18} />} title={t('Local position & controls', 'פוזיציה ובקרה מקומיות')}
            aside={<span className="chip">{readable(snapshot.state)}</span>} />
          <div className="position-grid">
            <Stat label={t('Position', 'פוזיציה')} value={lot ? snapshot.position_side : t('Flat', 'ללא פוזיציה')}
              sub={t('Pending ', 'ממתינים ') + snapshot.pending_quantity} />
            <Stat label={t('Take profit', 'יעד רווח')} value={lot ? number(lot.tp) : config.tp_ticks + ' t'} />
            <Stat label={t('Stop loss', 'סטופ')} value={lot ? number(lot.sl) : config.sl_ticks + ' t'} />
            <Stat label={t('Unrealized P&L', 'רווח והפסד לא ממומש')} value={usd(snapshot.unrealized)} />
          </div>
          {snapshot.position.length > 1 && <div className="quote-strip levels-strip">{snapshot.position.map((fill) =>
            <div key={fill.id}><span>{fill.quantity} × {number(fill.price)}</span><b>TP {number(fill.tp)} / SL {number(fill.sl)}</b></div>)}</div>}
          <div className="control-row">
            {button(t('Pause', 'השהיה'), 'pause', <Pause size={14} />, 'secondary', !snapshot.running)}
            {button(t('Stop', 'עצירה'), 'stop', <Square size={14} />, 'secondary', !snapshot.running && snapshot.state !== 'PAUSED')}
            {button(t('Flatten', 'סגירת פוזיציה'), 'flatten', <ArrowDownToLine size={15} />, 'secondary', !lot && !snapshot.pending_quantity)}
            {button(t('Reset', 'איפוס'), 'reset', <RotateCcw size={15} />, 'secondary', snapshot.running || !!lot || !!snapshot.pending_quantity)}
            {button(t('Emergency stop', 'עצירת חירום'), 'emergency', <Siren size={16} />, 'danger')}
          </div>
          <p className="risk-note">{t('A stop fill can exceed the planned loss when prices gap or liquidity is thin.',
            'ביצוע סטופ עלול לחרוג מההפסד המתוכנן עקב פערי מחיר או נזילות נמוכה.')}</p>
          {message && <div className="notice error" role="alert">{message}</div>}
        </section>
        {(crossDemo?.configured || crossRun) && <section className="panel">
          <PanelTitle icon={<Crosshair size={18} />} title="CrossTrade · Tradovate Demo"
            aside={<span className="chip">{crossDemo.busy ? t('Checking', 'בבדיקה') : crossDemo.armed ?
              t('Awaiting AI decision', 'ממתין להחלטת AI') : readable(crossRun?.stage ?? 'ready')}</span>} />
          {crossRun && <div className="position-grid" aria-live="polite">
            <Stat label={t('Account', 'חשבון')} value={crossRun.account} />
            <Stat label={t('Entry fill', 'מילוי כניסה')} value={number(crossRun.fill_price)}
              sub={crossRun.entry_order_id ? '#' + crossRun.entry_order_id : undefined} />
            <Stat label={t('Stop loss', 'סטופ')} value={number(crossRun.stop_price)}
              sub={crossRun.stop_order_id ? '#' + crossRun.stop_order_id : undefined} />
            <Stat label={t('Take profit', 'יעד רווח')} value={number(crossRun.target_price)}
              sub={crossRun.target_order_id ? '#' + crossRun.target_order_id : undefined} />
          </div>}
          <div className="control-row">
            {button(t('Check broker', 'בדיקת חשבון ופקודות'), 'cross_demo_check', <Radio size={15} />, 'secondary',
              crossDemo.busy || crossDemo.armed || !crossDemo.configured)}
            {button(t('Arm one demo order', 'הפעלת עסקת דמו אחת'), 'cross_demo_arm', <Play size={15} />, 'primary',
              crossDemo.busy || snapshot.running || !!run || config.mode !== 'SIMULATION' || config.contracts !== 1 ||
              !crossDemo.configured || (crossRun !== null && crossRun.stage !== 'rejected'))}
          </div>
          <p className="risk-note">{crossRun?.detail ?? t(
            'Observe the broker order and protections in TradingView. Manage broker orders from that account.',
            'אמתו ב־TradingView את פקודת הכניסה ואת ההגנות. ניהול פקודות הברוקר מתבצע בחשבון המחובר שם.')}</p>
        </section>}
      </div>
      <aside className="insight-column">
        <section className="panel analysis-panel">
          <PanelTitle icon={<Cpu size={18} />} title={t('AI observation', 'תצפית AI')}
            aside={<span className="chip subdued">{readable(snapshot.ai_status)}</span>} />
          <div className="analysis-body">
            <div className="analysis-state"><span className="analysis-icon"><ScanLine size={22} /></span>
              <div><strong>{decision?.action ?? t('Awaiting analysis', 'ממתין לניתוח')}</strong>
                <span>{decision?.setup_status ?? t('OpenAI responses appear here', 'תשובות OpenAI יוצגו כאן')}</span></div></div>
            <dl className="analysis-facts">
              <div><dt>{t('Market regime', 'משטר שוק')}</dt><dd>{decision?.market_regime ?? feature?.regime ?? '—'}</dd></div>
              <div><dt>{t('Higher timeframe bias', 'כיוון טווח גבוה')}</dt><dd>{decision?.higher_timeframe_bias ?? '—'}</dd></div>
              <div><dt>{t('Structure', 'מבנה')}</dt><dd>{decision?.market_structure ?? '—'}</dd></div>
              <div><dt>{t('Setup', 'תבנית')}</dt><dd>{decision?.setup_type ?? '—'}</dd></div>
              <div><dt>{t('Entry zone', 'אזור כניסה')}</dt><dd>{decision?.entry_zone_min != null ?
                number(decision.entry_zone_min) + ' – ' + number(decision.entry_zone_max) : '—'}</dd></div>
              <div><dt>{t('Order flow', 'זרימת פקודות')}</dt><dd>{snapshot.levels.order_flow?.classified_trades_complete ?
                'Δ ' + snapshot.levels.order_flow.cumulative_delta : t('Unavailable', 'לא זמין')}</dd></div>
            </dl>
            <div className="scores"><div><span>{t('Confidence', 'ציון ביטחון')}</span>
              <b>{decision ? number(decision.confidence_score * 100, 0) + ' / 100' : '—'}</b></div>
              <div><span>{t('Opportunity score', 'ציון הזדמנות')}</span><b>{number(snapshot.opportunity_score, 0)}</b></div></div>
            {decision && <div className="hypothesis"><strong>{t('Next observation', 'תצפית הבאה')}</strong><p>{decision.next_observation}</p>
              {snapshot.risk_reason && <p className="negative">{readable(snapshot.risk_reason)}</p>}</div>}
          </div>
        </section>
        <section className="panel journal-panel">
          <PanelTitle icon={<Terminal size={17} />} title={t('Decision journal', 'יומן החלטות')}
            aside={<span className="journal-zone">UTC</span>} />
          <div className="journal-list">
            {!snapshot.journal.length && <div className="inline-empty"><AudioLines size={24} />
              <span>{t('Decisions and execution events will appear here.', 'החלטות ואירועי ביצוע יוצגו כאן.')}</span></div>}
            {snapshot.journal.slice().reverse().map((event) => <div className="journal-item" key={event.id}>
              <time>{timestamp(event.timestamp)}</time>
              <div><span className="event-kind">{event.action ?? event.kind}</span><p>{event.message}</p>
                {event.risk_result && <small className="negative">{readable(event.risk_result)}</small>}</div>
            </div>)}
          </div>
        </section>
      </aside>
    </div>
  </>;
}

export default function App() {
  const { snapshot, connected, auth, language, setLanguage } = useDesk();
  const [tab, setTab] = useState<Tab>('desk');
  const [replay, setReplay] = useState(false);
  const t = useTranslation();
  useEffect(() => {
    document.documentElement.lang = language;
    document.documentElement.dir = language === 'he' ? 'rtl' : 'ltr';
  }, [language]);
  useEffect(() => {
    void api<Snapshot>('/state').then((data) => useDesk.setState({ snapshot: data, auth: 'signed-in' }))
      .catch(() => useDesk.setState({ auth: 'signed-out' }));
  }, []);
  useEffect(() => auth === 'signed-in' ? connect() : undefined, [auth]);
  async function signOut() {
    await api('/session', { method: 'DELETE' }).catch(() => {});
    useDesk.setState({ auth: 'signed-out', snapshot: null });
  }
  if (auth === 'checking') return <div className="loading"><Activity size={22} />{t('Connecting to workstation…', 'מתחבר לסביבת העבודה…')}</div>;
  if (auth === 'signed-out' || !snapshot) return <Login />;
  const latestTrade = snapshot.journal.findLast((event) => event.kind === 'trade')?.id ?? '';
  return <>
    <header className="topbar">
      <Brand />
      <nav aria-label={t('Workstation', 'סביבת עבודה')}>
        {([
          ['desk', <ChartNoAxesCombined size={16} />, t('Market desk', 'מסוף מסחר')],
          ['review', <History size={16} />, t('Trade review', 'תחקור עסקאות')],
          ['settings', <Settings2 size={16} />, t('Settings', 'הגדרות')],
        ] as const).map(([key, icon, label]) => <button type="button" key={key} onClick={() => setTab(key)}
          aria-current={key === tab ? 'page' : undefined}>{icon}{label}</button>)}
      </nav>
      <div className="topbar-end"><span className="mode-chip"><Shield size={14} />{readable(snapshot.mode)}</span>
        <button className="icon-btn language" onClick={() => setLanguage(language === 'en' ? 'he' : 'en')}
          aria-label={t('Switch to Hebrew', 'מעבר לאנגלית')}>{language === 'en' ? 'עב' : 'EN'}</button>
        <button className="icon-btn" onClick={() => void signOut()} aria-label={t('Sign out', 'התנתקות')}><LogOut size={16} /></button></div>
    </header>
    <main className="workspace">
      {!connected && <div className="notice error" role="status"><CircleStop size={16} />
        {t('Dashboard stream reconnecting', 'זרם העדכונים מתחבר מחדש')}</div>}
      {tab === 'desk' && <Workstation snapshot={snapshot} openReplay={() => setReplay(true)} />}
      {tab === 'settings' && <Configuration key={JSON.stringify(snapshot.configuration)} config={snapshot.configuration}
        locked={snapshot.running || !!snapshot.run_id || !!snapshot.pending_quantity || !!snapshot.position.length} />}
      {tab === 'review' && <TradeReview refreshKey={latestTrade + (snapshot.run_id ?? '')} />}
      {replay && <ReplayDialog onClose={() => setReplay(false)}
        done={(next) => { useDesk.setState({ snapshot: next }); setReplay(false); }} />}
    </main>
    <footer className="statusbar">
      <span><Radio size={13} />{t('Data', 'נתונים')} <b>{readable(snapshot.data_status)}</b></span>
      <span><Crosshair size={13} />{t('Execution', 'ביצוע')} <b>{readable(snapshot.broker_status)}</b></span>
      <span><Cpu size={13} />AI <b>{readable(snapshot.ai_status)}</b></span>
      <span className="live-lock"><LockKeyhole size={13} />{t('Live trading locked', 'מסחר חי נעול')}</span>
      <ChartAttribution />
    </footer>
  </>;
}
