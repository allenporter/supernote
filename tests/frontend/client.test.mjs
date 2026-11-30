import assert from 'node:assert/strict';
import test from 'node:test';

import {
    clearRecycleBin,
    computeSocketSignature,
    connectSocket,
    createApiKey,
    deleteRecycleItems,
    disconnectSocket,
    exportNoteToPdf,
    fetchAiModels,
    fetchAiStatus,
    fetchApiKeys,
    fetchFiles,
    fetchNotePdfUrl,
    fetchOAuthBridgeClient,
    fetchOAuthGrants,
    fetchProcessingStatus,
    fetchRecycleBin,
    fetchSummaries,
    fetchSystemComponents,
    fetchSystemQueueOverview,
    fetchSystemTasks,
    login,
    retryFailedSystemTasks,
    revertRecycleItems,
    revokeApiKey,
    revokeOAuthGrant,
    searchFiles,
    searchSemantic,
    storePasswordCredential,
    submitOAuthBridgeDecision,
    updateSystemComponent,
    uploadDocument,
} from '../../supernote/server/static/js/api/client.js';
import {
    ApiError,
    getToken,
    logout,
    onLogout,
    setToken,
} from '../../supernote/server/static/js/api/http.js';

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

test('client.js: login surfaces HTTP 429 lockout errorMsg from random-code challenge', async () => {
    const origFetch = globalThis.fetch;
    try {
        globalThis.fetch = async (url) => {
            if (url === '/api/official/user/query/random/code') {
                return new Response(
                    JSON.stringify({ errorMsg: 'Too many login attempts. Try again in 60s.' }),
                    { status: 429 },
                );
            }
            return new Response('{}', { status: 200 });
        };

        await assert.rejects(
            () => login('user@example.com', 'secret'),
            (err) => err instanceof ApiError && err.status === 429 && /Too many/.test(err.message),
        );
    } finally {
        globalThis.fetch = origFetch;
    }
});

test('client.js: storePasswordCredential stores credential when supported and fails gracefully otherwise', async () => {
    const origWindow = globalThis.window;
    const origNavigatorDesc = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
    /** @type {Array<{ id: string, password: string }>} */
    const stored = [];

    class FakePasswordCredential {
        /** @param {{ id: string, password: string }} data */
        constructor(data) {
            this.id = data.id;
            this.password = data.password;
        }
    }

    try {
        globalThis.window = /** @type {any} */ ({
            PasswordCredential: FakePasswordCredential,
        });
        Object.defineProperty(globalThis, 'navigator', {
            configurable: true,
            value: {
                credentials: {
                    /** @param {FakePasswordCredential} cred */
                    async store(cred) {
                        stored.push({ id: cred.id, password: cred.password });
                        return cred;
                    },
                },
            },
        });

        assert.equal(await storePasswordCredential('user@example.com', 'secret'), true);
        assert.deepEqual(stored, [{ id: 'user@example.com', password: 'secret' }]);
        assert.equal(await storePasswordCredential('', 'secret'), false);

        Object.defineProperty(globalThis, 'navigator', {
            configurable: true,
            value: {
                credentials: {
                    async store() {
                        throw new Error('Insecure context');
                    },
                },
            },
        });
        assert.equal(await storePasswordCredential('user@example.com', 'secret'), false);

        globalThis.window = /** @type {any} */ ({});
        assert.equal(await storePasswordCredential('user@example.com', 'secret'), false);
    } finally {
        globalThis.window = origWindow;
        if (origNavigatorDesc) {
            Object.defineProperty(globalThis, 'navigator', origNavigatorDesc);
        }
    }
});

