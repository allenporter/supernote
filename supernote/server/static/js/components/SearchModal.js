import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import { searchFiles } from '../api/client.js';
import { searchSemantic } from '../api/notes.js';
import { fetchTasks } from '../api/schedule.js';
import { useModalEscape } from '../composables/useModalEscape.js';
import { isComponentRunning } from '../composables/useServerFeatures.js';

export default {
    props: {
        initialQuery: {
            type: String,
            default: '',
        },
    },
    emits: ['close', 'select-file', 'select-task'],
    /**
     * @param {{ initialQuery?: string }} props
     * @param {{ emit: (event: string, ...args: any[]) => void }} context
     */
    setup(props, { emit }) {
        const query = ref(props.initialQuery || '');
        const isSearching = ref(false);
        /** @type {import('vue').Ref<SearchFileMatch[]>} */
        const results = ref([]);
        /** @type {import('vue').Ref<SemanticSearchMatch[]>} */
        const semanticResults = ref([]);
        /** @type {import('vue').Ref<ScheduleTask[]>} */
        const taskResults = ref([]);
        /** @type {import('vue').Ref<HTMLInputElement | null>} */
        const searchInput = ref(null);

        /** @type {ReturnType<typeof setTimeout> | null} */
        let searchTimeout = null;
        /** @type {Promise<ScheduleTask[]> | null} */
        let cachedTasksPromise = null;
        let activeSearchSeq = 0;

        const invalidateTaskCache = () => {
            cachedTasksPromise = null;
        };

        /**
         * Cache tasks for the duration of the open modal session (invalidated on `supernote:task-sync`)
         * so typing debounced queries does not re-fetch the entire task list on every keystroke.
         * @returns {Promise<ScheduleTask[]>}
         */
        const getModalTasks = () => {
            if (!cachedTasksPromise) {
                cachedTasksPromise = fetchTasks().catch(() => {
                    cachedTasksPromise = null;
                    return [];
                });
            }
            return cachedTasksPromise;
        };

        useModalEscape(() => emit('close'));

        const semanticSearchEnabled = computed(() => isComponentRunning('search'));
        const taskSearchEnabled = computed(() => isComponentRunning('schedule'));

        /**
         * @param {string} trimmed
         * @param {number} seq
         */
        const runSearchNow = async (trimmed, seq) => {
            try {
                const qLower = trimmed.toLowerCase();
                const [fileMatches, vectorMatches, allTasks] = await Promise.all([
                    searchFiles(trimmed).catch(() => []),
                    semanticSearchEnabled.value ? searchSemantic(trimmed).catch(() => []) : [],
                    taskSearchEnabled.value ? getModalTasks() : [],
                ]);
                if (seq !== activeSearchSeq) return;

                results.value = fileMatches;
                semanticResults.value = vectorMatches;
                taskResults.value = allTasks.filter(
                    (t) =>
                        t.title.toLowerCase().includes(qLower) ||
                        t.detail?.toLowerCase().includes(qLower),
                );
            } catch (e) {
                if (seq !== activeSearchSeq) return;
                console.error('Search failed:', e);
            } finally {
                if (seq === activeSearchSeq) {
                    isSearching.value = false;
                }
            }
        };

        /**
         * @param {boolean | Event} [immediate=false]
         */
        const handleSearch = (immediate = false) => {
            if (searchTimeout) clearTimeout(searchTimeout);
            const trimmed = query.value.trim();
            if (!trimmed) {
                activeSearchSeq++;
                results.value = [];
                semanticResults.value = [];
                taskResults.value = [];
                isSearching.value = false;
                return;
            }

            const seq = ++activeSearchSeq;
            isSearching.value = true;
            if (immediate === true) {
                runSearchNow(trimmed, seq);
            } else {
                searchTimeout = setTimeout(() => {
                    runSearchNow(trimmed, seq);
                }, 300);
            }
        };

        watch(
            () => props.initialQuery,
            (newVal) => {
                if (typeof newVal === 'string' && newVal !== query.value) {
                    query.value = newVal;
                    handleSearch(true);
                }
            },
        );

        /**
         * @param {Record<string, any>} item
         */
        const handleSelect = (item) => {
            emit('select-file', item);
            emit('close');
        };

        /**
         * @param {ScheduleTask} task
         */
        const handleSelectTaskItem = (task) => {
            emit('select-task', task);
            emit('close');
        };

        onMounted(() => {
            if (typeof window !== 'undefined') {
                window.addEventListener('supernote:task-sync', invalidateTaskCache);
            }
            if (query.value.trim()) {
                handleSearch(true);
            }
            nextTick(() => {
                if (searchInput.value) {
                    searchInput.value.focus();
                }
            });
        });

        onUnmounted(() => {
            if (typeof window !== 'undefined') {
                window.removeEventListener('supernote:task-sync', invalidateTaskCache);
            }
            if (searchTimeout) clearTimeout(searchTimeout);
        });

        return {
            query,
            isSearching,
            results,
            semanticResults,
            taskResults,
            searchInput,
            handleSearch,
            handleSelect,
            handleSelectTaskItem,
        };
    },
    template: `
    <div class="fixed inset-0 z-[150] flex items-start justify-center pt-16 px-4 bg-slate-900/40 backdrop-blur-[2px] animate-fade-in"
        @click.self="$emit('close')">
        <div class="bg-white border border-stone-200 rounded-2xl shadow-2xl w-full max-w-2xl overflow-hidden flex flex-col max-h-[80vh]"
            role="dialog" aria-modal="true" aria-label="Global Search">
            <!-- Unified Search Header -->
            <div class="p-3.5 border-b border-stone-200/80 bg-[#F7F6F2]/60 flex items-center gap-3">
                <svg class="w-4 h-4 text-stone-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z"></path></svg>
                <input ref="searchInput" v-model="query" @input="handleSearch" type="text"
                    aria-label="Global Search"
                    placeholder="Global Search (#keywords, notebooks, files, or tasks)..."
                    class="w-full bg-transparent text-slate-900 placeholder-stone-500 outline-none text-sm font-medium">
                <button type="button" @click="$emit('close')" title="Close search (Escape)" aria-label="Close search"
                    class="px-1.5 py-0.5 bg-white hover:bg-stone-100 text-stone-500 hover:text-slate-900 text-[10px] font-mono rounded border border-stone-200 transition-colors">
                    ESC
                </button>
            </div>

            <!-- Results Content Area -->
            <div class="p-3 overflow-y-auto space-y-4 flex-1">
                <!-- Initial Prompt State -->
                <div v-if="!query.trim() && !isSearching" class="py-10 text-center text-stone-500 text-xs">
                    Search across #keywords, handwritten notebook transcripts, filenames, and tasks.
                </div>

                <!-- Searching Indicator -->
                <div v-if="isSearching" class="py-10 text-center text-stone-500 text-xs">
                    <div class="animate-spin rounded-full h-5 w-5 border-2 border-stone-300 border-t-slate-900 mx-auto mb-2"></div>
                    Searching...
                </div>

                <!-- Matching Tasks -->
                <div v-if="!isSearching && taskResults.length > 0" class="space-y-0.5">
                    <div class="text-[11px] font-semibold text-stone-500 uppercase tracking-wider px-2.5 pb-1">
                        Tasks
                    </div>
                    <button type="button" v-for="t in taskResults" :key="t.id" @click="handleSelectTaskItem(t)"
                        class="w-full text-left px-2.5 py-2 rounded-xl hover:bg-stone-100/80 focus-visible:bg-stone-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-slate-900 cursor-pointer transition-colors flex items-start gap-2.5">
                        <svg aria-hidden="true" class="w-4 h-4 text-stone-400 shrink-0 mt-0.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z"></path>
                        </svg>
                        <div class="min-w-0 flex-1">
                            <p class="font-medium text-slate-900 text-xs truncate">{{ t.title }}</p>
                            <p v-if="t.detail" class="text-[11px] text-stone-500 mt-0.5 truncate">{{ t.detail }}</p>
                        </div>
                    </button>
                </div>

                <!-- Notebook Content Results -->
                <div v-if="!isSearching && semanticResults.length > 0" class="space-y-0.5">
                    <div class="text-[11px] font-semibold text-stone-500 uppercase tracking-wider px-2.5 pb-1">
                        Notebook Content
                    </div>
                    <button type="button" v-for="res in semanticResults" :key="res.key"
                        @click="handleSelect({ id: res.fileId, name: res.fileName, isDirectory: false, extension: res.extension, pageIndex: res.pageIndex })"
                        class="w-full text-left px-2.5 py-2 rounded-xl hover:bg-stone-100/80 focus-visible:bg-stone-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-slate-900 cursor-pointer transition-colors">
                        <div class="flex items-baseline justify-between gap-2">
                            <div class="flex items-baseline gap-1.5 min-w-0">
                                <span class="font-semibold text-slate-900 text-xs truncate">{{ res.fileName }}</span>
                                <span class="text-[11px] text-stone-500 font-mono shrink-0 tabular-nums">
                                    · Page {{ res.pageNumber }}
                                </span>
                            </div>
                            <span v-if="res.date" class="text-[11px] text-stone-500 font-mono shrink-0 tabular-nums">{{ res.date }}</span>
                        </div>
                        <p v-if="res.textPreview" class="text-xs text-stone-600 mt-1 line-clamp-2 leading-relaxed">{{ res.textPreview }}</p>
                    </button>
                </div>

                <!-- Keyword File Matches -->
                <div v-if="!isSearching && results.length > 0" class="space-y-0.5">
                    <div class="text-[11px] font-semibold text-stone-500 uppercase tracking-wider px-2.5 pb-1">
                        Files &amp; Folders
                    </div>
                    <button type="button" v-for="item in results" :key="item.id" @click="handleSelect(item)"
                        class="w-full text-left px-2.5 py-2 rounded-xl hover:bg-stone-100/80 focus-visible:bg-stone-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-slate-900 cursor-pointer transition-colors flex items-center gap-2.5">
                        <svg v-if="item.isDirectory" aria-hidden="true" class="w-4 h-4 text-amber-500 shrink-0" fill="currentColor" viewBox="0 0 20 20">
                            <path d="M2 6a2 2 0 012-2h5l2 2h5a2 2 0 012 2v6a2 2 0 01-2 2H4a2 2 0 01-2-2V6z"></path>
                        </svg>
                        <svg v-else aria-hidden="true" class="w-4 h-4 text-stone-400 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" d="M7 21h10a2 2 0 002-2V9.414a1 1 0 00-.293-.707l-5.414-5.414A1 1 0 0012.586 3H7a2 2 0 00-2 2v14a2 2 0 002 2z"></path>
                        </svg>
                        <div class="min-w-0 flex-1">
                            <p class="font-medium text-slate-900 text-xs truncate">{{ item.name }}</p>
                            <p class="text-[11px] text-stone-500 font-mono truncate">{{ item.path }}</p>
                        </div>
                    </button>
                </div>

                <!-- Empty State -->
                <div v-if="!isSearching && query.trim() && results.length === 0 && semanticResults.length === 0 && taskResults.length === 0"
                    class="py-10 text-center text-stone-500 text-xs">
                    No matching files, notebooks, or tasks found for "{{ query.trim() }}".
                </div>
            </div>
        </div>
    </div>
    `,
};
