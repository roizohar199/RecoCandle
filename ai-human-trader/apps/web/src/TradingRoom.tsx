import { useState, type CSSProperties } from 'react';
import { ArrowUpRight, ChartNoAxesCombined, History, MousePointerClick } from 'lucide-react';
import type { MarketView } from './LeanApp';
import type { Entry, useJournal } from './EntryHistory';
import { UnconfirmedDispatches } from './EntryHistory';
import { frames, type Frame, type Candle } from './model';
import { number, usd } from './i18n';
import { learningText, Money, timestamp, type Language } from './learningText';
import { roomArtwork } from './roomArtwork';
import { QuantInfluence } from './QuantStatus';

type RoomProps = {
  snapshot: MarketView;
  language: Language;
  disconnected: boolean;
  status: string;
  warning?: string;
  journal: ReturnType<typeof useJournal>;
  frame: Frame;
  setFrame: (frame: Frame) => void;
  openDesk: () => void;
  openBrain: () => void;
};

type Station = {
  id: string;
  name: string;
  state: 'ok' | 'idle' | 'alert';
  value: string;
  info: string;
  detail: string;
};

const spots = [
  [82, 209, '#ff657e'], [240, 209, '#66cfff'], [398, 209, '#ff90df'],
  [82, 325, '#5bebb5'], [240, 325, '#a898ff'], [398, 325, '#ffce54'],
  [82, 441, '#ffa356'], [398, 441, '#afdcff'],
] as const;
const tint = (i: number) => ({ '--ink': spots[i][2] }) as CSSProperties;

function Bot({ index }: { index: number }) {
  // A common visor with a distinct silhouette for each workstation.
  const tops = [
    'M3 4V1H6V3H10V1H13V4Z', 'M7 4V2H6V0H10V2H9V4Z',
    'M2 4V0H4V2H6V4H10V2H12V0H14V4Z', 'M1 7V3H4V5H12V3H15V7Z',
    'M4 4V2H6V0H10V2H12V4Z', 'M5 4V1H7V3H9V1H11V4Z',
    'M2 5V3H4V1H12V3H14V5Z', 'M4 4V2H7V4H10V1H12V4Z',
  ];
  return <svg viewBox="0 0 16 16" className="tr-bot" aria-hidden="true" shapeRendering="crispEdges">
    <path fill="#03051a" d="M4 2H12V3H14V6H16V13H13V15H3V13H0V6H2V3H4Z" />
    <g fill="currentColor">
      <path d={tops[index]} /><path d="M4 3H12V4H14V12H12V14H4V12H2V4H4ZM0 8H1V11H0ZM15 8H16V11H15ZM3 15H6V16H3ZM10 15H13V16H10Z"/>
    </g>
    <path fill="white" opacity=".6" d="M4 4H11V5H4ZM3 5H5V6H3Z"/>
    <path fill="#0b1026" d="M4 7H12V8H13V11H3V8H4Z"/>
    <path fill="#131039" opacity=".4" d="M2 11H4V12H12V11H14V13H12V14H4V13H2Z"/>
    <path fill="white" d={index % 3 === 1 ? 'M4 8H7V10H4ZM9 8H12V10H9Z' : 'M5 7H7V10H5ZM9 7H11V10H9Z'}/>
  </svg>;
}

