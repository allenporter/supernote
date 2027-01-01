import assert from 'node:assert/strict';
import test from 'node:test';

import {
    deletePdfMarkPair,
    movePdfMarkPair,
    renamePdfMarkPair,
} from '../../supernote/server/static/js/api/files.js';
import { logout, setToken } from '../../supernote/server/static/js/api/http.js';
import {
    expandPdfMarkSourceIds,
    groupPdfMarkFiles,
} from '../../supernote/server/static/js/utils/pdfMark.js';

/**
 * Deterministically drain pending promise chains (mocked fetch resolves on a
 * macrotask turn). Mirrors the helper in components.test.mjs.
 */
async function flushAsync() {
    for (let i = 0; i < 10; i += 1) {
        await new Promise((resolve) => setTimeout(resolve, 0));
    }
}

test('pdfMark.js: groups only exact same-directory PDF + sidecar pairs', () => {
    const files = [
        { id: '1', name: 'Paper.pdf', isDirectory: false },
        { id: '2', name: 'Paper.pdf.mark', isDirectory: false },
        { id: '3', name: 'Loose.pdf.mark', isDirectory: false },
        { id: '4', name: 'Folder.pdf', isDirectory: true },
        { id: '5', name: 'Notes.note', isDirectory: false },
    ];

    const grouped = groupPdfMarkFiles(files);
    assert.deepEqual(
        grouped.map((file) => file.name),
        ['Paper.pdf', 'Loose.pdf.mark', 'Folder.pdf', 'Notes.note'],
    );

    // The paired PDF absorbs its sidecar and carries pair metadata.
    const paired = grouped[0];
    assert.equal(paired.isPdfMarked, true);
    assert.equal(paired.pdfMarkFileId, '2');
    assert.deepEqual(paired.sourceIds, ['1', '2']);

    // The orphaned sidecar stays a standalone item with no pair metadata.
    assert.equal(grouped[1].isPdfMarked, undefined);
    assert.equal(grouped[1].pdfMarkFileId, undefined);
});

test('pdfMark.js: pairing is case-insensitive on the .pdf extension', () => {
    const files = [
        { id: '1', name: 'Case.PDF', isDirectory: false },
        { id: '2', name: 'Case.PDF.mark', isDirectory: false },
    ];

    const grouped = groupPdfMarkFiles(files);
    assert.deepEqual(
        grouped.map((file) => file.name),
        ['Case.PDF'],
    );
    assert.equal(grouped[0].isPdfMarked, true);
    assert.equal(grouped[0].pdfMarkFileId, '2');
});

test('pdfMark.js: a sidecar without its PDF is never paired', () => {
    const files = [
        { id: '1', name: 'Orphan.pdf.mark', isDirectory: false },
        { id: '2', name: 'Other.PDFX', isDirectory: false },
    ];

    const grouped = groupPdfMarkFiles(files);
    assert.deepEqual(
        grouped.map((file) => file.name),
        ['Orphan.pdf.mark', 'Other.PDFX'],
    );
    assert.equal(grouped[0].isPdfMarked, undefined);
});

test('pdfMark.js: expandPdfMarkSourceIds expands logical selections and dedupes', () => {
    const files = [
        { id: '1', name: 'Paper.pdf', isDirectory: false, sourceIds: ['1', '2'] },
        { id: '3', name: 'Loose.pdf.mark', isDirectory: false },
    ];

    // Paired logical file expands to both VFS ids; unpaired ids pass through;
    // duplicate selections collapse.
    assert.deepEqual(expandPdfMarkSourceIds(files, ['1', '3', '1']), ['1', '2', '3']);
    // Numeric ids are normalized to strings like the wire DTOs.
    assert.deepEqual(expandPdfMarkSourceIds(files, [1]), ['1', '2']);
});

test('files.js: renamePdfMarkPair posts both ids and the new name', async () => {
    const origFetch = globalThis.fetch;
    /** @type {Array<{ url: string, body: unknown }>} */
    const requests = [];
    try {
        setToken('pair-tok');
        globalThis.fetch = async (url, init) => {
            requests.push({ url: String(url), body: JSON.parse(String(init?.body || '{}')) });
            return new Response(JSON.stringify({ code: 0 }), { status: 200 });
        };

        await renamePdfMarkPair(11, 22, 'Renamed.pdf');
        await flushAsync();

        assert.equal(requests.length, 1);
        assert.equal(requests[0].url, '/api/extended/file/pdf/mark/rename');
        assert.deepEqual(requests[0].body, {
            pdfId: '11',
            markFileId: '22',
            newName: 'Renamed.pdf',
        });
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('files.js: movePdfMarkPair posts both ids and the target directory', async () => {
    const origFetch = globalThis.fetch;
    /** @type {Array<{ url: string, body: unknown }>} */
    const requests = [];
    try {
        setToken('pair-tok');
        globalThis.fetch = async (url, init) => {
            requests.push({ url: String(url), body: JSON.parse(String(init?.body || '{}')) });
            return new Response(JSON.stringify({ code: 0 }), { status: 200 });
        };

        await movePdfMarkPair('11', '22', 33);
        await flushAsync();

        assert.equal(requests.length, 1);
        assert.equal(requests[0].url, '/api/extended/file/pdf/mark/move');
        assert.deepEqual(requests[0].body, {
            pdfId: '11',
            markFileId: '22',
            targetDirectoryId: '33',
        });
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('files.js: deletePdfMarkPair posts both ids in one request', async () => {
    const origFetch = globalThis.fetch;
    /** @type {Array<{ url: string, body: unknown }>} */
    const requests = [];
    try {
        setToken('pair-tok');
        globalThis.fetch = async (url, init) => {
            requests.push({ url: String(url), body: JSON.parse(String(init?.body || '{}')) });
            return new Response(JSON.stringify({ code: 0 }), { status: 200 });
        };

        await deletePdfMarkPair(11, '22');
        await flushAsync();

        assert.equal(requests.length, 1);
        assert.equal(requests[0].url, '/api/extended/file/pdf/mark/delete');
        assert.deepEqual(requests[0].body, { pdfId: '11', markFileId: '22' });
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});
