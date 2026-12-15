import { describe, expect, it } from 'bun:test';

import { zClaimsClaimListQuery } from '../../../api/generated/zod.gen';
import {
  addressOf,
  apiQueryOf,
  CLAIM_PAGE_SIZE,
  lastPage,
  MAX_OFFSET,
  offsetOf,
  readListState,
  reachableRows,
} from './listState';

describe('claim list state', () => {
  it('reads the page and the filters from the address, and writes them back', () => {
    const query = { page: '3', search: 'visit', from: '2026-10-01', to: '2026-10-31' };
    expect(addressOf(readListState(query))).toEqual(query);
  });

  it('leaves the first page and empty filters out of the address', () => {
    expect(addressOf(readListState({ page: '1', search: '  ' }))).toEqual({});
  });

  it('ignores values that make no sense', () => {
    const state = readListState({ page: '-2', search: ['a', 'b'], from: '2026-02-31', to: 'soon' });
    expect(state).toEqual({ page: 1, search: '', from: '', to: '' });
    expect(readListState({ page: '1.5' }).page).toBe(1);
  });

  it('asks the API for whole days, the last one included', () => {
    const query = apiQueryOf(readListState({ page: '2', from: '2026-10-01', to: '2026-10-31' }));
    expect(query).toEqual({
      limit: 25,
      offset: 25,
      created_from: new Date(2026, 9, 1).toISOString(),
      created_to: new Date(2026, 10, 1).toISOString(),
    });
  });

  it('never asks for an offset that the API refuses', () => {
    expect(offsetOf(5000)).toBe(10_000);
    expect(reachableRows(20_000)).toBe(10_025);
    expect(lastPage(20_000)).toBe(401);
  });

  it('keeps the same page size and maximum offset as the API contract', () => {
    const accepts = (offset: number) =>
      zClaimsClaimListQuery.safeParse({ limit: CLAIM_PAGE_SIZE, offset }).success;
    expect(accepts(MAX_OFFSET)).toBe(true);
    expect(accepts(MAX_OFFSET + 1)).toBe(false);
  });

  it('has a first page even when nothing matches', () => {
    expect(lastPage(0)).toBe(1);
    expect(lastPage(26)).toBe(2);
  });
});
