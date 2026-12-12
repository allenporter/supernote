/**
 * System status, AI configuration/model discovery, background queue,
 * storage capacity, and admin server component management client.
 */

import { ApiError, apiRequest } from './http.js';

/** @type {AiStatus} */
const DEFAULT_AI_STATUS = {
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
};

/**
 * Fetch server AI processing configuration status.
 * @returns {Promise<AiStatus>}
 */
export async function fetchAiStatus() {
    const data = await apiRequest('/api/extended/ai/status', {
        method: 'GET',
        requireAuth: false,
        fallbackValue: null,
    });
    if (!data) return { ...DEFAULT_AI_STATUS };
    return {
        hasApiKey: Boolean(data.hasApiKey),
        ocrEnabled: Boolean(data.ocrEnabled),
        ocrModel: data.ocrModel ?? null,
        summaryEnabled: Boolean(data.summaryEnabled),
        summaryModel: data.summaryModel ?? null,
        vectorSearchEnabled: Boolean(data.vectorSearchEnabled),
        embeddingModel: data.embeddingModel ?? null,
        textEnabled: Boolean(data.textEnabled),
        textModel: data.textModel ?? null,
        model: data.model ?? null,
    };
}

/**
 * Discover available models across configured AI providers (admin-only).
 * Returns `[]` for non-admin sessions (`403`); rethrows other HTTP or network errors.
 * @returns {Promise<AiProviderModels[]>}
 */
export async function fetchAiModels() {
    try {
        const data = await apiRequest('/api/extended/ai/models', {
            method: 'GET',
            errorPrefix: 'Failed to discover AI models',
        });
        if (!Array.isArray(data?.providers)) return [];
        return data.providers.map((/** @type {any} */ p) => {
            /** @type {Record<string, string>} */
            const defaultModels = {};
            if (
                p?.defaultModels &&
                typeof p.defaultModels === 'object' &&
                !Array.isArray(p.defaultModels)
            ) {
                for (const [role, model] of Object.entries(p.defaultModels)) {
                    if (role === '__proto__' || role === 'constructor' || role === 'prototype') {
                        continue;
                    }
                    const trimmed = typeof model === 'string' ? model.trim() : '';
                    if (trimmed) {
                        defaultModels[role] = trimmed;
                    }
                }
            }
            return {
                name: String(p?.name || ''),
                providerType: String(p?.providerType || ''),
                capabilities: Array.isArray(p?.capabilities) ? p.capabilities.map(String) : [],
                models: Array.isArray(p?.models) ? p.models.map(String) : [],
                defaultModels,
                error: typeof p?.error === 'string' && p.error ? p.error : null,
            };
        });
    } catch (e) {
        if (e instanceof ApiError && e.status === 403) {
            return [];
        }
        throw e;
    }
}

/**
 * Fetch recent background system tasks (Extended API).
 * @returns {Promise<SystemTaskItem[]>}
 */
export async function fetchSystemTasks() {
    const data = await apiRequest('/api/extended/system/tasks', {
        method: 'GET',
        errorPrefix: 'Failed to fetch system tasks',
    });
    return Array.isArray(data?.tasks) ? data.tasks : [];
}

/**
 * Fetch system tasks alongside live queue state (`paused`, `queueSize`, `processingFileIds`).
 * @returns {Promise<SystemQueueOverview>}
 */
export async function fetchSystemQueueOverview() {
    const data = await apiRequest('/api/extended/system/tasks', {
        method: 'GET',
        errorPrefix: 'Failed to fetch system tasks',
    });
    return {
        tasks: Array.isArray(data?.tasks) ? data.tasks : [],
        paused: Boolean(data?.paused),
        queueSize: typeof data?.queueSize === 'number' ? data.queueSize : 0,
        processingFileIds: Array.isArray(data?.processingFileIds)
            ? data.processingFileIds.map(String)
            : [],
    };
}

/**
 * Retry failed processing tasks for a specific notebook (`fileId`) or all failed notebooks (`null`).
 * @param {string | number | null} [fileId=null]
 * @returns {Promise<string[]>}
 */
export async function retryFailedSystemTasks(fileId = null) {
    const body = fileId !== null && fileId !== undefined ? { fileId: String(fileId) } : {};
    const data = await apiRequest('/api/extended/system/tasks/retry', {
        body,
        errorPrefix: 'Failed to retry tasks',
    });
    return Array.isArray(data?.retriedFileIds) ? data.retriedFileIds.map(String) : [];
}

/**
 * Fetch storage capacity/quota.
 * @returns {Promise<CapacityInfo>}
 */
export function fetchCapacity() {
    return apiRequest('/api/file/capacity/query', {
        body: {},
        errorPrefix: 'Failed to fetch capacity',
    });
}

/**
 * @param {Record<string, any>} raw
 * @returns {SystemComponentStatus}
 */
function mapSystemComponentStatus(raw) {
    return {
        domain: String(raw?.domain || ''),
        enabled: Boolean(raw?.enabled),
        running: Boolean(raw?.running),
        source: raw?.source || 'default',
        readOnly: Boolean(raw?.readOnly),
        runtimeConfigurable: Boolean(raw?.runtimeConfigurable),
        restartRequired: Boolean(raw?.restartRequired),
        config: raw?.config && typeof raw.config === 'object' ? raw.config : {},
    };
}

/**
 * Fetch the domains of built-in server components currently running.
 * Returns `null` when the server cannot report them (older server, error
 * response, expired session, or network failure) so callers treat every
 * feature as available.
 * @returns {Promise<string[] | null>}
 */
export async function fetchServerFeatures() {
    try {
        const data = await apiRequest('/api/extended/system/features', {
            method: 'GET',
            fallbackValue: null,
        });
        return Array.isArray(data?.runningComponents) ? data.runningComponents.map(String) : null;
    } catch {
        return null;
    }
}

/**
 * Fetch built-in component configuration statuses (Admin only; returns `[]` for non-admins on 403).
 * @returns {Promise<SystemComponentStatus[]>}
 */
export async function fetchSystemComponents() {
    try {
        const data = await apiRequest('/api/extended/system/components', {
            method: 'GET',
            errorPrefix: 'Failed to load server components',
        });
        return Array.isArray(data?.components) ? data.components.map(mapSystemComponentStatus) : [];
    } catch (e) {
        if (e instanceof ApiError && e.status === 403) {
            return [];
        }
        throw e;
    }
}

/**
 * Update and persist configuration for a built-in server component (Admin only).
 * @param {string} domain
 * @param {Record<string, unknown>} config
 * @returns {Promise<SystemComponentStatus>}
 */
export async function updateSystemComponent(domain, config) {
    const data = await apiRequest(`/api/extended/system/components/${encodeURIComponent(domain)}`, {
        method: 'PUT',
        body: { config },
        errorPrefix: `Failed to update component '${domain}'`,
    });
    return mapSystemComponentStatus(data?.component || {});
}
