import assert from 'node:assert/strict';
import test from 'node:test';
import { ref } from 'vue';
import { logout, setToken } from '../../supernote/server/static/js/api/http.js';
import { normalizeTitleTranscripts } from '../../supernote/server/static/js/api/notes.js';
import ActivityPanel from '../../supernote/server/static/js/components/ActivityPanel.js';
import AiModelConfigCard from '../../supernote/server/static/js/components/AiModelConfigCard.js';
import AiProvidersConfigSection from '../../supernote/server/static/js/components/AiProvidersConfigSection.js';
import DigestCard from '../../supernote/server/static/js/components/digests/DigestCard.js';
import FileBrowserPanel, {
    compareItems,
} from '../../supernote/server/static/js/components/FileBrowserPanel.js';
import FileViewer from '../../supernote/server/static/js/components/FileViewer.js';
import NewDocumentModal, {
    resolveDefaultDirectoryPath,
    titleFromFilename,
} from '../../supernote/server/static/js/components/NewDocumentModal.js';
import SearchModal from '../../supernote/server/static/js/components/SearchModal.js';
import SystemPanel from '../../supernote/server/static/js/components/SystemPanel.js';
import {
    parseLocalDateInputToEpochMs,
    toLocalDateInputValue,
} from '../../supernote/server/static/js/components/tasks/TaskEditorModal.js';
import { getDueMeta } from '../../supernote/server/static/js/components/tasks/TaskRow.js';
import {
    buildDisplayTranscriptPages,
    buildOutlineItems,
    formatContent,
    formatLinkLabel,
    formatPageStyle,
    hasCopyablePageText,
    normalizeTranscriptPages,
    parseSafeHttpUrl,
    resolveFileCategory,
    resolveFileExt,
} from '../../supernote/server/static/js/components/viewer/noteMeta.js';
import ViewerOutlineList from '../../supernote/server/static/js/components/viewer/ViewerOutlineList.js';
import ViewerSidePanel from '../../supernote/server/static/js/components/viewer/ViewerSidePanel.js';
import ViewerToolbar from '../../supernote/server/static/js/components/viewer/ViewerToolbar.js';
import WikiLintDrawer from '../../supernote/server/static/js/components/wiki/WikiLintDrawer.js';
import WikiPageEditor from '../../supernote/server/static/js/components/wiki/WikiPageEditor.js';
import WikiPageReader, {
    formatEditPolicyLabel,
    stripDuplicateLeadingHeading,
} from '../../supernote/server/static/js/components/wiki/WikiPageReader.js';
import WikiSidebar from '../../supernote/server/static/js/components/wiki/WikiSidebar.js';
import {
    loadServerFeatures,
    resetServerFeatures,
} from '../../supernote/server/static/js/composables/useServerFeatures.js';
import {
    expandPdfMarkSourceIds,
    groupPdfMarkFiles,
} from '../../supernote/server/static/js/utils/pdfMark.js';
import { mountComposable } from './helpers/vue_test_scope.mjs';

/**
 * Deterministically drain pending promise chains (mocked fetch resolves on a
 * macrotask turn, so chained awaits need several event-loop yields). Prefer
 * this over `setTimeout(resolve, 0)` in tests.
 */
async function flushAsync() {
    for (let i = 0; i < 10; i += 1) {
        await new Promise((resolve) => setTimeout(resolve, 0));
    }
}

test('noteMeta.js: parseSafeHttpUrl, categories, page styles, link labels, and merged transcript pages', () => {
    assert.equal(
        parseSafeHttpUrl('https://supernote.com/docs?q=1'),
        'https://supernote.com/docs?q=1',
    );
    assert.equal(parseSafeHttpUrl('  http://localhost:8080/test  '), 'http://localhost:8080/test');
    assert.equal(parseSafeHttpUrl('javascript:alert(1)'), null);
    assert.equal(parseSafeHttpUrl('data:text/html,<script>alert(1)</script>'), null);
    assert.equal(parseSafeHttpUrl('file:///etc/passwd'), null);
    assert.equal(parseSafeHttpUrl('not a url'), null);
    assert.equal(parseSafeHttpUrl(''), null);
    assert.equal(parseSafeHttpUrl(null), null);

    assert.equal(resolveFileExt({ name: 'Sketch.NOTE' }), 'note');
    assert.equal(resolveFileCategory('note'), 'note');
    assert.equal(resolveFileCategory('png'), 'image');
    assert.equal(resolveFileCategory('pdf'), 'pdf');
    assert.equal(resolveFileCategory('md'), 'text');
    assert.equal(resolveFileCategory('epub'), 'unsupported');

    assert.equal(formatPageStyle('white'), null);
    assert.equal(formatPageStyle('8mm_ruled_line'), '8mm ruled');
    assert.equal(
        formatLinkLabel({ targetFileId: '2', target: '/Note/Ref.note', targetPageIndex: 4 }, '1'),
        'Ref.note · p.5',
    );

    const norm = normalizeTranscriptPages([{ page_index: 1, page_id: 'p-1', text: 'hello' }]);
    const merged = buildDisplayTranscriptPages(
        norm,
        { pages: [{ pageIndex: 0, pageId: 'meta-0', date: '2026-03-01', keywords: ['todo'] }] },
        new Map([[0, { pageIndex: 0, date: '2026-03-01', keywords: ['todo'] }]]),
        new Map(),
    );
    assert.deepEqual(merged, [
        {
            pageIndex: 0,
            pageId: 'meta-0',
            text: '',
            date: '2026-03-01',
            hasTranscript: false,
        },
        {
            pageIndex: 1,
            pageId: 'p-1',
            text: 'hello',
            date: null,
            hasTranscript: true,
        },
    ]);

    assert.equal(formatContent('Line 1\\nLine 2'), 'Line 1\nLine 2');
    assert.equal(hasCopyablePageText({ hasTranscript: true, text: 'OCR text' }), true);
    assert.equal(hasCopyablePageText({ hasTranscript: true, text: '   ' }), false);
    assert.equal(hasCopyablePageText({ hasTranscript: false, text: 'OCR text' }), false);

    assert.deepEqual(normalizeTitleTranscripts({ md5a: '  Intro  ', md5b: '   ', md5c: 123 }), {
        md5a: 'Intro',
    });
    assert.deepEqual(normalizeTitleTranscripts(null), {});

    const outline = buildOutlineItems(
        {
            titles: [
                {
                    pageIndex: 0,
                    level: 1,
                    style: '1000254',
                    rect: [10, 20, 100, 40],
                    bitmapMd5: 'md5a',
                    imageUrl: 'https://host/api/oss/title/1/md5a?sig=1',
                },
                {
                    pageIndex: 2,
                    level: 4,
                    style: '1000000',
                    rect: [10, 80, 100, 40],
                    bitmapMd5: 'md5b',
                    imageUrl: 'https://host/api/oss/title/1/md5b?sig=2',
                },
            ],
        },
        { md5a: 'Architecture Overview' },
    );
    assert.equal(outline.length, 2);
    assert.equal(outline[0].pageIndex, 0);
    assert.equal(outline[0].text, 'Architecture Overview');
    assert.equal(outline[0].styleLabel, 'Black');
    assert.equal(outline[1].pageIndex, 2);
    assert.equal(outline[1].text, null);
    assert.equal(outline[1].imageUrl, 'https://host/api/oss/title/1/md5b?sig=2');
    assert.equal(outline[1].styleLabel, 'Pattern');
});

test('TaskEditorModal.js & TaskRow.js: local calendar date round-trip and due badge metadata', () => {
    for (const dateStr of ['2026-01-01', '2026-06-18', '2026-12-31']) {
        const epochMs = parseLocalDateInputToEpochMs(dateStr);
        assert.ok(epochMs > 0);
        const d = new Date(epochMs);
        assert.equal(d.getHours(), 12);
        assert.equal(toLocalDateInputValue(d), dateStr);
    }
    assert.equal(parseLocalDateInputToEpochMs('2026-02-30'), 0);
    assert.equal(parseLocalDateInputToEpochMs('invalid'), 0);
    assert.equal(parseLocalDateInputToEpochMs(''), 0);

    const now = new Date();
    const todayNoon = new Date(
        now.getFullYear(),
        now.getMonth(),
        now.getDate(),
        12,
        0,
        0,
    ).getTime();
    assert.equal(getDueMeta({ dueTime: todayNoon, status: 'needsAction' })?.label, 'Due Today');
    const pastMs = new Date(2020, 0, 2, 12, 0, 0).getTime();
    assert.match(getDueMeta({ dueTime: pastMs, status: 'needsAction' })?.label || '', /^Overdue/);
});

test('FileBrowserPanel.js: compareItems groups folders first across name, size, and updatedAt sorts', () => {
    const items = [
        { id: '1', name: 'Note 10.note', isDirectory: false, size: 500, updatedAt: 2000 },
        { id: '2', name: 'Archive', isDirectory: true, size: 0, updatedAt: 1000 },
        { id: '3', name: 'Note 2.note', isDirectory: false, size: 1200, updatedAt: 3000 },
    ];

    assert.deepEqual(
        [...items].sort((a, b) => compareItems(a, b, 'name', 'asc')).map((i) => i.name),
        ['Archive', 'Note 2.note', 'Note 10.note'],
    );
    assert.deepEqual(
        [...items].sort((a, b) => compareItems(a, b, 'size', 'desc')).map((i) => i.name),
        ['Archive', 'Note 2.note', 'Note 10.note'],
    );
    assert.deepEqual(
        [...items].sort((a, b) => compareItems(a, b, 'updatedAt', 'asc')).map((i) => i.name),
        ['Archive', 'Note 10.note', 'Note 2.note'],
    );
});

