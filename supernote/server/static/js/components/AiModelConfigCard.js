import { computed, ref, watch } from 'vue';
import { fetchAiModels, updateSystemComponent } from '../api/client.js';
import { showToast } from '../composables/useToast.js';
import { getErrorMessage } from '../utils/format.js';
import AiProvidersConfigSection from './AiProvidersConfigSection.js';

/**
 * @typedef {'ocr' | 'summary' | 'embedding' | 'text'} AiRoleKey
 */

/**
 * @typedef {{
 *   provider: string,
 *   model: string,
 *   maxConcurrency: number,
 *   promptOverride: string | null,
 * }} AiRoleDraft
 */

/** @type {Array<{ key: AiRoleKey, label: string, description: string, emptyOption: string }>} */
const AI_ROLES = [
    {
        key: 'ocr',
        label: 'OCR',
        description: 'Handwritten page, title, and Digest annotation transcription',
        emptyOption: 'Disabled',
    },
    {
        key: 'summary',
        label: 'Summaries',
        description: 'Notebook summary generation',
        emptyOption: 'Disabled',
    },
    {
        key: 'embedding',
        label: 'Vector Search',
        description: 'Semantic search embeddings',
        emptyOption: 'Disabled',
    },
    {
        key: 'text',
        label: 'Text / Wiki',
        description: 'Structured JSON synthesis and wiki compilation',
        emptyOption: 'Inherit Summary',
    },
];

/** @type {Record<AiRoleKey, string>} */
const GEMINI_ROLE_DEFAULTS = {
    ocr: 'gemini-3.5-flash-lite',
    summary: 'gemini-3.5-flash-lite',
    embedding: 'gemini-embedding-2',
    text: 'gemini-3.5-flash-lite',
};

/** @type {Record<string, string>} */
const SOURCE_LABELS = {
    env: 'ENV',
    yaml: 'YAML',
    database: 'DATABASE',
    default: 'DEFAULT',
};

/**
 * @param {any} roleCfg
 * @returns {AiRoleDraft}
 */
function buildRoleDraft(roleCfg) {
    if (!roleCfg || typeof roleCfg !== 'object') {
        return { provider: '', model: '', maxConcurrency: 5, promptOverride: null };
    }
    const rawConc = Number(roleCfg.max_concurrency);
    return {
        provider: typeof roleCfg.provider === 'string' ? roleCfg.provider : '',
        model: typeof roleCfg.model === 'string' ? roleCfg.model : '',
        maxConcurrency: Number.isInteger(rawConc) && rawConc >= 1 ? rawConc : 5,
        promptOverride:
            typeof roleCfg.prompt_override === 'string' && roleCfg.prompt_override
                ? roleCfg.prompt_override
                : null,
    };
}

