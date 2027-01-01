<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type {
  BankTransaction,
  MatchCandidate,
  MatchVoucherSelection,
} from "@/types/bankRec";
import { deskRoute } from "@/utils/desk";
import { formatDate, formatMoney } from "@/utils/format";
import { isFullyAllocated, isOffset, planMatch } from "@/utils/matchAllocation";
import EmptyState from "@/components/EmptyState.vue";
import ErrorState from "@/components/ErrorState.vue";
import LoadingState from "@/components/LoadingState.vue";
import Check from "~icons/lucide/check";
import CheckCircle2 from "~icons/lucide/check-circle-2";
import ExternalLink from "~icons/lucide/external-link";
import RefreshCcw from "~icons/lucide/refresh-cw";
import Search from "~icons/lucide/search";

const props = defineProps<{
  transaction?: BankTransaction;
  candidates: MatchCandidate[];
  loading?: boolean;
  submitting?: boolean;
  error?: string;
  submitError?: string;
  currency?: string;
}>();

const emit = defineEmits<{
  refresh: [];
  submit: [vouchers: MatchVoucherSelection[]];
}>();

const selectedKeys = ref<string[]>([]);
const amounts = ref<Record<string, string>>({});
const search = ref("");

const filteredCandidates = computed(() => {
  const term = search.value.trim().toLowerCase();
  if (!term) {
    return props.candidates;
  }
  return props.candidates.filter((candidate) =>
    candidateSearchText(candidate).includes(term)
  );
});
const selectedCandidates = computed(() =>
  props.candidates.filter((candidate) => selectedKeys.value.includes(candidate.key))
);

const allocatableAmount = computed(() =>
  Math.max(0, props.transaction?.unallocated_amount ?? 0)
);
const plan = computed(() =>
  planMatch(selectedCandidates.value, amounts.value, allocatableAmount.value, props.transaction)
);
const canSubmit = computed(
  () => Boolean(plan.value.vouchers.length) && !plan.value.error
);
const fullyAllocated = computed(
  () => canSubmit.value && props.transaction && isFullyAllocated(props.transaction, plan.value.total)
);

function allocationAmount(candidate: MatchCandidate) {
  return plan.value.amounts[candidate.key] ??
    Math.min(Math.abs(candidate.amount), allocatableAmount.value);
}

function confidenceDotClass(confidence: MatchCandidate["confidence"]) {
  if (confidence === "high") {
    return "bg-surface-green-3";
  }
  if (confidence === "medium") {
    return "bg-surface-amber-3";
  }
  return "bg-bank-subtle";
}

function confidenceLabel(confidence: MatchCandidate["confidence"]) {
  if (confidence === "high") {
    return "High confidence";
  }
  if (confidence === "medium") {
    return "Medium confidence";
  }
  return "Low confidence";
}

function candidateSearchText(candidate: MatchCandidate) {
  return [
    candidate.voucher_name,
    candidate.voucher_type,
    candidate.source_type,
    candidate.reference_number,
    candidate.party_name,
    candidate.party,
    candidate.party_type,
    candidate.posting_date,
    candidate.reference_date,
    formatDate(candidate.posting_date),
    formatDate(candidate.reference_date),
    candidate.amount,
    formatMoney(candidate.amount, candidate.currency || props.currency),
    candidate.currency,
    confidenceLabel(candidate.confidence),
    ...candidate.reasons,
  ]
    .filter((value) => value !== undefined && value !== null)
    .join(" ")
    .toLowerCase();
}

function toggleCandidate(candidate: MatchCandidate, checked: boolean) {
  if (checked && !selectedKeys.value.includes(candidate.key)) {
    selectedKeys.value = [...selectedKeys.value, candidate.key];
  }
  if (!checked) {
    selectedKeys.value = selectedKeys.value.filter((key) => key !== candidate.key);
  }
}

function voucherUrl(candidate: MatchCandidate) {
  return deskRoute(candidate.voucher_type, candidate.voucher_name);
}

