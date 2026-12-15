import { describe, expect, it } from 'bun:test';

import { type NextStep, rememberLater, stepToOffer } from './nextSteps';

function memoryStore() {
  const values = new Map<string, string>();
  return {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => {
      values.set(key, value);
    },
  };
}

function step(kind: string): NextStep {
  return {
    kind,
    operation: `example.record.${kind}`,
    arguments: { record_id: 'r1' },
    label: 'Label',
    reason: 'Reason',
    critical: false,
    person_only: false,
    needs: [],
  };
}

describe('stepToOffer', () => {
  it('offers a step only when there is exactly one', () => {
    const store = memoryStore();
    expect(stepToOffer(store, 'r1', 'ready', [])).toBeNull();
    expect(stepToOffer(store, 'r1', 'ready', [step('send')])?.kind).toBe('send');
    expect(stepToOffer(store, 'r1', 'ready', [step('send'), step('close')])).toBeNull();
  });

  it('remembers "Later" for the record and kind until the state changes', () => {
    const store = memoryStore();
    rememberLater(store, 'r1', 'draft', 'check');
    expect(stepToOffer(store, 'r1', 'draft', [step('check')])).toBeNull();
    expect(stepToOffer(store, 'r2', 'draft', [step('check')])?.kind).toBe('check');
    expect(stepToOffer(store, 'r1', 'draft', [step('attach')])?.kind).toBe('attach');
    expect(stepToOffer(store, 'r1', 'ready', [step('check')])?.kind).toBe('check');
  });

  it('forgets a "Later" from an earlier state', () => {
    const store = memoryStore();
    rememberLater(store, 'r1', 'draft', 'check');
    rememberLater(store, 'r1', 'ready', 'send');
    expect(stepToOffer(store, 'r1', 'draft', [step('check')])?.kind).toBe('check');
  });

  it('ignores a value it cannot read', () => {
    const store = memoryStore();
    store.setItem('garden.next-step.later:r1', 'not json');
    expect(stepToOffer(store, 'r1', 'draft', [step('check')])?.kind).toBe('check');
  });
});
