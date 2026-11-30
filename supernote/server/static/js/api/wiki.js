/**
 * LLM Wiki API client wrapping `/api/extended/wiki/*` endpoints.
 */

import { ApiError, apiRequest, getToken } from './http.js';

/**
 * @typedef {Object} WikiSourceRef
 * @property {string} source_type
 * @property {string} source_key
 * @property {string | null} [file_id]
 * @property {number | null} [last_event_seq]
 * @property {boolean} [is_source_deleted]
 * @property {string | null} [file_name]
 * @property {number | null} [page_index]
 * @property {string | null} [task_title]
 */

/**
 * @typedef {Object} WikiPage
 * @property {string} page_id
 * @property {string} slug
 * @property {string} title
 * @property {string} page_kind
 * @property {string} summary
 * @property {string} body_md
 * @property {Record<string, any>[]} claims
 * @property {string} edit_policy
 * @property {string} last_author_kind
 * @property {number} version
 * @property {number} create_time
 * @property {number} update_time
 * @property {string[]} aliases
 * @property {string[]} outbound_links
 * @property {string[]} backlinks
 * @property {WikiSourceRef[]} source_refs
 */

/**
 * @typedef {Object} WikiLintIssue
 * @property {string} issue_id
 * @property {string} dedup_key
 * @property {string} issue_type
 * @property {string} severity
 * @property {string | null} page_id
 * @property {string | null} target_page_id
 * @property {string} description
 * @property {Record<string, any> | null} proposal
 * @property {string} status
 * @property {number} create_time
 * @property {number} update_time
 */

/**
 * @typedef {Object} WikiStatus
 * @property {number} page_count
 * @property {number} open_lint_count
 * @property {string | null} last_sync_token
 * @property {number} pending_events_since_lint
 * @property {number} tokens_used_day
 * @property {string | null} budget_day_utc
 * @property {string} status
 * @property {string | null} last_error
 * @property {number} [backfill_remaining_files]
 * @property {number} [backfill_total_files]
 * @property {number} [backfill_remaining_pages]
 * @property {number} [backfill_total_pages]
 * @property {string | null} [backfill_current_date]
 * @property {number} [backfill_untranscribed_files]
 * @property {string[]} [backfill_next_files]
 */

/**
 * @typedef {Object} WikiSearchHit
 * @property {string} slug
 * @property {string} title
 * @property {string} page_kind
 * @property {string} summary
 * @property {number} score
 * @property {string[]} neighbor_slugs
 * @property {WikiSourceRef[]} source_refs
 */

/**
 * Validate and percent-encode each segment of a wiki slug for URL interpolation.
 *
 * @param {string} slug
 * @returns {string}
 */
export function encodeSlugPath(slug) {
    const cleaned = String(slug || '')
        .trim()
        .replace(/^\/+|\/+$/g, '');
    if (!cleaned) {
        throw new Error('Wiki slug must be non-empty');
    }
    const segments = cleaned.split('/');
    for (const seg of segments) {
        if (!seg || seg === '.' || seg === '..') {
            throw new Error(`Invalid wiki slug: ${slug}`);
        }
    }
    return segments.map((seg) => encodeURIComponent(seg)).join('/');
}

/**
 * Fetch active wiki pages. Returns `null` when the wiki component is disabled (404).
 *
 * @param {{ pageKind?: string | null, limit?: number }} [options]
 * @returns {Promise<WikiPage[] | null>}
 */
export async function fetchWikiPages({ pageKind = null, limit = 200 } = {}) {
    const params = new URLSearchParams({ limit: String(limit) });
    if (pageKind) params.set('page_kind', pageKind);
    try {
        const data = await apiRequest(`/api/extended/wiki/pages?${params.toString()}`, {
            method: 'GET',
            errorPrefix: 'Failed to load wiki pages',
        });
        return Array.isArray(data?.pages) ? data.pages : [];
    } catch (err) {
        if (err instanceof ApiError && err.status === 404) {
            return null;
        }
        throw err;
    }
}

