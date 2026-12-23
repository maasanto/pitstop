<script setup>
import { Button, Dialog, ErrorMessage, LoadingText, useCall } from "frappe-ui";
import { computed, ref } from "vue";
import { descriptionText, formatMoney } from "../format";
import { __ } from "../translation";
import ReconciledDocument from "./ReconciledDocument.vue";

const props = defineProps({ line: { type: Object, required: true } });

const open = ref(false);
const documents = useCall({
	url: "/api/v2/method/pitstop.api.get_reconciled_documents",
	immediate: false,
	params: () => ({ bank_transaction: props.line.name }),
});

// The documents may have changed since the page loaded; the line's total has not
const reconciled = computed(() => (documents.data || []).reduce((sum, d) => sum + d.allocated_amount, 0));

function show() {
	open.value = true;
	// Reloading aborts a pending request, which would then show as an error
	if (!documents.loading) documents.reload();
}
</script>

<template>
	<Button
		class="shrink-0"
		variant="subtle"
		size="xs"
		icon-left="lucide-history"
		:label="__('{0} already reconciled', [formatMoney(line.allocated_amount, line.currency)])"
		@click.stop="show"
		@keydown.space.stop
	/>
	<Dialog v-model:open="open" size="xl" :title="__('What is already reconciled')">
		<p class="text-p-sm text-ink-gray-6">{{ descriptionText(line.description) }}</p>
		<ErrorMessage v-if="documents.error" class="mt-4" :message="documents.error" />
		<LoadingText v-else-if="!documents.data" class="mt-4" />
		<template v-else>
			<p class="mb-4 mt-1 text-base-medium tabular-nums text-ink-gray-9">
				{{
					__("{0} reconciled · {1} left", [
						formatMoney(reconciled, line.currency),
						formatMoney(line.total_amount - reconciled, line.currency),
					])
				}}
			</p>
			<div class="max-h-[55vh] space-y-2 overflow-y-auto">
				<ReconciledDocument
					v-for="document in documents.data"
					:key="document.payment_entry"
					:document="document"
					:currency="line.currency"
				/>
			</div>
		</template>
	</Dialog>
</template>
