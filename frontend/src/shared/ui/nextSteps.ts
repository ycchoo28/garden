// Next steps the server offers for a record (ADR 0033, docs/ui.md "Offer the next step").
// The screen never works a step out. It shows what the server sent and remembers "Later".

// The shape every module's `next_steps` item has. `kind` is each module's closed set.
export interface NextStep {
  kind: string;
  operation: string;
  arguments: Record<string, string>;
  label: string;
  reason: string;
  critical: boolean;
  person_only: boolean;
  needs: string[];
}

// The part of `localStorage` used here, so a test can pass a map.
export type LaterStore = Pick<Storage, 'getItem' | 'setItem'>;

const PREFIX = 'garden.next-step.later:';

interface Remembered {
  state: string;
  kinds: string[];
}

function read(store: LaterStore, recordId: string, state: string): string[] {
  try {
    const value = JSON.parse(store.getItem(PREFIX + recordId) ?? 'null') as Remembered | null;
    // A "Later" holds only while the record stays in the state it was given in.
    return value && value.state === state ? value.kinds : [];
  } catch {
    return [];
  }
}

// Remember that the person chose "Later" for this step, until the record's state changes.
export function rememberLater(store: LaterStore, recordId: string, state: string, kind: string): void {
  const kinds = read(store, recordId, state);
  if (!kinds.includes(kind)) kinds.push(kind);
  store.setItem(PREFIX + recordId, JSON.stringify({ state, kinds } satisfies Remembered));
}

// The step to offer in a dialog right after the person's own action: only when there is exactly
// one step and the person did not choose "Later" for it in this state.
export function stepToOffer<T extends NextStep>(
  store: LaterStore,
  recordId: string,
  state: string,
  steps: readonly T[],
): T | null {
  const step = steps.length === 1 ? steps[0] : undefined;
  if (!step) return null;
  return read(store, recordId, state).includes(step.kind) ? null : step;
}
