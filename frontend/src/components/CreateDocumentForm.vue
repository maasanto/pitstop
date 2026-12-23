<script setup>
import { Button, ErrorMessage, FormControl, call, debounce, useCall } from "frappe-ui";
import { computed, reactive, ref, watch } from "vue";
import { dateFormat, descriptionText, formatDate, formatMoney } from "../format";
import { __ } from "../translation";
import LinkField from "./LinkField.vue";

const INVOICES = {
	"Sales Invoice": { partyType: "Customer", taxTemplate: "Sales Taxes and Charges Template", itemFlag: "is_sales_item" },
	"Purchase Invoice": {
		partyType: "Supplier",
		taxTemplate: "Purchase Taxes and Charges Template",
		itemFlag: "is_purchase_item",
	},
};

const props = defineProps({
	line: { type: Object, required: true },
	doctype: { type: String, required: true },
	company: { type: String, default: null },
	bankAccount: { type: String, default: null },
});
const emit = defineEmits(["created"]);
const isCreating = defineModel("isCreating", { type: Boolean, default: false });

// Undefined for the other types. The form is mounted anew for each document: its props never change
const invoice = INVOICES[props.doctype];
const amount = Math.abs(props.line.amount);
// An item keeps its key when one above it is removed, and its field the name it shows
let lastItemKey = 0;
const newItem = (rate) => ({ key: ++lastItemKey, item_code: null, qty: 1, rate });
const form = reactive({
	party_type: invoice?.partyType || (props.line.amount > 0 ? "Customer" : "Supplier"),
	party: null,
	posting_date: props.line.date,
	bill_no: "",
	// null for the party's default template, empty for no tax
	taxes_and_charges: null,
	items: [newItem(amount)],
	mode_of_payment: null,
	account: null,
});

const accounts = useCall({
	url: "/api/v2/method/pitstop.api.get_bookable_accounts",
	immediate: props.doctype === "Journal Entry",
	params: () => ({ bank_transaction: props.line.name }),
});
const accountOptions = computed(() => (accounts.data || []).map((account) => account.name));

const creationError = ref(null);

const isComplete = computed(() => {
	if (props.doctype === "Journal Entry") return Boolean(form.account);
	if (!form.party) return false;
	return !invoice || (form.posting_date && form.items.every((item) => item.item_code && Number(item.qty) > 0));
});
const payload = () => ({
	bank_transaction: props.line.name,
	doctype: props.doctype,
	values: JSON.parse(JSON.stringify(form)),
});

// The invoice is only created once the user can see its total: `isCurrent` falls as soon as the form changes
const preview = reactive({ data: null, error: null, isCurrent: false });
let edits = 0;
const refreshPreview = debounce(async () => {
	const edit = edits;
	const change = await call("pitstop.creation.preview_invoice", payload()).then(
		(data) => ({ data, error: null, isCurrent: true }),
		(error) => ({ error }),
	);
	if (edit === edits) Object.assign(preview, change);
}, 300);
watch(form, () => {
	creationError.value = null;
	if (!invoice) return;
	edits += 1;
	preview.error = null;
	preview.isCurrent = false;
	if (isComplete.value) refreshPreview();
});
const isPreviewShown = computed(() => isComplete.value && preview.data && !preview.error);
// Three decimals, as some currencies have
const withoutFloatNoise = (value) => Number(value.toFixed(3));
const gap = computed(() => withoutFloatNoise(preview.data.grand_total - amount));

function addItem() {
	const booked = form.items.reduce((sum, item) => sum + item.qty * item.rate, 0);
	form.items.push(newItem(Math.max(0, withoutFloatNoise(amount - booked))));
}

// The desk's form, started from what is known here; the journal entry fills itself from the line
// (pitstop/public/js/journal_entry_from_bank_line.js)
const fullFormUrl = computed(() => {
	const { line, doctype } = props;
	if (doctype === "Journal Entry") return `/app/journal-entry/new?${new URLSearchParams({ pitstop_line: line.name })}`;
	if (invoice) {
		const params = new URLSearchParams({
			company: props.company,
			set_posting_time: 1,
			posting_date: form.posting_date,
			currency: line.currency,
			...(form.party && { [form.party_type.toLowerCase()]: form.party }),
		});
		return `/app/${doctype.toLowerCase().replace(" ", "-")}/new?${params}`;
	}
	// Without the party: the desk's form clears it as it sets the party type
	const params = new URLSearchParams({
		payment_type: line.amount > 0 ? "Receive" : "Pay",
		party_type: form.party_type,
		posting_date: line.date,
		paid_amount: amount,
		received_amount: amount,
		reference_no: line.reference_number || line.name,
		reference_date: line.date,
		bank_account: props.bankAccount,
	});
	return `/app/payment-entry/new?${params}`;
});

async function submit() {
	isCreating.value = true;
	creationError.value = null;
	try {
		emit("created", await call("pitstop.creation.create_document", payload()));
	} catch (error) {
		creationError.value = error;
	} finally {
		isCreating.value = false;
	}
}
</script>

