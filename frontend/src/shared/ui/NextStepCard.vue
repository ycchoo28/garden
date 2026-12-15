<script setup lang="ts">
import type { NextStep } from './nextSteps';
import SectionCard from './SectionCard.vue';

// Every next step the server offers for the record, so a closed dialog is never lost (docs/ui.md).
// Each button opens its step, as the dialog does. An empty list means no step is obvious.
defineProps<{ steps: readonly NextStep[] }>();
const emit = defineEmits<{ open: [step: NextStep] }>();
</script>

<template>
  <SectionCard title="Next step">
    <ul
      v-if="steps.length"
      class="space-y-3"
    >
      <li
        v-for="step in steps"
        :key="step.kind"
        class="flex flex-wrap items-center justify-between gap-3"
      >
        <p class="min-w-0 flex-1 text-sm text-muted">
          {{ step.reason }}
          <span v-if="step.person_only"> Only a person can take this step.</span>
          <span v-if="step.critical"> You confirm it before it runs.</span>
        </p>
        <button
          type="button"
          class="rounded-lg border border-line px-4 py-2 text-sm font-medium"
          @click="emit('open', step)"
        >
          {{ step.label }}
        </button>
      </li>
    </ul>
    <p
      v-else
      class="text-sm text-muted"
    >
      No step is obvious right now.
    </p>
  </SectionCard>
</template>
