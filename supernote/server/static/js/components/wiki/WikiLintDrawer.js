/**
 * Open lint issues triage drawer for LLM Wiki.
 */

import { formatLintTypeLabel } from '../../api/wiki.js';

export default {
    name: 'WikiLintDrawer',
    props: {
        issues: {
            type: Array,
            default: () => [],
        },
        isBusy: {
            type: Boolean,
            default: false,
        },
        isLinting: {
            type: Boolean,
            default: false,
        },
        backfillRemaining: {
            type: Number,
            default: 0,
        },
    },
    emits: ['run-lint', 'resolve'],
    /**
     * @param {{
     *   issues: import('../../api/wiki.js').WikiLintIssue[],
     *   isBusy: boolean,
     *   isLinting: boolean,
     *   backfillRemaining: number,
     * }} _props
     * @param {{
     *   emit: {
     *     (event: 'run-lint'): void,
     *     (event: 'resolve', payload: { issueId: string, resolution: 'resolved' | 'dismissed' }): void,
     *   }
     * }} ctx
     */
    setup(_props, { emit }) {
        return {
            formatLintTypeLabel,
            emit,
        };
    },
    template: `
        <div class="bg-white border border-stone-200/80 rounded-xl p-4 shadow-sm space-y-2.5">
            <div class="flex items-center justify-between">
                <h3 class="text-xs font-semibold text-slate-900">Open Lint Issues ({{ issues.length }})</h3>
                <button type="button" @click="emit('run-lint')" :disabled="isBusy"
                    class="text-[11px] font-medium text-slate-600 hover:text-slate-900 disabled:opacity-50">
                    {{ isLinting ? 'Linting…' : 'Run Lint Now' }}
                </button>
            </div>
            <div v-if="backfillRemaining > 0 && issues.length > 0"
                class="rounded-lg bg-stone-50 border border-stone-200/80 px-3 py-2 text-[11px] text-stone-600">
                Backfill is still in progress ({{ backfillRemaining }} {{ backfillRemaining === 1 ? 'notebook' : 'notebooks' }} left). Orphan pages and unresolved links are normal until remaining notebooks are compiled.
            </div>
            <div v-if="issues.length === 0" class="text-xs text-stone-500">All clear — zero open lint issues.</div>
            <div v-for="issue in issues" :key="issue.issue_id"
                class="flex items-start justify-between gap-3 p-2.5 rounded-lg bg-stone-50 border border-stone-200/60">
                <div class="min-w-0">
                    <span
                        :class="issue.severity === 'info' ? 'text-stone-500' : issue.severity === 'error' ? 'text-red-700' : 'text-amber-700'"
                        class="text-[10px] font-semibold uppercase tracking-wide">
                        {{ issue.severity }} · {{ formatLintTypeLabel(issue.issue_type) }}
                    </span>
                    <p class="text-xs text-slate-700 mt-0.5 break-words">{{ issue.description }}</p>
                </div>
                <div class="flex items-center gap-1.5 shrink-0">
                    <button type="button" @click="emit('resolve', { issueId: issue.issue_id, resolution: 'resolved' })"
                        class="px-2 py-1 text-[11px] rounded bg-emerald-50 text-emerald-700 hover:bg-emerald-100">Resolve</button>
                    <button type="button" @click="emit('resolve', { issueId: issue.issue_id, resolution: 'dismissed' })"
                        class="px-2 py-1 text-[11px] rounded bg-stone-200/70 text-stone-700 hover:bg-stone-200">Dismiss</button>
                </div>
            </div>
        </div>
    `,
};