/**
 * @param {string} slug
 * @returns {Promise<WikiPage | null>}
 */
export async function fetchWikiPage(slug) {
    try {
        const data = await apiRequest(`/api/extended/wiki/pages/${encodeSlugPath(slug)}`, {
            method: 'GET',
            errorPrefix: 'Failed to load wiki page',
        });
        return data?.page || null;
    } catch (err) {
        if (err instanceof ApiError && err.status === 404) {
            return null;
        }
        throw err;
    }
}

/**
 * @param {string} slug
 * @param {Record<string, any>} payload
 * @returns {Promise<WikiPage>}
 */
export async function saveWikiPage(slug, payload) {
    const data = await apiRequest(`/api/extended/wiki/pages/${encodeSlugPath(slug)}`, {
        method: 'PUT',
        body: payload,
        errorPrefix: 'Failed to save wiki page',
    });
    return data.page;
}

/**
 * @param {string} slug
 * @returns {Promise<void>}
 */
export async function deleteWikiPage(slug) {
    await apiRequest(`/api/extended/wiki/pages/${encodeSlugPath(slug)}`, {
        method: 'DELETE',
        errorPrefix: 'Failed to delete wiki page',
    });
}

/**
 * @param {string} query
 * @param {number} [topK=20]
 * @returns {Promise<WikiSearchHit[]>}
 */
export async function searchWikiPages(query, topK = 20) {
    const params = new URLSearchParams({ q: query, top_k: String(topK) });
    const data = await apiRequest(`/api/extended/wiki/search?${params.toString()}`, {
        method: 'GET',
        errorPrefix: 'Failed to search wiki',
    });
    return Array.isArray(data?.hits) ? data.hits : [];
}

/**
 * @returns {Promise<WikiStatus | null>}
 */
export async function fetchWikiStatus() {
    try {
        const data = await apiRequest('/api/extended/wiki/status', {
            method: 'GET',
            errorPrefix: 'Failed to load wiki status',
        });
        return data?.status || null;
    } catch (err) {
        if (err instanceof ApiError && err.status === 404) {
            return null;
        }
        throw err;
    }
}

/**
 * @typedef {Object} WikiCompileResult
 * @property {string} mode
 * @property {number | null} [events_processed]
 * @property {number | null} [pages_updated]
 * @property {number | null} [skipped_policy_pages]
 * @property {number | null} [lint_issues_open]
 * @property {string | null} [status]
 * @property {WikiLintIssue[] | null} [issues]
 * @property {string[]} [files_processed]
 * @property {string[]} [updated_pages]
 * @property {number | null} [remaining_files]
 */

const PAGE_KIND_LABELS = {
    project: 'Project',
    entity: 'Entity',
    topic: 'Topic',
    source_digest: 'Source',
    index: 'Index',
    log: 'Log',
};

/**
 * Format an internal wiki `page_kind` into a concise user-facing label.
 *
 * @param {string} kind
 * @returns {string}
 */
export function formatPageKindLabel(kind) {
    return PAGE_KIND_LABELS[/** @type {keyof typeof PAGE_KIND_LABELS} */ (kind)] || kind;
}

/**
 * Format an internal lint `issue_type` into a readable label.
 *
 * @param {string} issueType
 * @returns {string}
 */
export function formatLintTypeLabel(issueType) {
    return String(issueType || '').replace(/_/g, ' ');
}

/**
 * Format a `WikiSourceRef` into a human-readable label and navigation target,
 * preserving full 64-bit VFS `file_id` precision from `source_key`.
 *
 * @param {WikiSourceRef} ref
 * @returns {{
 *   label: string,
 *   tooltip: string,
 *   clickable: boolean,
 *   kind: 'note' | 'task' | 'other',
 *   fileId: string | null,
 *   pageIndex: number | null,
 *   taskId: string | null,
 * }}
 */
