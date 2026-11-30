/**
 * Timeline API client (`POST /api/extended/timeline/*`).
 *
 * Unwraps backend envelopes into normalized `TimelineEntriesResult`,
 * `TimelinePagesResult`, and `TimelineDayCount[]` domain models.
 */

import { apiRequest } from './http.js';

/**
 * @param {Record<string, any>} item
 * @returns {TimelinePage}
 */
function normalizeTimelinePage(item) {
    return {
        date: String(item.date || ''),
        timestampMs: Number(item.timestampMs || 0),
        fileId: String(item.fileId || ''),
        fileName: String(item.fileName || ''),
        pageIndex: Number(item.pageIndex || 0),
        pageId: String(item.pageId || ''),
        sources: Array.isArray(item.sources) ? item.sources.map(String) : [],
        isBlank: Boolean(item.isBlank),
        hasFiveStar: Boolean(item.hasFiveStar),
        keywords: Array.isArray(item.keywords) ? item.keywords.map(String) : [],
        summary:
            typeof item.summary === 'string' && item.summary.trim() ? item.summary.trim() : null,
        imageUrl: typeof item.imageUrl === 'string' ? item.imageUrl : null,
    };
}

/**
 * @param {Record<string, any>} item
 * @returns {TimelineRapidLog}
 */
function normalizeTimelineRapidLog(item) {
    return {
        diffId: String(item.diffId || ''),
        date: String(item.date || ''),
        timestampMs: Number(item.timestampMs || 0),
        fileId: String(item.fileId || ''),
        fileName: String(item.fileName || ''),
        pageIndex: typeof item.pageIndex === 'number' ? item.pageIndex : null,
        pageId: String(item.pageId || ''),
        changeType: String(item.changeType || ''),
        itemKind: String(item.itemKind || ''),
        text: String(item.text || ''),
        previousText: typeof item.previousText === 'string' ? item.previousText : null,
        parentText: typeof item.parentText === 'string' ? item.parentText : null,
        beforeState: typeof item.beforeState === 'string' ? item.beforeState : null,
        afterState: typeof item.afterState === 'string' ? item.afterState : null,
        starred: Boolean(item.starred),
        cancelled: Boolean(item.cancelled),
    };
}

/**
 * Fetch paginated multi-kind cross-notebook timeline entries.
 * @param {TimelineFilterOptions & { limit?: number, cursor?: string | null }} [options]
 * @returns {Promise<TimelineEntriesResult>}
 */
export async function fetchTimelineEntries(options = {}) {
    /** @type {Record<string, any>} */
    const body = {
        startDate: options.startDate ?? null,
        endDate: options.endDate ?? null,
        includeBlank: Boolean(options.includeBlank),
        starredOnly: Boolean(options.starredOnly),
        tzOffsetMinutes:
            typeof options.tzOffsetMinutes === 'number'
                ? options.tzOffsetMinutes
                : -new Date().getTimezoneOffset(),
        limit: options.limit ?? 40,
        cursor: options.cursor ?? null,
    };
    if (Array.isArray(options.kinds) && options.kinds.length > 0) {
        body.kinds = options.kinds;
    }
    const data = await apiRequest('/api/extended/timeline/entries', {
        method: 'POST',
        body,
    });
    /** @type {Record<string, any>[]} */
    const rawItems = Array.isArray(data?.items) ? data.items : [];
    /** @type {TimelineEntry[]} */
    const items = rawItems.map((entry) => ({
        kind: String(entry.kind || ''),
        entryId: String(entry.entryId || ''),
        date: String(entry.date || ''),
        timestampMs: Number(entry.timestampMs || 0),
        sources: Array.isArray(entry.sources) ? entry.sources.map(String) : [],
        page:
            entry.page && typeof entry.page === 'object' ? normalizeTimelinePage(entry.page) : null,
        rapidLog:
            entry.rapidLog && typeof entry.rapidLog === 'object'
                ? normalizeTimelineRapidLog(entry.rapidLog)
                : null,
    }));
    const availableKinds = Array.isArray(data?.availableKinds)
        ? data.availableKinds.map(String)
        : [];
    return {
        items,
        availableKinds,
        nextCursor: typeof data?.nextCursor === 'string' ? data.nextCursor : null,
        hasMore: Boolean(data?.hasMore),
    };
}

/**
 * Fetch paginated cross-notebook page activity entries.
 * @param {TimelineFilterOptions & { limit?: number, cursor?: string | null }} [options]
 * @returns {Promise<TimelinePagesResult>}
 */
export async function fetchTimelinePages(options = {}) {
    const body = {
        startDate: options.startDate ?? null,
        endDate: options.endDate ?? null,
        includeBlank: Boolean(options.includeBlank),
        starredOnly: Boolean(options.starredOnly),
        tzOffsetMinutes:
            typeof options.tzOffsetMinutes === 'number'
                ? options.tzOffsetMinutes
                : -new Date().getTimezoneOffset(),
        limit: options.limit ?? 40,
        cursor: options.cursor ?? null,
    };
    const data = await apiRequest('/api/extended/timeline/pages', {
        method: 'POST',
        body,
    });
    /** @type {Record<string, any>[]} */
    const rawItems = Array.isArray(data?.items) ? data.items : [];
    return {
        items: rawItems.map(normalizeTimelinePage),
        nextCursor: typeof data?.nextCursor === 'string' ? data.nextCursor : null,
        hasMore: Boolean(data?.hasMore),
    };
}

/**
 * Fetch per-day activity counts for calendar navigation.
 * @param {TimelineFilterOptions} [options]
 * @returns {Promise<TimelineDayCount[]>}
 */
export async function fetchTimelineDays(options = {}) {
    /** @type {Record<string, any>} */
    const body = {
        startDate: options.startDate ?? null,
        endDate: options.endDate ?? null,
        includeBlank: Boolean(options.includeBlank),
        starredOnly: Boolean(options.starredOnly),
        tzOffsetMinutes:
            typeof options.tzOffsetMinutes === 'number'
                ? options.tzOffsetMinutes
                : -new Date().getTimezoneOffset(),
    };
    if (Array.isArray(options.kinds) && options.kinds.length > 0) {
        body.kinds = options.kinds;
    }
    const data = await apiRequest('/api/extended/timeline/days', {
        method: 'POST',
        body,
    });
    /** @type {Record<string, any>[]} */
    const rawDays = Array.isArray(data?.days) ? data.days : [];
    return rawDays.map((day) => ({
        date: String(day.date || ''),
        count: Number(day.count || 0),
        createdCount: Number(day.createdCount || 0),
        editedCount: Number(day.editedCount || 0),
    }));
}
