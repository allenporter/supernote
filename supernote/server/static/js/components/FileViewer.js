import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { downloadFile, fetchDownloadUrl, searchFiles } from '../api/files.js';
import {
    convertNoteToPng,
    downloadPdfMarkPdf,
    exportNoteToPdf,
    fetchNoteCover,
    fetchNoteMetadata,
    fetchPdfMarkPdfUrl,
    fetchSummaries,
    fetchTranscript,
} from '../api/notes.js';
import { fetchAiStatus } from '../api/system.js';
import { useCanvasScrollSync } from '../composables/useCanvasScrollSync.js';
import { isComponentRunning } from '../composables/useServerFeatures.js';
import { showToast } from '../composables/useToast.js';
import { getErrorMessage, getFileExtension } from '../utils/format.js';
import {
    buildDisplayTranscriptPages,
    buildOutlineItems,
    formatPageStyle,
    MAX_TEXT_PREVIEW_BYTES,
    parseSafeHttpUrl,
    resolveFileCategory,
    resolveFileExt,
} from './viewer/noteMeta.js';
import ViewerMediaPreview from './viewer/ViewerMediaPreview.js';
import ViewerOutlineList from './viewer/ViewerOutlineList.js';
import ViewerSidePanel from './viewer/ViewerSidePanel.js';
import ViewerToolbar from './viewer/ViewerToolbar.js';