export function formatSourceRef(ref) {
    const rawKey = String(ref?.source_key || '');
    const deleted = Boolean(ref?.is_source_deleted);
    if (ref?.source_type === 'note_page') {
        const colonIdx = rawKey.indexOf(':');
        const keyPrefix = colonIdx > 0 ? rawKey.slice(0, colonIdx) : rawKey;
        const fileId = /^\d+$/.test(keyPrefix)
            ? keyPrefix
            : ref.file_id != null
              ? String(ref.file_id)
              : null;
        const pageIndex = typeof ref.page_index === 'number' ? ref.page_index : null;
        const resolvedName = ref.file_name?.trim() || '';
        const baseName = resolvedName || (fileId ? `Notebook #${fileId}` : rawKey);
        const label = pageIndex !== null ? `${baseName} · p.${pageIndex + 1}` : baseName;
        const clickable = !deleted && Boolean(fileId) && Boolean(resolvedName);
        return {
            label,
            tooltip: deleted
                ? `${label} (deleted)`
                : clickable
                  ? `Open ${label}`
                  : `${label} (unavailable)`,
            clickable,
            kind: 'note',
            fileId,
            pageIndex,
            taskId: null,
        };
    }
    if (ref?.source_type === 'schedule_task') {
        const resolvedTitle = ref.task_title?.trim() || '';
        const label = resolvedTitle || `Task ${rawKey}`;
        const clickable = !deleted && Boolean(rawKey) && Boolean(resolvedTitle);
        return {
            label,
            tooltip: deleted
                ? `${label} (deleted)`
                : clickable
                  ? `Open task: ${label}`
                  : `${label} (unavailable)`,
            clickable,
            kind: 'task',
            fileId: null,
            pageIndex: null,
            taskId: rawKey || null,
        };
    }
    const fallback = `${ref?.source_type || 'source'}:${rawKey}`;
    return {
        label: fallback,
        tooltip: fallback,
        clickable: false,
        kind: 'other',
        fileId: null,
        pageIndex: null,
        taskId: null,
    };
}

/**
 * @typedef {'incremental' | 'backfill' | 'backfill_start' | 'backfill_stop' | 'backfill_reset' | 'lint'} WikiCompileMode
 */

/**
 * @param {WikiCompileMode} [mode='incremental']
 * @param {{ maxFiles?: number }} [options]
 * @returns {Promise<WikiCompileResult>}
 */
export async function triggerWikiCompile(mode = 'incremental', { maxFiles } = {}) {
    /** @type {Record<string, any>} */
    const body = { mode };
    if (typeof maxFiles === 'number') {
        body.max_files = maxFiles;
    }
    return apiRequest('/api/extended/wiki/compile', {
        method: 'POST',
        body,
        errorPrefix: `Failed to run wiki ${mode}`,
    });
}

/**
 * Format a user-facing toast message and severity for a wiki compile/backfill/lint response.
 *
 * @param {WikiCompileMode} mode
 * @param {WikiCompileResult | null | undefined} result
 * @returns {{ message: string, type: 'success' | 'info' | 'error' }}
 */
