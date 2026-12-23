<script setup>
import { Combobox, call, debounce } from "frappe-ui";
import { computed, onMounted, ref, shallowRef } from "vue";

const props = defineProps({
	doctype: { type: String, required: true },
	// A search of the server's own, as on the desk's link fields
	query: { type: String, default: undefined },
	filters: { type: Object, default: () => ({}) },
	// Choices shown above the records found
	extraOptions: { type: Array, default: () => [] },
});
const model = defineModel({ type: String, default: null });

const found = shallowRef({ text: "", records: [] });
const picked = shallowRef(null);
const error = ref(null);

let lastText;
async function load(text) {
	lastText = text;
	const { doctype, query, filters } = props;
	try {
		const records = await call("frappe.desk.search.search_link", { doctype, txt: text, query, filters });
		if (text !== lastText) return;
		found.value = { text, records };
		error.value = null;
	} catch (failure) {
		if (text === lastText) error.value = failure.messages?.[0] || failure.message;
	}
}
const search = debounce(load, 300);
onMounted(() => load(""));

// The combobox hides the options whose label lacks the text typed, but the server also searches other fields and
// ignores accents: the text it answered goes in the label, and the list shows the title instead
const options = computed(() => {
	const { text, records } = found.value;
	const others = records.filter((record) => record.value !== picked.value?.value);
	return [
		...props.extraOptions.map((option) => ({ ...option, title: option.label })),
		...(picked.value ? [picked.value] : []),
		...others.map(({ value, label, description }) => ({
			value,
			title: label || value,
			label: `${label || value} ${text}`.trim(),
			description,
		})),
	];
});

function pick(option) {
	const isRecord = option && !props.extraOptions.some(({ value }) => value === option.value);
	picked.value = isRecord ? { ...option, label: option.title } : null;
	if (option) load("");
}
</script>

<template>
	<Combobox
		v-model="model"
		:options="options"
		:error="error"
		@update:query="search"
		@update:selected-option="pick"
	>
		<template #item-label="{ item }">
			<div class="min-w-0">
				<div class="truncate">{{ item.title }}</div>
				<div v-if="item.description" class="truncate text-p-sm text-ink-gray-5">{{ item.description }}</div>
			</div>
		</template>
	</Combobox>
</template>
