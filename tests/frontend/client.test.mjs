import assert from 'node:assert/strict';
import test from 'node:test';

import {
    clearRecycleBin,
    deleteRecycleItems,
    exportNoteToPdf,
    fetchAiModels,
    fetchAiStatus,
    fetchFiles,
    fetchNotePdfUrl,
    fetchProcessingStatus,
    fetchRecycleBin,
    fetchSummaries,
    fetchSystemComponents,
    fetchSystemQueueOverview,
    fetchSystemTasks,
    retryFailedSystemTasks,
    revertRecycleItems,
    searchFiles,
    searchSemantic,
    updateSystemComponent,
    uploadDocument,
} from '../../supernote/server/static/js/api/client.js';
import { ApiError, logout, setToken } from '../../supernote/server/static/js/api/http.js';

test('client.js: fetchFiles aggregates paginated userFileVOList responses', async () => {
    const origFetch = globalThis.fetch;
    /** @type {number[]} */
    const requestedPages = [];
    try {
        setToken('page-tok');
        globalThis.fetch = async (_url, init) => {
            const body = JSON.parse(String(init?.body || '{}'));
            requestedPages.push(body.pageNo);
            if (body.pageNo === 1) {
                return new Response(
                    JSON.stringify({
                        pages: 2,
                        userFileVOList: [
                            { id: '1', fileName: 'Note', isFolder: 'Y', size: 0, updateTime: 10 },
                        ],
                    }),
                    { status: 200 },
                );
            }
            return new Response(
                JSON.stringify({
                    pages: 2,
                    userFileVOList: [
                        {
                            id: '2',
                            fileName: 'Ideas.NOTE',
                            isFolder: 'N',
                            size: 2048,
                            updateTime: 20,
                        },
                    ],
                }),
                { status: 200 },
            );
        };

        const items = await fetchFiles('0', 1);
        assert.deepEqual(requestedPages, [1, 2]);
        assert.deepEqual(items, [
            {
                id: '1',
                name: 'Note',
                isDirectory: true,
                size: 0,
                updatedAt: 10,
                extension: null,
            },
            {
                id: '2',
                name: 'Ideas.NOTE',
                isDirectory: false,
                size: 2048,
                updatedAt: 20,
                extension: 'note',
            },
        ]);
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('client.js: searchFiles and searchSemantic normalize wire DTOs', async () => {
    const origFetch = globalThis.fetch;
    try {
        setToken('search-tok');
        globalThis.fetch = async (url) => {
            if (url === '/api/file/label/list/search') {
                return new Response(
                    JSON.stringify({
                        entries: [
                            {
                                id: '10',
                                name: 'Projects',
                                tag: 'folder',
                                path_display: '/Projects',
                            },
                            {
                                id: '20',
                                name: 'Spec.note',
                                tag: 'file',
                                path_display: '/Projects/Spec.note',
                                size: 4096,
                                lastUpdateTime: 1700000000000,
                            },
                        ],
                    }),
                    { status: 200 },
                );
            }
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

        assert.deepEqual(await searchFiles('Spec'), [
            {
                id: '10',
                name: 'Projects',
                path: '/Projects',
                isDirectory: true,
                size: 0,
                updatedAt: 0,
                extension: null,
            },
            {
                id: '20',
                name: 'Spec.note',
                path: '/Projects/Spec.note',
                isDirectory: false,
                size: 4096,
                updatedAt: 1700000000000,
                extension: 'note',
            },
        ]);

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

test('client.js: searchSemantic scopes keys by fileId/pageIndex/idx and clamps hybrid scores', async () => {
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

test('client.js: fetchSummaries, fetchProcessingStatus, fetchSystemTasks, and fetchAiStatus unwrap domain envelopes', async () => {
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
            if (url === '/api/extended/system/tasks') {
                return new Response(
                    JSON.stringify({
                        tasks: [
                            {
                                id: 't1',
                                fileId: '20',
                                taskType: 'OCR',
                                key: 'page_0',
                                status: 'COMPLETED',
                                retryCount: 0,
                                updateTime: 1000,
                                lastError: null,
                                fileName: 'Weekly.note',
                                pageIndex: 0,
                            },
                        ],
                        paused: false,
                        queueSize: 1,
                        processingFileIds: [20],
                    }),
                    { status: 200 },
                );
            }
            if (url === '/api/extended/system/tasks/retry') {
                return new Response(JSON.stringify({ retriedFileIds: ['20'] }), {
                    status: 200,
                });
            }
            return new Response(JSON.stringify({ ocrEnabled: true, model: 'gemini' }), {
                status: 200,
            });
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
        assert.deepEqual(await fetchSystemTasks(), [
            {
                id: 't1',
                fileId: '20',
                taskType: 'OCR',
                key: 'page_0',
                status: 'COMPLETED',
                retryCount: 0,
                updateTime: 1000,
                lastError: null,
                fileName: 'Weekly.note',
                pageIndex: 0,
            },
        ]);
        assert.deepEqual(await fetchSystemQueueOverview(), {
            tasks: [
                {
                    id: 't1',
                    fileId: '20',
                    taskType: 'OCR',
                    key: 'page_0',
                    status: 'COMPLETED',
                    retryCount: 0,
                    updateTime: 1000,
                    lastError: null,
                    fileName: 'Weekly.note',
                    pageIndex: 0,
                },
            ],
            paused: false,
            queueSize: 1,
            processingFileIds: ['20'],
        });
        assert.deepEqual(await fetchAiStatus(), {
            hasApiKey: false,
            ocrEnabled: true,
            ocrModel: null,
            summaryEnabled: false,
            summaryModel: null,
            vectorSearchEnabled: false,
            embeddingModel: null,
            textEnabled: false,
            textModel: null,
            model: 'gemini',
        });
        assert.deepEqual(await retryFailedSystemTasks('20'), ['20']);
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('client.js: fetchAiModels unwraps provider discovery list and returns [] on 403', async () => {
    const origFetch = globalThis.fetch;
    try {
        setToken('admin-tok');
        globalThis.fetch = async (url) => {
            if (url === '/api/extended/ai/models') {
                return new Response(
                    JSON.stringify({
                        success: true,
                        providers: [
                            {
                                name: 'local',
                                providerType: 'openai',
                                capabilities: ['ocr', 'summary', 'embedding', 'text'],
                                models: ['qwen2.5-vl:7b'],
                                defaultModels: {
                                    ocr: '  qwen2.5-vl:7b  ',
                                    summary: '   ',
                                    embedding: 123,
                                    constructor: 'bad',
                                    __proto__: 'bad',
                                },
                                error: null,
                            },
                        ],
                    }),
                    { status: 200 },
                );
            }
            throw new Error(`Unexpected URL: ${url}`);
        };
        assert.deepEqual(await fetchAiModels(), [
            {
                name: 'local',
                providerType: 'openai',
                capabilities: ['ocr', 'summary', 'embedding', 'text'],
                models: ['qwen2.5-vl:7b'],
                defaultModels: { ocr: 'qwen2.5-vl:7b' },
                error: null,
            },
        ]);

        globalThis.fetch = async () => new Response('Forbidden', { status: 403 });
        assert.deepEqual(await fetchAiModels(), []);

        globalThis.fetch = async () =>
            new Response(JSON.stringify({ errorMsg: 'boom' }), { status: 500 });
        await assert.rejects(
            () => fetchAiModels(),
            (err) => err instanceof ApiError && err.status === 500,
        );
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('client.js: recycle bin endpoints paginate, normalize, and pass string IDs', async () => {
    const origFetch = globalThis.fetch;
    /** @type {Array<{ url: string, body: any }>} */
    const calls = [];
    try {
        setToken('recycle-tok');
        globalThis.fetch = async (url, init) => {
            const body = JSON.parse(String(init?.body || '{}'));
            calls.push({ url: String(url), body });
            if (url === '/api/file/recycle/list/query') {
                if (body.pageNo === 1) {
                    return new Response(
                        JSON.stringify({
                            success: true,
                            total: 2,
                            recycleFileVOList: [
                                {
                                    fileId: '900719925474099301',
                                    isFolder: 'Y',
                                    fileName: 'OldFolder',
                                    size: 0,
                                    updateTime: '1700000000000',
                                },
                            ],
                        }),
                        { status: 200 },
                    );
                }
                return new Response(
                    JSON.stringify({
                        success: true,
                        total: 2,
                        recycleFileVOList: [
                            {
                                fileId: '900719925474099302',
                                isFolder: 'N',
                                fileName: 'Draft.note',
                                size: 4096,
                                updateTime: '1700000100000',
                            },
                        ],
                    }),
                    { status: 200 },
                );
            }
            return new Response(JSON.stringify({ success: true }), { status: 200 });
        };

        const items = await fetchRecycleBin(1);
        assert.deepEqual(items, [
            {
                id: '900719925474099301',
                name: 'OldFolder',
                isDirectory: true,
                size: 0,
                deletedAt: 1700000000000,
                extension: null,
            },
            {
                id: '900719925474099302',
                name: 'Draft.note',
                isDirectory: false,
                size: 4096,
                deletedAt: 1700000100000,
                extension: 'note',
            },
        ]);

        await revertRecycleItems(['900719925474099302']);
        await deleteRecycleItems(['900719925474099301']);
        await clearRecycleBin();

        assert.deepEqual(calls.slice(2), [
            { url: '/api/file/recycle/revert', body: { idList: ['900719925474099302'] } },
            { url: '/api/file/recycle/delete', body: { idList: ['900719925474099301'] } },
            { url: '/api/file/recycle/clear', body: {} },
        ]);
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('client.js: fetchSystemComponents and updateSystemComponent normalize component payloads and return [] on 403', async () => {
    const origFetch = globalThis.fetch;
    /** @type {Array<[string, string, unknown]>} */
    const calls = [];
    const rawWebhookComp = {
        domain: 'webhooks',
        enabled: false,
        running: false,
        source: 'default',
        readOnly: false,
        runtimeConfigurable: true,
        restartRequired: false,
        config: { enabled: false },
    };
    try {
        setToken('admin-tok');
        globalThis.fetch = async (url, init) => {
            const method = init?.method || 'GET';
            calls.push([String(url), method, init?.body ? JSON.parse(String(init.body)) : null]);
            if (url === '/api/extended/system/components' && method === 'GET') {
                return new Response(
                    JSON.stringify({ success: true, components: [rawWebhookComp] }),
                );
            }
            if (url === '/api/extended/system/components/webhooks' && method === 'PUT') {
                return new Response(
                    JSON.stringify({
                        success: true,
                        component: {
                            ...rawWebhookComp,
                            enabled: true,
                            running: true,
                            source: 'database',
                            config: { enabled: true },
                        },
                    }),
                );
            }
            return new Response(JSON.stringify({ success: true }));
        };

        assert.deepEqual(await fetchSystemComponents(), [rawWebhookComp]);
        assert.deepEqual(await updateSystemComponent('webhooks', { enabled: true }), {
            ...rawWebhookComp,
            enabled: true,
            running: true,
            source: 'database',
            config: { enabled: true },
        });
        assert.deepEqual(calls, [
            ['/api/extended/system/components', 'GET', null],
            ['/api/extended/system/components/webhooks', 'PUT', { config: { enabled: true } }],
        ]);

        globalThis.fetch = async () =>
            new Response(JSON.stringify({ error: 'Forbidden: Admin access required' }), {
                status: 403,
            });
        assert.deepEqual(await fetchSystemComponents(), []);
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('client.js: fetchNotePdfUrl posts /api/file/note/to/pdf and exportNoteToPdf triggers download', async () => {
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

test('client.js: uploadDocument posts snake_case payload and unwraps file envelope', async () => {
    const origFetch = globalThis.fetch;
    /** @type {Array<[string, Record<string, unknown>]>} */
    const calls = [];
    try {
        setToken('doc-tok');
        globalThis.fetch = async (url, init) => {
            const urlStr = String(url);
            if (urlStr === '/api/user/logout') return new Response('{}', { status: 200 });
            const body = JSON.parse(String(init?.body || '{}'));
            calls.push([urlStr, body]);
            if (body.title === 'Duplicate') {
                return new Response(
                    JSON.stringify({ success: false, errorMsg: 'File already exists' }),
                    { status: 409 },
                );
            }
            return new Response(
                JSON.stringify({
                    success: true,
                    file: {
                        file_id: 777,
                        parent_id: 42,
                        name: 'Architecture Notes.epub',
                        path: '/INBOX/Architecture Notes.epub',
                        is_folder: false,
                        size: 2048,
                        update_time: 1700000000000,
                    },
                    format: 'epub',
                    media_type: 'application/epub+zip',
                }),
                { status: 200 },
            );
        };

        const result = await uploadDocument({
            content: '# Hello\n\nBody',
            directoryPath: '/INBOX',
            format: 'epub',
            title: 'Architecture Notes',
            author: 'Ada',
            overwrite: true,
        });
        assert.deepEqual(calls[0], [
            '/api/extended/files/upload',
            {
                content: '# Hello\n\nBody',
                directory_path: '/INBOX',
                format: 'epub',
                title: 'Architecture Notes',
                author: 'Ada',
                overwrite: true,
            },
        ]);
        assert.deepEqual(result, {
            file: {
                id: '777',
                parentId: '42',
                name: 'Architecture Notes.epub',
                path: '/INBOX/Architecture Notes.epub',
                isDirectory: false,
                size: 2048,
                updatedAt: 1700000000000,
                extension: 'epub',
            },
            format: 'epub',
            mediaType: 'application/epub+zip',
        });

        await assert.rejects(
            () => uploadDocument({ content: '# Dup', format: 'epub', title: 'Duplicate' }),
            (err) =>
                err instanceof ApiError &&
                err.status === 409 &&
                /already exists/i.test(err.message),
        );
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});
