import assert from 'node:assert/strict';
import test from 'node:test';

import { ApiError, logout, setToken } from '../../supernote/server/static/js/api/http.js';
import {
    fetchAiModels,
    fetchAiStatus,
    fetchSystemComponents,
    fetchSystemQueueOverview,
    fetchSystemTasks,
    retryFailedSystemTasks,
    updateSystemComponent,
} from '../../supernote/server/static/js/api/system.js';

test('system.js: fetchSystemTasks, fetchSystemQueueOverview, fetchAiStatus, and retryFailedSystemTasks unwrap domain envelopes', async () => {
    const origFetch = globalThis.fetch;
    try {
        setToken('ext-tok');
        globalThis.fetch = async (url) => {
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

test('system.js: fetchAiModels unwraps provider discovery list and returns [] on 403', async () => {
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

test('system.js: fetchSystemComponents and updateSystemComponent normalize component payloads and return [] on 403', async () => {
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
