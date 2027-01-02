import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { useModalEscape } from '../../composables/useModalEscape.js';
import { formatSize } from '../../utils/format.js';
import { ZOOM_STEPS } from './noteMeta.js';

const MIN_ZOOM = ZOOM_STEPS[0];
const MAX_ZOOM = ZOOM_STEPS[ZOOM_STEPS.length - 1];

export default {
    name: 'ViewerToolbar',
    props: {
        file: { type: Object, default: null },
        fileExt: { type: String, default: '' },
        fileCategory: { type: String, default: 'unsupported' },
        parentFolderName: { type: String, default: 'Files' },
        equipment: { type: String, default: null },
        aiModel: { type: String, default: null },
        pageCount: { type: Number, default: 0 },
        activePageIndex: { type: Number, default: 0 },
        zoomPercent: { type: Number, default: 100 },
        downloading: { type: Boolean, default: false },
        canExportPdf: { type: Boolean, default: false },
        exportingPdf: { type: Boolean, default: false },
        hasOutline: { type: Boolean, default: false },
        isOutlineOpen: { type: Boolean, default: false },
        showSidePanel: { type: Boolean, default: false },
        isMobileSidePanelOpen: { type: Boolean, default: false },
        showOriginal: { type: Boolean, default: false },
        canToggleOriginal: { type: Boolean, default: false },
    },
    emits: [
        'close',
        'prev-page',
        'next-page',
        'zoom-in',
        'zoom-out',
        'reset-zoom',
        'download',
        'export-pdf',
        'toggle-outline',
        'toggle-side-panel',
        'toggle-original-pdf',
        'download-sidecar',
    ],
    /**
     * @param {{
     *   file?: Partial<FileItem> | null,
     *   fileCategory?: string,
     *   equipment?: string | null,
     *   aiModel?: string | null,
     *   pageCount?: number,
     * }} props
     */
    setup(props) {
        const formattedSize = computed(() => formatSize(props.file?.size));
        const showInfoPopover = ref(false);
        /** @type {import('vue').Ref<HTMLElement | null>} */
        const infoContainerRef = ref(null);

        const displayTitle = computed(() => {
            const raw = props.file?.name || 'Document Viewer';
            if (props.fileCategory === 'note' && raw.toLowerCase().endsWith('.note')) {
                return raw.slice(0, -5);
            }
            return raw;
        });

        const hasInfoDetails = computed(() =>
            Boolean(
                props.file?.name ||
                    props.equipment ||
                    (props.pageCount ?? 0) > 0 ||
                    formattedSize.value ||
                    props.aiModel,
            ),
        );

        const closeInfoPopover = () => {
            showInfoPopover.value = false;
        };

        /**
         * @param {MouseEvent} event
         */
        const handleDocumentClick = (event) => {
            if (!showInfoPopover.value) return;
            const target = /** @type {Node | null} */ (event.target);
            if (infoContainerRef.value && target && !infoContainerRef.value.contains(target)) {
                showInfoPopover.value = false;
            }
        };

        useModalEscape(closeInfoPopover, showInfoPopover);

        watch(
            () => props.file?.id,
            () => {
                showInfoPopover.value = false;
            },
        );

        onMounted(() => {
            if (typeof document !== 'undefined') {
                document.addEventListener('click', handleDocumentClick);
            }
        });

        onUnmounted(() => {
            if (typeof document !== 'undefined') {
                document.removeEventListener('click', handleDocumentClick);
            }
        });

        return {
            formattedSize,
            displayTitle,
            hasInfoDetails,
            showInfoPopover,
            infoContainerRef,
            MIN_ZOOM,
            MAX_ZOOM,
        };
    },
    template: `
    <!-- Top Viewer Header Bar -->
    <div class="flex-none bg-white border-b border-stone-200/80 px-3 sm:px-4 py-2 flex items-center justify-between gap-2 sm:gap-3 z-20">
        <!-- Left: Back Button, Desktop Outline Toggle & Clean Title -->
        <div class="flex items-center gap-1.5 sm:gap-2 min-w-0">
            <button @click="$emit('close')" type="button" aria-label="Back to files" :title="'Back to ' + parentFolderName"
                class="inline-flex items-center gap-1 p-1.5 sm:px-2 sm:py-1 rounded-lg text-xs font-medium text-stone-600 hover:text-slate-900 hover:bg-stone-100 transition-colors shrink-0">
                <svg class="w-4 h-4 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15 19l-7-7 7-7"></path>
                </svg>
                <span class="hidden sm:inline max-w-[120px] truncate">{{ parentFolderName }}</span>
            </button>

            <span class="hidden sm:inline text-stone-300 select-none">/</span>

            <button v-if="hasOutline" @click="$emit('toggle-outline')" type="button"
                data-toggle-outline-rail
                :aria-expanded="isOutlineOpen"
                aria-label="Toggle outline"
                :title="isOutlineOpen ? 'Hide outline' : 'Show outline'"
                :class="isOutlineOpen
                    ? 'bg-stone-200/80 text-slate-900'
                    : 'text-stone-500 hover:text-slate-900 hover:bg-stone-100'"
                class="hidden lg:inline-flex items-center justify-center p-1.5 rounded-lg transition-colors shrink-0">
                <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 6h16M4 12h10M4 18h7"></path>
                </svg>
            </button>

            <h3 class="text-sm font-semibold text-slate-900 truncate" :title="file?.name || 'Document Viewer'">
                {{ displayTitle }}
            </h3>
        </div>

        <!-- Center: Notebook Page Stepper & Zoom Controls (Desktop) -->
        <div v-if="fileCategory === 'note' && pageCount > 0" class="hidden sm:flex items-center gap-1.5 shrink-0">
            <!-- Page Jumper -->
            <div class="flex items-center bg-stone-100/90 rounded-lg p-0.5">
                <button @click="$emit('prev-page')" :disabled="activePageIndex <= 0" type="button"
                    aria-label="Previous page"
                    class="p-1 rounded-md text-stone-600 hover:text-slate-900 hover:bg-white disabled:opacity-35 disabled:hover:bg-transparent transition-all"
                    title="Previous page">
                    <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                        <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15 19l-7-7 7-7"></path>
                    </svg>
                </button>
                <span class="px-2 text-xs font-mono font-medium text-slate-700 tabular-nums">
                    {{ activePageIndex + 1 }} / {{ pageCount }}
                </span>
                <button @click="$emit('next-page')" :disabled="activePageIndex >= pageCount - 1" type="button"
                    aria-label="Next page"
                    class="p-1 rounded-md text-stone-600 hover:text-slate-900 hover:bg-white disabled:opacity-35 disabled:hover:bg-transparent transition-all"
                    title="Next page">
                    <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                        <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"></path>
                    </svg>
                </button>
            </div>

            <!-- Zoom Control -->
            <div class="flex items-center bg-stone-100/90 rounded-lg p-0.5">
                <button @click="$emit('zoom-out')" :disabled="zoomPercent <= MIN_ZOOM" type="button"
                    aria-label="Zoom out"
                    class="px-2 py-0.5 rounded-md text-xs font-mono font-bold text-stone-600 hover:text-slate-900 hover:bg-white disabled:opacity-35 transition-all"
                    title="Zoom out">−</button>
                <button @click="$emit('reset-zoom')" type="button"
                    aria-label="Reset zoom"
                    class="px-1.5 py-0.5 text-[11px] font-mono font-medium text-stone-600 hover:text-slate-900 tabular-nums"
                    title="Reset zoom">
                    {{ zoomPercent }}%
                </button>
                <button @click="$emit('zoom-in')" :disabled="zoomPercent >= MAX_ZOOM" type="button"
                    aria-label="Zoom in"
                    class="px-2 py-0.5 rounded-md text-xs font-mono font-bold text-stone-600 hover:text-slate-900 hover:bg-white disabled:opacity-35 transition-all"
                    title="Zoom in">+</button>
            </div>
        </div>

        <!-- Right: Version Toggle, Sidecar Download, Info Popover, Export PDF, Download & Mobile Inspector Toggle -->
        <div class="flex items-center gap-1 sm:gap-1.5 shrink-0">
            <!-- Original/Annotated segmented toggle for marked PDFs -->
            <div v-if="canToggleOriginal" data-viewer-version-toggle
                class="flex items-center bg-stone-100/90 rounded-lg p-0.5 shrink-0"
                role="group" aria-label="PDF version">
                <button @click="$emit('toggle-original-pdf')" :disabled="showOriginal" type="button"
                    data-viewer-version-original
                    :aria-pressed="showOriginal" title="Show the original PDF without annotations"
                    :class="showOriginal ? 'bg-stone-200/80 text-slate-900' : 'text-stone-500 hover:text-slate-900'"
                    class="px-1.5 sm:px-2 py-0.5 rounded-md text-[11px] font-semibold transition-colors disabled:cursor-default">
                    <span class="hidden sm:inline">Original</span><span class="sm:hidden">Orig</span>
                </button>
                <button @click="$emit('toggle-original-pdf')" :disabled="!showOriginal" type="button"
                    data-viewer-version-annotated
                    :aria-pressed="!showOriginal" title="Show the PDF with handwritten annotations"
                    :class="!showOriginal ? 'bg-stone-200/80 text-slate-900' : 'text-stone-500 hover:text-slate-900'"
                    class="px-1.5 sm:px-2 py-0.5 rounded-md text-[11px] font-semibold transition-colors disabled:cursor-default">
                    <span class="hidden sm:inline">Annotated</span><span class="sm:hidden">Ann</span>
                </button>
            </div>

            <!-- Download the paired binary .pdf.mark sidecar -->
            <button v-if="canToggleOriginal" @click="$emit('download-sidecar')" :disabled="downloading" type="button"
                data-viewer-sidecar-download
                aria-label="Download .mark sidecar" title="Download the .pdf.mark annotation file"
                class="flex items-center gap-1 p-1.5 sm:px-2 sm:py-1.5 text-stone-600 hover:text-slate-900 hover:bg-stone-100 rounded-lg text-xs font-medium transition-colors disabled:opacity-50 disabled:cursor-wait">
                <svg class="w-4 h-4 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z"></path>
                </svg>
                <span class="hidden lg:inline font-mono">.mark</span>
            </button>

            <!-- Progressive Disclosure: Technical File Info -->
            <div v-if="hasInfoDetails" ref="infoContainerRef" class="relative hidden sm:block">
                <button @click.stop="showInfoPopover = !showInfoPopover" type="button"
                    data-viewer-info-trigger
                    :aria-expanded="showInfoPopover"
                    aria-label="File details"
                    title="File details"
                    :class="showInfoPopover ? 'bg-stone-200/80 text-slate-900' : 'text-stone-500 hover:text-slate-900 hover:bg-stone-100'"
                    class="p-1.5 rounded-lg transition-colors">
                    <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                        <path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" d="M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"></path>
                    </svg>
                </button>

                <div v-if="showInfoPopover"
                    data-viewer-info-popover
                    class="absolute right-0 mt-1.5 w-64 bg-white rounded-xl border border-stone-200 shadow-lg p-3 z-30 text-xs space-y-2">
                    <p class="font-semibold text-slate-900 break-all leading-snug">{{ file?.name }}</p>
                    <dl class="space-y-1 text-[11px] text-stone-600 border-t border-stone-100 pt-2">
                        <div v-if="pageCount > 0" class="flex justify-between gap-2">
                            <dt class="text-stone-400">Pages</dt>
                            <dd class="font-mono tabular-nums text-slate-800">{{ pageCount }}</dd>
                        </div>
                        <div v-if="formattedSize" class="flex justify-between gap-2">
                            <dt class="text-stone-400">Size</dt>
                            <dd class="font-mono tabular-nums text-slate-800">{{ formattedSize }}</dd>
                        </div>
                        <div v-if="equipment" class="flex justify-between gap-2">
                            <dt class="text-stone-400">Device</dt>
                            <dd class="font-mono text-slate-800">{{ equipment }}</dd>
                        </div>
                        <div v-if="aiModel" class="flex justify-between gap-2">
                            <dt class="text-stone-400">OCR Model</dt>
                            <dd class="font-mono text-slate-800 truncate" :title="aiModel">{{ aiModel }}</dd>
                        </div>
                    </dl>
                </div>
            </div>

            <button v-if="fileCategory === 'note' && canExportPdf" @click="$emit('export-pdf')"
                :disabled="exportingPdf" :aria-busy="exportingPdf" type="button"
                :aria-label="exportingPdf ? 'Exporting PDF…' : 'Export PDF'"
                :title="exportingPdf ? 'Exporting PDF…' : 'Export PDF'"
                class="flex items-center gap-1.5 p-1.5 md:px-2.5 md:py-1.5 text-stone-600 hover:text-slate-900 hover:bg-stone-100 rounded-lg text-xs font-medium transition-colors disabled:opacity-50 disabled:cursor-wait">
                <svg aria-hidden="true" class="w-4 h-4 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" d="M7 21h10a2 2 0 002-2V9.414a1 1 0 00-.293-.707l-5.414-5.414A1 1 0 0012.586 3H7a2 2 0 00-2 2v14a2 2 0 002 2z"></path>
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" d="M9 13h6M9 17h4"></path>
                </svg>
                <span class="hidden md:inline">{{ exportingPdf ? 'Exporting…' : 'Export PDF' }}</span>
            </button>

            <button @click="$emit('download')" :disabled="downloading" type="button"
                aria-label="Download file"
                :title="downloading ? 'Downloading…' : 'Download'"
                class="flex items-center gap-1.5 p-1.5 sm:px-2.5 sm:py-1.5 text-stone-600 hover:text-slate-900 hover:bg-stone-100 rounded-lg text-xs font-medium transition-colors disabled:opacity-50 disabled:cursor-wait">
                <svg class="w-4 h-4 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" d="M4 16v2a2 2 0 002 2h12a2 2 0 002-2v-2M7 10l5 5 5-5M12 15V3"></path>
                </svg>
                <span class="hidden md:inline">{{ downloading ? 'Downloading…' : 'Download' }}</span>
            </button>

            <button v-if="showSidePanel" @click="$emit('toggle-side-panel')" type="button"
                :aria-expanded="isMobileSidePanelOpen"
                class="md:hidden px-2.5 py-1.5 bg-slate-900 text-white rounded-lg text-xs font-semibold shrink-0">
                {{ isMobileSidePanelOpen ? 'Hide Panel' : (hasOutline ? 'Notes' : 'Transcript') }}
            </button>
        </div>
    </div>

    <!-- Mobile Notebook Secondary Control Bar -->
    <div v-if="fileCategory === 'note' && pageCount > 0"
        class="flex sm:hidden items-center justify-between px-3 py-1 bg-stone-50/90 border-b border-stone-200/80 gap-2 z-20">
        <!-- Mobile Page Stepper -->
        <div class="flex items-center bg-white rounded-lg p-0.5 border border-stone-200/80">
            <button @click="$emit('prev-page')" :disabled="activePageIndex <= 0" type="button"
                aria-label="Previous page"
                class="p-1 rounded-md text-stone-600 hover:text-slate-900 hover:bg-stone-100 disabled:opacity-35 transition-all">
                <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15 19l-7-7 7-7"></path>
                </svg>
            </button>
            <span class="px-2 text-[11px] font-mono font-medium text-slate-700 tabular-nums">
                {{ activePageIndex + 1 }} / {{ pageCount }}
            </span>
            <button @click="$emit('next-page')" :disabled="activePageIndex >= pageCount - 1" type="button"
                aria-label="Next page"
                class="p-1 rounded-md text-stone-600 hover:text-slate-900 hover:bg-stone-100 disabled:opacity-35 transition-all">
                <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"></path>
                </svg>
            </button>
        </div>

        <!-- Mobile Zoom Controls -->
        <div class="flex items-center bg-white rounded-lg p-0.5 border border-stone-200/80">
            <button @click="$emit('zoom-out')" :disabled="zoomPercent <= MIN_ZOOM" type="button"
                aria-label="Zoom out"
                class="px-2 py-0.5 rounded-md text-xs font-mono font-bold text-stone-600 hover:text-slate-900 disabled:opacity-35 transition-all">−</button>
            <button @click="$emit('reset-zoom')" type="button"
                aria-label="Reset zoom"
                class="px-1.5 py-0.5 text-[11px] font-mono font-medium text-stone-600 hover:text-slate-900 tabular-nums">
                {{ zoomPercent }}%
            </button>
            <button @click="$emit('zoom-in')" :disabled="zoomPercent >= MAX_ZOOM" type="button"
                aria-label="Zoom in"
                class="px-2 py-0.5 rounded-md text-xs font-mono font-bold text-stone-600 hover:text-slate-900 disabled:opacity-35 transition-all">+</button>
        </div>
    </div>
    `,
};