export function formatWikiActionResult(mode, result) {
    if (result?.status === 'paused') {
        return {
            message: 'Wiki compiler is paused — check the status banner for details.',
            type: 'error',
        };
    }
    if (mode === 'backfill_start') {
        const remaining = result?.remaining_files ?? 0;
        if (result?.status === 'backfilling') {
            return {
                message: `Started background backfill (${remaining} ${remaining === 1 ? 'notebook' : 'notebooks'} queued, chronological page windows). You can safely leave this tab.`,
                type: 'success',
            };
        }
        return {
            message: 'No remaining OCR’d notebooks to backfill.',
            type: 'info',
        };
    }
    if (mode === 'backfill_stop') {
        return {
            message:
                result?.status === 'stopping'
                    ? 'Stopping backfill after the current page window finishes.'
                    : 'Background backfill is not running.',
            type: 'info',
        };
    }
    if (mode === 'backfill_reset') {
        const remaining = result?.remaining_files ?? 0;
        return {
            message: `Backfill cursor reset — ${remaining} ${remaining === 1 ? 'notebook' : 'notebooks'} ready to rebuild.`,
            type: 'info',
        };
    }
    if (mode === 'lint') {
        const count = Array.isArray(result?.issues) ? result.issues.length : 0;
        return {
            message: `Wiki lint finished (${count} open ${count === 1 ? 'issue' : 'issues'}).`,
            type: 'success',
        };
    }
    const processed = result?.events_processed ?? 0;
    const updated = result?.pages_updated ?? 0;
    if (mode === 'backfill') {
        const filesCount = Array.isArray(result?.files_processed)
            ? result.files_processed.length
            : 0;
        if (processed === 0 && filesCount === 0) {
            return {
                message: 'No remaining OCR’d notebooks to backfill.',
                type: 'info',
            };
        }
        const notebookPart =
            filesCount > 0
                ? `compiled ${filesCount} ${filesCount === 1 ? 'notebook' : 'notebooks'} (`
                : 'backfilled batch (';
        const pageSummary = `${updated} ${updated === 1 ? 'page' : 'pages'} updated`;
        if (result?.remaining_files === 0) {
            return {
                message: `Backfill complete — ${notebookPart}${pageSummary}).`,
                type: 'success',
            };
        }
        if (typeof result?.remaining_files === 'number' && result.remaining_files > 0) {
            return {
                message: `Backfilled batch — ${notebookPart}${pageSummary}). ${result.remaining_files} ${result.remaining_files === 1 ? 'notebook' : 'notebooks'} remaining.`,
                type: 'success',
            };
        }
        return {
            message: `Backfilled batch (${pageSummary}).`,
            type: 'success',
        };
    }
    if (processed === 0) {
        return {
            message: 'Wiki is up to date — no new notebook or task changes.',
            type: 'info',
        };
    }
    return {
        message: `Updated ${updated} ${updated === 1 ? 'page' : 'pages'} from ${processed} recent ${processed === 1 ? 'change' : 'changes'}.`,
        type: 'success',
    };
}

/**
 * @param {'open' | 'resolved' | 'dismissed' | 'all'} [status='open']
 * @returns {Promise<WikiLintIssue[]>}
 */
export async function fetchWikiLintIssues(status = 'open') {
    const data = await apiRequest(`/api/extended/wiki/lint?status=${encodeURIComponent(status)}`, {
        method: 'GET',
        errorPrefix: 'Failed to load wiki lint issues',
    });
    return Array.isArray(data?.issues) ? data.issues : [];
}

/**
 * @param {string} issueId
 * @param {'resolved' | 'dismissed'} [status='resolved']
 * @returns {Promise<WikiLintIssue>}
 */
export async function resolveWikiLintIssue(issueId, status = 'resolved') {
    const data = await apiRequest(
        `/api/extended/wiki/lint/${encodeURIComponent(String(issueId))}/resolve`,
        {
            method: 'POST',
            body: { status },
            errorPrefix: 'Failed to resolve lint issue',
        },
    );
    return data.issue;
}

/**
 * Download the authenticated user's Obsidian `.zip` vault.
 *
 * @returns {Promise<void>}
 */
