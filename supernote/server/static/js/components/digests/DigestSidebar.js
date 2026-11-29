export default {
    name: 'DigestSidebar',
    props: {
        categories: {
            type: Array,
            required: true,
        },
        availableSources: {
            type: Array,
            default: () => [],
        },
        selectedCategoryFilter: {
            type: String,
            required: true,
        },
        selectedSourcePath: {
            type: String,
            default: null,
        },
        categoryCounts: {
            type: Object,
            default: () => ({ all: 0, digests: 0, 'ai-summaries': 0, uncategorized: 0 }),
        },
    },
    emits: [
        'select-category',
        'select-source',
        'create-category',
        'rename-category',
        'delete-category',
    ],
    /**
     * @param {Record<string, any>} props
     */
    setup(props) {
        /**
         * @param {string} key
         */
        function getCount(key) {
            return props.categoryCounts?.[key] || 0;
        }

        return { getCount };
    },
    template: `
    <aside class="w-full md:w-64 flex-shrink-0">
        <!-- Mobile Compact Horizontal Filter Strip (keeps digests above the fold) -->
        <nav aria-label="Digest views and categories" class="flex md:hidden items-center gap-1.5 overflow-x-auto pb-1 -mx-1 px-1">
            <button @click="$emit('select-category', 'all')" type="button"
                :class="selectedCategoryFilter === 'all' ? 'bg-slate-900 text-white font-semibold' : 'bg-white text-stone-600 border border-stone-200/90'"
                class="px-3 py-1.5 rounded-full text-xs whitespace-nowrap shrink-0 transition-colors">
                All<span v-if="getCount('all') > 0" class="ml-1 opacity-75 font-mono tabular-nums">{{ getCount('all') }}</span>
            </button>
            <button @click="$emit('select-category', 'digests')" type="button"
                :class="selectedCategoryFilter === 'digests' ? 'bg-slate-900 text-white font-semibold' : 'bg-white text-stone-600 border border-stone-200/90'"
                class="px-3 py-1.5 rounded-full text-xs whitespace-nowrap shrink-0 transition-colors">
                Digests<span v-if="getCount('digests') > 0" class="ml-1 opacity-75 font-mono tabular-nums">{{ getCount('digests') }}</span>
            </button>
            <button @click="$emit('select-category', 'ai-summaries')" type="button"
                :class="selectedCategoryFilter === 'ai-summaries' ? 'bg-slate-900 text-white font-semibold' : 'bg-white text-stone-600 border border-stone-200/90'"
                class="px-3 py-1.5 rounded-full text-xs whitespace-nowrap shrink-0 transition-colors">
                AI Summaries<span v-if="getCount('ai-summaries') > 0" class="ml-1 opacity-75 font-mono tabular-nums">{{ getCount('ai-summaries') }}</span>
            </button>
            <button v-for="cat in categories" :key="'m-' + (cat.uniqueIdentifier || cat.id)"
                @click="$emit('select-category', cat.uniqueIdentifier)" type="button"
                :class="selectedCategoryFilter === cat.uniqueIdentifier ? 'bg-slate-900 text-white font-semibold' : 'bg-white text-stone-600 border border-stone-200/90'"
                class="px-3 py-1.5 rounded-full text-xs whitespace-nowrap shrink-0 transition-colors">
                {{ cat.name }}<span v-if="getCount(cat.uniqueIdentifier) > 0" class="ml-1 opacity-75 font-mono tabular-nums">{{ getCount(cat.uniqueIdentifier) }}</span>
            </button>
            <button @click="$emit('create-category')" type="button"
                class="px-3 py-1.5 rounded-full text-xs font-medium text-stone-600 bg-stone-100 hover:bg-stone-200/80 whitespace-nowrap shrink-0 transition-colors">
                + Category
            </button>
        </nav>

        <!-- Desktop Sidebar -->
        <div class="hidden md:block bg-white rounded-2xl border border-stone-200/90 shadow-sm p-4 space-y-5">
            <!-- Views -->
            <div>
                <h3 class="text-[11px] font-bold text-stone-500 uppercase tracking-wider px-2.5 mb-2">Views</h3>
                <nav aria-label="Digest views" class="space-y-1">
                    <button @click="$emit('select-category', 'all')" type="button"
                        data-digest-view="all"
                        :aria-current="selectedCategoryFilter === 'all' ? 'page' : undefined"
                        :class="selectedCategoryFilter === 'all' ? 'bg-slate-900 text-white font-semibold' : 'text-stone-600 hover:bg-stone-100/80 hover:text-slate-900'"
                        class="w-full flex items-center justify-between px-3 py-2 rounded-xl text-xs transition-colors">
                        <span class="flex items-center gap-2.5">
                            <svg aria-hidden="true" class="w-4 h-4 opacity-80 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 6h16M4 12h16M4 18h16"></path>
                            </svg>
                            All
                        </span>
                        <span v-if="getCount('all') > 0" :class="selectedCategoryFilter === 'all' ? 'text-stone-300' : 'text-stone-500'"
                            class="text-[11px] font-mono tabular-nums">{{ getCount('all') }}</span>
                    </button>

                    <button @click="$emit('select-category', 'digests')" type="button"
                        data-digest-view="digests"
                        :aria-current="selectedCategoryFilter === 'digests' ? 'page' : undefined"
                        :class="selectedCategoryFilter === 'digests' ? 'bg-slate-900 text-white font-semibold' : 'text-stone-600 hover:bg-stone-100/80 hover:text-slate-900'"
                        class="w-full flex items-center justify-between px-3 py-2 rounded-xl text-xs transition-colors">
                        <span class="flex items-center gap-2.5">
                            <svg aria-hidden="true" class="w-4 h-4 opacity-80 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 5a2 2 0 012-2h10a2 2 0 012 2v16l-7-3.5L5 21V5z"></path>
                            </svg>
                            Digests
                        </span>
                        <span v-if="getCount('digests') > 0" :class="selectedCategoryFilter === 'digests' ? 'text-stone-300' : 'text-stone-500'"
                            class="text-[11px] font-mono tabular-nums">{{ getCount('digests') }}</span>
                    </button>

                    <button @click="$emit('select-category', 'ai-summaries')" type="button"
                        data-digest-view="ai-summaries"
                        :aria-current="selectedCategoryFilter === 'ai-summaries' ? 'page' : undefined"
                        :class="selectedCategoryFilter === 'ai-summaries' ? 'bg-slate-900 text-white font-semibold' : 'text-stone-600 hover:bg-stone-100/80 hover:text-slate-900'"
                        class="w-full flex items-center justify-between px-3 py-2 rounded-xl text-xs transition-colors">
                        <span class="flex items-center gap-2.5">
                            <svg aria-hidden="true" class="w-4 h-4 shrink-0"
                                :class="selectedCategoryFilter === 'ai-summaries' ? 'text-indigo-200' : 'text-indigo-600'"
                                fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9.813 15.904L9 18.75l-.813-2.846a4.5 4.5 0 00-3.09-3.09L2.25 12l2.846-.813a4.5 4.5 0 003.09-3.09L9 5.25l.813 2.846a4.5 4.5 0 003.09 3.09L15.75 12l-2.846.813a4.5 4.5 0 00-3.09 3.09zM18.259 8.715L18 9.75l-.259-1.035a3.375 3.375 0 00-2.455-2.456L14.25 6l1.036-.259a3.375 3.375 0 002.455-2.456L18 2.25l.259 1.035a3.375 3.375 0 002.456 2.456L21.75 6l-1.035.259a3.375 3.375 0 00-2.456 2.456z"></path>
                            </svg>
                            AI Summaries
                        </span>
                        <span v-if="getCount('ai-summaries') > 0" :class="selectedCategoryFilter === 'ai-summaries' ? 'text-stone-300' : 'text-indigo-700 font-semibold'"
                            class="text-[11px] font-mono tabular-nums">{{ getCount('ai-summaries') }}</span>
                    </button>

                    <button @click="$emit('select-category', 'uncategorized')" type="button"
                        data-digest-view="uncategorized"
                        :aria-current="selectedCategoryFilter === 'uncategorized' ? 'page' : undefined"
                        :class="selectedCategoryFilter === 'uncategorized' ? 'bg-slate-900 text-white font-semibold' : 'text-stone-600 hover:bg-stone-100/80 hover:text-slate-900'"
                        class="w-full flex items-center justify-between px-3 py-2 rounded-xl text-xs transition-colors">
                        <span class="flex items-center gap-2.5">
                            <svg aria-hidden="true" class="w-4 h-4 text-stone-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M20 13V6a2 2 0 00-2-2H6a2 2 0 00-2 2v7m16 0v5a2 2 0 01-2 2H6a2 2 0 01-2-2v-5m16 0h-2.586a1 1 0 00-.707.293l-2.414 2.414a1 1 0 01-.707.293h-3.172a1 1 0 01-.707-.293l-2.414-2.414A1 1 0 006.586 13H4"></path>
                            </svg>
                            Uncategorized
                        </span>
                        <span v-if="getCount('uncategorized') > 0" :class="selectedCategoryFilter === 'uncategorized' ? 'text-stone-300' : 'text-stone-500'"
                            class="text-[11px] font-mono tabular-nums">{{ getCount('uncategorized') }}</span>
                    </button>
                </nav>
            </div>

            <!-- Categories -->
            <div class="border-t border-stone-100 pt-4">
                <div class="flex items-center justify-between px-2.5 mb-2">
                    <h3 class="text-[11px] font-bold text-stone-500 uppercase tracking-wider">Categories</h3>
                    <button @click="$emit('create-category')" type="button"
                        class="text-slate-900 hover:text-stone-600 text-xs font-semibold flex items-center gap-1">
                        + New
                    </button>
                </div>
                <nav v-if="categories.length > 0" aria-label="Digest categories" class="space-y-1">
                    <div v-for="cat in categories" :key="cat.uniqueIdentifier || cat.id"
                        class="group flex items-center justify-between gap-0.5">
                        <button @click="$emit('select-category', cat.uniqueIdentifier)" type="button"
                            :aria-current="selectedCategoryFilter === cat.uniqueIdentifier ? 'page' : undefined"
                            :class="selectedCategoryFilter === cat.uniqueIdentifier ? 'bg-stone-200/80 text-slate-900 font-semibold' : 'text-stone-600 hover:bg-stone-100/80 hover:text-slate-900'"
                            class="flex-grow min-w-0 flex items-center justify-between px-3 py-2 rounded-xl text-xs transition-colors text-left">
                            <span class="truncate">{{ cat.name }}</span>
                            <span v-if="getCount(cat.uniqueIdentifier) > 0" class="text-[11px] font-mono text-stone-500 ml-2 tabular-nums shrink-0">{{ getCount(cat.uniqueIdentifier) }}</span>
                        </button>
                        <button @click.stop="$emit('rename-category', cat)" type="button"
                            :aria-label="'Rename category ' + cat.name"
                            title="Rename Category"
                            class="hover-reveal text-stone-500 hover:text-slate-900 p-1.5 rounded-lg hover:bg-stone-100 transition-colors shrink-0">
                            <svg aria-hidden="true" class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M11 5H6a2 2 0 00-2 2v11a2 2 0 002 2h11a2 2 0 002-2v-5m-1.414-9.414a2 2 0 112.828 2.828L11.828 15H9v-2.828l8.586-8.586z"></path>
                            </svg>
                        </button>
                        <button @click.stop="$emit('delete-category', cat)" type="button"
                            :aria-label="'Delete category ' + cat.name"
                            title="Delete Category"
                            class="hover-reveal text-stone-500 hover:text-rose-600 p-1.5 rounded-lg hover:bg-rose-50 transition-colors shrink-0">
                            <svg aria-hidden="true" class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16"></path>
                            </svg>
                        </button>
                    </div>
                </nav>
                <p v-else class="px-2.5 text-xs text-stone-500">No categories yet.</p>
            </div>

            <!-- Sources -->
            <div v-if="availableSources.length > 0" class="border-t border-stone-100 pt-4">
                <div class="flex items-center justify-between px-2.5 mb-2">
                    <h3 class="text-[11px] font-bold text-stone-500 uppercase tracking-wider">Sources</h3>
                    <button v-if="selectedSourcePath" @click="$emit('select-source', null)" type="button"
                        class="text-[11px] font-semibold text-slate-700 hover:text-slate-900">
                        Clear
                    </button>
                </div>
                <nav aria-label="Digest sources" class="space-y-1 max-h-56 overflow-y-auto pr-0.5">
                    <button v-for="src in availableSources" :key="src.path"
                        @click="$emit('select-source', selectedSourcePath === src.path ? null : src.path)"
                        type="button"
                        :title="src.path"
                        :class="selectedSourcePath === src.path ? 'bg-stone-200/80 text-slate-900 font-semibold' : 'text-stone-600 hover:bg-stone-100/80 hover:text-slate-900'"
                        class="w-full flex items-center justify-between px-3 py-1.5 rounded-xl text-xs transition-colors text-left">
                        <span class="truncate">{{ src.label }}</span>
                        <span v-if="src.count > 0" class="text-[11px] font-mono text-stone-500 ml-2 tabular-nums shrink-0">{{ src.count }}</span>
                    </button>
                </nav>
            </div>
        </div>
    </aside>
    `,
};