test('pdfMark.js: pairs only exact PDF sidecars and expands logical selections', () => {
    const files = [
        { id: '1', name: 'Paper.pdf', isDirectory: false },
        { id: '2', name: 'Paper.pdf.mark', isDirectory: false },
        { id: '3', name: 'Loose.pdf.mark', isDirectory: false },
        { id: '4', name: 'Folder', isDirectory: true },
        { id: '5', name: 'Case.PDF', isDirectory: false },
        { id: '6', name: 'Case.PDF.mark', isDirectory: false },
    ];

    const grouped = groupPdfMarkFiles(files);
    assert.deepEqual(
        grouped.map((file) => file.name),
        ['Paper.pdf', 'Loose.pdf.mark', 'Folder', 'Case.PDF'],
    );
    assert.equal(grouped[0].isPdfMarked, true);
    assert.equal(grouped[0].pdfMarkFileId, '2');
    assert.deepEqual(expandPdfMarkSourceIds(grouped, ['1', '3', '4']), ['1', '2', '3', '4']);
});

test('FileViewer.js: reloads content when a PDF gains its .pdf.mark pairing in place', async () => {
    const origFetch = globalThis.fetch;
    const origWindow = globalThis.window;
    const markUrls = [];
    // Emulate Vue's automatic prop unwrapping: the component reads `props.file`
    // as the reactive file object itself, which the router swaps in place on refresh.
    const fileRef = ref({ id: '788898670727660012', name: 'Paper.pdf', isDirectory: false });
    const props = /** @type {any} */ ({});
    Object.defineProperty(props, 'file', {
        get: () => fileRef.value,
        set: (next) => {
            fileRef.value = next;
        },
    });
    props.initialPage = null;
    props.pageJumpSeq = 0;
    props.parentFolderName = 'Files';

    globalThis.window = /** @type {any} */ ({
        addEventListener() {},
        removeEventListener() {},
        innerWidth: 1360,
    });
    setToken('tok-pdfmark');
    globalThis.fetch = async (url, init) => {
        const body = init?.body ? JSON.parse(init.body) : {};
        if (url === '/api/file/download/url') {
            return new Response(JSON.stringify({ url: 'http://localhost/plain.pdf' }), {
                status: 200,
                headers: { 'Content-Type': 'application/json' },
            });
        }
        if (url === '/api/extended/file/pdf/mark/to/pdf') {
            markUrls.push(String(body.id));
            return new Response(JSON.stringify({ url: 'http://localhost/annotated.pdf' }), {
                status: 200,
                headers: { 'Content-Type': 'application/json' },
            });
        }
        return new Response(JSON.stringify({ success: true }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
        });
    };

    const scope = await mountComposable(() => FileViewer.setup(props, { emit() {} }));
    try {
        await flushAsync();
        assert.equal(markUrls.length, 0, 'unpaired PDF must not request the annotated PDF');
        assert.equal(scope.result.previewUrl?.value, 'http://localhost/plain.pdf?inline=1');

        // The router swaps in the grouped file object (same id, now annotated) on refresh.
        fileRef.value = { ...fileRef.value, isPdfMarked: true, pdfMarkFileId: '2' };
        await flushAsync();
        assert.equal(markUrls.length, 1, 'annotated pairing must reload the preview');
        assert.equal(
            scope.result.previewUrl?.value,
            'http://localhost/annotated.pdf?inline=1',
            'the cache-first merge endpoint serves the annotated preview',
        );
    } finally {
        scope.unmount();
        globalThis.fetch = origFetch;
        globalThis.window = origWindow;
        await logout({ reload: false });
    }
});

/**
 * Mount FileViewer with endpoint-capturing fetch and a document mock for
 * browser downloads. Returns the mounted scope plus capture arrays, including
 * `fileRef` so tests can swap the file in place (as the router does); callers
 * must restore globals in a finally block (see callers).
 */
async function mountMarkedPdfViewer() {
    /** @type {Array<{ url: string, body: Record<string, any> }>} */
    const requests = [];
    /** @type {Array<{ href: string, clicked: boolean }>} */
    const createdLinks = [];
    /**
     * Whether the server has a cached annotated-PDF export for the open file.
     * Tests flip this to simulate the merge becoming available while the viewer
     * is open (e.g. another client downloaded it). The cache-first `/to/pdf`
     * endpoint serves a URL when cached and errors otherwise; because probing
     * that endpoint can build the merge, the poller retries only a few times —
     * tests advance the simulated clock to walk through its retry budget.
     */
    const cacheState = { mergedCached: true };
    const fileRef = ref({
        id: '788898670727660012',
        name: 'Paper.pdf',
        isDirectory: false,
        isPdfMarked: true,
        pdfMarkFileId: '2',
    });
    const props = /** @type {any} */ ({});
    Object.defineProperty(props, 'file', {
        get: () => fileRef.value,
        set: (next) => {
            fileRef.value = next;
        },
    });
    props.initialPage = null;
    props.pageJumpSeq = 0;
    props.parentFolderName = 'Files';

    globalThis.window = /** @type {any} */ ({
        addEventListener() {},
        removeEventListener() {},
        innerWidth: 1360,
    });
    globalThis.document = /** @type {any} */ ({
        createElement(tag) {
            assert.equal(tag, 'a');
            const link = { href: '', rel: '', clicked: false };
            createdLinks.push(link);
            return link;
        },
        body: {
            appendChild() {},
            removeChild() {},
        },
    });
    setToken('tok-pdfmark-toggle');
    globalThis.fetch = async (url, init) => {
        const body = init?.body ? JSON.parse(init.body) : {};
        requests.push({ url: String(url), body });
        if (url === '/api/file/download/url') {
            return new Response(JSON.stringify({ url: 'http://localhost/plain.pdf' }), {
                status: 200,
                headers: { 'Content-Type': 'application/json' },
            });
        }
        if (url === '/api/extended/file/pdf/mark/to/pdf') {
            if (!cacheState.mergedCached) {
                // Uncached merge: the cache-first endpoint errors instead of
                // serving a URL, which the viewer treats as "not ready yet".
                return new Response(JSON.stringify({ error: 'not cached' }), {
                    status: 404,
                    headers: { 'Content-Type': 'application/json' },
                });
            }
            return new Response(JSON.stringify({ url: 'http://localhost/annotated.pdf' }), {
                status: 200,
                headers: { 'Content-Type': 'application/json' },
            });
        }
        if (url === '/api/extended/file/note/cover') {
            return new Response(
                JSON.stringify({ success: true, url: 'http://localhost/cover.png' }),
                {
                    status: 200,
                    headers: { 'Content-Type': 'application/json' },
                },
            );
        }
        return new Response(JSON.stringify({ success: true }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
        });
    };

    const scope = await mountComposable(() => FileViewer.setup(props, { emit() {} }));
    // Let the initial onMounted load settle.
    await flushAsync();
    return { scope, fileRef, requests, createdLinks, cacheState };
}

function restoreViewerGlobals(origFetch, origWindow, origDocument) {
    return async () => {
        globalThis.fetch = origFetch;
        globalThis.window = origWindow;
        globalThis.document = origDocument;
        await logout({ reload: false });
    };
}

test('FileViewer.js: marked PDF toggle switches preview between annotated and original', async () => {
    const origFetch = globalThis.fetch;
    const origWindow = globalThis.window;
    const origDocument = globalThis.document;
    const restore = restoreViewerGlobals(origFetch, origWindow, origDocument);

    let scope;
    let fileRef;
    let requests;
    try {
        ({ scope, fileRef, requests } = await mountMarkedPdfViewer());
        assert.equal(scope.result.canToggleOriginalPdf?.value, true);
        assert.equal(scope.result.showOriginalPdf?.value, false);
        assert.equal(
            scope.result.previewUrl?.value,
            'http://localhost/annotated.pdf?inline=1',
            'marked PDF must default to the annotated preview',
        );

        // Toggle to original: preview swaps to the base PDF's signed URL.
        await scope.result.handleToggleOriginalPdf();
        await flushAsync();
        assert.equal(scope.result.showOriginalPdf?.value, true);
        assert.equal(
            scope.result.previewUrl?.value,
            'http://localhost/plain.pdf?inline=1',
            'original mode must preview the base PDF',
        );

        // Toggle back to annotated.
        await scope.result.handleToggleOriginalPdf();
        await flushAsync();
        assert.equal(scope.result.showOriginalPdf?.value, false);
        assert.equal(
            scope.result.previewUrl?.value,
            'http://localhost/annotated.pdf?inline=1',
            'toggling back must restore the annotated preview',
        );

        // Download in original mode hits the plain download endpoint only.
        const before = requests.filter(
            (r) => r.url === '/api/extended/file/pdf/mark/to/pdf',
        ).length;
        await scope.result.handleToggleOriginalPdf();
        await flushAsync();
        await scope.result.handleDownload();
        assert.equal(
            requests.filter((r) => r.url === '/api/extended/file/pdf/mark/to/pdf').length,
            before,
            'original-mode download must not request the merged PDF',
        );
        const lastPlain = [...requests].reverse().find((r) => r.url === '/api/file/download/url');
        assert.equal(lastPlain?.body?.id, '788898670727660012');

        // Annotated-mode download requests the merged PDF again.
        await scope.result.handleToggleOriginalPdf();
        await flushAsync();
        await scope.result.handleDownload();
        const markRequests = requests.filter((r) => r.url === '/api/extended/file/pdf/mark/to/pdf');
        assert.equal(
            markRequests.at(-1)?.body?.id,
            '788898670727660012',
            'annotated-mode download must request the merged PDF for the base id',
        );

        // Switching files resets to annotated mode.
        fileRef.value = {
            id: '788898670727660099',
            name: 'Other.pdf',
            isDirectory: false,
            isPdfMarked: true,
            pdfMarkFileId: '3',
        };
        await flushAsync();
        assert.equal(
            scope.result.showOriginalPdf?.value,
            false,
            'switching files must reset to the annotated view',
        );
        assert.equal(
            scope.result.previewUrl?.value,
            'http://localhost/annotated.pdf?inline=1',
            'the new file must preview annotated',
        );
    } finally {
        scope?.unmount();
        await restore();
    }
});