test('client.js: login passes rememberMe and chooses sessionStorage vs localStorage', async () => {
    const origFetch = globalThis.fetch;
    const origSpark = /** @type {any} */ (globalThis).SparkMD5;
    const origWindow = globalThis.window;
    /** @type {Array<Record<string, any>>} */
    const loginBodies = [];

    try {
        /** @type {any} */ (globalThis).SparkMD5 = { hash: (s) => `md5:${s}` };
        globalThis.window = /** @type {any} */ ({
            sha256: (s) => `sha256:${s}`,
        });
        globalThis.fetch = async (url, init) => {
            if (url === '/api/official/user/query/random/code') {
                return new Response(JSON.stringify({ randomCode: 'abc', timestamp: '123' }), {
                    status: 200,
                });
            }
            if (url === '/api/official/user/account/login/new') {
                const body = JSON.parse(String(init?.body || '{}'));
                loginBodies.push(body);
                return new Response(
                    JSON.stringify({
                        success: true,
                        token: body.rememberMe ? 'tok-long' : 'tok-short',
                    }),
                    { status: 200 },
                );
            }
            return new Response('{}', { status: 200 });
        };

        await login('user@example.com', 'secret');
        assert.equal(loginBodies[0].rememberMe, undefined);
        assert.equal(sessionStorage.getItem('supernote_token'), 'tok-short');
        assert.equal(localStorage.getItem('supernote_token'), null);

        await login('user@example.com', 'secret', { rememberMe: true });
        assert.equal(loginBodies[1].rememberMe, true);
        assert.equal(localStorage.getItem('supernote_token'), 'tok-long');
        assert.equal(sessionStorage.getItem('supernote_token'), null);
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
        /** @type {any} */ (globalThis).SparkMD5 = origSpark;
        globalThis.window = origWindow;
    }
});

test('client.js: submitOAuthBridgeDecision sends JSON Accept + token headers and handles 400/401 without reload', async () => {
    const origFetch = globalThis.fetch;
    const origWindow = globalThis.window;
    let reloaded = false;
    let logoutCalled = 0;
    const unsub = onLogout(() => {
        logoutCalled++;
    });

    try {
        globalThis.window = /** @type {any} */ ({
            location: {
                reload() {
                    reloaded = true;
                },
            },
        });
        setToken('oauth-tok');

        /** @type {Array<{ url: string, init: any }>} */
        const calls = [];
        globalThis.fetch = async (url, init) => {
            calls.push({ url: String(url), init });
            if (String(url).includes('case=ok')) {
                return new Response(
                    JSON.stringify({ redirect_url: 'https://claude.ai/cb?code=123' }),
                    { status: 200 },
                );
            }
            if (String(url).includes('case=bad')) {
                return new Response(
                    JSON.stringify({
                        error: 'invalid_scope',
                        error_description: 'Unsupported scope',
                    }),
                    { status: 400 },
                );
            }
            if (String(url).includes('case=expired')) {
                return new Response('Unauthorized', { status: 401 });
            }
            return new Response('{}', { status: 200 });
        };

        assert.equal(
            await submitOAuthBridgeDecision('/login-bridge?case=ok', 'approve'),
            'https://claude.ai/cb?code=123',
        );
        assert.equal(calls[0].init.headers['x-access-token'], 'oauth-tok');
        assert.equal(calls[0].init.headers.Accept, 'application/json');
        assert.deepEqual(JSON.parse(calls[0].init.body), { decision: 'approve' });

        await submitOAuthBridgeDecision('/login-bridge?case=ok', 'deny', 'https://claude.ai/cb');
        assert.deepEqual(JSON.parse(calls[1].init.body), {
            decision: 'deny',
            redirect_uri: 'https://claude.ai/cb',
        });

        await assert.rejects(
            () => submitOAuthBridgeDecision('/login-bridge?case=bad', 'approve'),
            (err) =>
                err instanceof ApiError &&
                err.status === 400 &&
                err.message === 'Unsupported scope',
        );

        await assert.rejects(
            () => submitOAuthBridgeDecision('/login-bridge?case=expired', 'deny'),
            (err) => err instanceof ApiError && err.status === 401,
        );
        assert.equal(getToken(), null);
        assert.equal(logoutCalled, 1);
        assert.equal(reloaded, false);
    } finally {
        unsub();
        await logout({ reload: false });
        globalThis.fetch = origFetch;
        globalThis.window = origWindow;
    }
});