function stations({ snapshot:s, language, disconnected, warning, status }: RoomProps): Station[] {
  const { t, model, setup } = learningText(language);
  const { local_scan:scan, quant_engine:q, ninja_execution:bridge, roi_nq:roi, analysis_budget:budget,
    last_analysis:analysis, model_routing:route, es_feed:es, equities:stocks } = s;
  const nt = s.execution_venue === 'ninjatrader';
  const fresh = s.fresh;
  const triangle = roi?.recent.reduce<typeof roi.recent[number] | undefined>(
    (a, x) => !a || a.confirmed_at < x.confirmed_at ? x : a, undefined);
  const age = roi?.last_contact_at ? s.receivedAt - Date.parse(roi.last_contact_at) : Infinity;
  const contact = age >= -2000 && age <= 45000;
  const ready = q?.enabled && q.status === 'ready';
  const last = q?.latest;
  const label = t('Waiting', 'ממתין');
  const risk = s.fixed_stop_ticks != null && s.fixed_target_ticks != null
    ? 'SL ' + s.fixed_stop_ticks + ' · TP ' + s.fixed_target_ticks : '—';
  const items: Station[] = [
    { id:'FEED', name:t('Market data','נתוני שוק'), state:fresh ? 'ok':'idle',
      value:fresh ? t('Fresh','עדכני'):label, info:s.source || t('No quote source','אין מקור ציטוטים'),
      detail:t('Minute bars in memory','נרות דקה בזיכרון') + ' · ' + (s.history?.minutes ?? '—') },
    { id:'SCAN', name:t('Scanner','סריקה'), state:scan?.error ? 'alert' : scan?.active && fresh ? 'ok':'idle',
      value:scan?.error ? t('Error','שגיאה') : scan?.active && fresh ? t('Scanning','סורק'):label,
      info:t('Triggers since start','זיהויים מההפעלה') + ' · ' + (scan?.matches ?? '—'), detail:status },
    { id:'AI', name:t('Models','מודלים'), state:budget?.blocked || s.status === 'analysis_unavailable' ? 'alert' : s.ai_ready ? 'ok':'idle',
      value:budget?.blocked ? t('Paused','מושהה') : s.status === 'analysis_unavailable' ? t('Unavailable','לא זמין')
        : s.ai_ready ? t('Ready','מוכן'):label,
      info:analysis?.model ? model(analysis.model) : 'GPT · Astra',
      detail:t('Astra calls today','קריאות Astra היום') + ' · ' + (route ? route.used + ' / ' + route.limit : '—') +
        ' · ' + t('Estimated credit','יתרה משוערת') + ' ' + usd(budget?.remaining_usd) },
    { id:'ES', name:t('Context','הקשר שוק'), state:es?.fresh && es.ready ? 'ok':'idle',
      value:es?.ready && es.fresh ? t('ES ready','ES מוכן'):label,
      info:t('Stocks updated','מניות עדכניות') + ' · ' + (stocks ? stocks.fresh_symbols + '/' + stocks.configured_symbols : '—'),
      detail:analysis?.es_decision?.effect || t('No ES effect recorded on the latest decision','לא תועדה השפעת ES בהחלטה האחרונה') },
    { id:'QUANT', name:t('Quant','מנוע כמותי'), state:ready ? 'ok':'idle',
      value:ready ? (q.filters ? t('Filtering','מסנן') : q.advisory ? t('Advising','מייעץ למודלים')
        : t('Logging only','תיעוד בלבד')) : t('Inactive','לא פעיל'),
      info:q ? t('Trained','אומנו') + ' · ' + q.trained + '/' + q.registered : '—',
      detail:!ready ? t('No active model','אין מודל פעיל') : last ? [timestamp(last.at),setup(last.setup),last.side,
        'TP ' + (last.p_tp == null ? '—' : number(100*last.p_tp,1) + '%'), 'EV ' + usd(last.ev),
        last.estimate === 'historical_prior' ? t('Historical rate','שכיחות היסטורית') : ''].filter(Boolean).join(' · ')
        : t('No directional score yet','עדיין אין ציון לאיתות כיווני') },
    { id:'ROI NQ', name:t('Triangles','משולשים'), state:roi?.error ? 'alert':contact ? 'ok':'idle',
      value:roi?.error ? t('Error','שגיאה') : contact ? t('Connected','מחובר'):label,
      info:triangle ? triangle.side + ' · ' + number(triangle.level) : t('No recent signal','אין איתות אחרון'),
      detail:triangle ? [timestamp(new Date(triangle.confirmed_at*1000).toUTCString()),triangle.explanation || triangle.status].join(' · ')
        : roi?.last_contact_at ? t('Last contact','קשר אחרון') + ' · ' + timestamp(roi.last_contact_at)
        : t('Waiting for the indicator','ממתין לדיווח מהאינדיקטור') },
    { id:'RISK', name:t('Risk','סיכון'), state:warning || s.quantity_conflict ? 'alert':'idle',
      value:warning || s.quantity_conflict ? t('Check now','דרושה בדיקה') : t('Plan','תכנון'), info:risk,
      detail:warning || t('Planned risk','סיכון מתוכנן') + ' · ' + usd(s.fixed_planned_risk_usd) +
        ' · ' + t('Limit','תקרה') + ' ' + usd(s.risk_limit_usd) + ' · ' + t('Planned levels only','רמות מתוכננות בלבד') },
    { id:'EXEC', name:t('Execution','ביצוע'), state:nt && bridge?.connected && !bridge.pending ? 'ok':'idle',
      value:nt ? bridge?.pending ? t('Pending','ממתין לאימות') : bridge?.connected ? t('Connected','מחובר') : label : 'TradingView',
      info:nt ? 'NinjaTrader' : t('Chart execution','ביצוע מהגרף'),
      detail:[nt ? bridge?.account : 'TradingView',t('Contracts','חוזים') + ' · ' +
        ((nt ? bridge?.quantity:s.chart_quantity) ?? '—'),status].filter(Boolean).join(' · ') },
  ];
  return disconnected ? items.map(item => ({...item, state:'idle', value:t('Offline','מנותק'), info:'—', detail:status})) : items;
}