<template>
	<!-- No <form>: Enter picks an option of a list here, it must not submit an invoice -->
	<div class="flex min-h-0 flex-1 flex-col">
		<div class="border-b border-outline-gray-1 px-5 pb-4">
			<p class="line-clamp-2 break-words text-p-sm text-ink-gray-6">{{ descriptionText(line.description) }}</p>
			<p class="mt-1 text-sm tabular-nums text-ink-gray-6">
				{{ formatDate(line.date) }} ·
				<b class="text-ink-gray-9">{{ formatMoney(line.amount, line.currency) }}</b>
			</p>
		</div>

		<div class="flex-1 space-y-4 overflow-y-auto px-5 py-5">
			<FormControl
				v-if="doctype === 'Journal Entry'"
				v-model="form.account"
				type="combobox"
				required
				:label="__('Book it on the account')"
				:options="accountOptions"
				:placeholder="__('Search an account')"
			/>
			<template v-else>
				<FormControl
					v-if="!invoice"
					v-model="form.party_type"
					type="select"
					:label="__('Party type')"
					:options="['Customer', 'Supplier'].map((type) => ({ label: __(type), value: type }))"
					@update:model-value="form.party = null"
				/>
				<LinkField
					:key="form.party_type"
					v-model="form.party"
					required
					:doctype="form.party_type"
					:label="__(form.party_type)"
					:placeholder="__('Search by name')"
				/>
			</template>

			<FormControl
				v-model="form.posting_date"
				type="date"
				:format="dateFormat()"
				:label="__('Date')"
				:disabled="!invoice"
				:description="invoice ? undefined : __('The date the bank booked the line')"
			/>

			<LinkField
				v-if="doctype === 'Payment Entry'"
				v-model="form.mode_of_payment"
				doctype="Mode of Payment"
				:filters="{ enabled: 1 }"
				:label="__('Mode of payment')"
				:placeholder="__('Optional')"
			/>

			<template v-if="invoice">
				<FormControl
					v-if="doctype === 'Purchase Invoice'"
					v-model="form.bill_no"
					:label="__('Supplier invoice number')"
					:placeholder="__('Optional')"
				/>
				<fieldset class="space-y-3">
					<legend class="text-sm text-ink-gray-6">{{ __("Items, prices with taxes included") }}</legend>
					<div
						v-for="(item, index) in form.items"
						:key="item.key"
						class="space-y-2 rounded-6 border border-outline-gray-1 p-3"
					>
						<div class="flex items-end gap-2">
							<LinkField
								v-model="item.item_code"
								class="min-w-0 flex-1"
								required
								doctype="Item"
								query="erpnext.controllers.queries.item_query"
								:filters="{ [invoice.itemFlag]: 1, has_variants: 0 }"
								:label="__('Item')"
								:placeholder="__('Search an item')"
							/>
							<Button
								v-if="form.items.length > 1"
								variant="ghost"
								icon="lucide-trash-2"
								:label="__('Remove the item')"
								@click="form.items.splice(index, 1)"
							/>
						</div>
						<div class="grid grid-cols-2 gap-2">
							<FormControl v-model="item.qty" type="number" min="0" step="any" :label="__('Quantity')" />
							<FormControl v-model="item.rate" type="number" min="0" step="any" :label="__('Unit price')" />
						</div>
					</div>
					<Button variant="ghost" icon-left="lucide-plus" :label="__('Add an item')" @click="addItem" />
				</fieldset>
				<LinkField
					:model-value="form.taxes_and_charges ?? preview.data?.taxes_and_charges"
					:doctype="invoice.taxTemplate"
					:filters="{ company, disabled: 0 }"
					:extra-options="[{ label: __('No tax'), value: '' }]"
					:label="__('Taxes')"
					:placeholder="__('The default ones')"
					@update:model-value="form.taxes_and_charges = $event"
				/>
			</template>
		</div>

		<footer class="space-y-3 border-t border-outline-gray-1 px-5 py-4">
			<ErrorMessage v-if="creationError || preview.error" :message="creationError || preview.error" />
			<Button v-if="preview.error" icon-left="lucide-refresh-cw" :label="__('Retry')" @click="refreshPreview" />
			<dl
				v-if="invoice && isPreviewShown"
				class="space-y-1 text-sm tabular-nums text-ink-gray-7"
				:class="!preview.isCurrent && 'opacity-50'"
			>
				<div v-for="tax in preview.data.taxes" :key="tax.description" class="flex justify-between gap-4">
					<dt class="truncate">{{ tax.description }}</dt>
					<dd>{{ formatMoney(tax.amount, line.currency) }}</dd>
				</div>
				<div class="flex justify-between gap-4 text-base-semibold text-ink-gray-9">
					<dt>{{ __("Total") }}</dt>
					<dd>{{ formatMoney(preview.data.grand_total, line.currency) }}</dd>
				</div>
				<p v-if="gap" class="text-p-sm text-ink-amber-7">
					{{
						gap > 0
							? __("{0} more than the line: the invoice stays open for it", [formatMoney(gap, line.currency)])
							: __("{0} less than the line: the line stays open for it", [formatMoney(-gap, line.currency)])
					}}
				</p>
			</dl>
			<div class="flex items-center justify-between gap-2">
				<Button
					variant="ghost"
					icon-left="lucide-external-link"
					:label="__('Open the full form')"
					:link="fullFormUrl"
				/>
				<Button
					variant="solid"
					:label="__('Create and reconcile')"
					:disabled="!isComplete || (invoice && !preview.isCurrent)"
					:loading="isCreating"
					@click="submit"
				/>
			</div>
		</footer>
	</div>
</template>
