import { usd } from './i18n';
import type { Language } from './store';

export type { Language };
export type Side = 'BUY' | 'SELL' | 'WAIT';

export const adaptiveStatuses: Record<string, [string, string]> = {
  adaptive_review: ['Checking with the model selected for this setup', 'מבקש אישור מהמודל שנבחר לסטאפ'],
  adaptive_veto: ['The selected model did not confirm the entry', 'המודל שנבחר לא אישר את הכניסה'],
  adaptive_filter: ['The validated entry filter skipped this signal', 'מסנן הכניסה שעבר אימות חסם את האיתות'],
  adaptive_pacing: ['The selected model is cooling down or has reached its daily limit',
    'המודל שנבחר ממתין בין פניות או הגיע למכסה היומית'],
  adaptive_unavailable: ['Model confirmation unavailable. Entry skipped.', 'אישור המודל אינו זמין. הבוט דילג על הכניסה.'],
  adaptive_conflict: ['Conflicting trade directions. Entry skipped.', 'האיתותים מצביעים על כיוונים מנוגדים. הבוט דילג על הכניסה.'],
  risk_limit: ['Entry blocked by the risk check', 'בדיקת הסיכון חסמה כניסה'],
  adaptive_bracket: ['Entry skipped. The order ticket or exits could not be verified.',
    'הבוט דילג על הכניסה כי לא הצליח לאמת את הפקודה וההגנות.'],
  adaptive_protection: ['Check TradingView now. New entries are blocked.',
    'בדוק עכשיו את TradingView. הבוט חסם כניסות נוספות.'],
};

const setups: Record<string, [string, string]> = {
  absorption: ['RoiNQ absorption', 'ספיגת RoiNQ'], prior_high_short: ['Prior high false breakout', 'פריצת שווא של שיא אתמול'],
  breakout: ['Breakout', 'פריצה'], retest: ['Retest', 'ריטסט'], pullback: ['Pullback', 'תיקון במגמה'],
  reversal: ['Reversal', 'היפוך'], range: ['Range', 'מסחר בטווח'], other: ['Other', 'אחר'],
  sir: ['SIR', 'היפוך מבנה SIR'], breaker_block: ['Breaker Block', 'ריטסט Breaker Block'],
  dalton_acceptance: ['Dalton value acceptance', 'דלטון · קבלה מחוץ לערך'],
  dalton_rejection: ['Dalton value rejection', 'דלטון · דחייה חזרה לערך'],
  validated_setup: ['Validated setup', 'סטאפ מאומת'], sweep: ['False breakout', 'פריצת שווא'],
  vwap_cross: ['VWAP cross', 'חציית VWAP'], engulfing: ['Engulfing candle', 'נר בולע'],
};
const models = new Map([
  ['roi_nq_v11', 'ROI NQ v11'],
  ['gpt-4.1-mini', 'GPT-4.1 Mini'], ['gpt-4.1-mini-2025-04-14', 'GPT-4.1 Mini'], ['gpt-6.2-astra', 'Astra LOW'],
]);
const stamp = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Asia/Jerusalem', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit',
});
export function timestamp(value: string) {
  const date = Date.parse(value);
  return Number.isFinite(date) ? stamp.format(date) : '—';
}

export function Money({ amount }: { amount: number | null }) {
  return <bdi dir="ltr" className={amount ? (amount > 0 ? 'positive' : 'negative') : undefined}>
    {amount == null ? '—' : (amount > 0 ? '+' : '') + usd(amount)}
  </bdi>;
}

export function learningText(language: Language) {
  const lang = language === 'he' ? 1 : 0;
  const t = (en: string, he: string) => lang ? he : en;
  const side = (s: Side) => s === 'BUY' ? t('Long', 'לונג') : s === 'SELL' ? t('Short', 'שורט') : 'WAIT';
  const setup = (id: string | null) => id ? setups[id]?.[lang] ?? id : '—';
  const model = (id: string | null) => id === 'prior_high_rule' ? t('15s rule', 'כלל 15 שנ׳')
    : id === 'sir' || id === 'breaker_block' || id === 'dalton_acceptance' || id === 'dalton_rejection'
      ? t('Local rule', 'כלל מקומי')
    : id === 'validated_setup' ? t('Validated setup rule', 'כלל של סטאפ מאומת')
    : id === 'local' ? t('Local rule', 'כלל מקומי') : id ? models.get(id) ?? id : '—';
  return { lang, t, side, setup, model };
}