function Monitor({ candles, frame, symbol, language, fresh }: {
  candles: Candle[]; frame: Frame; symbol: string; language: Language; fresh: boolean;
}) {
  const {t} = learningText(language);
  const rows = candles.slice(-48).filter(c => [c.open,c.close,c.low,c.high].every(Number.isFinite));
  const max = Math.max(...rows.map(c=>c.high));
  const min = Math.min(...rows.map(c=>c.low));
  const y = (v: number) => 81 - 57 * (v-min)/Math.max(max-min,.25);
  return <svg viewBox="0 0 270 92" className="tr-monitor" role="img" aria-label={symbol + ' · ' + frame}>
    <path d="M6 26H264 M6 46H264 M6 66H264 M6 86H264" stroke="#1b2745" strokeDasharray="2 2" />
    <text x="7" y="14" fill="#e2edff" fontSize="10" fontWeight="bold">{symbol} · {frame}</text>
    <text x="262" y="14" fill={fresh ? '#50efbd':'#efc07a'} fontSize="9" textAnchor="end">
      {fresh ? 'LIVE' : rows.length ? t('Last available','היסטוריה') : t('Waiting','בהמתנה')}</text>
    {rows.map((c,i)=>{
      const x = 244 - (rows.length-1-i)*5;
      return <g key={c.time} fill={c.close>=c.open?'#41e7ac':'#ff647d'}>
        <rect x={x} width="1" y={y(c.high)} height={Math.max(1,y(c.low)-y(c.high))} />
        <rect x={x-1} width="3" y={y(Math.max(c.close,c.open))} height={Math.max(1,Math.abs(y(c.close)-y(c.open)))} />
      </g>;
    })}
    {!rows.length && <text x="135" y="53" textAnchor="middle" fontSize="11" fill="#acbbd5">
      {t('Waiting for bars','ממתין לנרות מהפיד')}</text>}
  </svg>;
}

export function recentResults(s: MarketView, entries: Entry[]) {
  const nt = s.execution_venue === 'ninjatrader';
  const account = s.ninja_execution?.account;
  const scoped = entries.filter(r=>{
    const venue = r.execution_venue ?? r.execution_observation?.execution_venue;
    const id = r.execution_account ?? r.execution_observation?.execution_account;
    if(!/^NQ(?:[HMUZ]\d{2,4}|\s|1!|$)/.test(r.symbol)) return false;
    return nt ? !!account && account === id && (venue==='ninjatrader' || venue==='ninjatrader_sim101') : venue==='tradingview';
  });
  const closed = scoped.filter(r=>r.closed && Number.isFinite(r.gross_pnl_usd)).reverse();
  let cents = 0;
  const points = [0,...closed.map(r=>(cents+=Math.round(r.gross_pnl_usd!*100))/100)];
  return { scoped, closed, points, gross:closed.length ? cents/100 : null };
}