test('FileViewer.js: marked PDF shows its cover placeholder and upgrades when the merge is cached', async () => {
    const origFetch = globalThis.fetch;
    const origWindow = globalThis.window;
    const origDocument = globalThis.document;
    const restore = restoreViewerGlobals(origFetch, origWindow, origDocument);

    let scope;
    let cacheState;
    let requests;
    try {
        // Simulate a fresh sync: the merged export is not cached yet, so the
        // viewer must render its cover placeholder instead of blocking. The
        // initial (cache-first) probe fires once the merge is uncached, so flip
        // the cache state before mounting to keep the scenario deterministic.
        ({ scope, cacheState, requests } = await mountMarkedPdfViewer());
        cacheState.mergedCached = false;
        scope.result.handleFileSync({ detail: { data: [{ id: '788898670727660012' }] } });
        await flushAsync();

        assert.equal(
            scope.result.previewUrl?.value,
            null,
            'an uncached merge must not block the preview on a build',
        );
        assert.equal(scope.result.isLoading?.value, false);
        assert.equal(
            scope.result.coverPreviewUrl?.value,
            'http://localhost/cover.png',
            'the cover placeholder must render immediately',
        );
        assert.equal(scope.result.showMergedPdfPlaceholder?.value, true);

        // The poller upgrades to the iframe once the export becomes cached. It
        // probes through the same cache-first endpoint, so give it a couple of
        // interval ticks to catch the flip (real time; the first probe fired on
        // load already missed).
        cacheState.mergedCached = true;
        for (let i = 0; i < 3 && !scope.result.previewUrl?.value; i += 1) {
            await new Promise((resolve) => setTimeout(resolve, 4500));
            await flushAsync();
        }
        assert.equal(
            scope.result.previewUrl?.value,
            'http://localhost/annotated.pdf?inline=1',
            'the poller must swap in the merged PDF once cached',
        );
        assert.equal(scope.result.showMergedPdfPlaceholder?.value, false);

        // Unmounting stops polling: no further probes are issued.
        scope.unmount();
        const probeCount = requests.filter(
            (r) => r.url === '/api/extended/file/pdf/mark/to/pdf',
        ).length;
        await new Promise((resolve) => setTimeout(resolve, 4500));
        assert.equal(
            requests.filter((r) => r.url === '/api/extended/file/pdf/mark/to/pdf').length,
            probeCount,
            'unmounting must stop the merge poller',
        );
        return;
    } finally {
        scope?.unmount();
        await restore();
    }
});

test('FileViewer.js: marked PDF without a cover falls back to the spinner placeholder', async () => {
    const origFetch = globalThis.fetch;
    const origWindow = globalThis.window;
    const origDocument = globalThis.document;
    const restore = restoreViewerGlobals(origFetch, origWindow, origDocument);

    let scope;
    try {
        ({ scope } = await mountMarkedPdfViewer());
        // An uncached merge plus a server that cannot render covers (page 0 not
        // ready yet) keeps the bare spinner until the poller finds the export.
        globalThis.fetch = async (url) => {
            if (url === '/api/extended/file/pdf/mark/to/pdf') {
                return new Response(JSON.stringify({ error: 'not cached' }), {
                    status: 404,
                    headers: { 'Content-Type': 'application/json' },
                });
            }
            if (url === '/api/extended/file/note/cover') {
                return new Response(JSON.stringify({ success: true, url: null }), {
                    status: 200,
                    headers: { 'Content-Type': 'application/json' },
                });
            }
            return new Response(JSON.stringify({ success: true }), {
                status: 200,
                headers: { 'Content-Type': 'application/json' },
            });
        };
        scope.result.handleFileSync({ detail: { data: [{ id: '788898670727660012' }] } });
        await flushAsync();

        assert.equal(scope.result.coverPreviewUrl?.value, null);
        assert.equal(scope.result.showMergedPdfPlaceholder?.value, true);
        assert.equal(scope.result.isLoading?.value, false);
    } finally {
        scope?.unmount();
        await restore();
    }
});

test('FileViewer.js: sidecar download requests the paired .pdf.mark id, not the merged PDF', async () => {
    const origFetch = globalThis.fetch;
    const origWindow = globalThis.window;
    const origDocument = globalThis.document;
    const restore = restoreViewerGlobals(origFetch, origWindow, origDocument);

    let scope;
    let requests;
    let createdLinks;
    try {
        ({ scope, requests, createdLinks } = await mountMarkedPdfViewer());
        const mergedBefore = requests.filter(
            (r) => r.url === '/api/extended/file/pdf/mark/to/pdf',
        ).length;

        await scope.result.handleDownloadSidecar();
        await flushAsync();

        const sidecarRequests = requests.filter(
            (r) => r.url === '/api/file/download/url' && String(r.body?.id) === '2',
        );
        assert.equal(sidecarRequests.length, 1, 'sidecar download must fetch the mark file id');
        assert.equal(
            createdLinks.at(-1)?.href,
            'http://localhost/plain.pdf',
            'sidecar download must stream the signed URL to the browser',
        );
        assert.equal(
            requests.filter((r) => r.url === '/api/extended/file/pdf/mark/to/pdf').length,
            mergedBefore,
            'sidecar download must never request the merged PDF',
        );
    } finally {
        scope?.unmount();
        await restore();
    }
});

test('FileViewer.js: sidecar download is a no-op when the file has no paired mark', async () => {
    const origFetch = globalThis.fetch;
    const origWindow = globalThis.window;
    const origDocument = globalThis.document;
    const restore = restoreViewerGlobals(origFetch, origWindow, origDocument);

    let scope;
    let fileRef;
    let requests;
    try {
        ({ scope, fileRef, requests } = await mountMarkedPdfViewer());
        // An unpaired PDF has no sidecar id.
        fileRef.value = {
            id: '788898670727660077',
            name: 'Unpaired.pdf',
            isDirectory: false,
            isPdfMarked: false,
        };
        await flushAsync();
        const before = requests.length;

        // Without the guard this fired a download request with an `undefined` id.
        await scope.result.handleDownloadSidecar();
        await flushAsync();

        assert.equal(
            requests.length,
            before,
            'a file without a sidecar pair must not request any download',
        );
    } finally {
        scope?.unmount();
        await restore();
    }
});

test('FileViewer.js: unrelated sync events do not reload a viewer without a sidecar pair', async () => {
    const origFetch = globalThis.fetch;
    const origWindow = globalThis.window;
    const origDocument = globalThis.document;
    const restore = restoreViewerGlobals(origFetch, origWindow, origDocument);

    let scope;
    let fileRef;
    let requests;
    try {
        ({ scope, fileRef, requests } = await mountMarkedPdfViewer());
        // A plain note has no sidecar id at all.
        fileRef.value = {
            id: '788898670727660055',
            name: 'Lecture.note',
            isDirectory: false,
            isPdfMarked: false,
        };
        await flushAsync();

        // `loadFileContent` re-requests the note preview; count those to see a reload.
        const noteReloads = () => requests.filter((r) => r.url === '/api/file/note/to/png').length;
        const before = noteReloads();

        // An event with neither `id` nor `newId` used to compare
        // `String(undefined) === String(undefined)` and reload the viewer.
        scope.result.handleFileSync({ detail: { data: [{ messageType: 'PROGRESS' }] } });
        await flushAsync();
        assert.equal(
            noteReloads(),
            before,
            'an unmatched sync event must not reload a viewer with no sidecar pair',
        );

        // A genuine match on this file's own id must still refresh it.
        scope.result.handleFileSync({
            detail: { data: [{ id: '788898670727660055', messageType: 'ENDSYNC' }] },
        });
        await flushAsync();
        assert.equal(
            noteReloads(),
            before + 1,
            'a sync event for the open file must still reload it',
        );

        // And a paired PDF must still refresh on its sidecar's id.
        fileRef.value = {
            id: '788898670727660012',
            name: 'Paper.pdf',
            isDirectory: false,
            isPdfMarked: true,
            pdfMarkFileId: '2',
        };
        await flushAsync();
        const markBefore = requests.filter(
            (r) => r.url === '/api/extended/file/pdf/mark/to/pdf',
        ).length;
        scope.result.handleFileSync({
            detail: { data: [{ id: '2', messageType: 'ENDSYNC' }] },
        });
        await flushAsync();
        assert.equal(
            requests.filter((r) => r.url === '/api/extended/file/pdf/mark/to/pdf').length,
            markBefore + 1,
            'a sync event for the paired sidecar must still reload the viewer',
        );
    } finally {
        scope?.unmount();
        await restore();
    }
});