test('client.js: fetchOAuthBridgeClient GETs /login-bridge/client with the bridge query', async () => {
    const origFetch = globalThis.fetch;
    try {
        setToken('consent-tok');
        /** @type {Array<{ url: string, init: any }>} */
        const calls = [];
        globalThis.fetch = async (url, init) => {
            calls.push({ url: String(url), init });
            if (String(url).endsWith('client_id=bad')) {
                return new Response(
                    JSON.stringify({
                        error: 'invalid_client',
                        error_description: "The client's metadata document is missing or invalid.",
                    }),
                    { status: 400 },
                );
            }
            return new Response(
                JSON.stringify({
                    client_id: 'https://client.example/client.json',
                    client_name: 'Example Client',
                    client_host: 'client.example',
                    redirect_uri: 'https://client.example/callback',
                }),
                { status: 200 },
            );
        };

        assert.deepEqual(await fetchOAuthBridgeClient('https://client.example/client.json', ''), {
            clientName: 'Example Client',
            clientHost: 'client.example',
            redirectUri: 'https://client.example/callback',
        });
        assert.equal(
            calls[0].url,
            '/login-bridge/client?client_id=https%3A%2F%2Fclient.example%2Fclient.json',
        );
        assert.equal(calls[0].init.method, 'GET');
        assert.equal(calls[0].init.headers['x-access-token'], 'consent-tok');

        await fetchOAuthBridgeClient('https://client.example/client.json', 'app:/cb');
        assert.match(calls[1].url, /&redirect_uri=app%3A%2Fcb$/);

        await assert.rejects(
            () => fetchOAuthBridgeClient('bad', ''),
            (err) =>
                err instanceof ApiError &&
                err.status === 400 &&
                /metadata document/.test(err.message),
        );
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('client.js: computeSocketSignature supports Web Crypto and plain-HTTP LAN fallback', async () => {
    const origWindow = globalThis.window;
    try {
        globalThis.window = /** @type {any} */ ({ crypto: globalThis.crypto });
        const sigWeb = await computeSocketSignature('tok1', 'WEB', '12345');
        assert.match(sigWeb, /^[A-Za-z0-9]{40,}$/);

        globalThis.window = /** @type {any} */ ({
            sha256: Object.assign(() => '', {
                hmac: { arrayBuffer: () => new Uint8Array([65, 66, 67, 255]).buffer },
            }),
        });
        assert.equal(await computeSocketSignature('tok1', 'WEB', '12345'), 'QUJDw');
    } finally {
        globalThis.window = origWindow;
    }
});

test('client.js: connectSocket guards logout/concurrent races and dispatches parsed sync events', async () => {
    const origWindow = globalThis.window;
    let ioCalls = 0;
    /** @type {(() => void) | null} */
    let releaseSign = null;
    /** @type {Record<string, (data: unknown) => void>} */
    const handlers = {};
    /** @type {Array<{ type: string, detail: any }>} */
    const dispatched = [];

    try {
        setToken('sock-tok');
        globalThis.window = /** @type {any} */ ({
            crypto: {
                subtle: {
                    async importKey() {
                        return {};
                    },
                    sign() {
                        return new Promise((resolve) => {
                            releaseSign = () => resolve(new Uint8Array([1, 2, 3, 4]).buffer);
                        });
                    },
                },
            },
            dispatchEvent(evt) {
                dispatched.push({ type: evt.type, detail: evt.detail });
                return true;
            },
            io() {
                ioCalls++;
                return {
                    connected: true,
                    on(evt, cb) {
                        handlers[evt] = cb;
                        return this;
                    },
                    emit() {
                        return this;
                    },
                    disconnect() {
                        this.connected = false;
                    },
                };
            },
        });

        const aborted = connectSocket();
        await Promise.resolve();
        await logout({ reload: false });
        releaseSign?.();
        assert.equal(await aborted, null);
        assert.equal(ioCalls, 0);

        setToken('sock-tok-2');
        const p1 = connectSocket();
        const p2 = connectSocket();
        await Promise.resolve();
        releaseSign?.();
        const [s1, s2] = await Promise.all([p1, p2]);
        assert.equal(s1, s2);
        assert.equal(ioCalls, 1);

        handlers.ServerMessage?.(JSON.stringify({ data: [{ id: '1' }] }));
        handlers['to-do']?.({ taskId: '9' });
        handlers.digest?.('{"fileId":"2"}');
        assert.deepEqual(dispatched, [
            { type: 'supernote:file-sync', detail: { data: [{ id: '1' }] } },
            { type: 'supernote:task-sync', detail: { taskId: '9' } },
            { type: 'supernote:digest-sync', detail: { fileId: '2' } },
        ]);

        handlers.ServerMessage?.({ code: 403 });
        assert.equal(s1?.connected, false);
    } finally {
        disconnectSocket();
        await logout({ reload: false });
        globalThis.window = origWindow;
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

test('client.js: OAuth grant and API key helpers unwrap envelopes and send DELETE by id', async () => {
    const origFetch = globalThis.fetch;
    /** @type {Array<[string, string, unknown]>} */
    const calls = [];
    const grant = {
        id: 'g1',
        clientId: 'https://client.example.com/',
        scopes: ['supernote:all'],
        createdAt: 1700000000,
        expiresAt: 1702592000,
        lastUsedAt: null,
    };
    const apiKey = {
        id: 'k1',
        name: 'Laptop CLI',
        keyPrefix: 'sn_01234567...',
        createdAt: 1700000000,
        lastUsedAt: null,
        expiresAt: null,
    };
    try {
        setToken('settings-tok');
        globalThis.fetch = async (url, init) => {
            const method = init?.method || 'GET';
            calls.push([String(url), method, init?.body ? JSON.parse(String(init.body)) : null]);
            if (url === '/api/extended/oauth/grants') {
                return new Response(JSON.stringify({ success: true, grants: [grant] }));
            }
            if (url === '/api/extended/keys' && method === 'GET') {
                return new Response(JSON.stringify({ success: true, keys: [apiKey] }));
            }
            if (url === '/api/extended/keys' && method === 'POST') {
                return new Response(
                    JSON.stringify({
                        success: true,
                        errorCode: null,
                        id: 'k2',
                        name: 'Laptop CLI',
                        key: 'sn_0123456789abcdef0123456789abcdef',
                        createdAt: 1700000100,
                        expiresAt: 1702592100,
                    }),
                );
            }
            return new Response(JSON.stringify({ success: true }));
        };

        assert.deepEqual(await fetchOAuthGrants(), [grant]);
        assert.deepEqual(await fetchApiKeys(), [apiKey]);
        assert.deepEqual(await createApiKey('Laptop CLI', 30), {
            id: 'k2',
            name: 'Laptop CLI',
            key: 'sn_0123456789abcdef0123456789abcdef',
            createdAt: 1700000100,
            expiresAt: 1702592100,
        });
        await revokeOAuthGrant('g1');
        await revokeApiKey('k/2');

        assert.deepEqual(calls, [
            ['/api/extended/oauth/grants', 'GET', null],
            ['/api/extended/keys', 'GET', null],
            ['/api/extended/keys', 'POST', { name: 'Laptop CLI', expiresInDays: 30 }],
            ['/api/extended/oauth/grants/g1', 'DELETE', null],
            ['/api/extended/keys/k%2F2', 'DELETE', null],
        ]);
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('client.js: revokeOAuthGrant surfaces the server error for an unknown grant', async () => {
    const origFetch = globalThis.fetch;
    try {
        setToken('settings-tok');
        globalThis.fetch = async () =>
            new Response(JSON.stringify({ error: 'OAuth grant not found or already revoked' }), {
                status: 404,
            });
        await assert.rejects(
            revokeOAuthGrant('missing'),
            (err) =>
                err instanceof ApiError &&
                err.status === 404 &&
                err.message === 'OAuth grant not found or already revoked',
        );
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