export default {
    name: 'AiModelConfigCard',
    components: { AiProvidersConfigSection },
    props: {
        aiStatus: {
            type: Object,
            default: null,
        },
        aiComponent: {
            type: Object,
            default: null,
        },
        geminiComponent: {
            type: Object,
            default: null,
        },
        openaiComponent: {
            type: Object,
            default: null,
        },
    },
    emits: ['updated'],
    template: `
        <div class="bg-stone-50/80 border border-stone-200/80 p-4 rounded-xl flex flex-col justify-between gap-3">
            <div class="flex items-center justify-between gap-2 flex-wrap">
                <div class="flex items-center gap-2 flex-wrap">
                    <span class="text-xs font-bold uppercase tracking-wider text-stone-500">AI Processing Pipeline</span>
                    <span v-if="pipelineStatusBadge"
                        :class="pipelineStatusBadge.badgeClass"
                        :title="pipelineStatusBadge.title"
                        class="px-2 py-0.5 text-[10px] font-mono font-semibold rounded-md border">
                        {{ pipelineStatusBadge.label }}
                    </span>
                    <span v-if="aiComponent && aiComponent.source !== 'default'"
                        :class="sourceBadgeClass"
                        class="px-1.5 py-0.5 text-[10px] font-mono font-semibold rounded border">
                        {{ sourceLabel }}
                    </span>
                </div>
                <button v-if="aiComponent"
                    @click="toggleEditor"
                    type="button"
                    :aria-expanded="String(editing)"
                    class="px-2.5 py-1 rounded-lg border border-stone-200/90 bg-white hover:bg-stone-50 text-xs font-semibold text-slate-700 shadow-sm transition-colors">
                    {{ editing ? 'Hide' : (canEditAny ? 'Configure' : 'Details') }}
                </button>
            </div>

            <!-- 4-Role Status Summary (hidden while inline role editor is open to avoid duplication) -->
            <div v-if="aiStatus && (!editing || aiComponent?.readOnly)" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2.5 text-xs">
                <div v-for="card in statusCards" :key="card.key"
                    class="bg-white p-2.5 rounded-lg border border-stone-200/80 flex flex-col gap-1 min-w-0">
                    <div class="flex items-center justify-between gap-1">
                        <span class="font-semibold text-slate-700">{{ card.label }}</span>
                        <span class="w-2 h-2 rounded-full shrink-0" :class="card.enabled ? 'bg-emerald-500' : 'bg-stone-300'"></span>
                    </div>
                    <span class="text-[11px] font-mono truncate" :class="card.enabled ? 'text-emerald-700' : 'text-stone-500'"
                        :title="card.value">
                        {{ card.value }}
                    </span>
                </div>
            </div>
            <div v-else-if="!aiStatus" class="animate-pulse bg-stone-200 h-14 rounded-lg"></div>

            <!-- Admin Inline Providers & Role Editor -->
            <div v-if="editing && aiComponent" class="pt-3 border-t border-stone-200/90 space-y-4">
                <AiProvidersConfigSection
                    v-if="geminiComponent || openaiComponent"
                    :gemini-component="geminiComponent"
                    :openai-component="openaiComponent"
                    @updated="handleProviderUpdated"
                />

                <div :class="(geminiComponent || openaiComponent) ? 'pt-3 border-t border-stone-200/80 space-y-3' : 'space-y-3'">
                    <div v-if="geminiComponent || openaiComponent">
                        <h4 class="text-xs font-bold uppercase tracking-wider text-stone-500">Pipeline Roles</h4>
                    </div>

                    <div v-if="aiComponent.readOnly"
                        class="px-3 py-2.5 rounded-lg bg-amber-50 border border-amber-200 text-xs text-amber-900">
                        AI role assignments are managed by <span class="font-mono font-semibold">{{ sourceLabel }}</span> configuration and are read-only here.
                        Remove <span class="font-mono">ai</span> role settings from <span class="font-mono">config.yaml</span> or environment variables to edit roles at runtime.
                    </div>

                    <form v-else @submit.prevent="handleSave" class="space-y-3">
                    <div class="flex items-center justify-between gap-2 flex-wrap">
                        <p class="text-xs text-stone-600">
                            Assign a configured provider and model to each role. Changes apply immediately without restarting.
                        </p>
                        <button v-if="showRoleInputs" @click="loadModels" :disabled="loadingModels" type="button"
                            class="px-2.5 py-1 rounded-lg border border-stone-200 bg-white hover:bg-stone-50 disabled:opacity-50 text-[11px] font-semibold text-slate-700 transition-colors">
                            {{ loadingModels ? 'Refreshing…' : 'Refresh Models' }}
                        </button>
                    </div>

                    <div v-if="loadModelsError" role="alert"
                        class="px-3 py-2 rounded-lg bg-rose-50 border border-rose-200 text-xs text-rose-800 break-words">
                        Could not discover available models: {{ loadModelsError }}. You can still enter model IDs manually.
                    </div>

                    <div v-if="!loadingModels && providerErrors.length > 0"
                        class="px-3 py-2 rounded-lg bg-amber-50/90 border border-amber-200 text-xs text-amber-900 space-y-1">
                        <div class="font-semibold">Some providers could not list models (manual model entry still works):</div>
                        <ul class="list-disc list-inside font-mono text-[11px] space-y-0.5">
                            <li v-for="p in providerErrors" :key="p.name" class="break-words">{{ p.name }}: {{ p.error }}</li>
                        </ul>
                    </div>

                    <div v-if="!loadingModels && !loadModelsError && discoveredProviders.length === 0"
                        class="px-3 py-2.5 rounded-lg bg-stone-100 border border-stone-200 text-xs text-stone-600">
                        Add a provider above to assign models to OCR, Summaries, Vector Search, and Text / Wiki.
                    </div>

                    <template v-if="showRoleInputs">
                        <div class="space-y-2.5">
                            <div v-for="role in roles" :key="role.key"
                                class="bg-white border border-stone-200/90 rounded-lg p-3 space-y-2">
                                <div class="flex items-center justify-between gap-2">
                                    <div class="min-w-0">
                                        <div class="text-xs font-bold text-slate-900">{{ role.label }}</div>
                                        <div class="text-[11px] text-stone-500">{{ role.description }}</div>
                                    </div>
                                    <button v-if="drafts[role.key].provider || drafts[role.key].model"
                                        @click="clearRole(role.key)"
                                        type="button"
                                        class="shrink-0 px-2 py-0.5 rounded border border-stone-200 bg-stone-50 hover:bg-stone-100 text-[11px] font-medium text-stone-600 transition-colors">
                                        Clear
                                    </button>
                                </div>
                                <div class="grid grid-cols-1 sm:grid-cols-12 gap-2">
                                    <label class="sm:col-span-4 flex flex-col gap-1 text-[11px] font-medium text-stone-600">
                                        Provider
                                        <select v-model="drafts[role.key].provider"
                                            @change="onProviderChange(role.key)"
                                            class="w-full px-2.5 py-1.5 rounded-lg border border-stone-200 bg-white text-xs text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/15">
                                            <option value="">{{ role.emptyOption }}</option>
                                            <option v-for="opt in providerOptionsFor(role.key)" :key="opt.name" :value="opt.name">
                                                {{ opt.label }}
                                            </option>
                                        </select>
                                    </label>
                                    <label class="sm:col-span-6 flex flex-col gap-1 text-[11px] font-medium text-stone-600">
                                        Model
                                        <input v-model.trim="drafts[role.key].model"
                                            :list="'ai-models-' + role.key"
                                            :disabled="!drafts[role.key].provider"
                                            :placeholder="drafts[role.key].provider ? 'Select or type a model ID' : role.emptyOption"
                                            type="text"
                                            class="w-full px-2.5 py-1.5 rounded-lg border border-stone-200 bg-white disabled:bg-stone-50 disabled:text-stone-400 text-xs font-mono text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/15" />
                                        <datalist :id="'ai-models-' + role.key">
                                            <option v-for="m in modelOptionsFor(role.key)" :key="m" :value="m"></option>
                                        </datalist>
                                    </label>
                                    <label class="sm:col-span-2 flex flex-col gap-1 text-[11px] font-medium text-stone-600">
                                        Concurrency
                                        <input v-model.number="drafts[role.key].maxConcurrency"
                                            :disabled="!drafts[role.key].provider"
                                            type="number"
                                            min="1"
                                            class="w-full px-2.5 py-1.5 rounded-lg border border-stone-200 bg-white disabled:bg-stone-50 disabled:text-stone-400 text-xs font-mono text-slate-900 tabular-nums focus:outline-none focus:ring-2 focus:ring-slate-900/15" />
                                    </label>
                                </div>
                            </div>
                        </div>

                        <div v-if="embeddingChanged"
                            class="px-3 py-2 rounded-lg bg-amber-50 border border-amber-200 text-xs text-amber-900">
                            Changing the embedding model does not automatically re-index existing notebooks. Reprocess notebooks if vector dimensions or embedding spaces differ.
                        </div>

                        <div v-if="saveError" role="alert"
                            class="px-3 py-2 rounded-lg bg-rose-50 border border-rose-200 text-xs text-rose-800 break-words">
                            {{ saveError }}
                        </div>

                        <div class="flex items-center justify-end gap-2 pt-1">
                            <button @click="cancelEditor" :disabled="saving" type="button"
                                class="px-3 py-1.5 rounded-lg border border-stone-200 bg-white hover:bg-stone-50 disabled:opacity-50 text-xs font-semibold text-slate-700 transition-colors">
                                Cancel
                            </button>
                            <button type="submit" :disabled="saving"
                                class="px-3.5 py-1.5 rounded-lg bg-slate-900 hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold shadow-sm transition-colors">
                                {{ saving ? 'Saving…' : 'Save Roles' }}
                            </button>
                        </div>
                    </template>
                </form>
                </div>
            </div>
        </div>
    `,
    /**
     * @param {{
     *   aiStatus: AiStatus | null,
     *   aiComponent: SystemComponentStatus | null,
     *   geminiComponent?: SystemComponentStatus | null,
     *   openaiComponent?: SystemComponentStatus | null,
     * }} props
     * @param {{ emit: (event: string, ...args: any[]) => void }} ctx
     */
    setup(props, { emit }) {
        const editing = ref(false);
        const loadingModels = ref(false);
        /** @type {import('vue').Ref<string | null>} */
        const loadModelsError = ref(null);
        const saving = ref(false);
        /** @type {import('vue').Ref<string | null>} */
        const saveError = ref(null);
        /** @type {import('vue').Ref<AiProviderModels[]>} */
        const discoveredProviders = ref([]);
        let modelsLoadSeq = 0;

        /** @type {import('vue').Ref<Record<AiRoleKey, AiRoleDraft>>} */
        const drafts = ref({
            ocr: buildRoleDraft(null),
            summary: buildRoleDraft(null),
            embedding: buildRoleDraft(null),
            text: buildRoleDraft(null),
        });

        const syncDraftsFromComponent = () => {
            const cfg = props.aiComponent?.config || {};
            drafts.value = {
                ocr: buildRoleDraft(cfg.ocr),
                summary: buildRoleDraft(cfg.summary),
                embedding: buildRoleDraft(cfg.embedding),
                text: buildRoleDraft(cfg.text),
            };
            saveError.value = null;
        };

        watch(
            () => props.aiComponent,
            (nextComp) => {
                if (!nextComp) {
                    editing.value = false;
                }
                if (!editing.value) {
                    syncDraftsFromComponent();
                }
            },
            { immediate: true },
        );

        const isAnyRoleActive = computed(() => {
            const s = props.aiStatus;
            if (!s) return false;
            return Boolean(
                s.ocrEnabled || s.summaryEnabled || s.vectorSearchEnabled || s.textEnabled,
            );
        });

        const pipelineStatusBadge = computed(() => {
            const s = props.aiStatus;
            if (!s) return null;
            const roleStates = [
                { label: 'OCR', active: Boolean(s.ocrEnabled) },
                { label: 'Summaries', active: Boolean(s.summaryEnabled) },
                { label: 'Vector Search', active: Boolean(s.vectorSearchEnabled) },
                { label: 'Text / Wiki', active: Boolean(s.textEnabled) },
            ];
            const activeCount = roleStates.filter((r) => r.active).length;
            const missing = roleStates.filter((r) => !r.active).map((r) => r.label);
            if (activeCount === 0) {
                return {
                    label: 'Not configured',
                    title: 'No AI pipeline roles are configured yet',
                    badgeClass: 'text-stone-600 bg-stone-100 border-stone-200',
                };
            }
            if (activeCount < roleStates.length) {
                return {
                    label: `Partial (${activeCount}/${roleStates.length})`,
                    title: `Not configured: ${missing.join(', ')}`,
                    badgeClass: 'text-amber-800 bg-amber-50 border-amber-200',
                };
            }
            return {
                label: 'Configured',
                title: 'All AI pipeline roles are configured',
                badgeClass: 'text-emerald-700 bg-emerald-50 border-emerald-200',
            };
        });

        const textStatusLabel = computed(() => {
            const s = props.aiStatus;
            if (!s?.textEnabled) return 'Disabled';
            const explicitText = props.aiComponent?.config?.text;
            const model = s.textModel || 'Enabled';
            if (
                props.aiComponent &&
                !explicitText &&
                s.summaryEnabled &&
                s.textModel === s.summaryModel
            ) {
                return `${model} (Summary)`;
            }
            return model;
        });

        const statusCards = computed(() => {
            const s = props.aiStatus;
            if (!s) return [];
            return [
                {
                    key: 'ocr',
                    label: 'OCR',
                    enabled: s.ocrEnabled,
                    value: s.ocrEnabled ? s.ocrModel || s.model || 'Enabled' : 'Disabled',
                },
                {
                    key: 'summary',
                    label: 'Summaries',
                    enabled: s.summaryEnabled,
                    value: s.summaryEnabled ? s.summaryModel || 'Enabled' : 'Disabled',
                },
                {
                    key: 'embedding',
                    label: 'Vector Search',
                    enabled: s.vectorSearchEnabled,
                    value: s.vectorSearchEnabled ? s.embeddingModel || 'Enabled' : 'Disabled',
                },
                {
                    key: 'text',
                    label: 'Text / Wiki',
                    enabled: s.textEnabled,
                    value: textStatusLabel.value,
                },
            ];
        });

        const canEditAny = computed(() =>
            Boolean(
                (props.aiComponent && !props.aiComponent.readOnly) ||
                    (props.geminiComponent && !props.geminiComponent.readOnly) ||
                    (props.openaiComponent && !props.openaiComponent.readOnly),
            ),
        );

        const sourceLabel = computed(() => {
            const src = props.aiComponent?.source || 'default';
            return SOURCE_LABELS[src] || String(src);
        });

        const sourceBadgeClass = computed(() => {
            const src = props.aiComponent?.source || 'default';
            if (src === 'env' || src === 'yaml') {
                return 'bg-amber-50 text-amber-800 border-amber-200';
            }
            if (src === 'database') {
                return 'bg-emerald-50 text-emerald-700 border-emerald-200';
            }
            return 'bg-stone-100 text-stone-600 border-stone-200';
        });

        const providerErrors = computed(() =>
            discoveredProviders.value.filter((p) => Boolean(p.error)),
        );

        const showRoleInputs = computed(() => {
            if (discoveredProviders.value.length > 0 || loadModelsError.value) return true;
            return AI_ROLES.some((r) => Boolean(drafts.value[r.key].provider));
        });

        const embeddingChanged = computed(() => {
            const saved = buildRoleDraft(props.aiComponent?.config?.embedding);
            const cur = drafts.value.embedding;
            if (!saved.provider) return false;
            return saved.provider !== cur.provider || saved.model !== cur.model;
        });

        const loadModels = async () => {
            const seq = ++modelsLoadSeq;
            loadingModels.value = true;
            loadModelsError.value = null;
            try {
                const providers = await fetchAiModels();
                if (seq === modelsLoadSeq) {
                    discoveredProviders.value = providers;
                }
            } catch (e) {
                if (seq === modelsLoadSeq) {
                    loadModelsError.value = getErrorMessage(e);
                }
            } finally {
                if (seq === modelsLoadSeq) {
                    loadingModels.value = false;
                }
            }
        };

        const toggleEditor = async () => {
            editing.value = !editing.value;
            if (editing.value) {
                syncDraftsFromComponent();
                if (!props.aiComponent?.readOnly) {
                    await loadModels();
                }
            }
        };

        /**
         * Return the recommended default model ID for `providerName` and `roleKey`, if any.
         * @param {string} providerName
         * @param {AiRoleKey} roleKey
         * @returns {string}
         */
        const defaultModelForProvider = (providerName, roleKey) => {
            const match = discoveredProviders.value.find((p) => p.name === providerName);
            const providerType = match?.providerType || (providerName === 'gemini' ? 'gemini' : '');
            return providerType === 'gemini' ? GEMINI_ROLE_DEFAULTS[roleKey] : '';
        };

        /**
         * Forward provider component updates to `SystemPanel` and immediately refresh discovered models.
         * When Google Gemini is newly connected and no roles are configured yet, pre-fill recommended defaults.
         * @param {SystemComponentStatus} updated
         */
        const handleProviderUpdated = async (updated) => {
            emit('updated', updated);
            if (editing.value && !props.aiComponent?.readOnly) {
                await loadModels();
                const noRolesConfigured = !AI_ROLES.some((r) =>
                    Boolean(drafts.value[r.key].provider),
                );
                if (updated.domain === 'gemini' && updated.enabled && noRolesConfigured) {
                    const rawProviders = updated.config?.providers;
                    const providerName =
                        rawProviders &&
                        typeof rawProviders === 'object' &&
                        !Array.isArray(rawProviders) &&
                        Object.keys(rawProviders).length > 0
                            ? Object.hasOwn(rawProviders, 'gemini')
                                ? 'gemini'
                                : Object.keys(rawProviders).sort()[0]
                            : '';
                    if (providerName) {
                        for (const key of /** @type {AiRoleKey[]} */ ([
                            'ocr',
                            'summary',
                            'embedding',
                        ])) {
                            drafts.value[key] = {
                                ...drafts.value[key],
                                provider: providerName,
                                model: GEMINI_ROLE_DEFAULTS[key],
                            };
                        }
                    }
                }
            }
        };

        const cancelEditor = () => {
            syncDraftsFromComponent();
            editing.value = false;
        };

        /**
         * @param {AiRoleKey} roleKey
         */
        const clearRole = (roleKey) => {
            drafts.value[roleKey] = buildRoleDraft(null);
        };

        /**
         * @param {AiRoleKey} roleKey
         */
        const providerOptionsFor = (roleKey) => {
            const opts = discoveredProviders.value
                .filter((p) => p.capabilities.includes(roleKey))
                .map((p) => ({
                    name: p.name,
                    label: p.name === p.providerType ? p.name : `${p.name} (${p.providerType})`,
                }));
            const currentProvider = drafts.value[roleKey].provider;
            if (currentProvider && !opts.some((o) => o.name === currentProvider)) {
                opts.push({ name: currentProvider, label: `${currentProvider} (configured)` });
            }
            return opts;
        };

        /**
         * @param {AiRoleKey} roleKey
         * @returns {string[]}
         */
        const modelOptionsFor = (roleKey) => {
            const providerName = drafts.value[roleKey].provider;
            if (!providerName) return [];
            const match = discoveredProviders.value.find((p) => p.name === providerName);
            if (!match) return [];
            const isEmbeddingRole = roleKey === 'embedding';
            return [...match.models].sort((a, b) => {
                const aEmbed = a.toLowerCase().includes('embed');
                const bEmbed = b.toLowerCase().includes('embed');
                if (aEmbed === bEmbed) return 0;
                return isEmbeddingRole ? (aEmbed ? -1 : 1) : aEmbed ? 1 : -1;
            });
        };

        /**
         * @param {AiRoleKey} roleKey
         */
        const onProviderChange = (roleKey) => {
            const draft = drafts.value[roleKey];
            if (!draft.provider) {
                clearRole(roleKey);
                return;
            }
            const nextModels = modelOptionsFor(roleKey);
            if (draft.model && !nextModels.includes(draft.model)) {
                draft.model = '';
            }
            if (!draft.model) {
                draft.model = defaultModelForProvider(draft.provider, roleKey);
            }
        };

        const handleSave = async () => {
            if (saving.value || props.aiComponent?.readOnly) return;
            saveError.value = null;

            /** @type {Record<string, any>} */
            const payload = {};
            for (const role of AI_ROLES) {
                const d = drafts.value[role.key];
                if (!d.provider) {
                    payload[role.key] = null;
                    continue;
                }
                const model = d.model.trim();
                if (!model) {
                    saveError.value = `Please enter or select a model ID for ${role.label}.`;
                    return;
                }
                const conc = Number(d.maxConcurrency);
                if (!Number.isInteger(conc) || conc < 1) {
                    saveError.value = `Concurrency for ${role.label} must be a positive integer.`;
                    return;
                }
                /** @type {Record<string, any>} */
                const rolePayload = {
                    provider: d.provider,
                    model,
                    max_concurrency: conc,
                };
                if (d.promptOverride) {
                    rolePayload.prompt_override = d.promptOverride;
                }
                payload[role.key] = rolePayload;
            }

            saving.value = true;
            try {
                const updated = await updateSystemComponent('ai', payload);
                editing.value = false;
                showToast('AI model configuration updated', 'success');
                emit('updated', updated);
            } catch (e) {
                saveError.value = getErrorMessage(e);
            } finally {
                saving.value = false;
            }
        };

        return {
            roles: AI_ROLES,
            editing,
            loadingModels,
            loadModelsError,
            saving,
            saveError,
            discoveredProviders,
            drafts,
            isAnyRoleActive,
            pipelineStatusBadge,
            statusCards,
            textStatusLabel,
            canEditAny,
            sourceLabel,
            sourceBadgeClass,
            providerErrors,
            showRoleInputs,
            embeddingChanged,
            loadModels,
            toggleEditor,
            handleProviderUpdated,
            cancelEditor,
            clearRole,
            providerOptionsFor,
            modelOptionsFor,
            onProviderChange,
            handleSave,
        };
    },
};
