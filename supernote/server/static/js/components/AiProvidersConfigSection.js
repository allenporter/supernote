import { computed, ref } from 'vue';
import { updateSystemComponent } from '../api/client.js';
import { showToast } from '../composables/useToast.js';
import { getErrorMessage } from '../utils/format.js';

/**
 * @typedef {{
 *   key: string,
 *   domain: 'gemini' | 'openai',
 *   name: string,
 *   typeLabel: string,
 *   baseUrl: string,
 *   source: string,
 *   readOnly: boolean,
 *   active: boolean,
 * }} ConfiguredProviderRow
 */

/** @type {Record<string, string>} */
const SOURCE_LABELS = {
    env: 'ENV',
    yaml: 'YAML',
    database: 'DATABASE',
    default: 'DEFAULT',
};

const PROVIDER_NAME_RE = /^[a-zA-Z0-9_-]+$/;
const RESERVED_PROVIDER_NAMES = new Set(['__proto__', 'constructor', 'prototype']);

/**
 * @param {string | undefined} source
 * @returns {string}
 */
function sourceBadgeClass(source) {
    if (source === 'env' || source === 'yaml') {
        return 'bg-amber-50 text-amber-800 border-amber-200';
    }
    if (source === 'database') {
        return 'bg-emerald-50 text-emerald-700 border-emerald-200';
    }
    return 'bg-stone-100 text-stone-600 border-stone-200';
}

/**
 * @param {SystemComponentStatus | null} comp
 * @returns {Record<string, Record<string, any>>}
 */
function readProvidersMap(comp) {
    const raw = comp?.config?.providers;
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {};
    return /** @type {Record<string, Record<string, any>>} */ (raw);
}

/**
 * Clone a providers map into a null-prototype object, optionally omitting one key.
 * @param {Record<string, Record<string, any>>} existing
 * @param {string | null} [omitName]
 * @returns {Record<string, Record<string, any>>}
 */
function cloneProvidersExcept(existing, omitName = null) {
    /** @type {Record<string, Record<string, any>>} */
    const next = Object.create(null);
    for (const [name, cfg] of Object.entries(existing)) {
        if (name !== omitName) {
            next[name] = { ...cfg };
        }
    }
    return next;
}

