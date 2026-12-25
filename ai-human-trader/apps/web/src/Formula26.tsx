import { number } from './i18n';
import { learningText, timestamp, type Language } from './learningText';

interface ResistanceLevel {
  kind: 'candle' | 'swing';
  level: number;
}

interface TickTurn {
  peak: number;
  trigger_last: number;
  trigger_bid: number;
  trigger_at: number;
  drop_last_ticks: number;
  drop_bid_ticks: number;
  quiet_ms: number;
}

export interface Formula26Evidence extends ResistanceLevel {
  high: number;
  low: number;
  confirmed_at: number;
  turn?: TickTurn | null;
}

export interface Formula26State {
  enabled: boolean;
  status: 'warming' | 'watching' | 'candidate' | 'reviewed' | 'error';
  mode?: 'dynamic_ticks' | 'classic';
  max_distance_points?: number;
  touch_points?: number;
  tick_ready?: boolean;
  levels: ResistanceLevel[];
  last_review: (ResistanceLevel & {
    model: string | null; action: string; at: string; approved: boolean; turn?: TickTurn | null;
  }) | null;
}

function tickDrop(turn: TickTurn, language: Language) {
  const { t } = learningText(language);
  return <>{t('Drop from the peak in ticks', 'ירידה מהשיא בטיקים')}{' '}
    <bdi dir="ltr">Last {turn.drop_last_ticks} · Bid {turn.drop_bid_ticks}</bdi></>;
}

function hasTickEvidence(turn: TickTurn | null | undefined): turn is TickTurn {
  return !!turn && [turn.peak, turn.trigger_last, turn.trigger_bid, turn.trigger_at,
    turn.drop_last_ticks, turn.drop_bid_ticks, turn.quiet_ms].every(Number.isFinite);
}

function evidenceTime(seconds: number) {
  const time = new Date(seconds * 1000);
  return Number.isFinite(time.getTime()) ? timestamp(time.toISOString()) : '—';
}

function Formula26Level({ data, language }: { data: ResistanceLevel; language: Language }) {
  const { t } = learningText(language);
  return <>{data.kind === 'candle' ? t('Candle', 'נר') : t('Downswing', 'מהלך ירידה')}{' '}
    <bdi dir="ltr">{number(data.level)}</bdi></>;
}

export function Formula26Badge({ data, language }: { data: Formula26Evidence; language: Language }) {
  const { t } = learningText(language);
  const at = evidenceTime(data.confirmed_at);
  const { turn } = data;
  const title = t(
    `High ${number(data.high)}, low ${number(data.low)}, 15s reversal at ${at}`,
    `שיא ${number(data.high)}, שפל ${number(data.low)}, היפוך בגרף 15 שניות · ${at}`,
  );
  return <>
    <span className="chip" title={title}>
      <bdi dir="ltr">2.6</bdi> · <Formula26Level data={data} language={language} />
    </span>
    {hasTickEvidence(turn) && <details className="entry-risk">
      <summary>{t('Dynamic entry · Tick confirmation', 'כניסה דינמית · אישור בטיקים')}</summary>
      <p>{title}<br />
        {t('Peak', 'שיא התנועה')} <bdi dir="ltr">{number(turn.peak)}</bdi>
        {' · '}{t('Time since peak', 'זמן מהשיא')} <bdi dir="ltr">{number(turn.quiet_ms, 0)} ms</bdi><br />
        {tickDrop(turn, language)}<br />
        {t('Tick confirmation at', 'אישור בטיקים בשעה')} <bdi dir="ltr">{evidenceTime(turn.trigger_at)}</bdi><br />
        <bdi dir="ltr">Last {number(turn.trigger_last)} · Bid {number(turn.trigger_bid)}</bdi>
      </p>
    </details>}
  </>;
}

export function Formula26Status({ data, language, paused, expired }: {
  data?: Formula26State | null; language: Language; paused?: string | null; expired?: boolean;
}) {
  if (!data?.enabled) return null;
  const { t, model } = learningText(language);
  const dynamic = data.mode === 'dynamic_ticks' && Number.isFinite(data.max_distance_points)
    && Number.isFinite(data.touch_points) && typeof data.tick_ready === 'boolean';
  const labels = {
    warming: t('Waiting for 15m candles', 'ממתין לנרות של 15 דקות'),
    watching: dynamic && !data.tick_ready ? t('Collecting ticks', 'אוסף טיקים לזיהוי בלימה וירידה')
      : !data.levels.length ? t('Waiting for a resistance level', 'ממתין לרמת התנגדות')
      : dynamic ? t('Waiting for a 15s rejection and a tick-confirmed drop',
        'ממתין לדחייה בנרות 15 שניות ולירידה בטיקים')
      : t('Waiting for a 15s reversal', 'ממתין להיפוך ב־15 שניות'),
    candidate: dynamic ? t('15s rejection and drop confirmed by ticks · Awaiting model review',
      'זוהו דחייה בנרות 15 שניות וירידה בטיקים · ממתין לבדיקת המודל')
      : t('Ready for model review', 'מוכן לבדיקת המודל'),
    reviewed: t('Model review complete', 'בדיקת המודל הסתיימה'),
    error: t('Check unavailable', 'הבדיקה אינה זמינה'),
  };
  const { status, last_review: review } = data;
  return <div className="lean-setup scan-line">
    <strong><bdi dir="ltr">2.6</bdi> · {t('Short at resistance', 'שורט בהתנגדות')}</strong>
    {dynamic && <span>
      <b>{t(`Dynamic entry up to ${data.max_distance_points} points below resistance`,
        `כניסה דינמית עד ${data.max_distance_points} נקודות מתחת להתנגדות`)}</b>
      {' · '}{t(`Touch within ${data.touch_points} points`, `נגיעה עד ${data.touch_points} נקודה מהרמה`)}
    </span>}
    <span className={!paused && status === 'error' ? 'scan-error' : ''}>{paused ?? labels[status]}</span>
    {!paused && status !== 'error' && status !== 'warming' && data.levels.map(level =>
      <span key={level.kind + level.level}><Formula26Level data={level} language={language} /></span>)}
    {!paused && review && <span>
      {t('Last review', 'בדיקה אחרונה')} <time dir="ltr" dateTime={review.at}>{timestamp(review.at)}</time>
      {' · '}<Formula26Level data={review} language={language} />
      {dynamic && hasTickEvidence(review.turn) && <> · {tickDrop(review.turn, language)}</>}
      {' · '}<bdi>{model(review.model)}</bdi> <bdi>{review.action}</bdi>
      {' · '}{review.approved ? t('Model approved the signal', 'המודל אישר את האיתות')
        : t('2.6 signal not approved', 'איתות 2.6 לא אושר')}
      {review.approved && !expired && t(' · See Entry history for confirmed trades', ' · כניסות שאומתו מופיעות בהיסטוריית הכניסות')}
    </span>}
    {!paused && expired && <span>{dynamic
      ? t('Entry blocked. The signal expired, price moved out of range or the decline weakened.',
        'הכניסה נחסמה. תוקף האיתות פג, המחיר יצא מהטווח או שהירידה נחלשה.')
      : t('Entry blocked. The signal expired or price moved out of range.',
        'הכניסה נחסמה. תוקף האיתות פג או שהמחיר יצא מהטווח.')}</span>}
  </div>;
}
