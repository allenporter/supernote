import { computed, nextTick, onUnmounted, ref, watch } from 'vue';
import { useModalEscape } from '../../composables/useModalEscape.js';
import { showToast } from '../../composables/useToast.js';
import { copyTextToClipboard } from '../../utils/clipboard.js';
import { renderMarkdown } from '../../utils/markdown.js';
import { splitMermaidSegments } from '../../utils/mermaid.js';
import MermaidBlock from './MermaidBlock.js';
import { formatContent, formatLinkLabel, hasCopyablePageText } from './noteMeta.js';
import ViewerOutlineList from './ViewerOutlineList.js';

export default {
    name: 'ViewerSidePanel',
    components: {
        MermaidBlock,
        ViewerOutlineList,
    },
    props: {
        fileId: { type: [String, Number], default: null },
        fileCategory: { type: String, default: 'note' },
        isOpenMobile: { type: Boolean, default: false },
        activeTab: { type: String, default: 'transcription' },
        activePageIndex: { type: Number, default: 0 },
        canNavigatePages: { type: Boolean, default: false },
        isLoadingTranscript: { type: Boolean, default: false },
        transcriptPages: { type: Array, default: () => [] },
        displayTranscriptPages: { type: Array, default: () => [] },
        outlineItems: { type: Array, default: () => [] },
        hasDesktopOutlineRail: { type: Boolean, default: false },
        pageMetaByIndex: { type: Map, default: () => new Map() },
        linksByPageIndex: { type: Map, default: () => new Map() },
        summaries: { type: Array, default: () => [] },
        aiStatus: { type: Object, default: null },
        transcriptEnabled: { type: Boolean, default: true },
        summariesEnabled: { type: Boolean, default: true },
    },
    emits: ['update:activeTab', 'close-mobile', 'select-page', 'keyword-click', 'link-click'],
    /**
     * @param {{
     *   fileId: string | number | null,
     *   fileCategory: string,
     *   isOpenMobile: boolean,
     *   activeTab: string,
     *   activePageIndex: number,
     *   canNavigatePages: boolean,
     *   isLoadingTranscript: boolean,
     *   transcriptPages: TranscriptPage[],
     *   displayTranscriptPages: TranscriptPage[],
     *   outlineItems: OutlineItem[],
     *   hasDesktopOutlineRail: boolean,
     *   pageMetaByIndex: Map<number, NotePageMeta>,
     *   linksByPageIndex: Map<number, NoteLink[]>,
     *   summaries: NoteSummary[],
     *   aiStatus: AiStatus | null,
     *   transcriptEnabled: boolean,
     *   summariesEnabled: boolean
     * }} props
     * @param {{
     *   expose: (exposed: Record<string, any>) => void,
     *   emit: (event: string, ...args: any[]) => void
     * }} context
     */
    setup(props, { expose, emit }) {
        /** @type {import('vue').Ref<HTMLElement | null>} */
        const transcriptScrollPane = ref(null);
        /** @type {import('vue').Ref<string | null>} */
        const copiedPageKey = ref(null);
        /** @type {ReturnType<typeof setTimeout> | null} */
        let copyResetTimer = null;

        function clearCopiedState() {
            if (copyResetTimer) {
                clearTimeout(copyResetTimer);
                copyResetTimer = null;
            }
            copiedPageKey.value = null;
        }

        /**
         * @param {number} pageIndex
         * @param {{ behavior?: ScrollBehavior }} [options={}]
         */
        function scrollToPage(pageIndex, options = {}) {
            const behavior = options.behavior || 'smooth';
            const pane = transcriptScrollPane.value;
            if (!pane) return;
            const cardEl = pane.querySelector(`[data-transcript-page="${pageIndex}"]`);
            if (!cardEl) return;

            if (pane.scrollHeight > pane.clientHeight) {
                const paneRect = pane.getBoundingClientRect();
                const cardRect = cardEl.getBoundingClientRect();
                if (cardRect.top < paneRect.top + 8 || cardRect.bottom > paneRect.bottom - 8) {
                    const targetTop = pane.scrollTop + (cardRect.top - paneRect.top) - 16;
                    pane.scrollTo({ top: Math.max(0, targetTop), behavior });
                }
            }
        }

        watch(
            () => props.activeTab,
            (tab) => {
                if (tab === 'transcription') {
                    nextTick(() => scrollToPage(props.activePageIndex));
                }
            },
        );

        watch(
            () => props.fileId,
            () => {
                clearCopiedState();
            },
        );

        useModalEscape(
            () => emit('close-mobile'),
            () => props.isOpenMobile,
        );

        onUnmounted(() => {
            clearCopiedState();
        });

        /**
         * @param {number} pageIdx
         */
        const getPageMeta = (pageIdx) => props.pageMetaByIndex.get(pageIdx) || null;
        /**
         * @param {number} pageIdx
         */
        const getPageKeywords = (pageIdx) => {
            const kws = getPageMeta(pageIdx)?.keywords;
            return Array.isArray(kws) ? kws : [];
        };
        /**
         * @param {number} pageIdx
         */
        const getPageLinks = (pageIdx) => props.linksByPageIndex.get(pageIdx) || [];
        /**
         * @param {NoteLink | null | undefined} link
         */
        const renderLinkLabel = (link) => formatLinkLabel(link, props.fileId);

        /**
         * @param {number} pageIndex
         */
        const isPageCopied = (pageIndex) => copiedPageKey.value === `page-${pageIndex}`;

        /**
         * @param {TranscriptPage} pageItem
         */
        async function copyPageTranscript(pageItem) {
            const text = formatContent(pageItem?.text);
            if (!text.trim()) return;
            const ok = await copyTextToClipboard(text);
            if (!ok) {
                showToast('Failed to copy transcript to clipboard', 'error');
                return;
            }
            const key = `page-${pageItem.pageIndex}`;
            copiedPageKey.value = key;
            if (copyResetTimer) clearTimeout(copyResetTimer);
            copyResetTimer = setTimeout(() => {
                if (copiedPageKey.value === key) {
                    copiedPageKey.value = null;
                }
                copyResetTimer = null;
            }, 2000);
        }

        const isStandaloneImage = computed(() => props.fileCategory === 'image');
        const hasOutline = computed(
            () => Array.isArray(props.outlineItems) && props.outlineItems.length > 0,
        );
        const visibleTabCount = computed(
            () => (hasOutline.value ? 1 : 0) + 1 + (props.summariesEnabled ? 1 : 0),
        );

        const primaryImagePage = computed(() => props.transcriptPages[0] || null);

        const primaryImageHtml = computed(() => {
            const page = primaryImagePage.value;
            if (!page?.text) return '';
            return renderMarkdown(page.text);
        });

        const transcriptEmptyMessage = computed(() => {
            if (!props.transcriptEnabled) {
                return 'Handwriting transcription is disabled on this server.';
            }
            if (props.aiStatus && !props.aiStatus.ocrEnabled) {
                return 'OCR is not enabled on this server. Configure an AI provider to automatically transcribe handwritten pages.';
            }
            return 'No OCR transcript available for this notebook yet. Background processing may still be running.';
        });

        const renderedSummaries = computed(() =>
            props.summaries.map((s, idx) => ({
                id: s.id || String(idx),
                name: s.name || null,
                html: renderMarkdown(s.content || ''),
            })),
        );

        /**
         * @param {string | null | undefined} text
         */
        const getTranscriptSegments = (text) => splitMermaidSegments(formatContent(text));

        expose({ scrollToPage });

        return {
            transcriptScrollPane,
            isStandaloneImage,
            hasOutline,
            visibleTabCount,
            primaryImagePage,
            primaryImageHtml,
            transcriptEmptyMessage,
            getPageMeta,
            getPageKeywords,
            getPageLinks,
            renderLinkLabel,
            formatContent,
            getTranscriptSegments,
            hasCopyablePageText,
            isPageCopied,
            copyPageTranscript,
            renderedSummaries,
        };
    },
    template: `
    <!-- Mobile Overlay Drawer Backdrop -->
    <div v-if="isOpenMobile" @click="$emit('close-mobile')" class="fixed inset-0 z-[60] bg-black/30 md:hidden"></div>

        <!-- Right Pane: Inspector (Transcript, Summaries & Mobile Outline) -->
        <div :class="isOpenMobile ? 'translate-y-0 visible pointer-events-auto' : 'translate-y-full invisible pointer-events-none md:translate-y-0 md:visible md:pointer-events-auto'"
            class="fixed md:static inset-x-0 bottom-0 z-[70] md:z-10 h-[65vh] md:h-full w-full max-w-[100vw] md:max-w-none md:w-80 lg:w-96 border-t md:border-t-0 md:border-l border-stone-200/80 bg-white flex flex-col shadow-2xl md:shadow-none transition-transform duration-200 ease-in-out flex-shrink-0 rounded-t-2xl md:rounded-none">

            <!-- Header Tab Bar (clean underline tabs; Outline tab hidden on lg: when left rail is active) -->
            <div v-if="!isStandaloneImage && visibleTabCount > 1"
                :class="hasDesktopOutlineRail && !summariesEnabled ? 'lg:hidden' : ''"
                class="flex items-center justify-between gap-2 px-3 border-b border-stone-200/80 bg-white flex-none">
                <div class="flex items-center gap-1 min-w-0">
                    <button v-if="hasOutline" @click="$emit('update:activeTab', 'outline')" type="button"
                        data-side-panel-tab="outline"
                        :class="[
                            activeTab === 'outline'
                                ? 'border-slate-900 text-slate-900 font-semibold'
                                : 'border-transparent text-stone-500 hover:text-slate-900 font-medium',
                            hasDesktopOutlineRail ? 'lg:hidden' : ''
                        ]"
                        class="py-2.5 px-2.5 border-b-2 text-xs transition-colors whitespace-nowrap">
                        Outline
                    </button>
                    <button @click="$emit('update:activeTab', 'transcription')" type="button"
                        data-side-panel-tab="transcription"
                        :class="activeTab === 'transcription'
                            ? 'border-slate-900 text-slate-900 font-semibold'
                            : 'border-transparent text-stone-500 hover:text-slate-900 font-medium'"
                        class="py-2.5 px-2.5 border-b-2 text-xs transition-colors whitespace-nowrap">
                        Transcript
                    </button>
                    <button v-if="summariesEnabled" @click="$emit('update:activeTab', 'insights')" type="button"
                        data-side-panel-tab="insights"
                        :class="activeTab === 'insights'
                            ? 'border-slate-900 text-slate-900 font-semibold'
                            : 'border-transparent text-stone-500 hover:text-slate-900 font-medium'"
                        class="py-2.5 px-2.5 border-b-2 text-xs transition-colors whitespace-nowrap">
                        Summaries
                    </button>
                </div>
                <button @click="$emit('close-mobile')" type="button"
                    class="md:hidden shrink-0 text-xs font-medium text-stone-500 hover:text-slate-900 px-1.5 py-1">
                    Done
                </button>
            </div>

            <!-- Standalone Image: OCR & Visual Description -->
            <div v-if="isStandaloneImage" class="p-4 flex-1 overflow-y-auto space-y-3" data-image-transcript-panel>
                <div class="flex items-center justify-between gap-2 pb-2 border-b border-stone-100">
                    <span class="text-xs font-semibold text-slate-900">Extracted Text &amp; Scene</span>
                    <div class="flex items-center gap-2 shrink-0">
                        <button v-if="primaryImagePage && primaryImageHtml"
                            type="button"
                            @click="copyPageTranscript(primaryImagePage)"
                            data-copy-image-transcript
                            :aria-label="isPageCopied(primaryImagePage.pageIndex) ? 'Copied image transcript' : 'Copy image transcript'"
                            :title="isPageCopied(primaryImagePage.pageIndex) ? 'Copied!' : 'Copy image transcript'"
                            :class="isPageCopied(primaryImagePage.pageIndex)
                                ? 'text-emerald-700'
                                : 'text-stone-500 hover:text-slate-900'"
                            class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px] font-medium transition-colors cursor-pointer">
                            <svg v-if="isPageCopied(primaryImagePage.pageIndex)" class="w-3.5 h-3.5 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2.25" d="M5 13l4 4L19 7"></path>
                            </svg>
                            <svg v-else class="w-3.5 h-3.5 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z"></path>
                            </svg>
                            <span>{{ isPageCopied(primaryImagePage.pageIndex) ? 'Copied' : 'Copy' }}</span>
                        </button>
                        <button @click="$emit('close-mobile')" type="button" class="md:hidden text-xs font-medium text-stone-500 hover:text-slate-900">Done</button>
                    </div>
                </div>

                <div v-if="isLoadingTranscript" class="py-12 text-center text-stone-500 text-xs">
                    <div class="animate-spin rounded-full h-5 w-5 border-2 border-stone-300 border-t-slate-900 mx-auto mb-2"></div>
                    Fetching image OCR &amp; description...
                </div>

                <div v-else-if="primaryImagePage" class="text-xs text-slate-800 leading-relaxed select-text">
                    <div v-if="primaryImageHtml" class="markdown-prose" data-image-analysis v-html="primaryImageHtml"></div>
                    <span v-else class="italic text-stone-500 font-sans">No text or description available for this image.</span>
                </div>
                <div v-else class="py-8 text-center text-xs text-stone-500 leading-relaxed">
                    {{ transcriptEmptyMessage }}
                </div>
            </div>

            <!-- Tab 0: Notebook Outline (Mobile / Tablet) -->
            <div v-else-if="activeTab === 'outline'" class="p-3 flex-1 overflow-y-auto" data-outline-panel>
                <ViewerOutlineList
                    v-if="outlineItems.length > 0"
                    :file-id="fileId"
                    :items="outlineItems"
                    :active-page-index="activePageIndex"
                    @select-page="$emit('select-page', $event)"
                />
                <div v-else class="py-8 text-center text-xs text-stone-500 leading-relaxed">
                    No headings found in this notebook.
                </div>
            </div>

            <!-- Tab 1: Editorial OCR Transcript -->
            <div v-else-if="activeTab === 'transcription'" ref="transcriptScrollPane" class="flex-1 overflow-y-auto">
                <div v-if="isLoadingTranscript" class="py-12 text-center text-stone-500 text-xs">
                    <div class="animate-spin rounded-full h-5 w-5 border-2 border-stone-300 border-t-slate-900 mx-auto mb-2"></div>
                    Fetching OCR transcript...
                </div>

                <div v-else-if="displayTranscriptPages.length > 0" class="divide-y divide-stone-200/70">
                    <div v-for="pageItem in displayTranscriptPages" :key="pageItem.pageId || pageItem.pageIndex"
                        :data-transcript-page="pageItem.pageIndex"
                        :class="activePageIndex === pageItem.pageIndex
                            ? 'border-l-2 border-slate-900 bg-stone-50/60'
                            : 'border-l-2 border-transparent bg-white'"
                        class="group px-4 py-3.5 transition-colors">
                        <div class="flex items-center justify-between gap-2 mb-2">
                            <button v-if="canNavigatePages" type="button"
                                @click="$emit('select-page', pageItem.pageIndex)"
                                class="flex items-center gap-1.5 min-w-0 text-left hover:text-slate-900 transition-colors cursor-pointer">
                                <span :class="activePageIndex === pageItem.pageIndex ? 'text-slate-900 font-semibold' : 'text-stone-600 font-medium'"
                                    class="text-xs tabular-nums shrink-0">
                                    Page {{ pageItem.pageIndex + 1 }}
                                </span>
                                <span v-if="pageItem.date || getPageMeta(pageItem.pageIndex)?.date" class="text-[11px] text-stone-400 font-mono tabular-nums truncate">
                                    · {{ pageItem.date || getPageMeta(pageItem.pageIndex)?.date }}
                                </span>
                                <span v-if="getPageMeta(pageItem.pageIndex)?.hasFiveStar" class="text-xs text-amber-500 shrink-0" title="Starred page">★</span>
                            </button>
                            <div v-else class="flex items-center gap-1.5 min-w-0">
                                <span class="text-xs font-medium text-stone-600 tabular-nums shrink-0">
                                    Page {{ pageItem.pageIndex + 1 }}
                                </span>
                                <span v-if="pageItem.date || getPageMeta(pageItem.pageIndex)?.date" class="text-[11px] text-stone-400 font-mono tabular-nums truncate">
                                    · {{ pageItem.date || getPageMeta(pageItem.pageIndex)?.date }}
                                </span>
                                <span v-if="getPageMeta(pageItem.pageIndex)?.hasFiveStar" class="text-xs text-amber-500 shrink-0" title="Starred page">★</span>
                            </div>

                            <button v-if="hasCopyablePageText(pageItem)"
                                type="button"
                                @click="copyPageTranscript(pageItem)"
                                :data-copy-page="pageItem.pageIndex"
                                :aria-label="isPageCopied(pageItem.pageIndex) ? ('Copied Page ' + (pageItem.pageIndex + 1) + ' transcript') : ('Copy Page ' + (pageItem.pageIndex + 1) + ' transcript')"
                                :title="isPageCopied(pageItem.pageIndex) ? 'Copied!' : ('Copy Page ' + (pageItem.pageIndex + 1) + ' transcript')"
                                :class="isPageCopied(pageItem.pageIndex)
                                    ? 'text-emerald-700 opacity-100'
                                    : 'text-stone-400 hover:text-slate-900 hover-reveal'"
                                class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px] font-medium transition-colors shrink-0 cursor-pointer">
                                <svg v-if="isPageCopied(pageItem.pageIndex)" class="w-3.5 h-3.5 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2.25" d="M5 13l4 4L19 7"></path>
                                </svg>
                                <svg v-else class="w-3.5 h-3.5 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z"></path>
                                </svg>
                                <span>{{ isPageCopied(pageItem.pageIndex) ? 'Copied' : 'Copy' }}</span>
                            </button>
                        </div>

                        <!-- Per-Page Keywords & Outgoing Links -->
                        <div v-if="getPageKeywords(pageItem.pageIndex).length > 0 || getPageLinks(pageItem.pageIndex).length > 0"
                            class="mb-2.5 flex flex-wrap items-center gap-1.5">
                            <button v-for="kw in getPageKeywords(pageItem.pageIndex)" :key="'kw-' + pageItem.pageIndex + '-' + kw"
                                type="button"
                                @click.stop="$emit('keyword-click', kw)"
                                :title="'Search notebooks for #' + kw"
                                class="inline-flex items-center px-2 py-0.5 rounded-md bg-stone-100 hover:bg-stone-200/80 text-stone-700 text-[11px] font-medium transition-colors cursor-pointer">
                                #{{ kw }}
                            </button>
                            <button v-for="(link, lIdx) in getPageLinks(pageItem.pageIndex)" :key="'lk-' + pageItem.pageIndex + '-' + lIdx"
                                type="button"
                                @click.stop="$emit('link-click', link)"
                                :title="link.target || renderLinkLabel(link)"
                                class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-sky-50/80 hover:bg-sky-100 text-sky-800 text-[11px] font-medium transition-colors cursor-pointer">
                                <svg class="w-3 h-3 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M13.828 10.172a4 4 0 00-5.656 0l-4 4a4 4 0 105.656 5.656l1.102-1.101m-.758-4.899a4 4 0 005.656 0l4-4a4 4 0 00-5.656-5.656l-1.1 1.1"></path>
                                </svg>
                                <span class="truncate max-w-[180px]">{{ renderLinkLabel(link) }}</span>
                            </button>
                        </div>

                        <div v-if="pageItem.hasTranscript" class="text-xs text-slate-800 leading-relaxed select-text space-y-2">
                            <template v-if="pageItem.text">
                                <template v-for="(seg, segIdx) in getTranscriptSegments(pageItem.text)" :key="'seg-' + pageItem.pageIndex + '-' + segIdx">
                                    <mermaid-block v-if="seg.type === 'mermaid'" :code="seg.content"></mermaid-block>
                                    <div v-else class="font-mono whitespace-pre-wrap">{{ seg.content }}</div>
                                </template>
                            </template>
                            <span v-else class="italic text-stone-400 font-sans">No text recognized on this page.</span>
                        </div>
                    </div>

                    <div v-if="transcriptPages.length === 0" class="p-6 text-center text-xs text-stone-500 leading-relaxed">
                        {{ transcriptEmptyMessage }}
                    </div>
                </div>

                <div v-else class="p-6 text-center text-xs text-stone-500 leading-relaxed">
                    {{ transcriptEmptyMessage }}
                </div>
            </div>

            <!-- Tab 2: Summaries -->
            <div v-if="activeTab === 'insights' && summariesEnabled" class="flex-1 overflow-y-auto divide-y divide-stone-200/70">
                <template v-if="renderedSummaries.length > 0">
                    <div v-for="s in renderedSummaries" :key="s.id"
                        data-summary-card
                        class="p-4 text-xs text-slate-800 leading-relaxed select-text">
                        <p v-if="s.name" class="font-semibold text-slate-900 mb-2">{{ s.name }}</p>
                        <div v-if="s.html" class="markdown-prose" v-html="s.html"></div>
                        <p v-else class="italic text-stone-400">No summary content.</p>
                    </div>
                </template>

                <div v-else class="p-6 text-center text-xs text-stone-500 leading-relaxed">
                    No summaries generated yet for this notebook.
                </div>
            </div>
        </div>
    `,
};
