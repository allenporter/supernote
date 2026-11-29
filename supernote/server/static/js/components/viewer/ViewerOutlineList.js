import { ref, watch } from 'vue';

export default {
    name: 'ViewerOutlineList',
    props: {
        fileId: { type: [String, Number], default: null },
        items: { type: Array, default: () => [] },
        activePageIndex: { type: Number, default: 0 },
    },
    emits: ['select-page'],
    /**
     * @param {{
     *   fileId: string | number | null,
     *   items: OutlineItem[],
     *   activePageIndex: number,
     * }} props
     */
    setup(props) {
        /** @type {import('vue').Ref<Set<string>>} */
        const failedImages = ref(new Set());

        /**
         * @param {string} key
         */
        function markImageFailed(key) {
            if (failedImages.value.has(key)) return;
            const next = new Set(failedImages.value);
            next.add(key);
            failedImages.value = next;
        }

        watch(
            () => props.fileId,
            () => {
                failedImages.value = new Set();
            },
        );

        return {
            failedImages,
            markImageFailed,
        };
    },
    template: `
    <nav aria-label="Notebook outline" class="space-y-0.5">
        <button v-for="item in items" :key="item.key" type="button"
            data-outline-item
            :data-outline-page="item.pageIndex"
            @click="$emit('select-page', item.pageIndex)"
            :class="activePageIndex === item.pageIndex
                ? 'border-l-2 border-slate-900 bg-white text-slate-900 font-semibold shadow-sm'
                : 'border-l-2 border-transparent text-stone-600 hover:bg-stone-200/50 hover:text-slate-900 font-medium'"
            class="w-full pl-2.5 pr-2 py-1.5 rounded-r-lg text-left transition-colors flex items-baseline justify-between gap-2 cursor-pointer">
            <span v-if="item.text" class="text-xs leading-snug line-clamp-2 break-words min-w-0 flex-1">
                {{ item.text }}
            </span>
            <img v-else-if="item.imageUrl && !failedImages.has(item.key)"
                :src="item.imageUrl"
                :alt="'Heading on page ' + (item.pageIndex + 1)"
                loading="lazy"
                @error="markImageFailed(item.key)"
                class="max-h-8 max-w-full object-contain rounded bg-white px-1 py-0.5 min-w-0" />
            <span v-else class="text-xs italic text-stone-400 min-w-0 flex-1">Heading</span>
            <span :class="activePageIndex === item.pageIndex ? 'text-slate-900' : 'text-stone-400'"
                class="text-[11px] font-mono tabular-nums shrink-0">
                {{ item.pageIndex + 1 }}
            </span>
        </button>
    </nav>
    `,
};
