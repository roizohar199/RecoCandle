import { useDesk } from './store';

export function useTranslation() {
  const language = useDesk((s) => s.language);
  return (en: string, he: string) => language === 'he' ? he : en;
}

export const usd = (value: number | null | undefined) => value == null ? '—' :
  new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(value);
export const number = (value: number | null | undefined, digits = 2) => value == null ? '—' :
  new Intl.NumberFormat('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits }).format(value);
export const readable = (value: string | null | undefined) => value?.replaceAll('_', ' ') ?? '—';
export const timestamp = (value: string | undefined) => value ?
  new Intl.DateTimeFormat('en-GB', { timeZone: 'UTC', timeStyle: 'medium', hour12: false }).format(new Date(value)) : '—';
