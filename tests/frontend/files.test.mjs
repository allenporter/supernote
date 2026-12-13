import assert from 'node:assert/strict';
import test from 'node:test';

import {
    fetchFiles,
    searchFiles,
    uploadDocument,
} from '../../supernote/server/static/js/api/files.js';
import { ApiError, logout, setToken } from '../../supernote/server/static/js/api/http.js';

test('files.js: fetchFiles aggregates paginated userFileVOList responses', async () => {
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

test('files.js: searchFiles normalizes wire DTOs', async () => {
    const origFetch = globalThis.fetch;
    try {
        setToken('search-tok');
        globalThis.fetch = async (url) => {
            assert.equal(url, '/api/file/label/list/search');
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
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('files.js: uploadDocument posts snake_case payload and unwraps file envelope', async () => {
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
