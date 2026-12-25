import { useState } from 'react';
import type { FormEvent } from 'react';
import { LockKeyhole, Save } from 'lucide-react';
import { useTranslation } from './i18n';
import { frames } from './model';
import type { Config, Frame, Snapshot } from './model';
import { api, json, useDesk } from './store';

type NumberKey = { [K in keyof Config]: Config[K] extends number | null ? K : never }[keyof Config];
const riskFields: [NumberKey, string, string, number?][] = [
  ['contracts', 'Contracts per entry', 'חוזים לכניסה'],
  ['maximum_position_size', 'Maximum contracts', 'מגבלת חוזים'],
  ['tp_ticks', 'Take profit · ticks', 'יעד רווח · טיקים'],
  ['sl_ticks', 'Stop loss · ticks', 'סטופ · טיקים'],
  ['max_daily_loss', 'Daily loss limit · USD', 'הפסד יומי מרבי · דולר', .01],
  ['max_daily_profit', 'Daily profit limit · USD', 'רווח יומי מרבי · דולר', .01],
  ['max_trades', 'Trades per day', 'עסקאות ביום'],
  ['max_consecutive_losses', 'Consecutive losses', 'הפסדים רצופים'],
  ['cooldown_s', 'Cooldown · seconds', 'המתנה · שניות'],
  ['max_slippage_ticks', 'Slippage cap · ticks', 'מגבלת החלקה · טיקים'],
  ['max_spread_ticks', 'Spread cap · ticks', 'מרווח מרבי · טיקים'],
  ['max_data_age_s', 'Quote age limit · seconds', 'גיל ציטוט מרבי · שניות', .01],
  ['max_decision_age_s', 'Decision age limit · seconds', 'גיל החלטה מרבי · שניות', .01],
];
const modelFields: [NumberKey, string, string, number?][] = [
  ['confidence', 'Minimum confidence · 0–1', 'ציון ביטחון מזערי · 0–1', .01],
  ['max_ai_cost', 'AI budget · USD', 'תקציב AI · דולר', .01],
  ['ai_interval_s', 'Observation interval · seconds', 'תדירות ניתוח · שניות', .1],
  ['sim_latency_ms', 'Fill delay · milliseconds', 'עיכוב מילוי · אלפיות שנייה'],
  ['sim_slippage_ticks', 'Simulated slippage · ticks', 'החלקה מדומה · טיקים'],
  ['commission_per_side', 'Commission per side · USD', 'עמלה לצד · דולר', .01],
  ['participation', 'Volume participation · 0–1', 'השתתפות בנפח · 0–1', .01],
];

