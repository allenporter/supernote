/**
 * Notebook rendering, transcript, summary, semantic search, PDF export, and metadata APIs.
 */

import { getFileExtension } from '../utils/format.js';
import { fetchDigests } from './digests.js';
import { apiRequest, triggerBrowserDownload } from './http.js';

/**
 * Convert Note to PNG pages.
 * @param {string} fileId
 * @returns {Promise<NotePngPage[]>}
 */
export async function convertNoteToPng(fileId) {
    const data = await apiRequest('/api/file/note/to/png', {
        body: { id: fileId }, // Pass as string to preserve 64-bit precision
        errorPrefix: 'Conversion failed',
    });
    return data.pngPageVOList || [];
}

/**
 * Normalize raw transcript page entries into canonical `TranscriptPage` objects.
 * @param {unknown} rawPages
 * @returns {TranscriptPage[]}
 */
export function normalizeTranscriptPages(rawPages) {
    if (!Array.isArray(rawPages)) return [];
    return rawPages.map((p, idx) => ({
        pageIndex:
            typeof p.pageIndex === 'number'
                ? p.pageIndex
                : typeof p.page_index === 'number'
                  ? p.page_index
                  : idx,
        pageId: String(p.pageId || p.page_id || `page-${idx}`),
        text: p.text ?? '',
        date: p.date || null,
    }));
}

/**
 * Normalize a `titles` bitmap-MD5 -> text map returned by `/api/extended/transcript`.
 * @param {unknown} rawTitles
 * @returns {Record<string, string>}
 */
export function normalizeTitleTranscripts(rawTitles) {
    /** @type {Record<string, string>} */
    const result = {};
    if (!rawTitles || typeof rawTitles !== 'object' || Array.isArray(rawTitles)) {
        return result;
    }
    for (const [md5, text] of Object.entries(rawTitles)) {
        if (typeof text === 'string' && text.trim()) {
            result[md5] = text.trim();
        }
    }
    return result;
}

/**
 * Fetch per-page OCR transcripts and title transcripts for a notebook file.
 * @param {string | number} fileId
 * @returns {Promise<TranscriptResult>}
 */
export async function fetchTranscript(fileId) {
    const data = await apiRequest('/api/extended/transcript', {
        body: { fileId: String(fileId) },
        fallbackValue: null,
    });
    return {
        pages: normalizeTranscriptPages(data?.pages),
        titles: normalizeTitleTranscripts(data?.titles),
    };
}

/**
 * Fetch synthesized non-OCR summaries for a notebook file.
 * @param {string | number} fileId
 * @returns {Promise<NoteSummary[]>}
 */
export async function fetchSummaries(fileId) {
    const digests = await fetchDigests({ fileId, errorPrefix: 'Summary fetch failed' });
    return digests
        .filter((d) => String(d.dataSource || '').toUpperCase() !== 'OCR')
        .map((d, idx) => ({
            id: d.id || d.uniqueIdentifier || String(idx),
            name: d.name,
            content: d.content,
            dataSource: d.dataSource,
        }));
}

/**
 * Perform hybrid keyword and semantic vector search across notebook pages.
 * @param {string} query
 * @param {number} [topN=5]
 * @returns {Promise<SemanticSearchMatch[]>}
 */
export async function searchSemantic(query, topN = 5) {
    const data = await apiRequest('/api/extended/search', {
        body: { query, topN },
        fallbackValue: null,
    });
    /** @type {Array<Record<string, any>>} */
    const rawResults = Array.isArray(data?.results) ? data.results : [];
    return rawResults.map((r, idx) => {
        const fileId = String(r.fileId ?? r.file_id ?? '');
        const fileName = String(r.fileName ?? r.file_name ?? `Notebook ${fileId}`);
        const pageIndex =
            typeof r.pageIndex === 'number' && Number.isFinite(r.pageIndex)
                ? r.pageIndex
                : typeof r.page_index === 'number' && Number.isFinite(r.page_index)
                  ? r.page_index
                  : 0;
        const score = typeof r.score === 'number' && Number.isFinite(r.score) ? r.score : 0;
        const extension = getFileExtension(fileName) || 'note';
        return {
            key: `${fileId}-${pageIndex}-${idx}`,
            fileId,
            fileName,
            extension,
            pageIndex,
            pageNumber: pageIndex + 1,
            score,
            matchPercent: Math.max(0, Math.min(100, Math.round(score * 100))),
            textPreview: String(r.textPreview ?? r.text_preview ?? ''),
            date: r.date || null,
        };
    });
}

