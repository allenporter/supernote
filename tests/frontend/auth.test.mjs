import assert from 'node:assert/strict';
import test from 'node:test';

import {
    createApiKey,
    fetchApiKeys,
    fetchOAuthBridgeClient,
    fetchOAuthGrants,
    login,
    revokeApiKey,
    revokeOAuthGrant,
    storePasswordCredential,
    submitOAuthBridgeDecision,
} from '../../supernote/server/static/js/api/auth.js';
import {
    ApiError,
    getToken,
    logout,
    onLogout,
    setToken,
} from '../../supernote/server/static/js/api/http.js';

test('auth.js: login surfaces HTTP 429 lockout errorMsg from random-code challenge', async () => {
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

test('auth.js: storePasswordCredential stores credential when supported and fails gracefully otherwise', async () => {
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

test('auth.js: login passes rememberMe and chooses sessionStorage vs localStorage', async () => {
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

test('auth.js: submitOAuthBridgeDecision sends JSON Accept + token headers and handles 400/401 without reload', async () => {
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

test('auth.js: fetchOAuthBridgeClient GETs /login-bridge/client with the bridge query', async () => {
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

test('auth.js: OAuth grant and API key helpers unwrap envelopes and send DELETE by id', async () => {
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

test('auth.js: revokeOAuthGrant surfaces the server error for an unknown grant', async () => {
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