export function Configuration({ config, locked }: { config: Config; locked: boolean }) {
  const [draft, setDraft] = useState(config);
  const [feedback, setFeedback] = useState('');
  const [saving, setSaving] = useState(false);
  const t = useTranslation();
  const set = <K extends keyof Config>(key: K, value: Config[K]) => setDraft((old) => ({ ...old, [key]: value }));
  function toggle(frame: Frame) {
    const next = draft.timeframes.includes(frame) ? draft.timeframes.filter((item) => item !== frame)
      : frames.filter((item) => item === frame || draft.timeframes.includes(item));
    if (next.length) set('timeframes', next);
  }
  async function save(event: FormEvent) {
    event.preventDefault();
    setSaving(true);
    try {
      const snapshot = await api<Snapshot>('/config', json('PUT', draft));
      useDesk.setState({ snapshot });
      setFeedback(t('Configuration saved.', 'ההגדרות נשמרו.'));
    } catch (error) {
      setFeedback((error as Error).message);
    } finally {
      setSaving(false);
    }
  }
  const numeric = ([key, en, he, step]: typeof riskFields[number]) =>
    <label key={key}>{t(en, he)}<input dir="ltr" type="number" step={step ?? 1}
      required={key !== 'max_daily_profit'} value={draft[key] ?? ''}
      onChange={(event) => set(key, event.target.value === '' && key === 'max_daily_profit' ? null : Number(event.target.value))}
      /></label>;
  return <form className="config-page" onSubmit={save}>
    <div className="section-heading"><div><h1>{t('Configuration', 'הגדרות')}</h1>
      <p>{t('Contract, observation, and paper execution settings.', 'הגדרות חוזה, תצפית וביצוע מדומה.')}</p></div>
      <button className="btn primary" disabled={locked || saving}><Save size={16} />{t('Save configuration', 'שמירת הגדרות')}</button></div>
    {locked && <div className="notice"><LockKeyhole size={16} />{t('Stop the bot and close open orders or playback before editing.',
      'עצרו את הבוט וסגרו פקודות פתוחות או Replay לפני עריכה.')}</div>}
    {feedback && <div className="notice" role="status">{feedback}</div>}
    <fieldset disabled={locked || saving}>
      <section className="panel form-panel"><h2>{t('Instrument & session', 'חוזה ושעות מסחר')}</h2>
        <div className="form-grid">
<label>{t('Instrument', 'חוזה')}<select aria-label={t('Instrument', 'חוזה')} value={draft.instrument}
            onChange={(e) => set('instrument', e.target.value as Config['instrument'])}><option>NQ</option><option>MNQ</option></select></label>
          <label>{t('Expiry · YYYY-MM', 'פקיעה · YYYY-MM')}<input dir="ltr" required pattern="20[0-9]{2}-(03|06|09|12)"
            value={draft.contract_expiry} onChange={(e) => set('contract_expiry', e.target.value)} /></label>
          <label>{t('Mode', 'מצב הפעלה')}<select value={draft.mode}
            onChange={(e) => set('mode', e.target.value as Config['mode'])}>
            <option>SIMULATION</option><option>OBSERVE_ONLY</option><option disabled>LIVE · LOCKED</option>
          </select></label>
          <label>{t('Direction', 'כיוון')}<select value={draft.direction}
            onChange={(e) => set('direction', e.target.value as Config['direction'])}>
            <option>BOTH</option><option>LONG</option><option>SHORT</option>
          </select></label>
          <label>{t('Trading session', 'סשן מסחר')}<select value={draft.session}
            onChange={(e) => set('session', e.target.value as Config['session'])}><option>RTH</option><option>ETH</option></select></label>
          <label>{t('Start · Chicago', 'התחלה · שעון שיקגו')}<input type="time" value={draft.trading_start.slice(0, 5)}
            onChange={(e) => set('trading_start', e.target.value)} required /></label>
          <label>{t('End · Chicago', 'סיום · שעון שיקגו')}<input type="time" value={draft.trading_end.slice(0, 5)}
            onChange={(e) => set('trading_end', e.target.value)} required /></label>
        </div>
        <div className="frame-settings"><span>{t('Active timeframes', 'טווחי זמן פעילים')}</span>
          <div className="segmented">{frames.map((frame) => <button type="button" key={frame} onClick={() => toggle(frame)}
            aria-pressed={draft.timeframes.includes(frame)} className={draft.timeframes.includes(frame) ? 'selected' : ''}>{frame}</button>)}</div>
        </div>
      </section>
      <section className="panel form-panel"><h2>{t('Risk limits', 'מגבלות סיכון')}</h2>
        <div className="form-grid">{riskFields.map(numeric)}</div>
        <label className="check-label"><input type="checkbox" checked={draft.news_filter}
          onChange={(e) => set('news_filter', e.target.checked)} />
          {t('Require a news calendar before entry', 'דרוש לוח חדשות לפני כניסה')}</label>
        <p>{t('Maximum open positions: 1. Enabling the news filter blocks entries while a calendar is unavailable.',
          'מקסימום פוזיציות פתוחות: 1. מסנן החדשות חוסם כניסות בהיעדר לוח מורשה.')}</p>
      </section>
      <section className="panel form-panel"><h2>{t('AI & simulated fills', 'AI ומילוי מדומה')}</h2>
        <div className="form-grid">{modelFields.map(numeric)}</div>
        <p>{t('A stop order may fill beyond its trigger because of slippage or available liquidity.',
          'פקודת סטופ יכולה להתבצע מעבר למחיר ההפעלה עקב החלקה או נזילות זמינה.')}</p>
      </section>
    </fieldset>
  </form>;
}
