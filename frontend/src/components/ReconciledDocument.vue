<script setup>
import { Tooltip } from "frappe-ui";
import { deskUrl, formatMoney } from "../format";
import { __ } from "../translation";
import DocumentTypeIcon from "./DocumentTypeIcon.vue";

defineProps({
	document: { type: Object, required: true },
	currency: { type: String, default: null },
});
</script>

<template>
	<div class="flex items-center gap-2">
		<DocumentTypeIcon :doctype="document.payment_document" />
		<a
			:href="deskUrl(document.payment_document, document.payment_entry)"
			target="_blank"
			class="shrink-0 whitespace-nowrap text-base text-ink-gray-8 hover:underline"
		>
			{{ document.payment_entry }}
		</a>
		<span v-if="document.party" class="truncate text-sm text-ink-gray-5">{{ document.party }}</span>
		<Tooltip v-if="document.created_by_reconciliation" :text="__('Created by the reconciliation')">
			<span
				class="lucide-circle-plus size-3.5 shrink-0 text-ink-blue-5"
				role="img"
				:aria-label="__('Created by the reconciliation')"
			/>
		</Tooltip>
		<span class="ml-auto shrink-0 pl-2 text-base tabular-nums text-ink-gray-7">
			{{ formatMoney(document.allocated_amount, currency) }}
		</span>
		<slot />
	</div>
</template>
