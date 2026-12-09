<script setup lang="ts">
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/vue-query';
import Paginator from 'primevue/paginator';
import { computed, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';

import {
  claimsClaimCreateMutation,
  claimsClaimListOptions,
} from '../../../api/generated/@tanstack/vue-query.gen';
import { problemMessage } from '../../../shared/problem';
import { PageHeader, SectionCard } from '../../../shared/ui';
import ClaimStatus from '../ClaimStatus.vue';
import { formatAmount } from '../format';
import {
  addressOf,
  apiQueryOf,
  CLAIM_PAGE_SIZE,
  type ClaimFilters,
  hasFilters,
  lastPage,
  offsetOf,
  reachableRows,
  readListState,
} from './listState';

const route = useRoute();
const router = useRouter();
const queryClient = useQueryClient();

const state = computed(() => readListState(route.query));
const { data, isPending, isError, isPlaceholderData, error } = useQuery(
  computed(() => ({
    ...claimsClaimListOptions({ query: apiQueryOf(state.value) }),
    // Keep the old rows on screen while the next page loads, so the list does not jump.
    placeholderData: keepPreviousData,
  })),
);
const claims = computed(() => data.value?.items ?? []);
const total = computed(() => data.value?.total ?? 0);
const filtered = computed(() => hasFilters(state.value));
const range = computed(() => {
  const first = offsetOf(state.value.page) + 1;
  return `Showing ${first}-${first + claims.value.length - 1} of ${total.value}`;
});

// A page can stop existing: an old link, or fewer claims than before. Show the last page instead.
watch([data, state], () => {
  if (route.name !== 'claims' || !data.value || isPlaceholderData.value) return;
  const last = lastPage(total.value);
  if (state.value.page > last) {
    void router.replace({ query: addressOf({ ...state.value, page: last }) });
  }
}, { immediate: true });

function showPage(page: number): void {
  void router.push({ query: addressOf({ ...state.value, page }) });
}

// What the filter fields hold until the person applies it.
const draft = ref<ClaimFilters>({ search: '', from: '', to: '' });
watch(
  () => [state.value.search, state.value.from, state.value.to] as const,
  ([search, from, to]) => {
    draft.value = { search, from, to };
  },
  { immediate: true },
);

// A changed filter starts again at the first page. Applying the same filters keeps the page.
function applyFilters(filters: ClaimFilters): void {
  const next = readListState({ ...filters });
  const current = state.value;
  if (next.search === current.search && next.from === current.from && next.to === current.to) return;
  void router.push({ query: addressOf(next) });
}

const title = ref('');
const create = useMutation({
  ...claimsClaimCreateMutation(),
  onSuccess: async (detail) => {
    await queryClient.invalidateQueries({ queryKey: claimsClaimListOptions().queryKey });
    await router.push({ name: 'claim', params: { id: detail.claim.id } });
  },
});

const canCreate = computed(() => title.value.trim().length > 0 && !create.isPending.value);

function startClaim(): void {
  if (!canCreate.value) return;
  create.mutate({ body: { title: title.value.trim() } });
}
</script>

<template>
  <PageHeader
    title="Claims"
    description="Your expense claims, and your department's claims if you manage one."
  />
  <div class="grid gap-6 lg:grid-cols-[minmax(0,1fr)_20rem]">
    <SectionCard
      title="Claims"
      flush
    >
      <form
        class="flex flex-wrap items-end gap-3 border-b border-line px-5 py-4"
        role="search"
        aria-label="Filter claims"
        @submit.prevent="applyFilters(draft)"
      >
        <label class="block min-w-48 flex-1">
          <span class="mb-1 block text-sm font-medium">Search title or claimant</span>
          <input
            v-model="draft.search"
            type="search"
            maxlength="200"
            class="w-full rounded-lg border border-line-strong bg-surface px-3 py-2"
          >
        </label>
        <label class="block">
          <span class="mb-1 block text-sm font-medium">Created from</span>
          <input
            v-model="draft.from"
            type="date"
            class="rounded-lg border border-line-strong bg-surface px-3 py-2"
          >
        </label>
        <label class="block">
          <span class="mb-1 block text-sm font-medium">Created to</span>
          <input
            v-model="draft.to"
            type="date"
            class="rounded-lg border border-line-strong bg-surface px-3 py-2"
          >
        </label>
        <button
          type="submit"
          class="rounded-lg border border-line-strong px-4 py-2 font-medium hover:bg-surface-hover"
        >
          Apply
        </button>
        <button
          v-if="filtered"
          type="button"
          class="rounded-lg px-3 py-2 text-muted hover:bg-surface-hover"
          @click="applyFilters({ search: '', from: '', to: '' })"
        >
          Clear
        </button>
      </form>
      <p
        v-if="isPending"
        class="p-5 text-muted"
      >
        Loading claims.
      </p>
      <p
        v-else-if="isError"
        role="alert"
        class="p-5 text-danger-fg"
      >
        {{ problemMessage(error) }}
      </p>
      <p
        v-else-if="!total"
        class="p-5 text-muted"
      >
        {{ filtered ? 'No claims match these filters.' : 'No claims yet. Start one with the form.' }}
      </p>
      <p
        v-else-if="!claims.length"
        class="p-5 text-muted"
      >
        Loading claims.
      </p>
      <template v-else>
        <ul class="divide-y divide-line">
          <li
            v-for="claim in claims"
            :key="claim.id"
          >
            <RouterLink
              :to="{ name: 'claim', params: { id: claim.id } }"
              class="flex flex-wrap items-center gap-x-4 gap-y-2 px-5 py-4 hover:bg-surface-hover"
            >
              <span class="min-w-0 flex-1">
                <span class="block truncate font-medium">{{ claim.title }}</span>
                <span class="block text-sm text-muted">
                  {{ claim.claimant_name }} · {{ claim.department_code }}
                </span>
              </span>
              <ClaimStatus :status="claim.status" />
              <span class="w-28 text-right font-medium tabular-nums">{{ formatAmount(claim.total) }}</span>
            </RouterLink>
          </li>
        </ul>
        <div class="flex flex-wrap items-center justify-between gap-3 border-t border-line px-5 py-3">
          <p
            class="text-sm text-muted tabular-nums"
            role="status"
          >
            {{ range }} · Page {{ state.page }} of {{ lastPage(total) }}
            <span v-if="total > reachableRows(total)">· Narrow the filters to reach older claims.</span>
          </p>
          <nav aria-label="Claim pages">
            <Paginator
              :first="offsetOf(state.page)"
              :rows="CLAIM_PAGE_SIZE"
              :total-records="reachableRows(total)"
              :always-show="false"
              template="FirstPageLink PrevPageLink PageLinks NextPageLink LastPageLink"
              @page="showPage($event.page + 1)"
            />
          </nav>
        </div>
      </template>
    </SectionCard>

    <SectionCard
      title="New claim"
      description="Give the claim a name, then add its lines and receipts."
    >
      <form
        class="space-y-4"
        @submit.prevent="startClaim"
      >
        <label class="block">
          <span class="mb-1 block text-sm font-medium">Claim title</span>
          <input
            v-model="title"
            type="text"
            maxlength="200"
            required
            class="w-full rounded-lg border border-line-strong bg-surface px-3 py-2"
            placeholder="Client visit, Penang"
          >
        </label>
        <button
          type="submit"
          class="rounded-lg bg-primary px-4 py-2 font-medium text-primary-contrast hover:bg-primary-hover disabled:opacity-60"
          :disabled="!canCreate"
        >
          Create draft
        </button>
        <p
          v-if="create.isError.value"
          role="alert"
          class="text-sm text-danger-fg"
        >
          {{ problemMessage(create.error.value) }}
        </p>
      </form>
    </SectionCard>
  </div>
</template>