test('FileBrowserPanel.js: move and delete paired PDFs as a unit', async () => {
    const calls = [];
    const noop = async () => {};
    const panel = await mountComposable(() =>
        FileBrowserPanel.setup(
            {
                files: [
                    { id: 'pdf-1', name: 'Paper.pdf', isDirectory: false },
                    { id: 'mark-1', name: 'Paper.pdf.mark', isDirectory: false },
                ],
                currentDirectoryId: '0',
                breadcrumbs: [{ id: '0', name: 'Cloud' }],
                isLoading: false,
                error: null,
                processingStatuses: {},
                selectedIds: ['pdf-1'],
                createFolder: noop,
                uploadFiles: noop,
                publishDocument: noop,
                deleteItems: async (ids) => calls.push(['delete', ids]),
                deletePdfMarkPair: async (...ids) => calls.push(['delete-pair', ...ids]),
                moveItems: async (ids, target) => calls.push(['move', ids, target]),
                movePdfMarkPair: async (...args) => calls.push(['move-pair', ...args]),
                renameItem: async () => {},
            },
            { emit() {} },
        ),
    );

    try {
        await panel.result.onConfirmMove('destination');
        await panel.result.confirmDeleteSelected();
        assert.deepEqual(calls, [
            ['move-pair', 'pdf-1', 'mark-1', 'destination'],
            ['delete-pair', 'pdf-1', 'mark-1'],
        ]);
    } finally {
        panel.unmount();
    }
});

test('FileBrowserPanel.js: + New menu actions close the menu and open target modals', async () => {
    const noop = async () => {};
    const panel = await mountComposable(() =>
        FileBrowserPanel.setup(
            {
                files: [],
                currentDirectoryId: '0',
                breadcrumbs: [{ id: '0', name: 'Cloud' }],
                isLoading: false,
                error: null,
                processingStatuses: {},
                selectedIds: [],
                createFolder: noop,
                uploadFiles: noop,
                publishDocument: noop,
                deleteItems: noop,
                deletePdfMarkPair: noop,
                moveItems: noop,
                movePdfMarkPair: noop,
                renameItem: noop,
            },
            { emit() {} },
        ),
    );
    try {
        panel.result.showNewMenu.value = true;
        panel.result.openNewFolderFromMenu();
        assert.equal(panel.result.showNewMenu.value, false);
        assert.equal(panel.result.showNewFolderModal.value, true);

        panel.result.showNewFolderModal.value = false;
        panel.result.showNewMenu.value = true;
        panel.result.openNewDocFromMenu();
        assert.equal(panel.result.showNewMenu.value, false);
        assert.equal(panel.result.showNewDocModal.value, true);

        panel.result.showNewMenu.value = true;
        panel.result.handleNewMenuFocusOut({ relatedTarget: null });
        assert.equal(panel.result.showNewMenu.value, false);
    } finally {
        panel.unmount();
    }
});

test('ViewerSidePanel.js: renders standalone image OCR & scene description as sanitized Markdown without notebook tabs', async () => {
    const scope = await mountComposable(() =>
        ViewerSidePanel.setup(
            {
                fileId: '42',
                fileCategory: 'image',
                isOpenMobile: false,
                activeTab: 'transcription',
                activePageIndex: 0,
                canNavigatePages: false,
                isLoadingTranscript: false,
                transcriptPages: [
                    {
                        pageIndex: 0,
                        pageId: 'img',
                        text: '## Whiteboard\\n\\n- **Scene**: Sunlit office whiteboard\\n- Action item',
                    },
                ],
                displayTranscriptPages: [],
                pageMetaByIndex: new Map(),
                linksByPageIndex: new Map(),
                summaries: [],
                aiStatus: { ocrEnabled: true, model: 'gemini-3.5-flash-lite' },
            },
            {
                expose() {},
                emit() {},
            },
        ),
    );

    try {
        assert.equal(scope.result.isStandaloneImage.value, true);
        assert.equal(scope.result.primaryImagePage.value?.pageId, 'img');
        assert.match(scope.result.primaryImageHtml.value, /<h2>Whiteboard<\/h2>/);
        assert.match(scope.result.primaryImageHtml.value, /Sunlit office whiteboard/);
    } finally {
        scope.unmount();
    }
});

test('ViewerSidePanel.js: hides image HTML on whitespace-only text and keeps notebook mode for note files', async () => {
    const emptyImage = await mountComposable(() =>
        ViewerSidePanel.setup(
            {
                fileId: '43',
                fileCategory: 'image',
                isOpenMobile: false,
                activeTab: 'transcription',
                activePageIndex: 0,
                canNavigatePages: false,
                isLoadingTranscript: false,
                transcriptPages: [{ pageIndex: 0, pageId: 'img', text: '   \n  ' }],
                displayTranscriptPages: [],
                pageMetaByIndex: new Map(),
                linksByPageIndex: new Map(),
                summaries: [],
                aiStatus: null,
                summariesEnabled: true,
            },
            { expose() {}, emit() {} },
        ),
    );
    try {
        assert.equal(emptyImage.result.isStandaloneImage.value, true);
        assert.equal(emptyImage.result.primaryImageHtml.value, '');
    } finally {
        emptyImage.unmount();
    }

    const notebook = await mountComposable(() =>
        ViewerSidePanel.setup(
            {
                fileId: '44',
                fileCategory: 'note',
                isOpenMobile: false,
                activeTab: 'transcription',
                activePageIndex: 0,
                canNavigatePages: true,
                isLoadingTranscript: false,
                transcriptPages: [{ pageIndex: 0, pageId: 'p1', text: 'Hello' }],
                displayTranscriptPages: [],
                pageMetaByIndex: new Map(),
                linksByPageIndex: new Map(),
                summaries: [],
                aiStatus: null,
                summariesEnabled: true,
            },
            { expose() {}, emit() {} },
        ),
    );
    try {
        assert.equal(notebook.result.isStandaloneImage.value, false);
        assert.equal(notebook.result.hasOutline.value, false);
        assert.equal(notebook.result.visibleTabCount.value, 2);
    } finally {
        notebook.unmount();
    }

    const withOutline = await mountComposable(() =>
        ViewerSidePanel.setup(
            {
                fileId: '44',
                fileCategory: 'note',
                isOpenMobile: false,
                activeTab: 'outline',
                activePageIndex: 1,
                canNavigatePages: true,
                isLoadingTranscript: false,
                transcriptPages: [],
                displayTranscriptPages: [],
                outlineItems: [
                    {
                        key: '1-0-abc',
                        pageIndex: 1,
                        level: 1,
                        style: '1000254',
                        styleLabel: 'Black',
                        styleBadgeClass: 'bg-slate-900 border-slate-900',
                        text: 'Chapter 1',
                        imageUrl: null,
                    },
                ],
                pageMetaByIndex: new Map(),
                linksByPageIndex: new Map(),
                summaries: [],
                aiStatus: null,
                transcriptEnabled: true,
                summariesEnabled: true,
            },
            { expose() {}, emit() {} },
        ),
    );
    try {
        assert.equal(withOutline.result.hasOutline.value, true);
        assert.equal(withOutline.result.visibleTabCount.value, 3);
    } finally {
        withOutline.unmount();
    }
});

test('ViewerSidePanel.js: explains transcript gaps by disabled component, OCR setup, or pending processing', async () => {
    /** @param {Record<string, unknown>} overrides */
    const mountPanel = (overrides) =>
        mountComposable(() =>
            ViewerSidePanel.setup(
                {
                    fileId: '45',
                    fileCategory: 'note',
                    isOpenMobile: false,
                    activeTab: 'transcription',
                    activePageIndex: 0,
                    canNavigatePages: true,
                    isLoadingTranscript: false,
                    transcriptPages: [],
                    displayTranscriptPages: [],
                    pageMetaByIndex: new Map(),
                    linksByPageIndex: new Map(),
                    summaries: [],
                    aiStatus: { ocrEnabled: false },
                    transcriptEnabled: true,
                    summariesEnabled: true,
                    ...overrides,
                },
                { expose() {}, emit() {} },
            ),
        );

    const cases = [
        [{ transcriptEnabled: false }, 'Handwriting transcription is disabled on this server.'],
        [
            {},
            'OCR is not enabled on this server. Configure an AI provider to automatically transcribe handwritten pages.',
        ],
        [
            { aiStatus: { ocrEnabled: true } },
            'No OCR transcript available for this notebook yet. Background processing may still be running.',
        ],
    ];
    for (const [overrides, expected] of cases) {
        const panel = await mountPanel(overrides);
        try {
            assert.equal(panel.result.transcriptEmptyMessage.value, expected);
        } finally {
            panel.unmount();
        }
    }
});