export async function downloadWikiVaultZip() {
    const token = getToken();
    if (!token) throw new ApiError('Unauthorized', 401);
    const res = await fetch('/api/extended/wiki/export.zip', {
        headers: { 'x-access-token': token },
    });
    if (!res.ok) {
        throw new ApiError(`Export failed (${res.status})`, res.status);
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = 'supernote-wiki.zip';
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
}

/**
 * @typedef {Object} WikiNotebookCoverage
 * @property {string} file_id
 * @property {string} file_name
 * @property {number} ocr_pages
 * @property {number} cited_pages
 * @property {number} avg_chars_per_page
 * @property {string[]} cited_slugs
 */

/**
 * @typedef {Object} WikiDryRunPage
 * @property {string} source_id
 * @property {string} [source_key]
 * @property {string} file_id
 * @property {string} file_path
 * @property {number} page_index
 * @property {string} page_date
 * @property {number} chars
 * @property {string} snippet
 * @property {string} [text_content]
 */

/**
 * @typedef {Object} WikiDryRunOp
 * @property {string} slug
 * @property {string} title
 * @property {string} page_kind
 * @property {string} summary
 * @property {number} body_chars
 * @property {string} [body_md]
 * @property {string[]} resolved_source_keys
 * @property {string[]} dropped_source_keys
 * @property {string | null} drop_reason
 */

/**
 * Translate a machine `drop_reason` code from dry-run compile into plain English.
 *
 * @param {string | null | undefined} reason
 * @returns {string}
 */
export function formatDryRunDropReason(reason) {
    if (!reason) return '';
    if (reason === 'edit_policy:protected_prose') {
        return 'Skipped: human-edited page is protected';
    }
    if (reason === 'edit_policy:locked') {
        return 'Skipped: page is locked';
    }
    if (reason === 'index_auto_maintained') {
        return 'Skipped: index page is auto-generated';
    }
    if (reason === 'page_cap_exceeded') {
        return 'Skipped: per-turn page limit reached';
    }
    if (reason === 'missing_slug_or_title') {
        return 'Skipped: AI omitted slug or title';
    }
    return `Skipped: ${reason}`;
}

/**
 * @typedef {Object} WikiDryRunReport
 * @property {WikiDryRunPage[]} pages_sent
 * @property {string[]} candidate_slugs
 * @property {WikiDryRunOp[]} ops
 * @property {number} lint_proposals_count
 * @property {number} elapsed_ms
 */

/**
 * Fetch per-notebook OCR vs. wiki citation coverage (`GET /api/extended/wiki/diagnostics`).
 *
 * @returns {Promise<WikiNotebookCoverage[]>}
 */
export async function fetchWikiDiagnostics() {
    const data = await apiRequest('/api/extended/wiki/diagnostics', {
        method: 'GET',
        errorPrefix: 'Failed to load wiki diagnostics',
    });
    return Array.isArray(data?.notebooks) ? data.notebooks : [];
}

/**
 * Run the production wiki compile pipeline read-only on a notebook or date slice
 * (`POST /api/extended/wiki/diagnostics/dry-run`).
 *
 * @param {{
 *   fileId?: string | number | null,
 *   startDate?: string | null,
 *   offsetPages?: number,
 *   maxPages?: number,
 * }} [options]
 * @returns {Promise<WikiDryRunReport>}
 */
export async function runWikiDryRun({
    fileId = null,
    startDate = null,
    offsetPages = 0,
    maxPages = 8,
} = {}) {
    /** @type {Record<string, any>} */
    const body = {
        offset_pages: offsetPages,
        max_pages: maxPages,
    };
    const trimmedFileId = fileId !== null && fileId !== undefined ? String(fileId).trim() : '';
    if (trimmedFileId) {
        body.file_id = trimmedFileId;
    }
    const trimmedDate = typeof startDate === 'string' ? startDate.trim() : '';
    if (trimmedDate) {
        body.start_date = trimmedDate;
    }
    const data = await apiRequest('/api/extended/wiki/diagnostics/dry-run', {
        method: 'POST',
        body,
        errorPrefix: 'Dry-run compile failed',
    });
    return {
        pages_sent: Array.isArray(data?.pages_sent) ? data.pages_sent : [],
        candidate_slugs: Array.isArray(data?.candidate_slugs) ? data.candidate_slugs : [],
        ops: Array.isArray(data?.ops) ? data.ops : [],
        lint_proposals_count: Number(data?.lint_proposals_count || 0),
        elapsed_ms: Number(data?.elapsed_ms || 0),
    };
}
