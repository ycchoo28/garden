<script setup lang="ts">
import Dialog from 'primevue/dialog';

import type { NextStep } from './nextSteps';

// The dialog that offers one next step right after the person's own action (docs/ui.md).
// "Open the step" only hands the step to the page, which shows its form. It never runs the step.
const props = defineProps<{ step: NextStep | null }>();
const emit = defineEmits<{ open: [step: NextStep]; later: [step: NextStep] }>();

function open() {
  if (props.step) emit('open', props.step);
}

function later() {
  if (props.step) emit('later', props.step);
}
</script>

<template>
  <Dialog
    :visible="step !== null"
    modal
    :header="step?.label"
    :closable="false"
    class="w-full max-w-md"
  >
    <p class="text-sm">
      {{ step?.reason }}
    </p>
    <p
      v-if="step?.critical"
      class="mt-2 text-sm text-muted"
    >
      You confirm this step before it runs.
    </p>
    <template #footer>
      <button
        type="button"
        class="rounded-lg border border-line px-4 py-2 text-sm font-medium"
        @click="later"
      >
        Later
      </button>
      <button
        type="button"
        class="rounded-lg bg-primary px-4 py-2 font-semibold text-primary-contrast"
        @click="open"
      >
        Open the step
      </button>
    </template>
  </Dialog>
</template>