/**
 * Fetch processing status map (`fileId -> status`) for a list of files.
 * @param {Array<string | number>} fileIds
 * @returns {Promise<Record<string, ProcessingStatus>>}
 */
export async function fetchProcessingStatus(fileIds) {
    const data = await apiRequest('/api/extended/file/processing/status', {
        body: { fileIds: fileIds.map(String) },
        errorPrefix: 'Failed to fetch processing status',
    });
    return data?.statusMap || {};
}

/**
 * Convert a `.note` file to PDF on the server and return its signed download URL.
 * @param {string | number} fileId
 * @param {number[]} [pageNoList=[]]
 * @returns {Promise<string>}
 */
export async function fetchNotePdfUrl(fileId, pageNoList = []) {
    const data = await apiRequest('/api/file/note/to/pdf', {
        body: { id: String(fileId), pageNoList },
        errorPrefix: 'PDF export failed',
    });
    if (!data?.url) throw new Error('No PDF download URL returned');
    return data.url;
}

/**
 * Convert a `.note` file to PDF and trigger a browser download of the signed URL.
 * @param {string | number} fileId
 */
export async function exportNoteToPdf(fileId) {
    const url = await fetchNotePdfUrl(fileId);
    triggerBrowserDownload(url);
}

/**
 * Convert a paired PDF and `.pdf.mark` sidecar to a merged PDF URL.
 * @param {string | number} fileId
 * @returns {Promise<string>}
 */
export async function fetchPdfMarkPdfUrl(fileId) {
    const data = await apiRequest('/api/extended/file/pdf/mark/to/pdf', {
        body: { id: String(fileId) },
        errorPrefix: 'Annotated PDF export failed',
    });
    if (!data?.url) throw new Error('No annotated PDF URL returned');
    return data.url;
}

/**
 * Download a merged PDF and `.pdf.mark` sidecar.
 * @param {string | number} fileId
 */
export async function downloadPdfMarkPdf(fileId) {
    const url = await fetchPdfMarkPdfUrl(fileId);
    triggerBrowserDownload(url);
}

/**
 * Resolve the merged annotated-PDF URL, preferring the server's cache. The
 * `/to/pdf` endpoint is cache-first (it skips the merge when the current
 * revision exists), so a cached export resolves immediately; an unpaired file
 * or any failure resolves to `null` and callers keep showing their cover
 * placeholder instead of erroring. Note: probing this endpoint on an uncached
 * file can start a build, so callers that poll must bound their retries (see
 * the FileViewer merged-PDF poller).
 * @param {string | number} fileId
 * @returns {Promise<string | null>}
 */
export async function fetchCachedPdfMarkUrl(fileId) {
    try {
        return await fetchPdfMarkPdfUrl(fileId);
    } catch {
        return null;
    }
}

/**
 * Fetch a lightweight single-page cover preview URL (page 0) for a notebook or PDF.
 * @param {string | number} fileId
 * @returns {Promise<string | null>}
 */
export async function fetchNoteCover(fileId) {
    const data = await apiRequest('/api/extended/file/note/cover', {
        body: { fileId: String(fileId) },
        fallbackValue: null,
    });
    return data?.url || null;
}

/**
 * Fetch structural and per-page metadata for a .note file.
 * @param {string | number} fileId
 * @returns {Promise<NoteMetadata | null>}
 */
export function fetchNoteMetadata(fileId) {
    return apiRequest('/api/extended/file/note/metadata', {
        body: { fileId: String(fileId) },
        fallbackValue: null,
    });
}