function submit() {
  if (!canSubmit.value || props.submitting) {
    return;
  }

  emit("submit", plan.value.vouchers);
}

watch(
  () => props.candidates,
  (candidates) => {
    amounts.value = {};

    const topRank = Math.max(0, ...candidates.map((candidate) => candidate.rank));
    const topCandidates = candidates.filter(
      (candidate) => candidate.rank === topRank && candidate.confidence === "high"
    );
    selectedKeys.value = topCandidates.length === 1 ? [topCandidates[0].key] : [];
    search.value = "";
  },
  { immediate: true }
);
</script>

<template>
  <div class="flex min-h-0 flex-1 flex-col">
    <div class="flex items-center justify-between gap-3 border-b border-bank-line px-4 py-3">
      <div>
        <div class="text-base font-semibold text-bank-ink">Match</div>
        <div class="text-sm tabular-nums text-bank-muted">
          {{ search ? `${filteredCandidates.length} of ${candidates.length}` : candidates.length }} candidates
        </div>
      </div>
      <Button variant="subtle" :loading="loading" @click="$emit('refresh')">
        <template #prefix>
          <RefreshCcw class="h-4 w-4" />
        </template>
        Refresh
      </Button>
    </div>

    <LoadingState v-if="loading" label="Loading candidates" />
    <ErrorState
      v-else-if="error"
      :message="error"
      can-retry
      @retry="$emit('refresh')"
    />
    <EmptyState
      v-else-if="!transaction"
      title="No transaction selected"
      detail="Select a bank transaction from the list."
    />
    <EmptyState
      v-else-if="!candidates.length"
      title="No match candidates"
      detail="Use Create when no existing document matches this bank transaction."
    />

    <template v-else>
      <div class="border-b border-bank-line px-4 py-3">
        <div class="relative">
          <Search class="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-bank-muted" />
          <input
            v-model="search"
            class="h-9 w-full rounded-md border border-bank-line bg-bank-panel pl-9 pr-3 text-sm outline-none focus:border-bank-accent focus:ring-2 focus:ring-bank-accent-soft"
            type="search"
            aria-label="Search match candidates"
            placeholder="Search documents, references, parties, dates, amounts"
          />
        </div>
      </div>

      <EmptyState
        v-if="!filteredCandidates.length"
        class="min-h-0 flex-1"
        title="No candidates match search"
        detail="Change the search term or refresh candidates."
      />

      <div v-else class="bank-rec-scrollbar min-h-0 flex-1 overflow-auto">
        <table class="min-w-full divide-y divide-bank-line text-sm">
          <thead class="sticky top-0 bg-bank-muted-surface text-left text-xs font-medium uppercase tracking-wide text-bank-muted">
            <tr>
              <th class="w-10 px-4 py-3"></th>
              <th class="px-4 py-3">Document</th>
              <th class="px-4 py-3">Reference</th>
              <th class="px-4 py-3">Date</th>
              <th class="px-4 py-3 text-right">Amount</th>
              <th class="px-4 py-3 text-right">Allocate</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-bank-line bg-bank-panel">
            <tr
              v-for="candidate in filteredCandidates"
              :key="candidate.key"
              :class="selectedKeys.includes(candidate.key) ? 'bg-bank-accent-soft' : ''"
            >
              <td class="px-4 py-3 align-top">
                <input
                  class="h-4 w-4 rounded border-bank-line text-bank-accent"
                  type="checkbox"
                  :aria-label="`Select ${candidate.voucher_name}`"
                  :checked="selectedKeys.includes(candidate.key)"
                  @change="toggleCandidate(candidate, ($event.target as HTMLInputElement).checked)"
                />
              </td>
              <td class="max-w-[260px] px-4 py-3 align-top">
                <a
                  class="inline-flex max-w-full items-center gap-2 truncate font-medium text-bank-accent"
                  :href="voucherUrl(candidate)"
                  target="_blank"
                  rel="noreferrer"
                >
                  <span class="truncate">
                  {{ candidate.voucher_name }}
                  </span>
                  <ExternalLink class="h-3.5 w-3.5 shrink-0" />
                </a>
                <div class="mt-1.5">
                  <span class="inline-flex items-center gap-1.5 text-xs font-semibold">
                    <span
                      class="h-2 w-2 rounded-full"
                      :class="confidenceDotClass(candidate.confidence)"
                    />
                    {{ confidenceLabel(candidate.confidence) }}
                  </span>
                </div>
                <div class="mt-1.5 flex flex-wrap gap-1">
                  <Badge
                    v-for="reason in candidate.reasons"
                    :key="reason"
                    theme="gray"
                  >
                    {{ reason }}
                  </Badge>
                </div>
                <div class="mt-1 text-xs text-bank-muted">
                  {{ candidate.is_internal_transfer ? "Internal Transfer" : candidate.voucher_type }}
                </div>
              </td>
              <td class="max-w-[180px] px-4 py-3 align-top text-bank-ink">
                <div class="truncate">{{ candidate.reference_number || "Not set" }}</div>
                <div class="truncate text-xs text-bank-muted">
                  {{ candidate.party_name || candidate.party || "No party" }}
                </div>
              </td>
              <td class="px-4 py-3 align-top tabular-nums text-bank-ink">
                {{ formatDate(candidate.posting_date || candidate.reference_date) }}
              </td>
              <td class="px-4 py-3 text-right align-top font-medium tabular-nums text-bank-ink">
                {{ formatMoney(candidate.amount, candidate.currency || currency) }}
              </td>
              <td class="px-4 py-3 text-right align-top">
                <input
                  :value="candidate.is_internal_transfer
                    ? allocationAmount(candidate)
                    : (amounts[candidate.key] ?? allocationAmount(candidate))"
                  :readonly="candidate.is_internal_transfer"
                  :aria-label="`Allocation for ${candidate.voucher_name}`"
                  @input="amounts[candidate.key] = ($event.target as HTMLInputElement).value"
                  class="h-9 w-28 rounded-md border border-bank-line bg-bank-panel px-2 text-right text-sm tabular-nums outline-none focus:border-bank-accent focus:ring-2 focus:ring-bank-accent-soft"
                  type="number"
                  min="0.01"
                  step="0.01"
                />
                <div v-if="candidate.is_internal_transfer" class="mt-1 text-xs text-bank-muted">
                  Automatic amount
                </div>
                <div v-else-if="isOffset(candidate, transaction.direction)" class="mt-1 text-xs text-bank-muted">
                  Deducted from total
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="border-t border-bank-line bg-bank-muted-surface px-4 py-3">
        <ErrorState
          v-if="submitError"
          title="Unable to reconcile"
          :message="submitError"
        />
        <div class="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
          <div class="flex flex-wrap items-center gap-2 text-sm text-bank-muted">
            <span>
              Selected total:
              <span class="font-semibold tabular-nums text-bank-ink">
                {{ formatMoney(plan.total, transaction.currency || currency) }}
              </span>
            </span>
            <span
              v-if="fullyAllocated"
              class="inline-flex items-center gap-1 rounded-full bg-surface-green-2 px-2 py-0.5 text-xs font-semibold text-ink-green-3"
            >
              <Check class="h-3.5 w-3.5" />
              Fully allocated
            </span>
            <span
              v-if="plan.error"
              role="alert"
              class="font-medium text-ink-red-4"
            >
              {{ plan.error }}
            </span>
          </div>
          <Button
            theme="blue"
            variant="solid"
            :disabled="!canSubmit || submitting"
            :loading="submitting"
            @click="submit"
          >
            <template #prefix>
              <CheckCircle2 class="h-4 w-4" />
            </template>
            Save and Reconcile
          </Button>
        </div>
      </div>
    </template>
  </div>
</template>