test('ViewerToolbar.js: strips .note suffix for notebooks and tracks info details', async () => {
    const noteToolbar = await mountComposable(() =>
        ViewerToolbar.setup({
            file: { id: '1', name: 'Architecture_Headings.note', size: 2048 },
            fileCategory: 'note',
            equipment: 'N5',
            aiModel: 'gemini-3.5-flash-lite',
            pageCount: 3,
        }),
    );
    try {
        assert.equal(noteToolbar.result.displayTitle.value, 'Architecture_Headings');
        assert.equal(noteToolbar.result.hasInfoDetails.value, true);
    } finally {
        noteToolbar.unmount();
    }

    const pdfToolbar = await mountComposable(() =>
        ViewerToolbar.setup({
            file: { id: '2', name: 'Spec.pdf', size: 4096 },
            fileCategory: 'pdf',
            pageCount: 0,
        }),
    );
    try {
        assert.equal(pdfToolbar.result.displayTitle.value, 'Spec.pdf');
        assert.equal(pdfToolbar.result.hasInfoDetails.value, true);
    } finally {
        pdfToolbar.unmount();
    }
});

test('ViewerOutlineList.js: records failed heading crop images', async () => {
    const outline = await mountComposable(() =>
        ViewerOutlineList.setup({
            fileId: '10',
            items: [],
            activePageIndex: 0,
        }),
    );
    try {
        assert.equal(outline.result.failedImages.value.has('0-0-abc'), false);
        outline.result.markImageFailed('0-0-abc');
        assert.equal(outline.result.failedImages.value.has('0-0-abc'), true);
    } finally {
        outline.unmount();
    }
});

test('WikiPageReader.js: strips duplicate leading H1 and maps edit_policy labels cleanly', () => {
    assert.equal(
        stripDuplicateLeadingHeading('# Alex Chen\n\nIndustrial designer.', 'Alex Chen'),
        'Industrial designer.',
    );
    assert.equal(
        stripDuplicateLeadingHeading('# Different Heading\n\nBody', 'Alex Chen'),
        '# Different Heading\n\nBody',
    );
    assert.equal(formatEditPolicyLabel('protected_prose'), 'Edited by you');
    assert.equal(formatEditPolicyLabel('locked'), 'Locked');
    assert.equal(formatEditPolicyLabel('auto'), null);
});

test('WikiPageReader.js: renders markdown, intercepts wikilinks, and opens note sources', () => {
    /** @type {Array<[string, ...unknown[]]>} */
    const emitted = [];
    const page = {
        slug: 'topics/optics',
        title: 'Optics',
        page_kind: 'topic',
        summary: 'Lens notes',
        body_md: '# Optics\n\nSee [[topics/lasers]].',
        version: 2,
        edit_policy: 'protected_prose',
        aliases: [],
        backlinks: [],
        source_refs: [
            {
                source_type: 'note_page',
                source_key: '42:0',
                file_id: 42,
                file_name: 'Lab.note',
                page_index: 0,
            },
        ],
        claims: [],
    };
    const state = WikiPageReader.setup(
        { page, isBusy: false },
        { emit: (event, ...args) => emitted.push([event, ...args]) },
    );
    assert.equal(state.policyLabel.value, 'Edited by you');
    assert.ok(state.renderedBodyHtml.value.includes('data-wiki-link="topics/lasers"'));
    assert.ok(!state.renderedBodyHtml.value.includes('<h1'));

    let prevented = false;
    state.handleBodyClick(
        /** @type {any} */ ({
            target: {
                closest: () => ({ getAttribute: () => 'topics/lasers' }),
            },
            preventDefault() {
                prevented = true;
            },
        }),
    );
    assert.equal(prevented, true);

    state.handleOpenSource(page.source_refs[0]);
    assert.deepEqual(emitted, [
        ['select-slug', 'topics/lasers'],
        ['open-file', { id: '42', pageIndex: 0 }],
    ]);
});

test('WikiPageEditor.js: initializes create/edit drafts and emits save payload', () => {
    /** @type {Array<[string, ...unknown[]]>} */
    const emitted = [];
    const page = {
        slug: 'topics/optics',
        title: 'Optics',
        page_kind: 'topic',
        summary: 'Lens notes',
        body_md: 'Initial body',
        version: 1,
        edit_policy: 'auto',
        aliases: [],
        backlinks: [],
        source_refs: [],
        claims: [],
    };
    const state = WikiPageEditor.setup(
        { isCreating: false, initialPage: page, isBusy: false },
        { emit: (event, ...args) => emitted.push([event, ...args]) },
    );
    assert.equal(state.editSlug.value, 'topics/optics');
    assert.equal(state.editTitle.value, 'Optics');
    state.editBody.value = 'User edited body';
    state.handleSubmit();
    assert.deepEqual(emitted, [
        [
            'save',
            {
                slug: 'topics/optics',
                title: 'Optics',
                page_kind: 'topic',
                summary: 'Lens notes',
                body_md: 'User edited body',
            },
        ],
    ]);

    const createState = WikiPageEditor.setup(
        { isCreating: true, initialPage: page, isBusy: false },
        { emit: () => {} },
    );
    assert.equal(createState.editSlug.value, 'topics/new-page');
    assert.equal(createState.editTitle.value, '');
    assert.equal(createState.editKind.value, 'topic');
});

test('WikiSidebar.js: filters pages by kind and emits search/clear events', () => {
    /** @type {Array<[string, ...unknown[]]>} */
    const emitted = [];
    const pages = [
        /** @type {any} */ ({ slug: 'projects/alpha', title: 'Alpha', page_kind: 'project' }),
        /** @type {any} */ ({ slug: 'topics/optics', title: 'Optics', page_kind: 'topic' }),
    ];
    const state = WikiSidebar.setup(
        { pages, searchHits: null, activeSlug: 'projects/alpha', isLoading: false, isBusy: false },
        { emit: (event, ...args) => emitted.push([event, ...args]) },
    );
    assert.equal(state.filteredPages.value.length, 2);
    state.selectedKind.value = 'topic';
    assert.deepEqual(
        state.filteredPages.value.map((p) => p.slug),
        ['topics/optics'],
    );

    state.searchQuery.value = 'optics';
    state.handleSearchSubmit();
    state.clearSearch();
    assert.equal(state.searchQuery.value, '');
    assert.deepEqual(emitted, [['search', 'optics'], ['clear-search']]);

    assert.equal(WikiLintDrawer.name, 'WikiLintDrawer');
    assert.equal(typeof WikiLintDrawer.setup, 'function');
});

