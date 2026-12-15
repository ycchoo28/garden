// What the claim list shows, as the address holds it: the page and the filters. Keeping them in the
// address means that going back from a claim, reloading or sharing a link shows the same list.

export const CLAIM_PAGE_SIZE = 25;
// The API refuses an offset beyond this, so later pages cannot be opened. A test holds it to the
// `offset` maximum of the generated contract.
export const MAX_OFFSET = 10_000;
const MAX_SEARCH_LENGTH = 200;

export interface ClaimFilters {
  search: string;
  // Days as YYYY-MM-DD in the person's own time zone, or '' for no limit. Both days are included.
  from: string;
  to: string;
}

export interface ClaimListState extends ClaimFilters {
  page: number;
}

type AddressQuery = Record<string, unknown>;

function text(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function day(value: unknown): string {
  const found = /^(\d{4})-(\d{2})-(\d{2})$/.exec(text(value));
  if (!found) return '';
  const [whole, year, month, date] = found;
  if (Number(year) < 1900 || Number(year) > 9998) return '';
  const read = new Date(Number(year), Number(month) - 1, Number(date));
  return read.getMonth() === Number(month) - 1 && read.getDate() === Number(date) ? whole : '';
}

// Anything the address holds that makes no sense is left out, so an edited link never breaks the page.
export function readListState(query: AddressQuery): ClaimListState {
  const page = Number(text(query.page));
  return {
    page: Number.isSafeInteger(page) && page > 1 ? page : 1,
    search: text(query.search).trim().slice(0, MAX_SEARCH_LENGTH),
    from: day(query.from),
    to: day(query.to),
  };
}

export function addressOf(state: ClaimListState): Record<string, string> {
  const query: Record<string, string> = {};
  if (state.search) query.search = state.search;
  if (state.from) query.from = state.from;
  if (state.to) query.to = state.to;
  if (state.page > 1) query.page = String(state.page);
  return query;
}

export function hasFilters(filters: ClaimFilters): boolean {
  return Boolean(filters.search || filters.from || filters.to);
}

export function offsetOf(page: number): number {
  return Math.min((page - 1) * CLAIM_PAGE_SIZE, MAX_OFFSET);
}

// The rows that page numbers can reach.
export function reachableRows(total: number): number {
  return Math.min(total, MAX_OFFSET + CLAIM_PAGE_SIZE);
}

export function lastPage(total: number): number {
  return Math.max(1, Math.ceil(reachableRows(total) / CLAIM_PAGE_SIZE));
}

// Midnight at the start of the day, `daysLater` days on, in the person's own time zone.
function midnight(value: string, daysLater = 0): string {
  const at = new Date(`${value}T00:00:00`);
  at.setDate(at.getDate() + daysLater);
  return at.toISOString();
}

export function apiQueryOf(state: ClaimListState) {
  return {
    limit: CLAIM_PAGE_SIZE,
    offset: offsetOf(state.page),
    ...(state.search ? { search: state.search } : {}),
    ...(state.from ? { created_from: midnight(state.from) } : {}),
    // The API leaves out its end time, so ask for everything before the next day starts.
    ...(state.to ? { created_to: midnight(state.to, 1) } : {}),
  };
}
