import assert from 'node:assert/strict';
import test from 'node:test';

import { logout, setToken } from '../../supernote/server/static/js/api/http.js';
import {
    getMonthCalendarMeta,
    shiftMonthKey,
    useTimeline,
} from '../../supernote/server/static/js/composables/useTimeline.js';

test('useTimeline.js: month helpers compute bounds and shift across year boundaries', () => {
    const meta = getMonthCalendarMeta('2026-02');
    assert.equal(meta.startDate, '2026-02-01');
    assert.equal(meta.endDate, '2026-02-28');
    assert.equal(meta.daysInMonth, 28);
    assert.equal(shiftMonthKey('2026-01', -1), '2025-12');
    assert.equal(shiftMonthKey('2026-12', 1), '2027-01');
});

test('useTimeline.js: loads grouped entries, filters by kind, paginates, toggles date filter, and resets on logout', async () => {
    const origFetch = globalThis.fetch;
    /** @type {Array<{ url: string, body: Record<string, any> }>} */
    const calls = [];
    try {
        setToken('tl-tok');
        globalThis.fetch = async (url, init) => {
            const body = JSON.parse(String(init?.body || '{}'));
            calls.push({ url: String(url), body });
            if (url === '/api/extended/timeline/days') {
                return new Response(
                    JSON.stringify({
                        success: true,
                        days: [{ date: '2026-03-14', count: 2, createdCount: 1, editedCount: 1 }],
                    }),
                    { status: 200 },
                );
            }
            if (url === '/api/extended/timeline/entries') {
                if (body.cursor === 'c1') {
                    return new Response(
                        JSON.stringify({
                            success: true,
                            availableKinds: ['page', 'rapid_log'],
                            items: [
                                {
                                    kind: 'page',
                                    entryId: '1001:0',
                                    date: '2026-03-10',
                                    timestampMs: 100,
                                    sources: ['created'],
                                    page: {
                                        date: '2026-03-10',
                                        timestampMs: 100,
                                        fileId: '1001',
                                        fileName: 'Alpha.note',
                                        pageIndex: 0,
                                        pageId: 'P1',
                                        sources: ['created'],
                                        isBlank: false,
                                        hasFiveStar: false,
                                        keywords: [],
                                        imageUrl: null,
                                    },
                                    rapidLog: null,
                                },
                            ],
                            nextCursor: null,
                            hasMore: false,
                        }),
                        { status: 200 },
                    );
                }
                const isRapidOnly =
                    Array.isArray(body.kinds) &&
                    body.kinds.length === 1 &&
                    body.kinds[0] === 'rapid_log';
                return new Response(
                    JSON.stringify({
                        success: true,
                        availableKinds: ['page', 'rapid_log'],
                        items: isRapidOnly
                            ? [
                                  {
                                      kind: 'rapid_log',
                                      entryId: '9001',
                                      date: '2026-03-14',
                                      timestampMs: 250,
                                      sources: ['state_changed'],
                                      page: null,
                                      rapidLog: {
                                          diffId: '9001',
                                          date: '2026-03-14',
                                          timestampMs: 250,
                                          fileId: '1001',
                                          fileName: 'Alpha.note',
                                          pageIndex: 1,
                                          pageId: 'P2',
                                          changeType: 'STATE_CHANGED',
                                          itemKind: 'TASK',
                                          text: 'Ship timeline',
                                          beforeState: 'INCOMPLETE',
                                          afterState: 'COMPLETED',
                                          starred: true,
                                          cancelled: false,
                                      },
                                  },
                              ]
                            : [
                                  {
                                      kind: 'rapid_log',
                                      entryId: '9001',
                                      date: '2026-03-14',
                                      timestampMs: 250,
                                      sources: ['state_changed'],
                                      page: null,
                                      rapidLog: {
                                          diffId: '9001',
                                          date: '2026-03-14',
                                          timestampMs: 250,
                                          fileId: '1001',
                                          fileName: 'Alpha.note',
                                          pageIndex: 1,
                                          pageId: 'P2',
                                          changeType: 'STATE_CHANGED',
                                          itemKind: 'TASK',
                                          text: 'Ship timeline',
                                          beforeState: 'INCOMPLETE',
                                          afterState: 'COMPLETED',
                                          starred: true,
                                          cancelled: false,
                                      },
                                  },
                                  {
                                      kind: 'page',
                                      entryId: '1001:1',
                                      date: '2026-03-14',
                                      timestampMs: 200,
                                      sources: ['edited'],
                                      page: {
                                          date: '2026-03-14',
                                          timestampMs: 200,
                                          fileId: '1001',
                                          fileName: 'Alpha.note',
                                          pageIndex: 1,
                                          pageId: 'P2',
                                          sources: ['edited'],
                                          isBlank: false,
                                          hasFiveStar: true,
                                          keywords: ['q1'],
                                          imageUrl: null,
                                      },
                                      rapidLog: null,
                                  },
                              ],
                        nextCursor: body.startDate ? null : 'c1',
                        hasMore: !body.startDate,
                    }),
                    { status: 200 },
                );
            }
            return new Response('{}', { status: 200 });
        };

        const tl = useTimeline();
        await tl.refreshAll();
        assert.deepEqual(tl.availableKinds.value, ['page', 'rapid_log']);
        assert.equal(tl.groupedDays.value.length, 1);
        assert.equal(tl.groupedDays.value[0].date, '2026-03-14');
        assert.equal(tl.groupedDays.value[0].pages.length, 1);
        assert.equal(tl.groupedDays.value[0].rapidLogs.length, 1);
        assert.equal(tl.daysByDate.value['2026-03-14'].count, 2);
        assert.equal(tl.hasMore.value, true);

        await tl.loadMore();
        assert.deepEqual(
            tl.groupedDays.value.map((g) => g.date),
            ['2026-03-14', '2026-03-10'],
        );
        assert.equal(tl.hasMore.value, false);

        await tl.selectKind('rapid_log');
        assert.equal(tl.selectedKind.value, 'rapid_log');
        assert.equal(tl.groupedDays.value[0].pages.length, 0);
        assert.equal(tl.groupedDays.value[0].rapidLogs.length, 1);
        const lastDaysCall = calls.filter((c) => c.url === '/api/extended/timeline/days').at(-1);
        assert.deepEqual(lastDaysCall?.body.kinds, ['rapid_log']);

        await tl.selectDate('2026-03-14');
        assert.equal(tl.selectedDate.value, '2026-03-14');
        assert.equal(tl.items.value.length, 1);

        // Clicking same date toggles off
        await tl.selectDate('2026-03-14');
        assert.equal(tl.selectedDate.value, null);

        logout();
        assert.equal(tl.items.value.length, 0);
        assert.deepEqual(tl.availableKinds.value, []);
        assert.equal(tl.selectedKind.value, 'all');
        assert.deepEqual(tl.daysByDate.value, {});
    } finally {
        globalThis.fetch = origFetch;
        logout();
    }
});