test('SystemPanel.js: loads read-only system components, active counts, and config summaries', async () => {
    const origFetch = globalThis.fetch;
    const initialComponents = [
        {
            domain: 'webhooks',
            enabled: true,
            running: true,
            source: 'database',
            readOnly: false,
            runtimeConfigurable: true,
            restartRequired: false,
            config: { enabled: true, endpoints: [{ url: 'http://127.0.0.1:9999/hook' }] },
        },
        {
            domain: 'wiki',
            enabled: false,
            running: false,
            source: 'env',
            readOnly: true,
            runtimeConfigurable: false,
            restartRequired: false,
            config: { enabled: false, debounce_seconds: 60 },
        },
    ];

    try {
        setToken('admin-tok');
        globalThis.fetch = async (url) => {
            if (url === '/api/extended/system/tasks') {
                return new Response(
                    JSON.stringify({
                        tasks: [],
                        paused: false,
                        queueSize: 0,
                        processingFileIds: [],
                    }),
                );
            }
            if (url === '/api/file/capacity/query') {
                return new Response(JSON.stringify({ usedCapacity: 1024, totalCapacity: 1048576 }));
            }
            if (url === '/api/extended/ai/status') {
                return new Response(JSON.stringify({ ocrEnabled: true, model: 'gemini' }));
            }
            if (url === '/api/extended/system/components') {
                return new Response(
                    JSON.stringify({ success: true, components: initialComponents }),
                );
            }
            if (url === '/api/extended/system/components/webhooks') {
                return new Response(
                    JSON.stringify({
                        success: true,
                        component: {
                            ...initialComponents[0],
                            enabled: false,
                            running: false,
                            config: { ...initialComponents[0].config, enabled: false },
                        },
                    }),
                );
            }
            return new Response(JSON.stringify({ success: true }));
        };

        globalThis.window = /** @type {any} */ ({
            addEventListener() {},
            removeEventListener() {},
        });
        const scope = await mountComposable(() => SystemPanel.setup());
        try {
            await scope.result.loadData();
            assert.equal(scope.result.systemComponents.value.length, 2);
            assert.equal(scope.result.activeComponentCount.value, 1);
            assert.equal(scope.result.formatComponentSource('env'), 'ENV');
            assert.deepEqual(scope.result.componentConfigSummary(initialComponents[0]), [
                'endpoints: 1',
            ]);
            assert.deepEqual(scope.result.componentConfigSummary(initialComponents[1]), [
                'debounce_seconds: 60',
            ]);
            assert.deepEqual(
                scope.result.componentConfigSummary({
                    ...initialComponents[0],
                    config: { enabled: true, providers: { gemini: {} }, max_retries: 3 },
                }),
                ['max_retries: 3'],
            );

            await scope.result.handleToggleComponent(scope.result.systemComponents.value[0]);
            assert.equal(scope.result.systemComponents.value[0].enabled, false);
        } finally {
            scope.unmount();
            delete (/** @type {any} */ (globalThis).window);
        }
    } finally {
        resetServerFeatures();
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('ActivityPanel.js: refreshes in place without flicker and skips queue requests when processor is disabled', async () => {
    const origFetch = globalThis.fetch;
    /** @type {string[]} */
    const requestedUrls = [];

    try {
        setToken('act-tok');
        globalThis.fetch = async (url) => {
            const urlStr = String(url);
            requestedUrls.push(urlStr);
            if (urlStr === '/api/extended/system/tasks') {
                return new Response(
                    JSON.stringify({
                        tasks: [],
                        paused: false,
                        queueSize: 0,
                        processingFileIds: [],
                    }),
                );
            }
            if (urlStr === '/api/extended/system/features') {
                return new Response(
                    JSON.stringify({
                        success: true,
                        runningComponents: ['config', 'http', 'web_ui'],
                    }),
                );
            }
            return new Response('Not Found', { status: 404 });
        };

        const scope = await mountComposable(() => ActivityPanel.setup());
        try {
            await scope.result.loadData();
            assert.equal(scope.result.loading.value, false);
            assert.equal(scope.result.refreshing.value, false);

            const refreshPromise = scope.result.loadData();
            assert.equal(scope.result.loading.value, false);
            assert.equal(scope.result.refreshing.value, true);
            await refreshPromise;
            assert.equal(scope.result.refreshing.value, false);

            await loadServerFeatures();
            requestedUrls.length = 0;
            await scope.result.loadData();
            assert.equal(scope.result.processorEnabled.value, false);
            assert.equal(scope.result.queueBadgeLabel.value, 'DISABLED');
            assert.equal(scope.result.queueHeadline.value, 'Background processing is disabled');
            assert.ok(!requestedUrls.includes('/api/extended/system/tasks'));
        } finally {
            scope.unmount();
        }
    } finally {
        resetServerFeatures();
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('SystemPanel.js: skips AI status request when ai is disabled', async () => {
    const origFetch = globalThis.fetch;
    /** @type {string[]} */
    const requestedUrls = [];

    try {
        setToken('sys-disabled-tok');
        globalThis.fetch = async (url) => {
            const urlStr = String(url);
            requestedUrls.push(urlStr);
            if (urlStr === '/api/extended/system/features') {
                return new Response(
                    JSON.stringify({
                        success: true,
                        runningComponents: ['config', 'http', 'web_ui'],
                    }),
                );
            }
            if (urlStr === '/api/file/capacity/query') {
                return new Response(
                    JSON.stringify({ success: true, usedCapacity: 512, totalCapacity: 2048 }),
                );
            }
            if (urlStr === '/api/extended/system/components') {
                return new Response(JSON.stringify({ success: true, components: [] }));
            }
            return new Response('Not Found', { status: 404 });
        };

        await loadServerFeatures();
        requestedUrls.length = 0;

        const scope = await mountComposable(() => SystemPanel.setup());
        try {
            await scope.result.loadData();
            assert.equal(scope.result.aiEnabled.value, false);
            assert.equal(scope.result.error.value, null);
            assert.equal(scope.result.aiStatus.value, null);
            assert.equal(scope.result.capacity.value?.usedCapacity, 512);
            assert.ok(!requestedUrls.includes('/api/extended/ai/status'));
        } finally {
            scope.unmount();
        }
    } finally {
        resetServerFeatures();
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('SearchModal.js: skips semantic and task requests when search and schedule are disabled', async () => {
    const origFetch = globalThis.fetch;
    /** @type {string[]} */
    const requestedUrls = [];

    try {
        setToken('search-disabled-tok');
        globalThis.fetch = async (url) => {
            const urlStr = String(url);
            requestedUrls.push(urlStr);
            if (urlStr === '/api/extended/system/features') {
                return new Response(
                    JSON.stringify({ success: true, runningComponents: ['http', 'web_ui'] }),
                );
            }
            if (urlStr === '/api/file/label/list/search') {
                return new Response(
                    JSON.stringify({
                        success: true,
                        entries: [{ id: '1', fileName: 'Stroller.note', isFolder: 'N' }],
                    }),
                );
            }
            return new Response('Not Found', { status: 404 });
        };

        await loadServerFeatures();
        requestedUrls.length = 0;

        globalThis.window = /** @type {any} */ ({
            addEventListener() {},
            removeEventListener() {},
        });
        const scope = await mountComposable(() =>
            SearchModal.setup({ initialQuery: 'stroller' }, { emit() {} }),
        );
        try {
            await new Promise((resolve) => setImmediate(resolve));
            assert.equal(scope.result.results.value.length, 1);
            assert.deepEqual(scope.result.semanticResults.value, []);
            assert.deepEqual(scope.result.taskResults.value, []);
            assert.deepEqual(requestedUrls, ['/api/file/label/list/search']);
        } finally {
            scope.unmount();
            delete (/** @type {any} */ (globalThis).window);
        }
    } finally {
        resetServerFeatures();
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('DigestCard.js: handwriting preview handles load, error/retry, image error, and AI summary tooltip', async () => {
    const origFetch = globalThis.fetch;
    let shouldFail = true;
    let fetchCount = 0;
    try {
        setToken('digest-card-tok');
        globalThis.fetch = async () => {
            fetchCount += 1;
            if (shouldFail) {
                return new Response(JSON.stringify({ errorMsg: 'Render failed' }), { status: 500 });
            }
            return new Response(
                JSON.stringify({
                    pngPageVOList: [{ pageNo: 0, url: 'https://example.test/hw/0?sig=fresh' }],
                }),
                { status: 200 },
            );
        };

        const scope = await mountComposable(() =>
            DigestCard.setup({
                digest: {
                    id: '901',
                    uniqueIdentifier: 'u-901',
                    content: 'Digest body',
                    dataSource: 'USER',
                    hasHandwriting: true,
                    handwriting: { md5: 'm1', transcript: 'Note', modelId: null, updateTime: null },
                    creationTime: 1000,
                    lastModifiedTime: 2000,
                },
                categoryName: 'AI Summaries',
                isResolvingSource: false,
            }),
        );
        try {
            // Category-based AI Summary does not show raw USER dataSource in tooltip
            assert.equal(scope.result.isAiSummary.value, true);
            assert.equal(scope.result.aiSummaryTitle.value, 'AI Notebook Summary');

            // Initial expand fails and surfaces error for Retry
            scope.result.toggleHandwritingPreview();
            assert.equal(scope.result.showHandwritingPreview.value, true);
            await new Promise((resolve) => setImmediate(resolve));
            assert.equal(scope.result.handwritingError.value, 'Render failed');
            assert.deepEqual(scope.result.handwritingPages.value, []);

            // Retry succeeds
            shouldFail = false;
            await scope.result.loadHandwritingPreview();
            assert.equal(scope.result.handwritingError.value, null);
            assert.deepEqual(scope.result.handwritingPages.value, [
                { pageNo: 0, url: 'https://example.test/hw/0?sig=fresh' },
            ]);

            // Broken/expired image surfaces error so Retry button appears
            scope.result.handleHandwritingImageError();
            assert.match(scope.result.handwritingError.value || '', /could not be loaded/i);

            // Collapse and re-expand fetches fresh signed URLs
            scope.result.toggleHandwritingPreview();
            assert.equal(scope.result.showHandwritingPreview.value, false);
            scope.result.toggleHandwritingPreview();
            await new Promise((resolve) => setImmediate(resolve));
            assert.equal(fetchCount, 3);
            assert.equal(scope.result.handwritingError.value, null);
        } finally {
            scope.unmount();
        }
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('NewDocumentModal.js: derives default path, validates formats, and emits normalized submit payload', async () => {
    assert.equal(resolveDefaultDirectoryPath([]), '/INBOX');
    assert.equal(resolveDefaultDirectoryPath([{ id: '0', name: 'Cloud' }]), '/INBOX');
    assert.equal(
        resolveDefaultDirectoryPath([
            { id: '0', name: 'Cloud' },
            { id: '1', name: 'DOCUMENT' },
            { id: '2', name: 'Reading' },
        ]),
        '/DOCUMENT/Reading',
    );
    assert.equal(titleFromFilename('Design_Notes.md'), 'Design_Notes');
    assert.equal(titleFromFilename('Readme.TXT'), 'Readme');

    /** @type {Array<[string, unknown[]]>} */
    const emitted = [];
    const scope = await mountComposable(() =>
        NewDocumentModal.setup(
            { defaultDirectoryPath: '/INBOX', isSubmitting: false, errorMessage: null },
            { emit: (event, ...args) => emitted.push([event, args]) },
        ),
    );
    try {
        assert.equal(scope.result.format.value, 'epub');
        assert.equal(scope.result.canSubmit.value, false);

        scope.result.title.value = ' Weekly Brief ';
        scope.result.author.value = ' Alice ';
        scope.result.content.value = '# Summary\n\nBody';
        scope.result.directoryPath.value = 'INBOX';
        scope.result.overwrite.value = true;
        assert.equal(scope.result.canSubmit.value, true);

        scope.result.handleSubmit();
        assert.deepEqual(emitted, [
            [
                'submit',
                [
                    {
                        content: '# Summary\n\nBody',
                        directoryPath: '/INBOX',
                        format: 'epub',
                        title: 'Weekly Brief',
                        author: 'Alice',
                        overwrite: true,
                    },
                ],
            ],
        ]);

        // Switching to raw requires fileName instead of title and omits author
        emitted.length = 0;
        scope.result.format.value = 'raw';
        assert.equal(scope.result.canSubmit.value, false);
        scope.result.fileName.value = 'brief.md';
        assert.equal(scope.result.canSubmit.value, true);
        scope.result.handleSubmit();
        assert.deepEqual(emitted, [
            [
                'submit',
                [
                    {
                        content: '# Summary\n\nBody',
                        directoryPath: '/INBOX',
                        format: 'raw',
                        fileName: 'brief.md',
                        overwrite: true,
                    },
                ],
            ],
        ]);
    } finally {
        scope.unmount();
    }
});

test('AiModelConfigCard: preserves prompt_override, clears stale model on provider change, validates, and handles discovery errors', async () => {
    const origFetch = globalThis.fetch;
    /** @type {any[]} */
    const putPayloads = [];
    /** @type {Array<[string, any[]]>} */
    const emitted = [];
    let failModels = false;

    const props = {
        aiStatus: {
            hasApiKey: true,
            ocrEnabled: true,
            ocrModel: 'DeepSeek-OCR',
            summaryEnabled: true,
            summaryModel: 'gemini-2.5-flash',
            vectorSearchEnabled: true,
            embeddingModel: 'gemini-embedding-001',
            textEnabled: true,
            textModel: 'gemini-2.5-flash',
            model: 'DeepSeek-OCR',
        },
        aiComponent: {
            domain: 'ai',
            enabled: true,
            running: true,
            source: 'database',
            readOnly: false,
            runtimeConfigurable: true,
            restartRequired: false,
            config: {
                enabled: true,
                ocr: {
                    provider: 'local',
                    model: 'DeepSeek-OCR',
                    max_concurrency: 2,
                    prompt_override: 'Convert to markdown.',
                },
                summary: {
                    provider: 'gemini',
                    model: 'gemini-2.5-flash',
                    max_concurrency: 5,
                },
                embedding: {
                    provider: 'gemini',
                    model: 'gemini-embedding-001',
                    max_concurrency: 5,
                },
            },
        },
    };

    try {
        setToken('admin-tok');
        globalThis.fetch = async (url, init) => {
            if (url === '/api/extended/ai/models') {
                if (failModels) {
                    return new Response(JSON.stringify({ errorMsg: 'discovery down' }), {
                        status: 500,
                    });
                }
                return new Response(
                    JSON.stringify({
                        success: true,
                        providers: [
                            {
                                name: 'local',
                                providerType: 'openai',
                                capabilities: ['ocr', 'summary', 'embedding', 'text'],
                                models: ['DeepSeek-OCR', 'qwen2.5-vl:7b'],
                                error: null,
                            },
                            {
                                name: 'gemini',
                                providerType: 'gemini',
                                capabilities: ['ocr', 'summary', 'embedding', 'text'],
                                models: ['gemini-2.5-flash', 'gemini-2.5-pro'],
                                defaultModels: {
                                    ocr: 'gemini-3.5-flash-lite',
                                    summary: 'gemini-3.5-flash-lite',
                                    embedding: 'gemini-embedding-2',
                                    text: 'gemini-3.5-flash-lite',
                                },
                                error: null,
                            },
                        ],
                    }),
                    { status: 200 },
                );
            }
            if (url === '/api/extended/system/components/ai' && init?.method === 'PUT') {
                const body = JSON.parse(String(init.body));
                putPayloads.push(body);
                return new Response(
                    JSON.stringify({
                        success: true,
                        component: {
                            ...props.aiComponent,
                            config: { ...props.aiComponent.config, ...body.config },
                        },
                    }),
                    { status: 200 },
                );
            }
            throw new Error(`Unexpected fetch: ${url}`);
        };

        const scope = await mountComposable(() =>
            AiModelConfigCard.setup(props, {
                emit: (event, ...args) => emitted.push([event, args]),
            }),
        );
        try {
            assert.equal(scope.result.textStatusLabel.value, 'gemini-2.5-flash (Summary)');
            assert.equal(scope.result.pipelineStatusBadge.value?.label, 'Configured');
            assert.equal(scope.result.embeddingChanged.value, false);

            await scope.result.toggleEditor();
            assert.equal(scope.result.editing.value, true);
            assert.equal(scope.result.discoveredProviders.value.length, 2);

            scope.result.drafts.value.summary.provider = 'local';
            scope.result.onProviderChange('summary');
            assert.equal(scope.result.drafts.value.summary.model, '');

            await scope.result.handleSave();
            assert.match(String(scope.result.saveError.value), /model ID for Summaries/);
            assert.equal(putPayloads.length, 0);

            scope.result.drafts.value.summary.model = 'qwen2.5-vl:7b';
            scope.result.drafts.value.embedding.model = 'gemini-embedding-002';
            assert.equal(scope.result.embeddingChanged.value, true);

            await scope.result.handleSave();
            assert.equal(scope.result.saveError.value, null);
            assert.equal(scope.result.editing.value, false);
            assert.equal(putPayloads.length, 1);
            assert.equal(putPayloads[0].config.ocr.prompt_override, 'Convert to markdown.');
            assert.equal(putPayloads[0].config.summary.provider, 'local');
            assert.equal(putPayloads[0].config.summary.model, 'qwen2.5-vl:7b');
            assert.equal(putPayloads[0].config.text, null);
            assert.equal(emitted.length, 1);
            assert.equal(emitted[0][0], 'updated');

            failModels = true;
            await scope.result.loadModels();
            assert.match(String(scope.result.loadModelsError.value), /discovery down/);

            // Provider updates forward 'updated' and immediately refresh discovered models while editing
            failModels = false;
            emitted.length = 0;
            scope.result.editing.value = true;
            const fakeProviderComp = {
                domain: 'openai',
                enabled: true,
                running: true,
                source: 'database',
                readOnly: false,
                runtimeConfigurable: true,
                restartRequired: false,
                config: {
                    enabled: true,
                    providers: { local: { base_url: 'http://localhost:11434/v1' } },
                },
            };
            await scope.result.handleProviderUpdated(fakeProviderComp);
            assert.equal(emitted.length, 1);
            assert.equal(emitted[0][0], 'updated');
            assert.equal(emitted[0][1][0].domain, 'openai');
            assert.equal(scope.result.loadModelsError.value, null);
            assert.equal(scope.result.discoveredProviders.value.length, 2);
        } finally {
            scope.unmount();
        }

        // Verify pipelineStatusBadge for Not configured and Partial (e.g. missing Vector Search)
        const emptyScope = await mountComposable(() =>
            AiModelConfigCard.setup(
                {
                    aiStatus: {
                        hasApiKey: false,
                        ocrEnabled: false,
                        ocrModel: null,
                        summaryEnabled: false,
                        summaryModel: null,
                        vectorSearchEnabled: false,
                        embeddingModel: null,
                        textEnabled: false,
                        textModel: null,
                        model: null,
                    },
                    aiComponent: props.aiComponent,
                },
                { emit() {} },
            ),
        );
        try {
            assert.equal(emptyScope.result.pipelineStatusBadge.value?.label, 'Not configured');
        } finally {
            emptyScope.unmount();
        }

        const partialScope = await mountComposable(() =>
            AiModelConfigCard.setup(
                {
                    aiStatus: {
                        ...props.aiStatus,
                        vectorSearchEnabled: false,
                        embeddingModel: null,
                    },
                    aiComponent: props.aiComponent,
                },
                { emit() {} },
            ),
        );
        try {
            assert.equal(partialScope.result.pipelineStatusBadge.value?.label, 'Partial (3/4)');
            assert.equal(
                partialScope.result.pipelineStatusBadge.value?.title,
                'Not configured: Vector Search',
            );
        } finally {
            partialScope.unmount();
        }

        // Connecting Gemini with zero roles configured pre-fills recommended defaults and prioritizes models by role
        const freshScope = await mountComposable(() =>
            AiModelConfigCard.setup(
                {
                    aiStatus: {
                        hasApiKey: false,
                        ocrEnabled: false,
                        ocrModel: null,
                        summaryEnabled: false,
                        summaryModel: null,
                        vectorSearchEnabled: false,
                        embeddingModel: null,
                        textEnabled: false,
                        textModel: null,
                        model: null,
                    },
                    aiComponent: {
                        ...props.aiComponent,
                        config: { enabled: true },
                    },
                },
                { emit() {} },
            ),
        );
        try {
            freshScope.result.editing.value = true;
            await freshScope.result.handleProviderUpdated({
                domain: 'gemini',
                enabled: true,
                running: true,
                source: 'database',
                readOnly: false,
                runtimeConfigurable: true,
                restartRequired: false,
                config: { enabled: true, providers: { gemini: {} } },
            });
            assert.equal(freshScope.result.drafts.value.ocr.provider, 'gemini');
            assert.equal(freshScope.result.drafts.value.ocr.model, 'gemini-3.5-flash-lite');
            assert.equal(freshScope.result.drafts.value.summary.provider, 'gemini');
            assert.equal(freshScope.result.drafts.value.summary.model, 'gemini-3.5-flash-lite');
            assert.equal(freshScope.result.drafts.value.embedding.provider, 'gemini');
            assert.equal(freshScope.result.drafts.value.embedding.model, 'gemini-embedding-2');
            assert.equal(freshScope.result.drafts.value.text.provider, '');

            // Editing an already-discovered provider does NOT re-populate cleared roles
            freshScope.result.clearRole('ocr');
            freshScope.result.clearRole('summary');
            freshScope.result.clearRole('embedding');
            await freshScope.result.handleProviderUpdated({
                domain: 'gemini',
                enabled: true,
                running: true,
                source: 'database',
                readOnly: false,
                runtimeConfigurable: true,
                restartRequired: false,
                config: { enabled: true, providers: { gemini: {} } },
            });
            assert.equal(freshScope.result.drafts.value.ocr.provider, '');

            // Selecting gemini on text role auto-fills flash-lite from server defaultModels; embedding role sorts embed models first
            freshScope.result.discoveredProviders.value = [
                {
                    name: 'gemini',
                    providerType: 'gemini',
                    capabilities: ['ocr', 'summary', 'embedding', 'text'],
                    models: ['gemini-3.5-flash-lite', 'gemini-embedding-2', 'gemini-2.5-pro'],
                    defaultModels: {
                        ocr: 'gemini-3.5-flash-lite',
                        summary: 'gemini-3.5-flash-lite',
                        embedding: 'gemini-embedding-2',
                        text: 'gemini-3.5-flash-lite',
                    },
                    error: null,
                },
            ];
            freshScope.result.drafts.value.text.provider = 'gemini';
            freshScope.result.onProviderChange('text');
            assert.equal(freshScope.result.drafts.value.text.model, 'gemini-3.5-flash-lite');
            freshScope.result.drafts.value.embedding.provider = 'gemini';
            freshScope.result.drafts.value.ocr.provider = 'gemini';
            assert.deepEqual(freshScope.result.modelOptionsFor('embedding'), [
                'gemini-embedding-2',
                'gemini-3.5-flash-lite',
                'gemini-2.5-pro',
            ]);
            assert.deepEqual(freshScope.result.modelOptionsFor('ocr'), [
                'gemini-3.5-flash-lite',
                'gemini-2.5-pro',
                'gemini-embedding-2',
            ]);
        } finally {
            freshScope.unmount();
        }
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});

test('AiProvidersConfigSection: lists configured providers, adds/edits/removes Gemini & OpenAI-compatible entries, preserves omitted keys, and respects readOnly', async () => {
    const origFetch = globalThis.fetch;
    /** @type {Array<{ url: string, body: any }>} */
    const putCalls = [];
    /** @type {Array<[string, any[]]>} */
    const emitted = [];
    let failPut = false;

    const props = {
        geminiComponent: {
            domain: 'gemini',
            enabled: false,
            running: false,
            source: 'default',
            readOnly: false,
            runtimeConfigurable: true,
            restartRequired: false,
            config: { enabled: false, providers: {} },
        },
        openaiComponent: {
            domain: 'openai',
            enabled: true,
            running: true,
            source: 'database',
            readOnly: false,
            runtimeConfigurable: true,
            restartRequired: false,
            config: {
                enabled: true,
                providers: {
                    ollama: { base_url: 'http://localhost:11434/v1' },
                },
            },
        },
    };

    try {
        setToken('admin-tok');
        globalThis.fetch = async (url, init) => {
            if (init?.method === 'PUT') {
                const body = JSON.parse(String(init.body));
                if (failPut) {
                    return new Response(JSON.stringify({ errorMsg: 'save rejected' }), {
                        status: 400,
                    });
                }
                putCalls.push({ url: String(url), body });
                const domain = String(url).endsWith('/gemini') ? 'gemini' : 'openai';
                return new Response(
                    JSON.stringify({
                        success: true,
                        component: {
                            domain,
                            enabled: Boolean(body.config.enabled),
                            running: Boolean(body.config.enabled),
                            source: 'database',
                            readOnly: false,
                            runtimeConfigurable: true,
                            restartRequired: false,
                            config: body.config,
                        },
                    }),
                    { status: 200 },
                );
            }
            throw new Error(`Unexpected fetch: ${url}`);
        };

        const scope = await mountComposable(() =>
            AiProvidersConfigSection.setup(props, {
                emit: (event, ...args) => emitted.push([event, args]),
            }),
        );
        try {
            // Only configured providers appear in the list (ollama, not unconfigured gemini)
            assert.equal(scope.result.configuredProviders.value.length, 1);
            assert.equal(scope.result.configuredProviders.value[0].name, 'ollama');
            assert.equal(scope.result.canAddGemini.value, true);
            assert.equal(scope.result.canAddOpenai.value, true);

            // Add Google Gemini: requires API key
            scope.result.openAddForm();
            assert.equal(scope.result.formMode.value, 'add');
            assert.equal(scope.result.draftDomain.value, 'gemini');
            await scope.result.submitForm();
            assert.match(String(scope.result.formError.value), /API key/);
            assert.equal(putCalls.length, 0);

            // Save Google Gemini with API key and base URL
            scope.result.draftApiKey.value = 'AIzaSy-secret-key';
            scope.result.draftBaseUrl.value = 'https://proxy.example/gemini';
            await scope.result.submitForm();
            assert.equal(scope.result.formMode.value, null);
            assert.equal(scope.result.formError.value, null);
            assert.equal(putCalls.length, 1);
            assert.equal(putCalls[0].url, '/api/extended/system/components/gemini');
            assert.deepEqual(putCalls[0].body.config, {
                enabled: true,
                providers: {
                    gemini: {
                        api_key: 'AIzaSy-secret-key',
                        base_url: 'https://proxy.example/gemini',
                    },
                },
            });
            assert.equal(emitted.length, 1);

            // Simulate parent updating geminiComponent (api_key stripped by backend)
            props.geminiComponent = {
                ...props.geminiComponent,
                enabled: true,
                running: true,
                source: 'database',
                config: {
                    enabled: true,
                    providers: { gemini: { base_url: 'https://proxy.example/gemini' } },
                },
            };

            // Edit Gemini base_url with blank apiKey omits api_key to preserve stored key
            const geminiRow = {
                key: 'gemini:gemini',
                domain: /** @type {'gemini'} */ ('gemini'),
                name: 'gemini',
                typeLabel: 'Google Gemini',
                baseUrl: 'https://proxy.example/gemini',
                source: 'database',
                readOnly: false,
                active: true,
            };
            scope.result.openEditForm(geminiRow);
            scope.result.draftBaseUrl.value = 'https://proxy2.example/gemini';
            scope.result.draftApiKey.value = '';
            await scope.result.submitForm();
            assert.equal(putCalls.length, 2);
            assert.deepEqual(putCalls[1].body.config, {
                enabled: true,
                providers: {
                    gemini: { base_url: 'https://proxy2.example/gemini' },
                },
            });
            assert.equal(Object.hasOwn(putCalls[1].body.config.providers.gemini, 'api_key'), false);

            // Remove Gemini disables component and clears providers.gemini
            await scope.result.removeProvider(geminiRow);
            assert.equal(putCalls.length, 3);
            assert.deepEqual(putCalls[2].body.config, { enabled: false, providers: {} });

            // Add OpenAI-compatible provider: validation catches duplicate, invalid, and reserved names
            scope.result.openAddForm();
            scope.result.draftDomain.value = 'openai';
            scope.result.onDomainChange();
            scope.result.draftName.value = 'ollama';
            scope.result.draftBaseUrl.value = 'http://other:11434/v1';
            await scope.result.submitForm();
            assert.match(String(scope.result.formError.value), /already configured/);

            scope.result.draftName.value = '__proto__';
            await scope.result.submitForm();
            assert.match(String(scope.result.formError.value), /Invalid endpoint name/);

            // Valid OpenAI endpoint without API key explicitly sends api_key: null
            scope.result.draftName.value = 'vllm';
            scope.result.draftBaseUrl.value = 'http://localhost:8000/v1';
            scope.result.draftApiKey.value = '';
            await scope.result.submitForm();
            assert.equal(scope.result.formMode.value, null);
            assert.equal(putCalls.length, 4);
            assert.equal(putCalls[3].url, '/api/extended/system/components/openai');
            assert.deepEqual(putCalls[3].body.config, {
                enabled: true,
                providers: {
                    ollama: { base_url: 'http://localhost:11434/v1' },
                    vllm: { base_url: 'http://localhost:8000/v1', api_key: null },
                },
            });

            // Error handling keeps form open with error message
            scope.result.openEditForm(scope.result.configuredProviders.value[0]);
            failPut = true;
            await scope.result.submitForm();
            assert.match(String(scope.result.formError.value), /save rejected/);
            assert.equal(scope.result.formMode.value, 'edit');
            failPut = false;

            // Removing the last OpenAI provider disables the component
            await scope.result.removeProvider(scope.result.configuredProviders.value[0]);
            assert.equal(putCalls.length, 5);
            assert.deepEqual(putCalls[4].body.config, { enabled: false, providers: {} });
        } finally {
            scope.unmount();
        }

        // Read-only components cannot add/edit/remove
        const roScope = await mountComposable(() =>
            AiProvidersConfigSection.setup(
                {
                    geminiComponent: {
                        ...props.geminiComponent,
                        source: 'env',
                        readOnly: true,
                    },
                    openaiComponent: {
                        ...props.openaiComponent,
                        source: 'yaml',
                        readOnly: true,
                    },
                },
                { emit() {} },
            ),
        );
        try {
            assert.equal(roScope.result.canAddAny.value, false);
            assert.equal(roScope.result.configuredProviders.value.length, 2);
            const before = putCalls.length;
            await roScope.result.removeProvider(roScope.result.configuredProviders.value[0]);
            assert.equal(putCalls.length, before);
        } finally {
            roScope.unmount();
        }
    } finally {
        await logout({ reload: false });
        globalThis.fetch = origFetch;
    }
});