export default {
    name: 'FileViewer',
    components: {
        ViewerToolbar,
        ViewerMediaPreview,
        ViewerOutlineList,
        ViewerSidePanel,
    },
    props: {
        file: { type: Object, default: null },
        initialPage: { type: Number, default: null },
        pageJumpSeq: { type: Number, default: 0 },
        parentFolderName: { type: String, default: 'Files' },
    },
    emits: ['close', 'page-change', 'open-file', 'search'],
    /**
     * @param {Record<string, any>} props
     * @param {{ emit: (event: string, ...args: any[]) => void }} context
     */
    setup(props, { emit }) {
        /** @type {import('vue').Ref<NotePngPage[]>} */
        const pages = ref([]);
        /** @type {import('vue').Ref<string | null>} */
        const previewUrl = ref(null);
        /**
         * Cover PNG shown behind a marked-PDF placeholder while the merged
         * annotated export builds. `null` keeps the generic spinner fallback.
         * @type {import('vue').Ref<string | null>}
         */
        const coverPreviewUrl = ref(null);
        /** Resolved merged annotated-PDF URL for the current file, kept so toggling back to Annotated needs no second request. */
        /** @type {import('vue').Ref<string | null>} */
        const mergedPdfUrl = ref(null);
        /** True while a merged annotated-PDF request is in flight (drives the "Building annotated PDF…" badge). */
        const mergedPdfLoading = ref(false);
        /** Inline error message when the merged annotated-PDF request fails; clears on retry. */
        /** @type {import('vue').Ref<string | null>} */
        const mergedPdfError = ref(null);
        /** When true, a marked PDF previews/downloads the untouched base file instead of the merged annotated PDF. */
        const showOriginalPdf = ref(false);
        const textContent = ref('');
        const isTextTooLarge = ref(false);
        const isLoading = ref(true);
        /** @type {import('vue').Ref<string | null>} */
        const error = ref(null);
        const downloading = ref(false);
        const exportingPdf = ref(false);

        const activeRightTab = ref('transcription'); // 'outline' | 'transcription' | 'insights'
        const transcriptEnabled = computed(() => isComponentRunning('transcript'));
        const summariesEnabled = computed(() => isComponentRunning('summary'));
        const previewsEnabled = computed(() => isComponentRunning('conversion'));
        const isOutlineOpen = ref(true);
        const isMobileSidePanelOpen = ref(false);
        /** @type {import('vue').Ref<TranscriptPage[]>} */
        const transcriptPages = ref([]);
        /** @type {import('vue').Ref<Record<string, string>>} */
        const titleTranscripts = ref({});
        /** @type {import('vue').Ref<NoteMetadata | null>} */
        const noteMetadata = ref(null);
        /** @type {import('vue').Ref<NoteSummary[]>} */
        const realSummaries = ref([]);
        /** @type {import('vue').Ref<AiStatus | null>} */
        const aiStatus = ref(null);
        const isLoadingTranscript = ref(false);

        const {
            activePageIndex,
            leftScrollPane,
            sidePanelRef,
            zoomPercent,
            canvasMaxWidthPx,
            zoomIn,
            zoomOut,
            resetZoom,
            prevPage,
            nextPage,
            jumpToTargetPage,
            scrollToCanvasPage,
            scrollTranscriptToPage,
            handlePageImageLoad,
            updateActivePageFromScroll,
            setupPageObserver,
            teardownPageObserver,
            clearPendingTargetPage,
        } = useCanvasScrollSync({ pages, transcriptPages });

        let activeLoadSeq = 0;
        /** @type {AbortController | null} */
        let textFetchController = null;

        function abortTextFetch() {
            if (textFetchController) {
                textFetchController.abort();
                textFetchController = null;
            }
        }

        /** Bumped by every preview swap so a background merge resolves only for the current one. */
        let previewSeq = 0;

        function invalidatePreviews() {
            previewSeq += 1;
        }

        /**
         * Append the browser's `inline=1` hint so PDFs render inside the viewer
         * iframe instead of triggering a download.
         * @param {string} signedUrl
         */
        const withInlineFlag = (signedUrl) =>
            signedUrl.includes('?') ? `${signedUrl}&inline=1` : `${signedUrl}?inline=1`;

        /**
         * Apply an inline PDF URL as the active preview, honoring a requested
         * initial page via the `#page=` fragment.
         * @param {string} inlineUrl
         */
        const setPreviewUrl = (inlineUrl) => {
            previewUrl.value =
                typeof props.initialPage === 'number' && props.initialPage >= 0
                    ? `${inlineUrl}#page=${props.initialPage + 1}`
                    : inlineUrl;
        };

        const fileExt = computed(() => resolveFileExt(props.file));
        const fileCategory = computed(() => resolveFileCategory(fileExt.value));

        const showSidePanel = computed(() => {
            return (
                fileCategory.value === 'note' ||
                (fileCategory.value === 'pdf' && Boolean(props.file?.isPdfMarked)) ||
                transcriptPages.value.length > 0 ||
                realSummaries.value.length > 0
            );
        });
        const canNavigatePages = computed(
            () =>
                pages.value.length > 0 ||
                (fileCategory.value === 'pdf' && Boolean(props.file?.isPdfMarked)),
        );

        const pageMetaByIndex = computed(() => {
            /** @type {Map<number, NotePageMeta>} */
            const map = new Map();
            const list = noteMetadata.value?.pages;
            if (Array.isArray(list)) {
                for (const item of list) {
                    if (typeof item.pageIndex === 'number') {
                        map.set(item.pageIndex, item);
                    }
                }
            }
            return map;
        });

        const transcriptByIndex = computed(() => {
            /** @type {Map<number, TranscriptPage>} */
            const map = new Map();
            for (const item of transcriptPages.value) {
                if (typeof item.pageIndex === 'number') {
                    map.set(item.pageIndex, item);
                }
            }
            return map;
        });

        const linksByPageIndex = computed(() => {
            /** @type {Map<number, NoteLink[]>} */
            const map = new Map();
            const list = noteMetadata.value?.links;
            if (Array.isArray(list)) {
                for (const lk of list) {
                    if (typeof lk.pageIndex === 'number') {
                        const arr = map.get(lk.pageIndex) || [];
                        arr.push(lk);
                        map.set(lk.pageIndex, arr);
                    }
                }
            }
            return map;
        });

        /**
         * @param {number} pageIdx
         */
        const getPageMeta = (pageIdx) => pageMetaByIndex.value.get(pageIdx) || null;

        /**
         * @param {number} pageIdx
         */
        const getPageRightMeta = (pageIdx) => {
            const meta = getPageMeta(pageIdx);
            const date = meta?.date || transcriptByIndex.value.get(pageIdx)?.date || null;
            const styleLabel = formatPageStyle(meta?.style);
            const parts = [date, styleLabel].filter(Boolean);
            return parts.join(' · ');
        };

        const displayTranscriptPages = computed(() =>
            buildDisplayTranscriptPages(
                transcriptPages.value,
                noteMetadata.value,
                pageMetaByIndex.value,
                linksByPageIndex.value,
            ),
        );

        const outlineItems = computed(() =>
            buildOutlineItems(noteMetadata.value, titleTranscripts.value),
        );
        const hasOutline = computed(() => outlineItems.value.length > 0);

        /**
         * @param {number} pageIndex
         */
        const handleSelectSidePanelPage = (pageIndex) => {
            if (fileCategory.value === 'pdf' && props.file?.isPdfMarked) {
                activePageIndex.value = pageIndex;
                if (previewUrl.value) {
                    previewUrl.value = `${previewUrl.value.split('#')[0]}#page=${pageIndex + 1}`;
                }
                isMobileSidePanelOpen.value = false;
                return;
            }
            scrollToCanvasPage(pageIndex);
            scrollTranscriptToPage(pageIndex);
            isMobileSidePanelOpen.value = false;
        };

        /**
         * @param {string} keyword
         */
        const handleKeywordClick = (keyword) => {
            const trimmed = String(keyword || '').trim();
            if (!trimmed) return;
            isMobileSidePanelOpen.value = false;
            emit('search', trimmed);
        };

        /**
         * @param {string | number} fileId
         * @param {string} fileName
         * @param {number | null | undefined} targetPageIndex
         */
        const buildLinkedFilePayload = (fileId, fileName, targetPageIndex) => ({
            id: String(fileId),
            name: fileName || undefined,
            extension: getFileExtension(fileName) || 'note',
            isDirectory: false,
            pageIndex: typeof targetPageIndex === 'number' ? targetPageIndex : 0,
        });

        /**
         * @param {NoteLink | null | undefined} link
         */
        const handleNoteLinkClick = async (link) => {
            if (!link) return;
            if (link.linkType === 'web' && link.target) {
                const safeUrl = parseSafeHttpUrl(link.target);
                if (safeUrl) {
                    window.open(safeUrl, '_blank', 'noopener,noreferrer');
                } else {
                    showToast('Blocked unsafe or invalid web link URL.');
                }
                return;
            }
            const targetBaseName = link.target ? (link.target.split('/').pop() || '').trim() : '';
            if (link.targetFileId && String(link.targetFileId) !== String(props.file?.id)) {
                isMobileSidePanelOpen.value = false;
                emit(
                    'open-file',
                    buildLinkedFilePayload(link.targetFileId, targetBaseName, link.targetPageIndex),
                );
                return;
            }
            if (link.linkType === 'file' && targetBaseName) {
                isMobileSidePanelOpen.value = false;
                try {
                    const matches = await searchFiles(targetBaseName);
                    const fileMatches = matches.filter((m) => !m.isDirectory);
                    const exact =
                        fileMatches.find((m) => m.name === targetBaseName) ||
                        fileMatches[0] ||
                        null;
                    if (exact?.id) {
                        const fileName = exact.name || targetBaseName;
                        emit(
                            'open-file',
                            buildLinkedFilePayload(exact.id, fileName, link.targetPageIndex),
                        );
                        return;
                    }
                } catch {
                    // Fall back to opening search modal with the target filename
                }
                emit('search', targetBaseName);
                return;
            }
            if (typeof link.targetPageIndex === 'number') {
                scrollToCanvasPage(link.targetPageIndex);
                scrollTranscriptToPage(link.targetPageIndex);
                isMobileSidePanelOpen.value = false;
            }
        };

        const loadingMessage = computed(() => {
            switch (fileCategory.value) {
                case 'note':
                    return 'Rendering notebook pages...';
                case 'image':
                    return 'Loading image preview...';
                case 'pdf':
                    return 'Loading PDF document...';
                case 'text':
                    return 'Loading text content...';
                default:
                    return 'Loading file...';
            }
        });

        const handleDownload = async () => {
            if (!props.file || downloading.value) return;
            downloading.value = true;
            try {
                if (
                    fileCategory.value === 'pdf' &&
                    props.file.isPdfMarked &&
                    !showOriginalPdf.value
                ) {
                    await downloadPdfMarkPdf(props.file.id);
                } else {
                    await downloadFile(props.file.id);
                }
            } catch (e) {
                showToast(`Failed to download: ${getErrorMessage(e)}`);
            } finally {
                downloading.value = false;
            }
        };

        /**
         * Request the merged annotated-PDF export for the file currently shown,
         * off the critical rendering path. The `/to/pdf` endpoint builds the merge
         * inline on a cache miss and only errors on a genuine failure (unpaired
         * pair, unreadable PDF), so this fires once — there is nothing to poll.
         * Results are guarded by `previewSeq`: a file switch or another preview
         * swap invalidates them, while a toggle leaves the merge request alone
         * because its answer still applies to the Annotated view. On success the
         * iframe swaps in; on failure the placeholder stays and an inline retry is
         * offered instead of an endless "Building annotated PDF…" pulse.
         */
        const loadMergedPdfPreview = () => {
            if (!props.file?.isPdfMarked) return;
            const seq = previewSeq;
            mergedPdfLoading.value = true;
            mergedPdfError.value = null;
            void fetchPdfMarkPdfUrl(props.file.id)
                .then((resolvedUrl) => {
                    if (seq !== previewSeq || !props.file) return;
                    mergedPdfUrl.value = resolvedUrl;
                    if (!showOriginalPdf.value) setPreviewUrl(withInlineFlag(resolvedUrl));
                })
                .catch(() => {
                    if (seq !== previewSeq || !props.file) return;
                    mergedPdfError.value = 'Annotated PDF unavailable.';
                })
                .finally(() => {
                    if (seq === previewSeq) mergedPdfLoading.value = false;
                });
        };

        /** Retry a failed merged-PDF request after clearing its error. */
        const handleRetryMergedPdf = () => loadMergedPdfPreview();

        /**
         * Switch the marked-PDF preview between the merged annotated PDF and the
         * untouched base PDF. Swaps only `previewUrl` — no full `loadFileContent()`
         * re-fetch, so the side panel/transcript state survives the toggle, and a
         * separate `previewSeq` guard drops stale results when another preview
         * swap races this request (a file switch bumps both). Toggling back to
         * Annotated clears the base PDF's URL first so the placeholder never shows
         * the wrong document, then reuses an already-resolved export or requests
         * it once in the background.
         */
        const handleToggleOriginalPdf = async () => {
            if (!props.file || isLoading.value) return;
            showOriginalPdf.value = !showOriginalPdf.value;
            invalidatePreviews();
            mergedPdfError.value = null;
            const seq = previewSeq;
            const category = fileCategory.value;
            if (category !== 'pdf') return;

            // Switching to Annotated with no resolved export: clear whatever the
            // iframe was showing so it cannot keep rendering the base PDF, and
            // let the placeholder carry the cover until the merge swaps in.
            if (!showOriginalPdf.value && !previewUrl.value) {
                previewUrl.value = null;
                loadMergedPdfPreview();
                return;
            }

            try {
                if (showOriginalPdf.value) {
                    const signedUrl = await fetchDownloadUrl(props.file.id);
                    if (seq !== previewSeq || !props.file) return;
                    setPreviewUrl(withInlineFlag(signedUrl));
                    return;
                }

                // Switching to Annotated without a cached export: reuse the one
                // already resolved for this file, otherwise request it now.
                if (mergedPdfUrl.value) {
                    setPreviewUrl(withInlineFlag(mergedPdfUrl.value));
                    return;
                }
                loadMergedPdfPreview();
            } catch (e) {
                if (seq !== previewSeq) return;
                // Restore the previous mode so the toggle reflects what is shown.
                showOriginalPdf.value = !showOriginalPdf.value;
                showToast(`Failed to switch PDF version: ${getErrorMessage(e)}`);
            }
        };

        /** Download the paired binary `.pdf.mark` sidecar (backup / re-sync to another device). */
        const handleDownloadSidecar = async () => {
            // `pdfMarkFileId` is undefined for notes and unpaired PDFs; bail out rather
            // than request a download with no id.
            if (!props.file?.pdfMarkFileId || downloading.value) return;
            downloading.value = true;
            try {
                await downloadFile(props.file.pdfMarkFileId);
            } catch (e) {
                showToast(`Failed to download sidecar: ${getErrorMessage(e)}`);
            } finally {
                downloading.value = false;
            }
        };

        const handleExportPdf = async () => {
            if (!props.file || exportingPdf.value) return;
            exportingPdf.value = true;
            try {
                await exportNoteToPdf(props.file.id);
            } catch (e) {
                showToast(`Failed to export PDF: ${getErrorMessage(e)}`);
            } finally {
                exportingPdf.value = false;
            }
        };

        /**
         * @param {string | number} fileId
         * @param {number} seq
         * @param {{ preserveMetaOnNull?: boolean }} [options={}]
         * @returns {Promise<boolean>}
         */
        const fetchAndApplyNoteInsights = async (
            fileId,
            seq,
            { preserveMetaOnNull = false } = {},
        ) => {
            const id = String(fileId);
            isLoadingTranscript.value = true;
            /** @type {TranscriptResult} */
            const emptyTranscript = { pages: [], titles: {} };
            /** @type {[TranscriptResult, NoteSummary[], NoteMetadata | null]} */
            const [transcriptData, summariesData, metaData] = await Promise.all([
                transcriptEnabled.value
                    ? fetchTranscript(id).catch(() => emptyTranscript)
                    : emptyTranscript,
                summariesEnabled.value ? fetchSummaries(id).catch(() => []) : [],
                isComponentRunning('note_metadata')
                    ? fetchNoteMetadata(id).catch(() => null)
                    : null,
            ]);
            if (seq !== activeLoadSeq) return false;

            transcriptPages.value = transcriptData.pages;
            titleTranscripts.value = transcriptData.titles;
            if (!preserveMetaOnNull || metaData) {
                noteMetadata.value = metaData;
            }
            realSummaries.value = summariesData;
            return true;
        };

        /**
         * Fire the transcript/summary/metadata fetch off the critical rendering
         * path: the page already shows its cover or preview, and results land in
         * the side panel whenever they arrive (stale loads are dropped via `seq`).
         * @param {string | number} fileId
         * @param {number} seq
         */
        const loadInsightsAsync = async (fileId, seq) => {
            try {
                const applied = await fetchAndApplyNoteInsights(fileId, seq);
                if (!applied || seq !== activeLoadSeq) return;
                if (
                    summariesEnabled.value &&
                    displayTranscriptPages.value.length === 0 &&
                    realSummaries.value.length > 0
                ) {
                    activeRightTab.value = 'insights';
                } else if (
                    displayTranscriptPages.value.length === 0 &&
                    outlineItems.value.length > 0 &&
                    typeof window !== 'undefined' &&
                    window.innerWidth < 1024
                ) {
                    activeRightTab.value = 'outline';
                } else {
                    activeRightTab.value = 'transcription';
                }
            } catch {
                // Side-panel data is best-effort; a failed insights fetch must not
                // blank out an already-rendered page.
            } finally {
                // The side panel's own lifecycle owns this flag: `loadFileContent()`
                // must not clear it while the insights fetch is still in flight, or
                // a background merge request would leave it stuck on "loading".
                if (seq === activeLoadSeq) {
                    isLoadingTranscript.value = false;
                }
            }
        };

        /**
         * Reload the viewer content. External callers (file switch, pairing
         * change) pass no options and land on the annotated view; the
         * Original/Annotated toggle re-invokes this with an explicit mode so
         * the flag is never read-and-reset here (that would flip the mode back).
         * @param {{ original?: boolean }} [options]
         */
        const loadFileContent = async ({ original = false } = {}) => {
            if (!props.file) return;
            const seq = ++activeLoadSeq;
            abortTextFetch();

            teardownPageObserver();
            clearPendingTargetPage();
            invalidatePreviews();
            mergedPdfUrl.value = null;
            mergedPdfLoading.value = false;
            mergedPdfError.value = null;
            pages.value = [];
            previewUrl.value = null;
            coverPreviewUrl.value = null;
            showOriginalPdf.value = original;
            textContent.value = '';
            isTextTooLarge.value = false;
            transcriptPages.value = [];
            titleTranscripts.value = {};
            noteMetadata.value = null;
            activePageIndex.value =
                typeof props.initialPage === 'number' && props.initialPage >= 0
                    ? props.initialPage
                    : 0;
            realSummaries.value = [];
            isLoading.value = true;
            error.value = null;

            const category = fileCategory.value;

            try {
                if (category === 'note' && previewsEnabled.value) {
                    const pngPages = await convertNoteToPng(props.file.id);
                    if (seq !== activeLoadSeq) return;
                    pages.value = pngPages;
                } else if (category === 'image') {
                    isLoadingTranscript.value = true;
                    /** @type {TranscriptResult} */
                    const emptyTranscript = { pages: [], titles: {} };
                    const [signedUrl, transcriptData] = await Promise.all([
                        fetchDownloadUrl(props.file.id),
                        transcriptEnabled.value
                            ? fetchTranscript(String(props.file.id)).catch(() => emptyTranscript)
                            : emptyTranscript,
                    ]);
                    if (seq !== activeLoadSeq) return;
                    previewUrl.value = signedUrl;
                    transcriptPages.value = transcriptData.pages;
                } else if (category === 'pdf' && props.file.isPdfMarked) {
                    // Marked PDFs render their cover placeholder immediately and
                    // resolve the merged annotated export in the background: a
                    // cached one swaps into the iframe right away, otherwise the
                    // request completes once and an inline error/retry appears if
                    // it fails. Only if no cover exists yet do we fall back to
                    // the plain spinner.
                    const useMerged = !showOriginalPdf.value;
                    if (useMerged) {
                        coverPreviewUrl.value = previewsEnabled.value
                            ? await fetchNoteCover(props.file.id).catch(() => null)
                            : null;
                        if (seq !== activeLoadSeq || !props.file) return;
                        loadMergedPdfPreview();
                    } else {
                        const signedUrl = await fetchDownloadUrl(props.file.id);
                        if (seq !== activeLoadSeq || !props.file) return;
                        setPreviewUrl(withInlineFlag(signedUrl));
                    }
                } else if (category === 'pdf') {
                    const signedUrl = await fetchDownloadUrl(props.file.id);
                    if (seq !== activeLoadSeq || !props.file) return;
                    setPreviewUrl(withInlineFlag(signedUrl));
                } else if (category === 'text') {
                    const fileSize = Number(props.file.size || 0);
                    if (fileSize > MAX_TEXT_PREVIEW_BYTES) {
                        isTextTooLarge.value = true;
                    } else {
                        const signedUrl = await fetchDownloadUrl(props.file.id);
                        if (seq !== activeLoadSeq) return;
                        const controller = new AbortController();
                        textFetchController = controller;
                        const resp = await fetch(signedUrl, { signal: controller.signal });
                        if (seq !== activeLoadSeq) return;
                        if (!resp.ok) {
                            throw new Error(`Failed to fetch text file (${resp.status})`);
                        }
                        const contentLength = Number(resp.headers.get('Content-Length') || 0);
                        if (contentLength > MAX_TEXT_PREVIEW_BYTES) {
                            if (resp.body) {
                                await resp.body.cancel().catch(() => {});
                            }
                            isTextTooLarge.value = true;
                        } else {
                            const txt = await resp.text();
                            if (seq !== activeLoadSeq) return;
                            textContent.value = txt;
                        }
                    }
                }

                if (
                    category === 'note' ||
                    (category === 'pdf' && Boolean(props.file.isPdfMarked))
                ) {
                    // Insights fill the side panel asynchronously — the page renders
                    // from its cover/preview above without waiting on OCR results,
                    // and `fetchAndApplyNoteInsights` drops stale writes via `seq`.
                    activeRightTab.value = 'transcription';
                    void loadInsightsAsync(props.file.id, seq);
                } else {
                    activeRightTab.value = 'transcription';
                }
            } catch (e) {
                if (seq !== activeLoadSeq) return;
                console.error('Failed to load file content:', e);
                error.value =
                    category === 'note' || (category === 'pdf' && Boolean(props.file.isPdfMarked))
                        ? 'Failed to load document preview.'
                        : `Failed to load file preview: ${getErrorMessage(e)}`;
            } finally {
                if (seq === activeLoadSeq) {
                    textFetchController = null;
                    isLoading.value = false;
                    if (category === 'note' && pages.value.length > 0) {
                        const initialTarget =
                            typeof props.initialPage === 'number' && props.initialPage >= 0
                                ? props.initialPage
                                : 0;
                        await jumpToTargetPage(initialTarget, { smooth: false });
                        if (seq === activeLoadSeq) {
                            await setupPageObserver();
                        }
                    } else if (typeof props.initialPage === 'number' && props.initialPage >= 0) {
                        await jumpToTargetPage(props.initialPage, { smooth: false });
                    }
                }
            }
        };

        const refreshInsights = async () => {
            if (!props.file) return;
            if (fileCategory.value === 'image') {
                if (!transcriptEnabled.value) return;
                const seq = activeLoadSeq;
                isLoadingTranscript.value = true;
                try {
                    const transcriptData = await fetchTranscript(String(props.file.id));
                    if (seq === activeLoadSeq) {
                        transcriptPages.value = transcriptData.pages;
                    }
                } catch {
                    // Preserve any already-rendered image analysis on transient refresh failure.
                } finally {
                    if (seq === activeLoadSeq) {
                        isLoadingTranscript.value = false;
                    }
                }
                return;
            }
            if (
                fileCategory.value !== 'note' &&
                !(fileCategory.value === 'pdf' && props.file?.isPdfMarked)
            ) {
                transcriptPages.value = [];
                titleTranscripts.value = {};
                realSummaries.value = [];
                noteMetadata.value = null;
                return;
            }
            const seq = activeLoadSeq;
            try {
                await fetchAndApplyNoteInsights(props.file.id, seq, { preserveMetaOnNull: true });
            } finally {
                if (seq === activeLoadSeq) {
                    isLoadingTranscript.value = false;
                }
            }
        };

        const handleDigestSync = () => {
            refreshInsights();
        };

        /**
         * @param {CustomEvent<any>} event
         */
        const handleFileSync = (event) => {
            if (!props.file) return;
            // `pdfMarkFileId` is undefined for notes and unpaired PDFs. Without this
            // guard, an event carrying neither `id` nor `newId` compares
            // `String(undefined) === String(undefined)` and reloads the viewer for an
            // unrelated file.
            const markFileId = props.file.pdfMarkFileId;
            const hasMarkPair = Boolean(markFileId);
            const entries = event?.detail?.data;
            if (Array.isArray(entries)) {
                const matchesFile = entries.some(
                    (item) =>
                        String(item.id) === String(props.file.id) ||
                        String(item.newId) === String(props.file.id) ||
                        (hasMarkPair &&
                            (String(item.id) === String(markFileId) ||
                                String(item.newId) === String(markFileId))) ||
                        item.messageType === 'STARTSYNC',
                );
                if (matchesFile) {
                    loadFileContent();
                }
            } else {
                loadFileContent();
            }
        };

        onMounted(() => {
            window.addEventListener('supernote:digest-sync', handleDigestSync);
            window.addEventListener('supernote:file-sync', handleFileSync);
            if (isComponentRunning('ai')) {
                fetchAiStatus()
                    .then((status) => {
                        aiStatus.value = status;
                    })
                    .catch(() => {});
            }
            loadFileContent();
        });

        onUnmounted(() => {
            activeLoadSeq++;
            invalidatePreviews();
            abortTextFetch();
            window.removeEventListener('supernote:digest-sync', handleDigestSync);
            window.removeEventListener('supernote:file-sync', handleFileSync);
        });

        watch(
            () => [props.file?.id, fileCategory.value, props.file?.isPdfMarked],
            ([newId, newCategory, newPdfMarked], [oldId, oldCategory, oldPdfMarked]) => {
                if (newId !== oldId) {
                    isMobileSidePanelOpen.value = false;
                }
                if (
                    newId &&
                    (newId !== oldId ||
                        newCategory !== oldCategory ||
                        Boolean(newPdfMarked) !== Boolean(oldPdfMarked))
                ) {
                    loadFileContent();
                }
            },
        );

        watch(
            () => [props.initialPage, props.pageJumpSeq],
            ([newPage]) => {
                if (!isLoading.value && typeof newPage === 'number' && newPage >= 0) {
                    jumpToTargetPage(newPage, { smooth: true });
                }
            },
        );

        watch(activePageIndex, (newIdx) => {
            if (!isLoading.value && fileCategory.value === 'note' && pages.value.length > 0) {
                emit('page-change', newIdx);
            }
        });

        return {
            pages,
            previewUrl,
            coverPreviewUrl,
            mergedPdfLoading,
            mergedPdfError,
            handleRetryMergedPdf,
            showMergedPdfPlaceholder: computed(
                () =>
                    fileCategory.value === 'pdf' &&
                    Boolean(props.file?.isPdfMarked) &&
                    !showOriginalPdf.value &&
                    isLoading.value === false &&
                    error.value === null &&
                    !previewUrl.value,
            ),
            textContent,
            isTextTooLarge,
            fileExt,
            fileCategory,
            showSidePanel,
            canNavigatePages,
            zoomPercent,
            canvasMaxWidthPx,
            zoomOut,
            zoomIn,
            resetZoom,
            prevPage,
            nextPage,
            loadingMessage,
            isLoading,
            error,
            downloading,
            handleDownload,
            showOriginalPdf,
            canToggleOriginalPdf: computed(
                () => fileCategory.value === 'pdf' && Boolean(props.file?.isPdfMarked),
            ),
            handleToggleOriginalPdf,
            handleDownloadSidecar,
            handleFileSync,
            exportingPdf,
            handleExportPdf,
            isLoadingTranscript,
            activeRightTab,
            transcriptEnabled,
            summariesEnabled,
            previewsEnabled,
            isOutlineOpen,
            hasOutline,
            isMobileSidePanelOpen,
            transcriptPages,
            displayTranscriptPages,
            outlineItems,
            noteMetadata,
            pageMetaByIndex,
            linksByPageIndex,
            getPageMeta,
            getPageRightMeta,
            handleKeywordClick,
            handleNoteLinkClick,
            handleSelectSidePanelPage,
            activePageIndex,
            leftScrollPane,
            sidePanelRef,
            scrollToCanvasPage,
            handlePageImageLoad,
            updateActivePageFromScroll,
            realSummaries,
            aiStatus,
        };
    },
    template: `
    <div class="bg-white h-[calc(100vh-6.25rem)] min-h-[480px] sm:min-h-[560px] rounded-2xl border border-stone-200/90 shadow-sm flex flex-col overflow-hidden relative animate-fade-in">
        <ViewerToolbar
            :file="file"
            :file-ext="fileExt"
            :file-category="fileCategory"
            :parent-folder-name="parentFolderName"
            :equipment="noteMetadata?.equipment || null"
            :ai-model="aiStatus?.ocrEnabled ? (aiStatus?.model || null) : null"
            :page-count="pages.length"
            :active-page-index="activePageIndex"
            :zoom-percent="zoomPercent"
            :downloading="downloading"
            :can-export-pdf="previewsEnabled"
            :exporting-pdf="exportingPdf"
            :has-outline="hasOutline"
            :is-outline-open="isOutlineOpen"
            :show-side-panel="showSidePanel"
            :is-mobile-side-panel-open="isMobileSidePanelOpen"
            :show-original="showOriginalPdf"
            :can-toggle-original="canToggleOriginalPdf"
            @toggle-original-pdf="handleToggleOriginalPdf"
            @download-sidecar="handleDownloadSidecar"
            @close="$emit('close')"
            @prev-page="prevPage"
            @next-page="nextPage"
            @zoom-in="zoomIn"
            @zoom-out="zoomOut"
            @reset-zoom="resetZoom"
            @download="handleDownload"
            @export-pdf="handleExportPdf"
            @toggle-outline="isOutlineOpen = !isOutlineOpen"
            @toggle-side-panel="isMobileSidePanelOpen = !isMobileSidePanelOpen"
        />

        <!-- Main Split Workspace -->
        <div class="flex-1 flex overflow-hidden relative">
            <!-- Left Navigation Rail: Notebook Outline (Desktop lg+) -->
            <aside v-if="hasOutline && isOutlineOpen"
                data-desktop-outline-rail
                class="hidden lg:flex w-56 xl:w-64 border-r border-stone-200/80 bg-stone-50/50 flex-col flex-shrink-0 overflow-hidden">
                <div class="px-3.5 pt-3 pb-2 flex items-center justify-between">
                    <span class="text-[11px] font-semibold text-stone-400 uppercase tracking-wider">Outline</span>
                </div>
                <div class="px-2 pb-4 flex-1 overflow-y-auto">
                    <ViewerOutlineList
                        :file-id="file?.id ?? null"
                        :items="outlineItems"
                        :active-page-index="activePageIndex"
                        @select-page="handleSelectSidePanelPage"
                    />
                </div>
            </aside>

            <!-- Center / Main Pane: Document Canvas -->
            <div ref="leftScrollPane" @scroll.passive="updateActivePageFromScroll"
                class="flex-1 overflow-y-auto paper-surface p-4 sm:p-6 lg:p-8 flex flex-col">
                <div v-if="isLoading" class="flex flex-col items-center justify-center py-20 space-y-3 my-auto">
                    <div class="animate-spin rounded-full h-7 w-7 border-2 border-stone-300 border-t-slate-900"></div>
                    <p class="text-xs text-stone-500 font-mono">{{ loadingMessage }}</p>
                </div>

                <div v-else-if="error" class="bg-white border border-stone-200 p-6 rounded-2xl text-center text-xs text-stone-600 max-w-md mx-auto my-auto space-y-4 shadow-sm">
                    <p class="font-medium text-slate-900">{{ error }}</p>
                    <button @click="handleDownload" :disabled="downloading" type="button"
                        class="inline-flex items-center gap-2 px-4 py-2 bg-slate-900 hover:bg-slate-800 text-white rounded-xl text-xs font-semibold transition-colors shadow-sm disabled:opacity-50">
                        <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 16v2a2 2 0 002 2h12a2 2 0 002-2v-2M7 10l5 5 5-5M12 15V3"></path>
                        </svg>
                        Download File
                    </button>
                </div>

                <!-- Notebook (.note) Preview -->
                <template v-else-if="fileCategory === 'note'">
                    <div v-if="pages.length === 0" class="bg-white border border-stone-200/90 rounded-2xl p-8 flex flex-col items-center justify-center text-center max-w-md mx-auto space-y-2 my-auto shadow-sm">
                        <p class="text-sm font-bold text-slate-900">No page previews available</p>
                        <p v-if="!previewsEnabled" class="text-xs text-stone-500 leading-relaxed">Page rendering is disabled on this server. Download the file to view it on your device.</p>
                        <p v-else class="text-xs text-stone-500 leading-relaxed">Page rendering may still be queued or disabled on this server. Check the panel on the right for transcripts and summaries.</p>
                    </div>

                    <div v-else class="w-full mx-auto space-y-6" :style="{ maxWidth: canvasMaxWidthPx + 'px' }">
                        <div v-for="(page, idx) in pages" :key="page.pageNo ?? idx"
                            :data-page-index="idx"
                            class="space-y-1.5">
                            <div class="px-1 flex justify-between items-center gap-2 text-[11px] text-stone-400 font-mono tabular-nums">
                                <div class="flex items-center gap-1.5 min-w-0">
                                    <span :class="activePageIndex === idx ? 'text-stone-700 font-semibold' : 'text-stone-400'">
                                        p. {{ idx + 1 }}
                                    </span>
                                    <span v-if="getPageMeta(idx)?.hasFiveStar"
                                        class="text-amber-500"
                                        title="Starred page">★</span>
                                </div>
                                <span v-if="getPageRightMeta(idx)" class="text-stone-400 shrink-0">{{ getPageRightMeta(idx) }}</span>
                            </div>
                            <div :class="activePageIndex === idx
                                    ? 'border-stone-300 shadow-md'
                                    : 'border-stone-200/80 shadow-sm'"
                                class="bg-white rounded-xl notebook-page-shadow border overflow-hidden transition-all">
                                <img :src="page.url" loading="lazy" class="w-full h-auto min-h-[240px] sm:min-h-[360px] block bg-white" alt="Handwriting Page" @load="handlePageImageLoad" />
                            </div>
                        </div>
                    </div>
                </template>

                <!-- Marked-PDF cover placeholder: renders immediately while the merged
                     annotated export is requested in the background; the iframe
                     swaps in once it resolves, or an inline error offers a retry. -->
                <template v-else-if="showMergedPdfPlaceholder">
                    <div class="max-w-5xl w-full mx-auto flex flex-col items-center space-y-3 my-auto">
                        <div v-if="coverPreviewUrl"
                            class="w-full bg-white rounded-xl notebook-page-shadow border border-stone-200/80 overflow-hidden">
                            <img :src="coverPreviewUrl" class="w-full h-auto block bg-white" alt="Annotated PDF cover preview" />
                        </div>
                        <div v-else
                            class="w-full min-h-[240px] sm:min-h-[360px] bg-white rounded-xl notebook-page-shadow border border-stone-200/80 flex items-center justify-center">
                            <div class="animate-spin rounded-full h-7 w-7 border-2 border-stone-300 border-t-slate-900"></div>
                        </div>
                        <p v-if="mergedPdfError" data-viewer-merge-error
                            class="text-xs text-rose-600 font-medium">{{ mergedPdfError }}</p>
                        <button v-if="mergedPdfError" @click="handleRetryMergedPdf" type="button" data-viewer-merge-retry
                            class="inline-flex items-center gap-1.5 px-3 py-1.5 bg-slate-900 hover:bg-slate-800 text-white rounded-lg text-[11px] font-semibold transition-colors">
                            Retry annotated PDF
                        </button>
                        <p v-else-if="mergedPdfLoading" class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md bg-stone-100 text-[11px] font-mono font-semibold uppercase tracking-wider text-stone-600">
                            <span class="animate-pulse w-1.5 h-1.5 rounded-full bg-slate-900"></span>
                            Building annotated PDF…
                        </p>
                    </div>
                </template>

                <!-- Image, PDF, Text, and Fallback Previews -->
                <ViewerMediaPreview
                    v-else
                    :file="file"
                    :file-ext="fileExt"
                    :file-category="fileCategory"
                    :preview-url="previewUrl"
                    :text-content="textContent"
                    :is-text-too-large="isTextTooLarge"
                    :downloading="downloading"
                    @download="handleDownload"
                />
            </div>

            <!-- Right Pane: OCR Transcript & Summaries (plus Mobile Outline) -->
            <ViewerSidePanel
                v-if="showSidePanel"
                ref="sidePanelRef"
                :file-id="file?.id ?? null"
                :file-category="fileCategory"
                :is-open-mobile="isMobileSidePanelOpen"
                :active-tab="activeRightTab"
                :active-page-index="activePageIndex"
                :can-navigate-pages="canNavigatePages"
                :is-loading-transcript="isLoadingTranscript"
                :transcript-pages="transcriptPages"
                :display-transcript-pages="displayTranscriptPages"
                :outline-items="outlineItems"
                :has-desktop-outline-rail="hasOutline"
                :page-meta-by-index="pageMetaByIndex"
                :links-by-page-index="linksByPageIndex"
                :summaries="realSummaries"
                :ai-status="aiStatus"
                :transcript-enabled="transcriptEnabled"
                :summaries-enabled="summariesEnabled"
                @update:active-tab="activeRightTab = $event"
                @close-mobile="isMobileSidePanelOpen = false"
                @select-page="handleSelectSidePanelPage"
                @keyword-click="handleKeywordClick"
                @link-click="handleNoteLinkClick"
            />
        </div>
    </div>
    `,
};
