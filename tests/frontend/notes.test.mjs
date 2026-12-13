import assert from 'node:assert/strict';
import test from 'node:test';

import { logout, setToken } from '../../supernote/server/static/js/api/http.js';
import {
    exportNoteToPdf,
    fetchNotePdfUrl,
    fetchProcessingStatus,
    fetchSummaries,
    searchSemantic,
} from '../../supernote/server/static/js/api/notes.js';

test('notes.js: searchSemantic normalizes wire DTOs', async () => {
    const origFetch = globalThis.fetch;
    try {
        setToken('search-tok');
        globalThis.fetch = async (url) => {
            assert.equal(url, '/api/extended/search');
            return new Response(
                JSON.stringify({
                    results: [
                        {
                            page_id: 'p-2',
                            file_id: 20,
                            file_name: 'Spec.note',
                            page_index: 2,
                            score: 0.91,
                            text_preview: 'Architecture notes',
                            date: '2026-06-18',
                        },
                    ],
                }),
                { status: 200 },
            );
        };

        assert.deepEqual(await searchSemantic('Architecture'), [
            {
                key: '20-2-0',
                fileId: '20',
                fileName: 'Spec.note',
                extension: 'note',
                pageIndex: 2,
                pageNumber: 3,
                score: 0.91,
                matchPercent: 91,
                textPreview: 'Architecture notes',
                date: '2026-06-18',
            },
        ]);
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('notes.js: searchSemantic scopes keys by fileId/pageIndex/idx and clamps hybrid scores', async () => {
    const origFetch = globalThis.fetch;
    try {
        setToken('hybrid-tok');
        globalThis.fetch = async () =>
            /** @type {any} */ ({
                ok: true,
                status: 200,
                json: async () => ({
                    results: [
                        {
                            page_id: '',
                            file_id: '9007199254740993',
                            file_name: 'Legacy.note',
                            page_index: 0,
                            score: 1.04,
                            text_preview: 'Keywords: #optics',
                            date: null,
                        },
                        {
                            page_id: '',
                            file_id: '9007199254740993',
                            file_name: 'Legacy.note',
                            page_index: 1,
                            score: -0.35,
                            text_preview: '',
                            date: null,
                        },
                        {
                            page_id: 'shared-page-id',
                            file_id: 42,
                            file_name: 'CopyA.note',
                            page_index: Number.NaN,
                            score: Number.NaN,
                            text_preview: 'Copied page A',
                            date: '2026-04-01',
                        },
                        {
                            page_id: 'shared-page-id',
                            file_id: 43,
                            file_name: 'CopyB.note',
                            pageIndex: Number.POSITIVE_INFINITY,
                            score: Number.NEGATIVE_INFINITY,
                            text_preview: 'Copied page B',
                            date: '2026-04-01',
                        },
                        {
                            page_id: 'chunk-2',
                            file_id: 42,
                            file_name: 'CopyA.note',
                            page_index: 0,
                            score: 0.5,
                            text_preview: 'Second chunk on same page',
                            date: '2026-04-01',
                        },
                    ],
                }),
            });

        const matches = await searchSemantic('#optics');
        assert.equal(new Set(matches.map((m) => m.key)).size, matches.length);
        assert.deepEqual(matches, [
            {
                key: '9007199254740993-0-0',
                fileId: '9007199254740993',
                fileName: 'Legacy.note',
                extension: 'note',
                pageIndex: 0,
                pageNumber: 1,
                score: 1.04,
                matchPercent: 100,
                textPreview: 'Keywords: #optics',
                date: null,
            },
            {
                key: '9007199254740993-1-1',
                fileId: '9007199254740993',
                fileName: 'Legacy.note',
                extension: 'note',
                pageIndex: 1,
                pageNumber: 2,
                score: -0.35,
                matchPercent: 0,
                textPreview: '',
                date: null,
            },
            {
                key: '42-0-2',
                fileId: '42',
                fileName: 'CopyA.note',
                extension: 'note',
                pageIndex: 0,
                pageNumber: 1,
                score: 0,
                matchPercent: 0,
                textPreview: 'Copied page A',
                date: '2026-04-01',
            },
            {
                key: '43-0-3',
                fileId: '43',
                fileName: 'CopyB.note',
                extension: 'note',
                pageIndex: 0,
                pageNumber: 1,
                score: 0,
                matchPercent: 0,
                textPreview: 'Copied page B',
                date: '2026-04-01',
            },
            {
                key: '42-0-4',
                fileId: '42',
                fileName: 'CopyA.note',
                extension: 'note',
                pageIndex: 0,
                pageNumber: 1,
                score: 0.5,
                matchPercent: 50,
                textPreview: 'Second chunk on same page',
                date: '2026-04-01',
            },
        ]);
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('notes.js: fetchSummaries and fetchProcessingStatus unwrap domain envelopes', async () => {
    const origFetch = globalThis.fetch;
    try {
        setToken('ext-tok');
        globalThis.fetch = async (url) => {
            if (url === '/api/extended/digests?limit=200&offset=0&fileId=20') {
                return new Response(
                    JSON.stringify({
                        digests: [
                            { id: '1', content: 'raw ocr', dataSource: 'OCR' },
                            {
                                id: '3',
                                name: 'Weekly Digest',
                                content: '## Highlights',
                                dataSource: 'gemini-2.5-flash',
                            },
                        ],
                        total: 2,
                    }),
                    { status: 200 },
                );
            }
            if (url === '/api/extended/file/processing/status') {
                return new Response(JSON.stringify({ statusMap: { 20: 'COMPLETED' } }), {
                    status: 200,
                });
            }
            throw new Error(`Unexpected URL: ${url}`);
        };

        assert.deepEqual(await fetchSummaries('20'), [
            {
                id: '3',
                name: 'Weekly Digest',
                content: '## Highlights',
                dataSource: 'gemini-2.5-flash',
            },
        ]);
        assert.deepEqual(await fetchProcessingStatus(['20']), { 20: 'COMPLETED' });
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('notes.js: fetchNotePdfUrl posts /api/file/note/to/pdf and exportNoteToPdf triggers download', async () => {
    const origFetch = globalThis.fetch;
    const origDocument = globalThis.document;
    /** @type {Array<[string, Record<string, unknown>]>} */
    const requests = [];
    /** @type {Array<{ href: string, rel: string, clicked: boolean, appended: boolean, removed: boolean }>} */
    const createdLinks = [];

    try {
        setToken('pdf-tok');
        globalThis.fetch = async (url, init) => {
            requests.push([String(url), JSON.parse(String(init?.body || '{}'))]);
            return new Response(
                JSON.stringify({ success: true, url: 'http://localhost/api/oss/pdf/9001?sig=abc' }),
                { status: 200 },
            );
        };
        globalThis.document = /** @type {any} */ ({
            createElement(tag) {
                assert.equal(tag, 'a');
                const link = {
                    href: '',
                    rel: '',
                    clicked: false,
                    appended: false,
                    removed: false,
                    click() {
                        this.clicked = true;
                    },
                };
                createdLinks.push(link);
                return link;
            },
            body: {
                appendChild(el) {
                    el.appended = true;
                },
                removeChild(el) {
                    el.removed = true;
                },
            },
        });

        assert.equal(
            await fetchNotePdfUrl(9001, [0, 2]),
            'http://localhost/api/oss/pdf/9001?sig=abc',
        );
        await exportNoteToPdf('9001');

        assert.deepEqual(requests, [
            ['/api/file/note/to/pdf', { id: '9001', pageNoList: [0, 2] }],
            ['/api/file/note/to/pdf', { id: '9001', pageNoList: [] }],
        ]);
        assert.equal(createdLinks.length, 1);
        assert.equal(createdLinks[0].href, 'http://localhost/api/oss/pdf/9001?sig=abc');
        assert.equal(createdLinks[0].rel, 'noopener');
        assert.equal(createdLinks[0].clicked, true);
        assert.equal(createdLinks[0].appended, true);
        assert.equal(createdLinks[0].removed, true);

        globalThis.fetch = async () =>
            new Response(JSON.stringify({ success: true, url: null }), { status: 200 });
        await assert.rejects(() => fetchNotePdfUrl('9001'), /No PDF download URL returned/);
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
        globalThis.document = origDocument;
    }
});