export default {
    name: 'AiProvidersConfigSection',
    props: {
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
        <div v-if="geminiComponent || openaiComponent" class="space-y-2.5">
            <div class="flex items-center justify-between gap-2 flex-wrap">
                <div>
                    <h4 class="text-xs font-bold uppercase tracking-wider text-stone-500">Providers</h4>
                    <p class="text-xs text-stone-600 mt-0.5">
                        Connected AI providers apply immediately and refresh available models below.
                    </p>
                </div>
                <button v-if="canAddAny && !formMode"
                    @click="openAddForm"
                    :disabled="saving"
                    type="button"
                    class="px-2.5 py-1 rounded-lg border border-stone-200 bg-white hover:bg-stone-50 disabled:opacity-50 text-xs font-semibold text-slate-700 shadow-sm transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-slate-900">
                    + Add Provider
                </button>
            </div>

            <!-- Installed / Configured Providers List -->
            <div v-if="configuredProviders.length > 0" class="space-y-2">
                <div v-for="row in configuredProviders" :key="row.key"
                    class="bg-white border border-stone-200/90 rounded-lg px-3 py-2.5 space-y-2">
                    <div class="flex items-center justify-between gap-2 flex-wrap">
                        <div class="flex items-center gap-2 min-w-0 flex-wrap">
                            <span :class="row.active ? 'bg-emerald-500' : 'bg-stone-300'"
                                aria-hidden="true"
                                :title="row.active ? 'Active' : 'Disabled'"
                                class="w-2 h-2 rounded-full shrink-0"></span>
                            <span class="text-xs font-mono font-bold text-slate-900">{{ row.name }}</span>
                            <span class="text-[11px] text-stone-500">{{ row.typeLabel }}</span>
                            <span v-if="row.source !== 'default'"
                                :class="badgeClass(row.source)"
                                class="px-1.5 py-0.5 text-[10px] font-mono font-semibold rounded border">
                                {{ formatSource(row.source) }}
                            </span>
                        </div>
                        <div v-if="!row.readOnly && !(formMode === 'edit' && editingKey === row.key)"
                            class="flex items-center gap-1.5 shrink-0">
                            <button @click="openEditForm(row)"
                                :disabled="saving"
                                type="button"
                                class="px-2 py-0.5 rounded-md border border-stone-200 bg-white hover:bg-stone-50 disabled:opacity-50 text-[11px] font-medium text-slate-700 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-slate-900">
                                Edit
                            </button>
                            <button @click="removeProvider(row)"
                                :disabled="saving"
                                type="button"
                                class="px-2 py-0.5 rounded-md border border-stone-200 bg-stone-50 hover:bg-stone-100 disabled:opacity-50 text-[11px] font-medium text-stone-600 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-slate-900">
                                Remove
                            </button>
                        </div>
                    </div>

                    <div v-if="row.baseUrl && !(formMode === 'edit' && editingKey === row.key)"
                        class="text-[11px] font-mono text-stone-500 break-all pl-4">
                        {{ row.baseUrl }}
                    </div>

                    <!-- Inline Edit Form for this Provider -->
                    <form v-if="formMode === 'edit' && editingKey === row.key"
                        @submit.prevent="submitForm"
                        class="pt-2 border-t border-stone-100 space-y-2.5">
                        <div class="grid grid-cols-1 sm:grid-cols-12 gap-2">
                            <label class="sm:col-span-6 flex flex-col gap-1 text-[11px] font-medium text-stone-600">
                                API Key
                                <input v-model="draftApiKey"
                                    type="password"
                                    autocomplete="new-password"
                                    :placeholder="draftDomain === 'gemini' ? 'Leave blank to keep saved key' : 'Optional / keep saved'"
                                    class="w-full px-2.5 py-1.5 rounded-lg border border-stone-200 bg-white text-xs font-mono text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/15" />
                            </label>
                            <label class="sm:col-span-6 flex flex-col gap-1 text-[11px] font-medium text-stone-600">
                                {{ draftDomain === 'gemini' ? 'Base URL (optional)' : 'Base URL' }}
                                <input v-model.trim="draftBaseUrl"
                                    type="text"
                                    :placeholder="draftDomain === 'gemini' ? 'Default Google Gemini endpoint' : 'http://localhost:11434/v1'"
                                    class="w-full px-2.5 py-1.5 rounded-lg border border-stone-200 bg-white text-xs font-mono text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/15" />
                            </label>
                        </div>

                        <div v-if="formError" role="alert"
                            class="px-2.5 py-1.5 rounded-lg bg-rose-50 border border-rose-200 text-xs text-rose-800 break-words">
                            {{ formError }}
                        </div>

                        <div class="flex items-center justify-end gap-2">
                            <button @click="closeForm" :disabled="saving" type="button"
                                class="px-2.5 py-1 rounded-lg border border-stone-200 bg-white hover:bg-stone-50 disabled:opacity-50 text-xs font-medium text-slate-700 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-slate-900">
                                Cancel
                            </button>
                            <button type="submit" :disabled="saving"
                                class="px-3 py-1 rounded-lg bg-slate-900 hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold shadow-sm transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-slate-900 focus-visible:ring-offset-1">
                                {{ saving ? 'Saving…' : 'Save Provider' }}
                            </button>
                        </div>
                    </form>
                </div>
            </div>

            <div v-else-if="!formMode"
                class="bg-white border border-stone-200/80 rounded-lg px-3 py-2.5 text-xs text-stone-500">
                No AI providers configured yet. Click <span class="font-semibold text-slate-700">+ Add Provider</span> to connect Google Gemini or an OpenAI-compatible server (Ollama, OpenAI, vLLM).
            </div>

            <!-- Inline Add Provider Form -->
            <form v-if="formMode === 'add'"
                @submit.prevent="submitForm"
                class="bg-white border border-stone-200/90 rounded-lg p-3 space-y-2.5">
                <div class="flex items-center justify-between gap-2">
                    <span class="text-xs font-bold text-slate-900">Add Provider</span>
                </div>

                <div class="grid grid-cols-1 sm:grid-cols-12 gap-2">
                    <label v-if="canAddGemini && canAddOpenai"
                        class="sm:col-span-4 flex flex-col gap-1 text-[11px] font-medium text-stone-600">
                        Provider Type
                        <select v-model="draftDomain"
                            @change="onDomainChange"
                            class="w-full px-2.5 py-1.5 rounded-lg border border-stone-200 bg-white text-xs text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/15">
                            <option value="gemini">Google Gemini</option>
                            <option value="openai">OpenAI-Compatible (Ollama, OpenAI, vLLM)</option>
                        </select>
                    </label>
                    <label v-if="draftDomain === 'openai'"
                        :class="canAddGemini && canAddOpenai ? 'sm:col-span-4' : 'sm:col-span-4'"
                        class="flex flex-col gap-1 text-[11px] font-medium text-stone-600">
                        Name
                        <input v-model.trim="draftName"
                            type="text"
                            placeholder="ollama"
                            class="w-full px-2.5 py-1.5 rounded-lg border border-stone-200 bg-white text-xs font-mono text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/15" />
                    </label>
                    <label v-if="draftDomain === 'gemini'"
                        :class="canAddGemini && canAddOpenai ? 'sm:col-span-4' : 'sm:col-span-6'"
                        class="flex flex-col gap-1 text-[11px] font-medium text-stone-600">
                        API Key
                        <input v-model="draftApiKey"
                            type="password"
                            autocomplete="new-password"
                            placeholder="AIzaSy..."
                            class="w-full px-2.5 py-1.5 rounded-lg border border-stone-200 bg-white text-xs font-mono text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/15" />
                    </label>
                    <label v-if="draftDomain === 'gemini'"
                        :class="canAddGemini && canAddOpenai ? 'sm:col-span-4' : 'sm:col-span-6'"
                        class="flex flex-col gap-1 text-[11px] font-medium text-stone-600">
                        Base URL (optional)
                        <input v-model.trim="draftBaseUrl"
                            type="text"
                            placeholder="Default Google Gemini endpoint"
                            class="w-full px-2.5 py-1.5 rounded-lg border border-stone-200 bg-white text-xs font-mono text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/15" />
                    </label>
                    <label v-if="draftDomain === 'openai'"
                        :class="canAddGemini && canAddOpenai ? 'sm:col-span-4' : 'sm:col-span-5'"
                        class="flex flex-col gap-1 text-[11px] font-medium text-stone-600">
                        Base URL
                        <input v-model.trim="draftBaseUrl"
                            type="text"
                            placeholder="http://localhost:11434/v1"
                            class="w-full px-2.5 py-1.5 rounded-lg border border-stone-200 bg-white text-xs font-mono text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/15" />
                    </label>
                    <label v-if="draftDomain === 'openai'"
                        :class="canAddGemini && canAddOpenai ? 'sm:col-span-12' : 'sm:col-span-3'"
                        class="flex flex-col gap-1 text-[11px] font-medium text-stone-600">
                        API Key (optional for local servers)
                        <input v-model="draftApiKey"
                            type="password"
                            autocomplete="new-password"
                            placeholder="Optional"
                            class="w-full px-2.5 py-1.5 rounded-lg border border-stone-200 bg-white text-xs font-mono text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/15" />
                    </label>
                </div>

                <div v-if="formError" role="alert"
                    class="px-2.5 py-1.5 rounded-lg bg-rose-50 border border-rose-200 text-xs text-rose-800 break-words">
                    {{ formError }}
                </div>

                <div class="flex items-center justify-end gap-2">
                    <button @click="closeForm" :disabled="saving" type="button"
                        class="px-2.5 py-1 rounded-lg border border-stone-200 bg-white hover:bg-stone-50 disabled:opacity-50 text-xs font-medium text-slate-700 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-slate-900">
                        Cancel
                    </button>
                    <button type="submit" :disabled="saving"
                        class="px-3 py-1 rounded-lg bg-slate-900 hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold shadow-sm transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-slate-900 focus-visible:ring-offset-1">
                        {{ saving ? 'Saving…' : 'Save Provider' }}
                    </button>
                </div>
            </form>

            <div v-if="actionError" role="alert"
                class="px-2.5 py-1.5 rounded-lg bg-rose-50 border border-rose-200 text-xs text-rose-800 break-words">
                {{ actionError }}
            </div>
        </div>
    `,
    /**
     * @param {{ geminiComponent: SystemComponentStatus | null, openaiComponent: SystemComponentStatus | null }} props
     * @param {{ emit: (event: string, ...args: any[]) => void }} ctx
     */
    setup(props, { emit }) {
        /** @type {import('vue').Ref<'add' | 'edit' | null>} */
        const formMode = ref(null);
        /** @type {import('vue').Ref<string | null>} */
        const editingKey = ref(null);
        /** @type {import('vue').Ref<'gemini' | 'openai'>} */
        const draftDomain = ref('gemini');
        const draftName = ref('');
        const draftBaseUrl = ref('');
        const draftApiKey = ref('');
        const saving = ref(false);
        /** @type {import('vue').Ref<string | null>} */
        const formError = ref(null);
        /** @type {import('vue').Ref<string | null>} */
        const actionError = ref(null);

        const configuredProviders = computed(() => {
            /** @type {ConfiguredProviderRow[]} */
            const rows = [];
            if (props.geminiComponent) {
                const map = readProvidersMap(props.geminiComponent);
                for (const name of Object.keys(map).sort()) {
                    rows.push({
                        key: `gemini:${name}`,
                        domain: 'gemini',
                        name,
                        typeLabel: 'Google Gemini',
                        baseUrl: typeof map[name]?.base_url === 'string' ? map[name].base_url : '',
                        source: props.geminiComponent.source || 'default',
                        readOnly: Boolean(props.geminiComponent.readOnly),
                        active: Boolean(props.geminiComponent.enabled),
                    });
                }
            }
            if (props.openaiComponent) {
                const map = readProvidersMap(props.openaiComponent);
                for (const name of Object.keys(map).sort()) {
                    rows.push({
                        key: `openai:${name}`,
                        domain: 'openai',
                        name,
                        typeLabel: 'OpenAI-Compatible',
                        baseUrl: typeof map[name]?.base_url === 'string' ? map[name].base_url : '',
                        source: props.openaiComponent.source || 'default',
                        readOnly: Boolean(props.openaiComponent.readOnly),
                        active: Boolean(props.openaiComponent.enabled),
                    });
                }
            }
            return rows;
        });

        const hasSavedGemini = computed(() =>
            Object.hasOwn(readProvidersMap(props.geminiComponent), 'gemini'),
        );

        const canAddGemini = computed(() =>
            Boolean(
                props.geminiComponent && !props.geminiComponent.readOnly && !hasSavedGemini.value,
            ),
        );

        const canAddOpenai = computed(() =>
            Boolean(props.openaiComponent && !props.openaiComponent.readOnly),
        );

        const canAddAny = computed(() => canAddGemini.value || canAddOpenai.value);

        const closeForm = () => {
            formMode.value = null;
            editingKey.value = null;
            draftName.value = '';
            draftBaseUrl.value = '';
            draftApiKey.value = '';
            formError.value = null;
        };

        const openAddForm = () => {
            if (!canAddAny.value) return;
            actionError.value = null;
            formError.value = null;
            formMode.value = 'add';
            editingKey.value = null;
            draftDomain.value = canAddGemini.value ? 'gemini' : 'openai';
            draftName.value = '';
            draftBaseUrl.value = '';
            draftApiKey.value = '';
        };

        const onDomainChange = () => {
            draftName.value = '';
            draftBaseUrl.value = '';
            draftApiKey.value = '';
            formError.value = null;
        };

        /**
         * @param {ConfiguredProviderRow} row
         */
        const openEditForm = (row) => {
            if (row.readOnly) return;
            actionError.value = null;
            formError.value = null;
            formMode.value = 'edit';
            editingKey.value = row.key;
            draftDomain.value = row.domain;
            draftName.value = row.name;
            draftBaseUrl.value = row.baseUrl;
            draftApiKey.value = '';
        };

        const submitForm = async () => {
            if (saving.value || !formMode.value) return;
            formError.value = null;
            actionError.value = null;

            const domain = draftDomain.value;
            const comp = domain === 'gemini' ? props.geminiComponent : props.openaiComponent;
            if (!comp || comp.readOnly) return;

            const existing = readProvidersMap(comp);
            const name =
                domain === 'gemini' ? draftName.value.trim() || 'gemini' : draftName.value.trim();
            const baseUrl = draftBaseUrl.value.trim();
            const apiKey = draftApiKey.value.trim();

            if (domain === 'gemini') {
                if (formMode.value === 'add' && !apiKey) {
                    formError.value = 'Please enter a Google Gemini API key.';
                    return;
                }
            } else {
                if (!name) {
                    formError.value = 'Please enter an endpoint name (for example, ollama).';
                    return;
                }
                if (!PROVIDER_NAME_RE.test(name) || RESERVED_PROVIDER_NAMES.has(name)) {
                    formError.value = `Invalid endpoint name "${name}". Use letters, numbers, hyphens, or underscores.`;
                    return;
                }
                if (formMode.value === 'add' && Object.hasOwn(existing, name)) {
                    formError.value = `A provider named "${name}" is already configured.`;
                    return;
                }
                if (formMode.value === 'add' && !baseUrl && !apiKey) {
                    formError.value = `Endpoint "${name}" requires a Base URL or API key.`;
                    return;
                }
            }

            const providers = cloneProvidersExcept(existing, name);
            /** @type {Record<string, any>} */
            const entry = {};
            if (baseUrl) {
                entry.base_url = baseUrl;
            }
            if (apiKey) {
                entry.api_key = apiKey;
            } else if (formMode.value === 'add') {
                entry.api_key = null;
            }
            providers[name] = entry;

            saving.value = true;
            try {
                const updated = await updateSystemComponent(domain, {
                    enabled: true,
                    providers,
                });
                closeForm();
                saving.value = false;
                showToast(`Provider "${name}" saved`, 'success');
                emit('updated', updated);
            } catch (e) {
                formError.value = getErrorMessage(e);
            } finally {
                saving.value = false;
            }
        };

        /**
         * @param {ConfiguredProviderRow} row
         */
        const removeProvider = async (row) => {
            if (saving.value || row.readOnly) return;
            const comp = row.domain === 'gemini' ? props.geminiComponent : props.openaiComponent;
            if (!comp || comp.readOnly) return;

            actionError.value = null;
            const providers = cloneProvidersExcept(readProvidersMap(comp), row.name);

            saving.value = true;
            try {
                const updated = await updateSystemComponent(row.domain, {
                    enabled: Object.keys(providers).length > 0,
                    providers,
                });
                if (editingKey.value === row.key) {
                    closeForm();
                }
                saving.value = false;
                showToast(`Provider "${row.name}" removed`, 'success');
                emit('updated', updated);
            } catch (e) {
                actionError.value = getErrorMessage(e);
            } finally {
                saving.value = false;
            }
        };

        /**
         * @param {string | undefined} source
         */
        const formatSource = (source) =>
            (source && SOURCE_LABELS[source]) || String(source || 'default');

        return {
            formMode,
            editingKey,
            draftDomain,
            draftName,
            draftBaseUrl,
            draftApiKey,
            saving,
            formError,
            actionError,
            configuredProviders,
            canAddGemini,
            canAddOpenai,
            canAddAny,
            openAddForm,
            openEditForm,
            closeForm,
            onDomainChange,
            submitForm,
            removeProvider,
            formatSource,
            badgeClass: sourceBadgeClass,
        };
    },
};