function Curve({points}: {points: number[]}) {
  const low = Math.min(...points), span = Math.max(...points)-low;
  const y = (p:number) => span ? 88-76*(p-low)/span : 50;
  const xy = points.map((p,i)=>[6+488*i/(points.length-1),y(p)]).map(a=>a.join(',')).join(' ');
  const hue = points.at(-1)!>=0 ? '#42e9ba' : '#ff788a';
  return <svg aria-hidden="true" className="tr-curve" viewBox="0 0 500 100" preserveAspectRatio="none">
    <defs><linearGradient id="tr-glow" x2="0" y2="1"><stop stopColor={hue} stopOpacity=".26" />
      <stop offset="1" stopColor={hue} stopOpacity=".01"/></linearGradient></defs>
    <path d="M6 12H494M6 50H494M6 88H494" stroke="#22263f"/>
    <path d={'M6 '+y(0)+'H494'} stroke="#677092" strokeDasharray="3 5"/>
    <polygon points={'6,98 '+xy+' 494,98'} fill="url(#tr-glow)" />
    <polyline stroke={hue} strokeWidth="2.3" fill="none" points={xy} strokeLinejoin="round" vectorEffect="non-scaling-stroke"/>
    <circle fill={hue} cx={494} cy={y(points.at(-1)!)} r="3" />
  </svg>;
}

function exitName(e:Entry, language:Language) {
  const {t} = learningText(language);
  if(!e.closed) return t('Exit unconfirmed','סגירה לא מאומתת');
  switch(e.exit_kind?.toLowerCase()) {
    case 'stop loss': case 'sl': return 'SL';
    case 'take profit': case 'tp': return 'TP';
    case 'manual': return t('Manual','ידני');
    case 'mixed': return t('Multiple exits','יציאות שונות');
    default:return e.exit_kind || '—';
  }
}

function Results({snapshot:s, language, journal, openDesk}:RoomProps) {
  const {t,side,setup} = learningText(language);
  const entries = journal.data?.entries ?? [];
  const {scoped,closed,gross,points} = recentResults(s,entries);
  const message = journal.readError || s.entry_review_version == null ? t('Journal unavailable','היומן אינו זמין')
    : !journal.data ? t('Loading journal…','טוען יומן…') : t('No matching entries on this page','אין כניסות מתאימות בעמוד זה');
  const nt = s.execution_venue === 'ninjatrader';
  return <>
    <section className="tr-pane tr-performance">
      <div className="tr-row"><h2><ChartNoAxesCombined size={17} />{t('Cumulative gross','ברוטו מצטבר')}</h2>
        <span><bdi>{nt ? s.ninja_execution?.account ?? 'NinjaTrader' : t('TradingView · All accounts','TradingView · כל החשבונות')}</bdi></span></div>
      {s.entry_review_error && <p className="negative" role="alert">{t('Journal write error','שגיאה בשמירת היומן')}</p>}
      {closed.length > 0 ? <>
        <div className="tr-row"><strong><Money amount={gross}/></strong>
          <span>{t('Known closes','סגירות ידועות')} <bdi>{closed.length}</bdi> · {t('Latest journal entries','כניסות אחרונות ביומן')} <bdi>{entries.length}</bdi></span></div>
        <Curve points={points} />
        <div className="tr-row tr-axis"><bdi>{timestamp(closed[0].decided_at).slice(0,12)}</bdi>
          <span>{t('Entry order · before fees','לפי סדר הכניסות · לפני עמלות')}</span>
          <bdi>{timestamp(closed.at(-1)!.decided_at).slice(0,12)}</bdi></div>
      </> : <p className="tr-empty">{scoped.length ? t('No known results','אין תוצאות סגירה ידועות') : message}</p>}
    </section>
    <section className="tr-pane tr-journal">
      <div className="tr-row"><h2><History size={16}/>{t('Recent journal entries','כניסות אחרונות ביומן')}</h2>
        <button type="button" onClick={openDesk}>{t('Market desk','מסוף מסחר')} <ArrowUpRight size={14}/></button></div>
      <UnconfirmedDispatches attempts={journal.data?.unconfirmed_dispatches} language={language}/>
      {scoped.length ? <ol>{scoped.slice(0,4).map(r=><li key={r.id}>
        <time dateTime={r.decided_at} dir="ltr">{timestamp(r.decided_at).slice(0,12)}</time>
        <span><bdi>{setup(r.setup)}</bdi> · {side(r.side)}</span>
        <span>{exitName(r,language)}</span>
        <Money amount={r.closed ? r.gross_pnl_usd : null}/>
      </li>)}</ol> : <p className="tr-empty">{message}</p>}
    </section>
  </>;
}

