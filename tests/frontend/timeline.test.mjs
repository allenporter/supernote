import assert from 'node:assert/strict';
import test from 'node:test';

import { logout, setToken } from '../../supernote/server/static/js/api/http.js';
import {
    fetchTimelineDays,
    fetchTimelineEntries,
    fetchTimelinePages,
} from '../../supernote/server/static/js/api/timeline.js';

test('timeline.js: fetchTimelinePages sends POST payload and normalizes response items', async () => {
    const origFetch = globalThis.fetch;
    /** @type {Record<string, any> | null} */
    let capturedBody = null;
    try {
        setToken('tl-tok');
        globalThis.fetch = async (url, init) => {
            assert.equal(url, '/api/extended/timeline/pages');
            assert.equal(init?.method, 'POST');
            capturedBody = JSON.parse(String(init?.body || '{}'));
            return new Response(
                JSON.stringify({
                    success: true,
                    items: [
                        {
                            date: '2026-03-14',
                            timestampMs: 1773496800000,
                            fileId: '1001',
                            fileName: 'Project.note',
                            pageIndex: 2,
                            pageId: 'P20260314120000',
                            sources: ['created', 'edited'],
                            isBlank: false,
                            hasFiveStar: true,
                            keywords: ['roadmap'],
                            summary: 'Planned Q2 roadmap',
                            imageUrl: 'http://localhost/api/oss/png/1001/2?sig=x',
                        },
                    ],
                    nextCursor: '1773496800000:1001:2',
                    hasMore: true,
                }),
                { status: 200 },
            );
        };

        const result = await fetchTimelinePages({
            startDate: '2026-03-14',
            endDate: '2026-03-14',
            starredOnly: true,
            tzOffsetMinutes: -480,
            limit: 20,
        });

        assert.deepEqual(capturedBody, {
            startDate: '2026-03-14',
            endDate: '2026-03-14',
            includeBlank: false,
            starredOnly: true,
            tzOffsetMinutes: -480,
            limit: 20,
            cursor: null,
        });
        assert.deepEqual(result, {
            items: [
                {
                    date: '2026-03-14',
                    timestampMs: 1773496800000,
                    fileId: '1001',
                    fileName: 'Project.note',
                    pageIndex: 2,
                    pageId: 'P20260314120000',
                    sources: ['created', 'edited'],
                    isBlank: false,
                    hasFiveStar: true,
                    keywords: ['roadmap'],
                    summary: 'Planned Q2 roadmap',
                    imageUrl: 'http://localhost/api/oss/png/1001/2?sig=x',
                },
            ],
            nextCursor: '1773496800000:1001:2',
            hasMore: true,
        });
    } finally {
        globalThis.fetch = origFetch;
        logout();
    }
});

test('timeline.js: fetchTimelineDays sends POST payload and normalizes day counts', async () => {
    const origFetch = globalThis.fetch;
    try {
        setToken('tl-tok');
        globalThis.fetch = async (url, init) => {
            assert.equal(url, '/api/extended/timeline/days');
            assert.equal(init?.method, 'POST');
            return new Response(
                JSON.stringify({
                    success: true,
                    days: [
                        {
                            date: '2026-03-14',
                            count: 3,
                            createdCount: 2,
                            editedCount: 1,
                        },
                    ],
                }),
                { status: 200 },
            );
        };

        const days = await fetchTimelineDays({
            startDate: '2026-03-01',
            endDate: '2026-03-31',
            tzOffsetMinutes: 0,
        });
        assert.deepEqual(days, [{ date: '2026-03-14', count: 3, createdCount: 2, editedCount: 1 }]);
    } finally {
        globalThis.fetch = origFetch;
        logout();
    }
});

test('timeline.js: fetchTimelineEntries normalizes page and rapid_log entries with kinds filter', async () => {
    const origFetch = globalThis.fetch;
    /** @type {Record<string, any> | null} */
    let capturedBody = null;
    try {
        setToken('tl-tok');
        globalThis.fetch = async (url, init) => {
            assert.equal(url, '/api/extended/timeline/entries');
            assert.equal(init?.method, 'POST');
            capturedBody = JSON.parse(String(init?.body || '{}'));
            return new Response(
                JSON.stringify({
                    success: true,
                    availableKinds: ['page', 'rapid_log'],
                    items: [
                        {
                            kind: 'rapid_log',
                            entryId: '9001',
                            date: '2026-04-11',
                            timestampMs: 1775916000000,
                            sources: ['state_changed'],
                            page: null,
                            rapidLog: {
                                diffId: '9001',
                                date: '2026-04-11',
                                timestampMs: 1775916000000,
                                fileId: '5001',
                                fileName: 'Daily.note',
                                pageIndex: 0,
                                pageId: 'P1',
                                changeType: 'STATE_CHANGED',
                                itemKind: 'TASK',
                                text: 'Ship timeline',
                                previousText: null,
                                parentText: null,
                                beforeState: 'INCOMPLETE',
                                afterState: 'COMPLETED',
                                starred: true,
                                cancelled: false,
                            },
                        },
                    ],
                    nextCursor: null,
                    hasMore: false,
                }),
                { status: 200 },
            );
        };

        const result = await fetchTimelineEntries({
            kinds: ['rapid_log'],
            tzOffsetMinutes: 0,
        });

        assert.deepEqual(capturedBody?.kinds, ['rapid_log']);
        assert.deepEqual(result.availableKinds, ['page', 'rapid_log']);
        assert.equal(result.items.length, 1);
        assert.equal(result.items[0].kind, 'rapid_log');
        assert.equal(result.items[0].rapidLog?.text, 'Ship timeline');
        assert.equal(result.items[0].rapidLog?.afterState, 'COMPLETED');
        assert.equal(result.items[0].rapidLog?.starred, true);
    } finally {
        globalThis.fetch = origFetch;
        logout();
    }
});
