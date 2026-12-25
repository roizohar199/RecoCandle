import { useId, useState } from 'react';
import type { FormEvent } from 'react';
import { usd } from './i18n';
import { learningText } from './learningText';

export interface AnalysisBudget {
  limit_usd: number;
  remaining_usd: number;
  period_end: string;
  authorized: boolean;
  blocked: boolean;
}

const creditGrantsUrl = 'https://platform.openai.com/settings/organization/billing/credit-grants';

export function GrantVerification({ budget, lastModel, language, onVerified }: {
  budget: AnalysisBudget;
  lastModel?: string;
  language: 'he' | 'en';
  onVerified: (budget: AnalysisBudget) => void;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [amount, setAmount] = useState('');
  const [saving, setSaving] = useState(false);
  const [invalidAmount, setInvalidAmount] = useState(false);
  const [error, setError] = useState('');
  const [savedBalance, setSavedBalance] = useState<number | null>(null);
  const { t, model } = learningText(language);
  const expiry = new Date(budget.period_end).toLocaleDateString(language === 'he' ? 'he-IL' : 'en-US', {
    timeZone: 'Asia/Jerusalem',
  });

  async function verify(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saving) return;
    setSavedBalance(null);
    setError('');
    const dollars = amount.trim().replace(/^\$\s*/, '').replace(',', '.');
    const valid = /^\d+(?:\.\d{1,2})?$/.test(dollars) && Number(dollars) <= budget.limit_usd;
    setInvalidAmount(!valid);
    if (!valid) {
      setError(t(`Enter an amount from $0 to ${usd(budget.limit_usd)} with up to two decimal places.`,
        `הזן סכום בין 0 ל־${usd(budget.limit_usd)}, עם עד שתי ספרות אחרי הנקודה.`));
      return;
    }

    setSaving(true);
    const failure = t('The local allowance could not be updated.', 'לא ניתן היה לעדכן את המכסה המקומית.');
    try {
      const response = await fetch('/api/lean/budget/verify', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ remaining_usd: dollars, period_end: budget.period_end }),
      });
      const data = await response.json() as { analysis_budget?: AnalysisBudget; detail?: unknown };
      if (!response.ok || !data.analysis_budget) {
        throw new Error(typeof data.detail === 'string' ? data.detail : failure);
      }
      onVerified(data.analysis_budget);
      setAmount('');
      setSavedBalance(data.analysis_budget.remaining_usd);
    } catch (failureReason) {
      setError(failureReason instanceof Error && failureReason.message ? failureReason.message : failure);
    } finally {
      setSaving(false);
    }
  }

  return <>
    <div className="lean-setup workspace-actions">
      <span>{t('Bot API allocation', 'מכסת API לבוט')} · {budget.authorized
        ? <bdi>{usd(budget.remaining_usd)} / {usd(budget.limit_usd)}</bdi>
        : t('Awaiting verification of the new grant', 'ממתין לאימות יתרת ההטבה החדשה')}
        {' · '}{t('Until', 'בתוקף עד')} <bdi>{expiry}</bdi>
        {lastModel && <> · {t('Last decision source', 'מקור החלטה אחרונה')} <bdi>{model(lastModel)}</bdi></>}
      </span>
      <button className="btn secondary" type="button" aria-controls={`${id}-form`} aria-expanded={open}
        disabled={saving} onClick={() => setOpen((visible) => !visible)}>
        {t('Verify credit', 'אימות זיכוי')}
      </button>
    </div>
    <form id={`${id}-form`} className="panel form-panel" hidden={!open} aria-labelledby={`${id}-title`}
      aria-busy={saving} onSubmit={(event) => void verify(event)}>
      <h2 id={`${id}-title`}>{t('Verify the Pro credit balance', 'אימות יתרת ההטבה של Pro')}</h2>
      <p id={`${id}-instructions`}>
        {t(`Find the ${usd(budget.limit_usd)} Pro grant expiring on ${expiry} and copy its remaining Balance in USD.`,
          `מצא את הטבת Pro בסך ${usd(budget.limit_usd)} שתוקפה עד ${expiry}, והעתק את היתרה בעמודת Balance בדולרים.`)}
        {' '}{t('The entry updates the bot’s local allowance.', 'הסכום שתזין מעדכן את המכסה המקומית של הבוט.')}
      </p>
      <div className="workspace-actions">
        <a className="btn secondary" href={creditGrantsUrl} target="_blank" rel="noopener noreferrer">
          {t('Open OpenAI credit grants ↗', 'פתח את פירוט הזיכויים ב־OpenAI ↗')}
        </a>
        <label htmlFor={`${id}-amount`}>
          {t('Remaining grant (USD)', 'יתרת ההטבה בדולרים')}
          <input id={`${id}-amount`} type="text" dir="ltr" inputMode="decimal" autoComplete="off"
            placeholder="54.23" value={amount} disabled={saving} required aria-invalid={invalidAmount}
            aria-describedby={`${id}-instructions${invalidAmount ? ` ${id}-error` : ''}`}
            onChange={(event) => {
              setAmount(event.target.value);
              setInvalidAmount(false);
              setError('');
              setSavedBalance(null);
            }} />
        </label>
        <button type="submit" className="btn primary" disabled={saving || !amount.trim()}>
          {saving ? t('Saving…', 'שומר…') : t('Save verified balance', 'שמור יתרה מאומתת')}
        </button>
      </div>
      {error && <div id={`${id}-error`} className="notice error" role="alert" style={{ marginBlockStart: 12 }}>{error}</div>}
      {savedBalance !== null && <div className="notice" role="status" style={{ marginBlockStart: 12 }}>
        {t('Local balance saved', 'היתרה המקומית נשמרה')} <bdi>{usd(savedBalance)}</bdi>
      </div>}
    </form>
  </>;
}