export function TradingRoom(props: RoomProps) {
  const {snapshot:s, language, disconnected, status, frame, setFrame, openBrain} = props;
  const { t, model } = learningText(language);
  const [active,select] = useState(1);
  const cards = stations(props);
  const focus = cards[active];
  const wait = s.recent_waits?.[0];
  const live = !disconnected && s.fresh;
  const symbol = s.instrument + ' ' + s.expiry;
  return <div className="tr-room" dir="ltr">
    <div className="tr-visual">
      <div className="tr-strip">
        <strong>{symbol}</strong>
        <div className="tr-frames">{frames.map(f=><button key={f} type="button" aria-pressed={frame===f}
          onClick={()=>setFrame(f)}>{f}</button>)}</div>
        <bdi>{live ? number(s.price) : '—'}</bdi>
      </div>
      <div className="tr-stage">
        <img src={roomArtwork} width="480" height="500" alt="" draggable={false}/>
        <Monitor candles={disconnected ? [] : s.charts[frame] ?? []} symbol={symbol} language={language} fresh={live} frame={frame}/>
        {cards.map((item,i)=><button key={item.id} type="button"
          onClick={()=>select(i)} className={'tr-pilot ' +item.state} aria-pressed={active===i}
          aria-label={item.name+' · '+item.value} style={{...tint(i),left:spots[i][0]/4.8+'%',top:spots[i][1]/5+'%'}}>
          <Bot index={i}/><b>{item.id}</b>
        </button>)}
      </div>
      <div className="tr-hint" dir={language==='he'?'rtl':'ltr'}><MousePointerClick size={15}/>
        {t('Select a character or a card for details','לחצו על דמות או על כרטיס לפרטים')}</div>
    </div>
    <div className="tr-data" dir={language==='he'?'rtl':'ltr'}>
      <div className="tr-cards">
        {cards.map((item,i)=><button type="button" className={'tr-card '+item.state} style={tint(i)}
          key={item.id} aria-pressed={active===i} onClick={()=>select(i)}>
          <span className="tr-key" dir="ltr"><Bot index={i}/>{item.id}</span>
          <strong>{item.name}</strong>
          <span className="tr-state"><i/><bdi>{item.value}</bdi></span>
          <span className="tr-note"><bdi>{item.info}</bdi></span>
        </button>)}
      </div>
      <div className="tr-details">
        <section className="tr-pane tr-focus" style={tint(active)} aria-label={focus.name}>
          <div className="tr-row"><h2><Bot index={active}/>{focus.name}</h2>
            <span>{focus.value}</span></div>
          <p><bdi>{focus.detail}</bdi></p>
          {focus.id==='QUANT' && !disconnected && <QuantInfluence decision={s.last_analysis?.quant_decision} language={language}/>}
          {focus.id==='QUANT' && <button type="button" onClick={openBrain}>{t('Bot brain','המוח של הבוט')} <ArrowUpRight size={14}/></button>}
        </section>
        <section className="tr-pane tr-decision">
          <div className="tr-row"><h2>{t('Bot status','מצב הבוט')}</h2><bdi>{disconnected ? '—' : s.signal ?? '—'}</bdi></div>
          <p>{status}</p>
          {!disconnected && wait && <details><summary><bdi>WAIT · {timestamp(wait.at)} · {model(wait.model)}</bdi></summary>
            <bdi>{wait.reason || '—'}</bdi><QuantInfluence decision={wait.quant_decision} language={language}/></details>}
        </section>
      </div>
      {disconnected ? <p className="tr-pane">{t('Journal paused until reconnection','היומן יופיע לאחר חידוש החיבור')}</p> : <Results {...props}/>}
    </div>
  </div>;
}
