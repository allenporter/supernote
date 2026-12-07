/**
 * Socket.IO client for Supernote Cloud real-time sync notifications.
 */

import { getToken, onLogout } from './http.js';

/** @type {SocketClient | null} */
let socketInstance = null;
/** @type {Promise<SocketClient | null> | null} */
let connectingSocketPromise = null;
let socketEpoch = 0;
const SOCKET_IO_KEY = 'K+5xFzxbnB1iSZWqmu3Etw==';

/**
 * @param {ArrayBuffer} buffer
 * @returns {string}
 */
function arrayBufferToBase64Alnum(buffer) {
    const bytes = new Uint8Array(buffer);
    let binary = '';
    for (let i = 0; i < bytes.byteLength; i++) {
        binary += String.fromCharCode(bytes[i]);
    }
    return btoa(binary).replace(/[^a-zA-Z0-9]/g, '');
}

/**
 * @param {string} token
 * @param {string} connType
 * @param {string} randomVal
 * @returns {Promise<string>}
 */
export async function computeSocketSignature(token, connType, randomVal) {
    const raw = `${token}_${connType}_${randomVal}`;
    if (window.crypto?.subtle) {
        const enc = new TextEncoder();
        const cryptoKey = await window.crypto.subtle.importKey(
            'raw',
            enc.encode(SOCKET_IO_KEY),
            { name: 'HMAC', hash: 'SHA-256' },
            false,
            ['sign'],
        );
        const sigBuffer = await window.crypto.subtle.sign('HMAC', cryptoKey, enc.encode(raw));
        return arrayBufferToBase64Alnum(sigBuffer);
    }
    if (typeof window.sha256?.hmac?.arrayBuffer === 'function') {
        const sigBuffer = window.sha256.hmac.arrayBuffer(SOCKET_IO_KEY, raw);
        return arrayBufferToBase64Alnum(sigBuffer);
    }
    throw new Error('HMAC-SHA256 is not available.');
}

/**
 * @param {unknown} raw
 * @returns {Record<string, unknown> | null}
 */
function parseSocketPayload(raw) {
    if (!raw) return null;
    if (typeof raw === 'object') return /** @type {Record<string, unknown>} */ (raw);
    if (typeof raw === 'string') {
        if (raw === 'true' || raw === 'Received') return null;
        try {
            return JSON.parse(raw);
        } catch {
            return null;
        }
    }
    return null;
}

export function connectSocket() {
    const token = getToken();
    const ioFactory = window.io;
    if (!token || typeof ioFactory !== 'function') return Promise.resolve(null);
    if (socketInstance?.connected) return Promise.resolve(socketInstance);
    if (connectingSocketPromise) return connectingSocketPromise;

    const epoch = ++socketEpoch;
    if (socketInstance) {
        socketInstance.disconnect();
        socketInstance = null;
    }

    connectingSocketPromise = (async () => {
        try {
            const connType = 'WEB';
            const randomVal = String(Date.now());
            const sign = await computeSocketSignature(token, connType, randomVal);
            if (epoch !== socketEpoch || getToken() !== token) {
                return null;
            }
            const socket = ioFactory('/', {
                path: '/socket.io',
                query: {
                    token,
                    type: connType,
                    random: randomVal,
                    sign,
                },
                transports: ['polling', 'websocket'],
            });

            socket.on('ServerMessage', (data) => {
                const parsed = parseSocketPayload(data);
                if (!parsed) return;
                if (String(parsed.code) === '403') {
                    disconnectSocket();
                    return;
                }
                socket.emit('ClientMessage', 'Received');
                window.dispatchEvent(new CustomEvent('supernote:file-sync', { detail: parsed }));
            });

            socket.on('to-do', (data) => {
                const parsed = parseSocketPayload(data);
                if (!parsed) return;
                socket.emit('to-do', 'Received');
                window.dispatchEvent(new CustomEvent('supernote:task-sync', { detail: parsed }));
            });

            socket.on('digest', (data) => {
                const parsed = parseSocketPayload(data);
                if (!parsed) return;
                socket.emit('digest', 'Received');
                window.dispatchEvent(new CustomEvent('supernote:digest-sync', { detail: parsed }));
            });

            socketInstance = socket;
            return socket;
        } catch (e) {
            console.error('Failed to connect Socket.IO:', e);
            return null;
        } finally {
            if (epoch === socketEpoch) {
                connectingSocketPromise = null;
            }
        }
    })();

    return connectingSocketPromise;
}

export function disconnectSocket() {
    socketEpoch++;
    connectingSocketPromise = null;
    if (socketInstance) {
        socketInstance.disconnect();
        socketInstance = null;
    }
}

onLogout(disconnectSocket);
