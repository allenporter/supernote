/**
 * System configuration & server administration view (`#/settings/system`):
 * storage quota, AI processing pipeline configuration, and admin server component toggles.
 */

import { computed, onMounted, ref } from 'vue';
import {
    fetchAiStatus,
    fetchCapacity,
    fetchSystemComponents,
    updateSystemComponent,
} from '../api/client.js';
import { isComponentRunning, loadServerFeatures } from '../composables/useServerFeatures.js';
import { showToast } from '../composables/useToast.js';
import { formatSize, getErrorMessage } from '../utils/format.js';
import AiModelConfigCard from './AiModelConfigCard.js';

/** @type {Record<string, string>} */
const COMPONENT_SOURCE_LABELS = {
    env: 'ENV',
    yaml: 'YAML',
    database: 'DATABASE',
    default: 'DEFAULT',
};

export default {
    name: 'SystemPanel',
    components: { AiModelConfigCard },
    template: `
        <div class="space-y-5">
            <!-- 1. Storage Usage -->
            <div class="bg-stone-50/80 border border-stone-200/80 p-4 rounded-xl flex flex-col justify-center">
                <div class="flex items-center justify-between mb-2.5">
                    <span class="text-xs font-bold uppercase tracking-wider text-stone-500">Storage Usage</span>
                    <span v-if="capacity" class="text-xs font-mono font-semibold text-slate-700 tabular-nums">
                        {{ usagePercent.toFixed(1) }}%
                    </span>
                </div>
                <div v-if="capacity" class="space-y-2">
                    <div class="w-full bg-stone-200/80 rounded-full h-1.5 overflow-hidden">
                        <div class="bg-slate-900 h-1.5 rounded-full transition-all duration-500" :style="{ width: Math.max(usagePercent, capacity.usedCapacity > 0 ? 1.5 : 0) + '%' }"></div>
                    </div>
                    <div class="flex justify-between text-xs font-mono text-stone-500 tabular-nums">
                        <span class="font-semibold text-slate-900">{{ formatSize(capacity.usedCapacity, '0 B') }} used</span>
                        <span>{{ formatSize(capacity.totalCapacity, '0 B') }} total</span>
                    </div>
                </div>
                <div v-else class="animate-pulse bg-stone-200 h-8 rounded-lg"></div>
            </div>

            <!-- 2. AI Pipeline Capabilities -->
            <AiModelConfigCard
                v-if="aiEnabled"
                :ai-status="aiStatus"
                :ai-component="aiComponent"
                :gemini-component="geminiComponent"
                :openai-component="openaiComponent"
                @updated="handleAiConfigUpdated"
            />

            <!-- 3. Server Components (Admin Only, Progressive Disclosure) -->
            <section v-if="systemComponents.length > 0" aria-labelledby="server-components-heading"
                class="bg-stone-50/80 border border-stone-200/80 rounded-xl overflow-hidden">
                <button @click="showComponents = !showComponents" type="button"
                    data-toggle-server-components
                    :aria-expanded="showComponents"
                    class="w-full px-4 py-3 flex items-center justify-between gap-2 text-left hover:bg-stone-100/70 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-slate-900">
                    <div>
                        <h3 id="server-components-heading" class="text-xs font-bold uppercase tracking-wider text-stone-600">
                            Server Components ({{ activeComponentCount }}/{{ systemComponents.length }} active)
                        </h3>
                        <p v-if="showComponents" class="text-xs text-stone-600 mt-0.5">
                            Effective configuration priority: <span class="font-mono text-slate-700">env &gt; yaml &gt; database &gt; default</span>.
                        </p>
                    </div>
                    <span class="inline-flex items-center gap-1 text-xs font-medium text-stone-500 shrink-0">
                        <span>{{ showComponents ? 'Hide' : 'Show' }}</span>
                        <svg aria-hidden="true" :class="showComponents ? 'rotate-180' : ''" class="w-4 h-4 transition-transform" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7"></path>
                        </svg>
                    </span>
                </button>
                <div v-if="showComponents" class="px-4 pb-4 pt-1 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5">
                    <div v-for="comp in systemComponents" :key="comp.domain"
                        class="bg-white border border-stone-200/80 rounded-lg px-3 py-2.5 flex flex-col justify-between gap-1.5">
                        <div class="flex items-center justify-between gap-2 min-w-0">
                            <div class="flex items-center gap-2 min-w-0">
                                <span :class="comp.running ? 'bg-emerald-500' : 'bg-stone-300'"
                                    class="w-2 h-2 rounded-full shrink-0"
                                    :title="comp.running ? 'Active in runtime' : 'Inactive'"></span>
                                <span class="text-xs font-mono font-bold text-slate-900 truncate">{{ comp.domain }}</span>
                            </div>
                            <div class="flex items-center gap-1 shrink-0">
                                <span v-if="comp.source !== 'default'" :class="componentSourceClass(comp.source)"
                                    class="px-1.5 py-0.5 text-[10px] font-mono font-semibold rounded border">
                                    {{ formatComponentSource(comp.source) }}
                                </span>
                                <span v-if="comp.restartRequired"
                                    class="px-1.5 py-0.5 text-[10px] font-mono font-semibold rounded bg-amber-50 text-amber-800 border border-amber-200"
                                    title="Persisted enabled state differs from running state">
                                    RESTART
                                </span>
                                <button v-if="!comp.readOnly"
                                    @click="handleToggleComponent(comp)"
                                    :disabled="savingComponentDomain !== null"
                                    type="button"
                                    role="switch"
                                    :aria-checked="String(comp.enabled)"
                                    :aria-label="(comp.enabled ? 'Disable ' : 'Enable ') + comp.domain"
                                    :class="comp.enabled ? 'bg-emerald-600' : 'bg-stone-300'"
                                    class="relative inline-flex h-4 w-7 shrink-0 items-center rounded-full transition-colors disabled:opacity-40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-slate-900 focus-visible:ring-offset-1">
                                    <span :class="comp.enabled ? 'translate-x-3.5' : 'translate-x-0.5'"
                                        class="inline-block h-3 w-3 rounded-full bg-white shadow-sm transition-transform"></span>
                                </button>
                            </div>
                        </div>
                        <div v-if="componentConfigSummary(comp).length > 0" class="flex items-center gap-1.5 flex-wrap pt-0.5">
                            <span v-for="item in componentConfigSummary(comp)" :key="item"
                                class="px-1.5 py-0.5 rounded bg-stone-100/90 text-[10px] font-mono text-stone-600 truncate max-w-full"
                                :title="item">
                                {{ item }}
                            </span>
                        </div>
                    </div>
                </div>
            </section>

            <div v-if="error" class="p-4 bg-rose-50 border border-rose-200 text-rose-700 rounded-xl text-xs">
                {{ error }}
            </div>
        </div>
    `,
    setup() {
        const loading = ref(true);
        /** @type {import('vue').Ref<string | null>} */
        const error = ref(null);
        /** @type {import('vue').Ref<CapacityInfo | null>} */
        const capacity = ref(null);
        /** @type {import('vue').Ref<AiStatus | null>} */
        const aiStatus = ref(null);
        /** @type {import('vue').Ref<SystemComponentStatus[]>} */
        const systemComponents = ref([]);
        const showComponents = ref(false);
        /** @type {import('vue').Ref<string | null>} */
        const savingComponentDomain = ref(null);

        const aiEnabled = computed(() => isComponentRunning('ai'));

        const usagePercent = computed(() => {
            if (!capacity.value || capacity.value.totalCapacity === 0) return 0;
            return Math.min(
                100,
                (capacity.value.usedCapacity / capacity.value.totalCapacity) * 100,
            );
        });

        let loadSeq = 0;

        const loadData = async () => {
            const seq = ++loadSeq;
            loading.value = true;
            error.value = null;
            try {
                const [capacityResult, aiStatusResult, componentsResult] = await Promise.all([
                    fetchCapacity(),
                    aiEnabled.value ? fetchAiStatus() : null,
                    fetchSystemComponents(),
                ]);
                if (seq !== loadSeq) return;

                capacity.value = capacityResult;
                aiStatus.value = aiStatusResult;
                systemComponents.value = componentsResult;
            } catch (e) {
                if (seq === loadSeq) {
                    error.value = getErrorMessage(e);
                }
            } finally {
                if (seq === loadSeq) {
                    loading.value = false;
                }
            }
        };

        const activeComponentCount = computed(
            () => systemComponents.value.filter((c) => c.running).length,
        );

        const aiComponent = computed(
            () => systemComponents.value.find((c) => c.domain === 'ai') || null,
        );
        const geminiComponent = computed(
            () => systemComponents.value.find((c) => c.domain === 'gemini') || null,
        );
        const openaiComponent = computed(
            () => systemComponents.value.find((c) => c.domain === 'openai') || null,
        );

        /**
         * Refresh AI status and component list after saving AI role configuration.
         * @param {SystemComponentStatus} updated
         */
        const handleAiConfigUpdated = async (updated) => {
            systemComponents.value = systemComponents.value.map((c) =>
                c.domain === updated.domain ? updated : c,
            );
            const seq = ++loadSeq;
            try {
                const nextStatus = await fetchAiStatus();
                if (seq === loadSeq) {
                    aiStatus.value = nextStatus;
                }
            } catch (e) {
                showToast(getErrorMessage(e));
            }
        };

        /**
         * @param {ComponentConfigSource | string} source
         */
        const formatComponentSource = (source) => COMPONENT_SOURCE_LABELS[source] || String(source);

        /**
         * @param {ComponentConfigSource | string} source
         */
        const componentSourceClass = (source) => {
            /** @type {Record<string, string>} */
            const classes = {
                env: 'bg-amber-50 text-amber-800 border-amber-200',
                yaml: 'bg-amber-50 text-amber-800 border-amber-200',
                database: 'bg-emerald-50 text-emerald-700 border-emerald-200',
                default: 'bg-stone-100 text-stone-600 border-stone-200',
            };
            return classes[source] || 'bg-stone-100 text-stone-600 border-stone-200';
        };

        /**
         * Build compact read-only key/value summaries for non-`enabled` component config entries.
         * @param {SystemComponentStatus} comp
         * @returns {string[]}
         */
        const componentConfigSummary = (comp) => {
            const cfg = comp?.config || {};
            /** @type {string[]} */
            const summary = [];
            for (const [key, val] of Object.entries(cfg)) {
                if (key === 'enabled' || val === undefined || val === null) continue;
                if (Array.isArray(val)) {
                    summary.push(`${key}: ${val.length}`);
                } else if (typeof val !== 'object') {
                    summary.push(`${key}: ${String(val)}`);
                }
            }
            return summary;
        };

        /**
         * Toggle `enabled` for an editable component (`!comp.readOnly`) via `PUT /api/extended/system/components/{domain}`.
         * @param {SystemComponentStatus} comp
         */
        const handleToggleComponent = async (comp) => {
            if (comp.readOnly || savingComponentDomain.value !== null) return;
            savingComponentDomain.value = comp.domain;
            try {
                const updated = await updateSystemComponent(comp.domain, {
                    ...comp.config,
                    enabled: !comp.enabled,
                });
                systemComponents.value = systemComponents.value.map((c) =>
                    c.domain === updated.domain ? updated : c,
                );
                if (!updated.restartRequired) {
                    await loadServerFeatures();
                }
                showToast(
                    updated.restartRequired
                        ? `Saved '${updated.domain}' config (restart required to apply)`
                        : `${updated.enabled ? 'Enabled' : 'Disabled'} '${updated.domain}'`,
                    'success',
                );
            } catch (e) {
                showToast(getErrorMessage(e));
            } finally {
                savingComponentDomain.value = null;
            }
        };

        onMounted(() => {
            loadData();
        });

        return {
            loading,
            error,
            aiEnabled,
            capacity,
            aiStatus,
            aiComponent,
            geminiComponent,
            openaiComponent,
            systemComponents,
            showComponents,
            savingComponentDomain,
            activeComponentCount,
            usagePercent,
            formatSize,
            loadData,
            handleAiConfigUpdated,
            formatComponentSource,
            componentSourceClass,
            componentConfigSummary,
            handleToggleComponent,
        };
    },
};
