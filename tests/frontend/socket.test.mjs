import assert from 'node:assert/strict';
import test from 'node:test';

import { logout, setToken } from '../../supernote/server/static/js/api/http.js';
import {
    computeSocketSignature,
    connectSocket,
    disconnectSocket,
} from '../../supernote/server/static/js/api/socket.js';

test('socket.js: computeSocketSignature supports Web Crypto and plain-HTTP LAN fallback', async () => {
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

test('socket.js: connectSocket guards logout/concurrent races and dispatches parsed sync events', async () => {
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
