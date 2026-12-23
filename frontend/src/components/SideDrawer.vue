<script setup>
import { Button } from "frappe-ui";
import { DialogClose, DialogContent, DialogOverlay, DialogPortal, DialogRoot, DialogTitle } from "reka-ui";
import { __ } from "../translation";

// frappe-ui's Dialog only opens in the middle: this one is built on the same primitives
defineProps({ title: { type: String, default: "" } });
const open = defineModel("open", { type: Boolean, default: false });
</script>

<template>
	<DialogRoot v-model:open="open">
		<DialogPortal>
			<DialogOverlay class="fixed inset-0 z-20 bg-black-overlay-200 dark:bg-black-overlay-700" />
			<DialogContent
				class="drawer fixed inset-y-0 right-0 z-20 flex w-full max-w-md flex-col bg-surface-elevation-1 text-ink-gray-8 shadow-2xl focus-visible:outline-none"
				:aria-describedby="undefined"
			>
				<header class="flex items-center gap-3 px-5 pb-2 pt-4">
					<DialogTitle class="flex-1 text-xl-semibold text-ink-gray-9">{{ title }}</DialogTitle>
					<DialogClose as-child>
						<Button variant="ghost" icon="lucide-x" :label="__('Close')" />
					</DialogClose>
				</header>
				<slot />
			</DialogContent>
		</DialogPortal>
	</DialogRoot>
</template>

<style scoped>
.drawer[data-state="open"] {
	animation: slide-in 200ms ease-out;
}
.drawer[data-state="closed"] {
	animation: slide-out 150ms ease-in;
}
@keyframes slide-in {
	from {
		transform: translateX(100%);
	}
}
@keyframes slide-out {
	to {
		transform: translateX(100%);
	}
}
@media (prefers-reduced-motion: reduce) {
	.drawer[data-state] {
		animation: none;
	}
}
</style>
