/**
 * Authentication, OAuth 2.1 consent bridging, and API key management client.
 */

import { ApiError, apiRequest, setToken } from './http.js';

/**
 * Notify the browser Credential Management API (when available) after a
 * successful SPA login so password managers can offer to save credentials.
 * @param {string} email
 * @param {string} password
 * @returns {Promise<boolean>}
 */
export async function storePasswordCredential(email, password) {
    if (
        !email ||
        !password ||
        typeof window === 'undefined' ||
        typeof window.PasswordCredential !== 'function' ||
        typeof navigator === 'undefined' ||
        typeof navigator.credentials?.store !== 'function'
    ) {
        return false;
    }
    try {
        const credential = new window.PasswordCredential({ id: email, password });
        await navigator.credentials.store(credential);
        return true;
    } catch {
        return false;
    }
}

/**
 * SHA-256 using Web Crypto API with fallback for non-secure contexts (e.g. plain HTTP on LAN IP).
 * @param {string} message
 * @returns {Promise<string>}
 */
async function sha256(message) {
    if (window.crypto?.subtle) {
        const msgBuffer = new TextEncoder().encode(message);
        const hashBuffer = await crypto.subtle.digest('SHA-256', msgBuffer);
        const hashArray = Array.from(new Uint8Array(hashBuffer));
        return hashArray.map((b) => b.toString(16).padStart(2, '0')).join('');
    }
    if (typeof window.sha256 === 'function') {
        return window.sha256(message);
    }
    throw new Error(
        'SHA-256 is not available. Please access via HTTPS/localhost or ensure js-sha256 is loaded.',
    );
}

/**
 * Secure challenge-response login flow.
 * @param {string} email
 * @param {string} password
 * @param {{ rememberMe?: boolean }} [options]
 * @returns {Promise<void>}
 */
export async function login(email, password, { rememberMe = false } = {}) {
    // Pre-check / wakeup token endpoint (mirrors the CLI client session flow
    // before starting the challenge-response handshake).
    await fetch('/api/user/query/token', { method: 'POST', body: '{}' }).catch(() => null);

    // Request login challenge (randomCode + timestamp); surfaces 429 rate-limit errorMsg via ApiError
    const { randomCode, timestamp } = await apiRequest('/api/official/user/query/random/code', {
        body: { account: email },
        requireAuth: false,
        reloadOnUnauthorized: false,
        errorPrefix: 'Failed to get login challenge',
    });

    // Hash password with challenge: SHA256(MD5(password) + randomCode)
    const md5Password = SparkMD5.hash(password);
    const sha256Hash = await sha256(md5Password + randomCode);

    // Submit challenge-response credentials
    let loginData;
    try {
        loginData = await apiRequest('/api/official/user/account/login/new', {
            body: {
                account: email,
                password: sha256Hash,
                timestamp,
                loginMethod: '2', // Email
                equipment: 1, // WEB
                ...(rememberMe ? { rememberMe: true } : {}),
            },
            requireAuth: false,
            reloadOnUnauthorized: false,
            errorPrefix: 'Login failed',
        });
    } catch (e) {
        if (e instanceof ApiError && e.status === 401) {
            throw new Error('Invalid credentials');
        }
        throw e;
    }

    if (!loginData?.success || !loginData.token) {
        throw new Error(loginData?.errorMsg || 'Invalid credentials');
    }
    setToken(loginData.token, { persist: Boolean(rememberMe) });
    void storePasswordCredential(email, password);
}

/**
 * Resolve the client named in a pending `/login-bridge` request from its Client ID
 * Metadata Document, including the redirect URI a decision will be sent to.
 * @param {string} clientId
 * @param {string} redirectUri The requested redirect URI, or '' when omitted.
 * @returns {Promise<OAuthBridgeClient>}
 */
export async function fetchOAuthBridgeClient(clientId, redirectUri) {
    const params = new URLSearchParams({ client_id: clientId });
    if (redirectUri) params.set('redirect_uri', redirectUri);
    const data = await apiRequest(`/login-bridge/client?${params}`, {
        method: 'GET',
        headers: { Accept: 'application/json' },
        reloadOnUnauthorized: false,
        errorPrefix: 'Could not verify the client',
    });
    return {
        clientName: String(data.client_name),
        clientHost: String(data.client_host),
        redirectUri: String(data.redirect_uri),
    };
}

/**
 * Submit an OAuth 2.1 consent decision (`approve` or `deny`) to `/login-bridge`
 * and return the authorized redirect URL. The server refuses the decision if the
 * client's redirect URI no longer matches the one the user was shown.
 * @param {string} bridgePathWithQuery
 * @param {'approve' | 'deny'} decision
 * @param {string} [redirectUri] Redirect URI shown on the consent card.
 * @returns {Promise<string>}
 */
export async function submitOAuthBridgeDecision(bridgePathWithQuery, decision, redirectUri) {
    const data = await apiRequest(bridgePathWithQuery, {
        body: redirectUri ? { decision, redirect_uri: redirectUri } : { decision },
        headers: { Accept: 'application/json' },
        reloadOnUnauthorized: false,
        errorPrefix: 'Authorization failed',
    });
    if (!data?.redirect_url) {
        throw new Error('Authorization failed: missing redirect URL');
    }
    return String(data.redirect_url);
}

/**
 * List MCP OAuth clients the user has authorized.
 * @returns {Promise<OAuthGrant[]>}
 */
export async function fetchOAuthGrants() {
    const data = await apiRequest('/api/extended/oauth/grants', {
        method: 'GET',
        errorPrefix: 'Failed to load connected clients',
    });
    return Array.isArray(data?.grants) ? data.grants : [];
}

/**
 * Disconnect an MCP OAuth client, ending its access and refresh tokens.
 * @param {string} grantId
 * @returns {Promise<void>}
 */
export async function revokeOAuthGrant(grantId) {
    await apiRequest(`/api/extended/oauth/grants/${encodeURIComponent(grantId)}`, {
        method: 'DELETE',
        errorPrefix: 'Failed to disconnect client',
    });
}

/**
 * List the user's static Bearer API keys.
 * @returns {Promise<ApiKeyInfo[]>}
 */
export async function fetchApiKeys() {
    const data = await apiRequest('/api/extended/keys', {
        method: 'GET',
        errorPrefix: 'Failed to load API keys',
    });
    return Array.isArray(data?.keys) ? data.keys : [];
}

/**
 * Create a static Bearer API key. The raw `key` is only ever returned here.
 * @param {string} name
 * @param {number | null} [expiresInDays=null]
 * @returns {Promise<CreatedApiKey>}
 */
export async function createApiKey(name, expiresInDays = null) {
    const data = await apiRequest('/api/extended/keys', {
        body: { name, expiresInDays },
        errorPrefix: 'Failed to create API key',
    });
    return {
        id: data.id,
        name: data.name,
        key: data.key,
        createdAt: data.createdAt,
        expiresAt: data.expiresAt ?? null,
    };
}

/**
 * Revoke a static Bearer API key.
 * @param {string} keyId
 * @returns {Promise<void>}
 */
export async function revokeApiKey(keyId) {
    await apiRequest(`/api/extended/keys/${encodeURIComponent(keyId)}`, {
        method: 'DELETE',
        errorPrefix: 'Failed to revoke API key',
    });
}
