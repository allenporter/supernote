/**
 * Left navigation sidebar for LLM Wiki: keyword search, page-kind filters, and page list.
 */

import { computed, ref } from 'vue';
import { formatPageKindLabel } from '../../api/wiki.js';

export const KIND_FILTERS = [
    { id: '', label: 'All' },
    { id: 'project', label: 'Projects' },
    { id: 'entity', label: 'Entities' },
    { id: 'topic', label: 'Topics' },
    { id: 'source_digest', label: 'Sources' },
];

export default {
    name: 'WikiSidebar',
    props: {
        pages: {
            type: Array,
            default: () => [],
        },
        searchHits: {
            type: Array,
            default: null,
        },
        activeSlug: {
            type: String,
            default: '',
        },
        isLoading: {
            type: Boolean,
            default: false,
        },
        isBusy: {
            type: Boolean,
            default: false,
        },
    },
    emits: ['search', 'clear-search', 'select-slug'],
    /**
     * @param {{
     *   pages: import('../../api/wiki.js').WikiPage[],
     *   searchHits: import('../../api/wiki.js').WikiSearchHit[] | null,
     *   activeSlug: string,
     *   isLoading: boolean,
     *   isBusy: boolean,
     * }} props
     * @param {{
     *   emit: {
     *     (event: 'search', query: string): void,
     *     (event: 'clear-search'): void,
     *     (event: 'select-slug', slug: string): void,
     *   }
     * }} ctx
     */
    setup(props, { emit }) {
        const selectedKind = ref('');
        const searchQuery = ref('');

        const filteredPages = computed(() => {
            const source = props.searchHits !== null ? props.searchHits : props.pages;
            if (!selectedKind.value) return source;
            return source.filter((p) => p.page_kind === selectedKind.value);
        });

        function handleSearchSubmit() {
            emit('search', searchQuery.value);
        }

        function clearSearch() {
            searchQuery.value = '';
            emit('clear-search');
        }

        return {
            KIND_FILTERS,
            formatPageKindLabel,
            selectedKind,
            searchQuery,
            filteredPages,
            handleSearchSubmit,
            clearSearch,
            emit,
        };
    },
    template: `
        <aside class="lg:col-span-4 bg-white border border-stone-200/80 rounded-xl p-3 shadow-sm space-y-3">
            <form @submit.prevent="handleSearchSubmit" class="flex gap-1.5">
                <input v-model="searchQuery" type="search" placeholder="Search wiki pages or aliases..."
                    class="flex-1 min-w-0 px-2.5 py-1.5 text-xs bg-stone-50 border border-stone-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-slate-300" />
                <button type="submit" :disabled="isBusy"
                    class="px-2.5 py-1.5 text-xs font-medium bg-stone-100 hover:bg-stone-200 text-slate-700 rounded-lg transition-colors">
                    Go
                </button>
                <button v-if="searchHits !== null" type="button" @click="clearSearch"
                    class="px-2 py-1.5 text-xs text-stone-500 hover:text-slate-800 rounded-lg transition-colors"
                    title="Clear search">
                    &times;
                </button>
            </form>

            <div class="flex flex-wrap gap-1">
                <button v-for="k in KIND_FILTERS" :key="k.id" type="button"
                    @click="selectedKind = k.id"
                    :class="selectedKind === k.id ? 'bg-slate-900 text-white' : 'bg-stone-100 text-stone-600 hover:bg-stone-200'"
                    class="px-2 py-1 rounded-md text-[11px] font-medium transition-colors">
                    {{ k.label }}
                </button>
            </div>

            <div v-if="isLoading" class="py-8 text-center text-xs text-stone-400">Loading pages...</div>
            <div v-else-if="filteredPages.length === 0" class="py-8 text-center text-xs text-stone-400">
                <template v-if="searchHits !== null || selectedKind">No matching wiki pages.</template>
                <template v-else>No wiki pages yet.</template>
            </div>
            <ul v-else class="divide-y divide-stone-100 max-h-[62vh] overflow-y-auto">
                <li v-for="p in filteredPages" :key="p.slug">
                    <button type="button" @click="emit('select-slug', p.slug)"
                        :class="activeSlug === p.slug ? 'bg-stone-100/90' : 'hover:bg-stone-50'"
                        class="w-full text-left px-2.5 py-2 rounded-lg transition-colors">
                        <div class="flex items-center justify-between gap-2">
                            <span class="text-xs font-semibold text-slate-900 truncate">{{ p.title }}</span>
                            <span class="text-[10px] px-1.5 py-0.5 rounded bg-stone-100 text-stone-600 shrink-0">{{ formatPageKindLabel(p.page_kind) }}</span>
                        </div>
                        <div class="text-[11px] text-stone-500 truncate mt-0.5">{{ p.summary || p.slug }}</div>
                    </button>
                </li>
            </ul>
        </aside>
    `,
};
