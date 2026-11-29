import { computed, ref, watch } from 'vue';
import { fetchAiModels, updateSystemComponent } from '../api/client.js';
import { showToast } from '../composables/useToast.js';
import { getErrorMessage } from '../utils/format.js';

/**
 * @typedef {'ocr' | 'summary' | 'embedding' | 'text'} AiRoleKey
 */

/**
 * @typedef {{
 *   provider: string,
 *   model: string,
 *   maxConcurrency: number,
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
        return { provider: '', model: '', maxConcurrency: 5 };
    }
    const rawConc = Number(roleCfg.max_concurrency);
    return {
        provider: typeof roleCfg.provider === 'string' ? roleCfg.provider : '',
        model: typeof roleCfg.model === 'string' ? roleCfg.model : '',
        maxConcurrency: Number.isInteger(rawConc) && rawConc >= 1 ? rawConc : 5,
    };
}

export default {
    name: 'AiModelConfigCard',
    props: {
        aiStatus: {
            type: Object,
            default: null,
        },
        aiComponent: {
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
                    <span v-if="aiStatus"
                        :class="isAnyRoleActive ? 'text-emerald-700 bg-emerald-50 border-emerald-200' : 'text-stone-600 bg-stone-100 border-stone-200'"
                        class="px-2 py-0.5 text-[10px] font-mono font-semibold rounded-md border">
                        {{ isAnyRoleActive ? 'Active' : 'Standby' }}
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
                    class="px-2.5 py-1 rounded-lg border border-stone-200/90 bg-white hover:bg-stone-50 text-xs font-semibold text-slate-700 shadow-sm transition-colors">
                    {{ editing ? 'Close' : (aiComponent.readOnly ? 'View Config' : 'Configure') }}
                </button>
            </div>

            <!-- 4-Role Status Summary -->
            <div v-if="aiStatus" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2.5 text-xs">
                <div class="bg-white p-2.5 rounded-lg border border-stone-200/80 flex flex-col gap-1 min-w-0">
                    <div class="flex items-center justify-between gap-1">
                        <span class="font-semibold text-slate-700">OCR</span>
                        <span class="w-2 h-2 rounded-full shrink-0" :class="aiStatus.ocrEnabled ? 'bg-emerald-500' : 'bg-stone-300'"></span>
                    </div>
                    <span class="text-[11px] font-mono truncate" :class="aiStatus.ocrEnabled ? 'text-emerald-700' : 'text-stone-500'"
                        :title="aiStatus.ocrEnabled ? (aiStatus.ocrModel || aiStatus.model || 'Enabled') : 'Disabled'">
                        {{ aiStatus.ocrEnabled ? (aiStatus.ocrModel || aiStatus.model || 'Enabled') : 'Disabled' }}
                    </span>
                </div>
                <div class="bg-white p-2.5 rounded-lg border border-stone-200/80 flex flex-col gap-1 min-w-0">
                    <div class="flex items-center justify-between gap-1">
                        <span class="font-semibold text-slate-700">Summaries</span>
                        <span class="w-2 h-2 rounded-full shrink-0" :class="aiStatus.summaryEnabled ? 'bg-emerald-500' : 'bg-stone-300'"></span>
                    </div>
                    <span class="text-[11px] font-mono truncate" :class="aiStatus.summaryEnabled ? 'text-emerald-700' : 'text-stone-500'"
                        :title="aiStatus.summaryEnabled ? (aiStatus.summaryModel || 'Enabled') : 'Disabled'">
                        {{ aiStatus.summaryEnabled ? (aiStatus.summaryModel || 'Enabled') : 'Disabled' }}
                    </span>
                </div>
                <div class="bg-white p-2.5 rounded-lg border border-stone-200/80 flex flex-col gap-1 min-w-0">
                    <div class="flex items-center justify-between gap-1">
                        <span class="font-semibold text-slate-700">Vector Search</span>
                        <span class="w-2 h-2 rounded-full shrink-0" :class="aiStatus.vectorSearchEnabled ? 'bg-emerald-500' : 'bg-stone-300'"></span>
                    </div>
                    <span class="text-[11px] font-mono truncate" :class="aiStatus.vectorSearchEnabled ? 'text-emerald-700' : 'text-stone-500'"
                        :title="aiStatus.vectorSearchEnabled ? (aiStatus.embeddingModel || 'Enabled') : 'Disabled'">
                        {{ aiStatus.vectorSearchEnabled ? (aiStatus.embeddingModel || 'Enabled') : 'Disabled' }}
                    </span>
                </div>
                <div class="bg-white p-2.5 rounded-lg border border-stone-200/80 flex flex-col gap-1 min-w-0">
                    <div class="flex items-center justify-between gap-1">
                        <span class="font-semibold text-slate-700">Text / Wiki</span>
                        <span class="w-2 h-2 rounded-full shrink-0" :class="aiStatus.textEnabled ? 'bg-emerald-500' : 'bg-stone-300'"></span>
                    </div>
                    <span class="text-[11px] font-mono truncate" :class="aiStatus.textEnabled ? 'text-emerald-700' : 'text-stone-500'"
                        :title="textStatusLabel">
                        {{ textStatusLabel }}
                    </span>
                </div>
            </div>
            <div v-else class="animate-pulse bg-stone-200 h-14 rounded-lg"></div>

            <!-- Admin Inline Role Editor -->
            <div v-if="editing && aiComponent" class="pt-3 border-t border-stone-200/90 space-y-3">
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
                        <button @click="loadModels" :disabled="loadingModels" type="button"
                            class="px-2.5 py-1 rounded-lg border border-stone-200 bg-white hover:bg-stone-50 disabled:opacity-50 text-[11px] font-semibold text-slate-700 transition-colors">
                            {{ loadingModels ? 'Refreshing…' : 'Refresh Models' }}
                        </button>
                    </div>

                    <div v-if="!loadingModels && providerErrors.length > 0"
                        class="px-3 py-2 rounded-lg bg-amber-50/90 border border-amber-200 text-xs text-amber-900 space-y-1">
                        <div class="font-semibold">Some providers could not list models (manual model entry still works):</div>
                        <ul class="list-disc list-inside font-mono text-[11px] space-y-0.5">
                            <li v-for="p in providerErrors" :key="p.name">{{ p.name }}: {{ p.error }}</li>
                        </ul>
                    </div>

                    <div v-if="!loadingModels && discoveredProviders.length === 0"
                        class="px-3 py-2.5 rounded-lg bg-stone-100 border border-stone-200 text-xs text-stone-700">
                        No AI providers are currently configured. Add provider credentials or endpoints in <span class="font-mono">config.yaml</span>
                        (e.g. <span class="font-mono">ai.providers</span>) or <span class="font-mono">SUPERNOTE_GEMINI_API_KEY</span>, then restart to assign models here.
                    </div>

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
                                        max="32"
                                        class="w-full px-2.5 py-1.5 rounded-lg border border-stone-200 bg-white disabled:bg-stone-50 disabled:text-stone-400 text-xs font-mono text-slate-900 tabular-nums focus:outline-none focus:ring-2 focus:ring-slate-900/15" />
                                </label>
                            </div>
                        </div>
                    </div>

                    <div v-if="embeddingChanged"
                        class="px-3 py-2 rounded-lg bg-amber-50 border border-amber-200 text-xs text-amber-900">
                        Changing the embedding model does not automatically re-index existing notebooks. Reprocess notebooks if vector dimensions or embedding spaces differ.
                    </div>

                    <div v-if="saveError"
                        class="px-3 py-2 rounded-lg bg-rose-50 border border-rose-200 text-xs text-rose-800">
                        {{ saveError }}
                    </div>

                    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pt-1">
                        <p class="text-[11px] text-stone-500">
                            Providers and API keys are managed in <span class="font-mono">config.yaml</span> or environment variables.
                        </p>
                        <div class="flex items-center gap-2 shrink-0">
                            <button @click="cancelEditor" :disabled="saving" type="button"
                                class="px-3 py-1.5 rounded-lg border border-stone-200 bg-white hover:bg-stone-50 disabled:opacity-50 text-xs font-semibold text-slate-700 transition-colors">
                                Cancel
                            </button>
                            <button type="submit" :disabled="saving"
                                class="px-3.5 py-1.5 rounded-lg bg-slate-900 hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold shadow-sm transition-colors">
                                {{ saving ? 'Saving…' : 'Save Changes' }}
                            </button>
                        </div>
                    </div>
                </form>
            </div>
        </div>
    `,
    /**
     * @param {{ aiStatus: AiStatus | null, aiComponent: SystemComponentStatus | null }} props
     * @param {{ emit: (event: string, ...args: any[]) => void }} ctx
     */
    setup(props, { emit }) {
        const editing = ref(false);
        const loadingModels = ref(false);
        const saving = ref(false);
        /** @type {import('vue').Ref<string | null>} */
        const saveError = ref(null);
        /** @type {import('vue').Ref<AiProviderModels[]>} */
        const discoveredProviders = ref([]);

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
            () => {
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

        const embeddingChanged = computed(() => {
            const saved = buildRoleDraft(props.aiComponent?.config?.embedding);
            const cur = drafts.value.embedding;
            if (!saved.provider && !cur.provider) return false;
            return saved.provider !== cur.provider || saved.model !== cur.model;
        });

        const loadModels = async () => {
            loadingModels.value = true;
            try {
                discoveredProviders.value = await fetchAiModels();
            } finally {
                loadingModels.value = false;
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

        const cancelEditor = () => {
            syncDraftsFromComponent();
            editing.value = false;
        };

        /**
         * @param {AiRoleKey} roleKey
         */
        const clearRole = (roleKey) => {
            drafts.value[roleKey] = { provider: '', model: '', maxConcurrency: 5 };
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
            return match ? match.models : [];
        };

        /**
         * @param {AiRoleKey} roleKey
         */
        const onProviderChange = (roleKey) => {
            if (!drafts.value[roleKey].provider) {
                drafts.value[roleKey] = { provider: '', model: '', maxConcurrency: 5 };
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
                payload[role.key] = {
                    provider: d.provider,
                    model,
                    max_concurrency: conc,
                };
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
            saving,
            saveError,
            discoveredProviders,
            drafts,
            isAnyRoleActive,
            textStatusLabel,
            sourceLabel,
            sourceBadgeClass,
            providerErrors,
            embeddingChanged,
            loadModels,
            toggleEditor,
            cancelEditor,
            clearRole,
            providerOptionsFor,
            modelOptionsFor,
            onProviderChange,
            handleSave,
        };
    },
};
