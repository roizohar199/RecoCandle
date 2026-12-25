// The historical archive reconciles some missing fills and fees. It owns its
// existing Israel dates. Only actual journal entries supply the other dates.
export interface PerformanceRow {
  key: string;
  entries: number;
  closed: number;
  wins: number;
  losses: number;
  flat: number;
  gross_usd: number;
  net_count: number;
  net_usd: number | null;
  detail?: {
    winsCents: number;
    lossesCents: number;
    feesCents: number;
    sizes: Record<string, { count: number; cents: number }>;
  };
}

interface JournalEntry {
  id: string;
  decided_at: string;
  symbol: string;
  closed: boolean;
  gross_pnl_usd: number | null;
  quantity?: number | null;
}

const israel = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Jerusalem', year: 'numeric', month: '2-digit', day: '2-digit',
});
export const israelDay = (iso: string) => israel.format(new Date(iso));
const roundTripCents = 310; // Same per-contract estimate as learning._history.

function emptyDay(key: string): PerformanceRow {
  return { key, entries: 0, closed: 0, wins: 0, losses: 0, flat: 0, gross_usd: 0, net_count: 0, net_usd: null };
}

export function groupJournal(entries: JournalEntry[]): PerformanceRow[] {
  const groups = new Map<string, PerformanceRow>();
  const ids = new Set<string>();
  for (const entry of entries) {
    if (!entry.id || !entry.symbol || !entry.decided_at) throw new Error('Invalid journal record');
    if (ids.has(entry.id) || !/^(?:[^:]+:)?NQ(?:[HMUZ]\d{2,4}|1!)?$/.test(entry.symbol)) continue;
    ids.add(entry.id);
    const key = israelDay(entry.decided_at);
    const day = groups.get(key) ?? emptyDay(key);
    groups.set(key, day);
    day.entries++;
    const gross = entry.gross_pnl_usd;
    if (!entry.closed || gross == null || !Number.isFinite(gross)) continue;
    day.closed++;
    const cents = Math.round(gross * 100);
    if (cents > 0) day.wins++;
    else if (cents < 0) day.losses++;
    else day.flat++;
    day.gross_usd = (Math.round(day.gross_usd * 100) + cents) / 100;
    const qty = entry.quantity;
    const detail = day.detail ??= { winsCents: 0, lossesCents: 0, feesCents: 0, sizes: {} };
    detail.winsCents += Math.max(0, cents);
    detail.lossesCents += Math.min(0, cents);
    const known = qty != null && Number.isSafeInteger(qty) && qty > 0;
    const size = detail.sizes[known ? String(qty) : 'unknown'] ??= { count: 0, cents: 0 };
    size.count++;
    size.cents += cents;
    if (known) {
      detail.feesCents += roundTripCents * qty;
      day.net_count++;
      day.net_usd = (Math.round((day.net_usd ?? 0) * 100) + cents - roundTripCents * qty) / 100;
    }
  }
  return [...groups.values()];
}

export function dailyRows(archive: PerformanceRow[], journal: PerformanceRow[], today: string) {
  const days = new Map<string, PerformanceRow>([[today, emptyDay(today)]]);
  for (const day of journal) days.set(day.key, day);
  for (const day of archive) days.set(day.key, day);
  return [...days.values()].sort((a, b) => b.key.localeCompare(a.key));
}

// Pages are newest first. Stop at the settled archive rather than downloading
// all the old orders again. A moving page boundary can repeat an entry.
export async function readJournal(archiveEnd: string, signal: AbortSignal): Promise<PerformanceRow[]> {
  const entries: JournalEntry[] = [];
  for (let page = 1; ; page++) {
    const response = await fetch('/api/lean/entries?page=' + page, { cache: 'no-store', signal });
    if (!response.ok) throw new Error('Journal unavailable');
    const data = await response.json();
    if (!Array.isArray(data.entries) || typeof data.has_more !== 'boolean' || (data.has_more && !data.entries.length)) {
      throw new Error('Incomplete journal page');
    }
    for (const entry of data.entries as JournalEntry[]) {
      if (archiveEnd && israelDay(entry.decided_at) <= archiveEnd) return groupJournal(entries);
      entries.push(entry);
    }
    if (!data.has_more) return groupJournal(entries);
  }
}
