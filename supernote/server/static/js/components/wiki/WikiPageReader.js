/**
 * Rendered Markdown reader card for an active LLM Wiki page, with wikilink navigation,
 * edit/delete controls, and backlinks/sources/aliases metadata footer.
 */

import { computed, ref, watch } from 'vue';
import { formatPageKindLabel, formatSourceRef } from '../../api/wiki.js';
import { isComponentRunning } from '../../composables/useServerFeatures.js';
import { renderWikiMarkdown } from '../../utils/markdown.js';

/**
 * Strip a leading `# H1` heading when it duplicates the page header title.
 * @param {string | null | undefined} markdown
 * @param {string | null | undefined} title
 * @returns {string}
 */
export function stripDuplicateLeadingHeading(markdown, title) {
    const body = String(markdown || '');
    const normalizedTitle = String(title || '')
        .trim()
        .toLowerCase();
    if (!body || !normalizedTitle) return body;
    const match = body.match(/^\s*#\s+([^\n]+?)\s*(?:\r?\n|$)/);
    if (!match) return body;
    if (match[1].trim().toLowerCase() !== normalizedTitle) return body;
    return body.slice(match[0].length).replace(/^\s+/, '');
}

/**
 * Map internal `edit_policy` enum values to user-facing labels (omitting default `'auto'`).
 * @param {string | null | undefined} policy
 * @returns {string | null}
 */
export function formatEditPolicyLabel(policy) {
    if (policy === 'protected_prose') return 'Edited by you';
    if (policy === 'locked') return 'Locked';
    return null;
}

export default {
    name: 'WikiPageReader',
    props: {
        page: {
            type: Object,
            required: true,
        },
        isBusy: {
            type: Boolean,
            default: false,
        },
    },
    emits: ['edit', 'delete', 'select-slug', 'open-file', 'open-task'],
    /**
     * @param {{ page: import('../../api/wiki.js').WikiPage, isBusy: boolean }} props
     * @param {{
     *   emit: {
     *     (event: 'edit'): void,
     *     (event: 'delete', slug: string): void,
     *     (event: 'select-slug', slug: string): void,
     *     (event: 'open-file', target: { id: string, pageIndex?: number | null }): void,
     *     (event: 'open-task', task: { id: string, title?: string }): void,
     *   }
     * }} ctx
     */
    setup(props, { emit }) {
        const confirmDeleteSlug = ref('');

        watch(
            () => props.page?.slug,
            () => {
                confirmDeleteSlug.value = '';
            },
        );

        const renderedBodyHtml = computed(() =>
            renderWikiMarkdown(stripDuplicateLeadingHeading(props.page.body_md, props.page.title)),
        );

        const policyLabel = computed(() => formatEditPolicyLabel(props.page.edit_policy));

        /**
         * @param {import('../../api/wiki.js').WikiSourceRef} sourceRef
         * @returns {boolean}
         */
        function isSourceClickable(sourceRef) {
            const info = formatSourceRef(sourceRef);
            if (!info.clickable) return false;
            if (info.kind === 'task' && !isComponentRunning('schedule')) return false;
            return true;
        }

        /**
         * Open a notebook page or schedule task cited in the Sources footer.
         * @param {import('../../api/wiki.js').WikiSourceRef} sourceRef
         */
        function handleOpenSource(sourceRef) {
            if (!isSourceClickable(sourceRef)) return;
            const info = formatSourceRef(sourceRef);
            if (info.kind === 'note' && info.fileId) {
                emit('open-file', { id: info.fileId, pageIndex: info.pageIndex });
            } else if (info.kind === 'task' && info.taskId) {
                emit('open-task', { id: info.taskId, title: info.label });
            }
        }

        /**
         * Intercept clicks on rendered `[[wikilink]]` anchors to navigate in-place.
         * @param {MouseEvent} event
         */
        function handleBodyClick(event) {
            const target = /** @type {HTMLElement | null} */ (event.target);
            const link = target?.closest?.('a[data-wiki-link]');
            if (!link) return;
            const slug = link.getAttribute('data-wiki-link');
            if (slug) {
                event.preventDefault();
                emit('select-slug', slug);
            }
        }

        return {
            confirmDeleteSlug,
            renderedBodyHtml,
            policyLabel,
            formatPageKindLabel,
            formatSourceRef,
            isSourceClickable,
            handleOpenSource,
            handleBodyClick,
            emit,
        };
    },
    template: `
        <article class="bg-white border border-stone-200/80 rounded-xl p-5 shadow-sm space-y-4">
            <div class="flex flex-wrap items-start justify-between gap-3 border-b border-stone-100 pb-3">
                <div class="min-w-0">
                    <div class="flex flex-wrap items-center gap-2 text-[11px] text-stone-500">
                        <span class="font-medium text-stone-600">{{ formatPageKindLabel(page.page_kind) }}</span>
                        <span class="text-stone-300">·</span>
                        <span class="font-mono break-all" :title="'Version ' + page.version">{{ page.slug }}</span>
                        <template v-if="policyLabel">
                            <span class="text-stone-300">·</span>
                            <span class="text-stone-600 font-medium" :title="'Version ' + page.version">{{ policyLabel }}</span>
                        </template>
                    </div>
                    <h1 class="text-lg font-semibold text-slate-900 mt-1.5">{{ page.title }}</h1>
                    <p v-if="page.summary" class="text-xs text-stone-500 mt-0.5">{{ page.summary }}</p>
                </div>
                <div class="flex items-center gap-2">
                    <button type="button" @click="emit('edit')"
                        class="px-2.5 py-1 text-xs font-medium rounded-lg border border-stone-200 text-slate-700 hover:bg-stone-50">
                        Edit
                    </button>
                    <button v-if="confirmDeleteSlug !== page.slug" type="button"
                        @click="confirmDeleteSlug = page.slug"
                        class="px-2.5 py-1 text-xs font-medium rounded-lg border border-red-200 text-red-600 hover:bg-red-50">
                        Delete
                    </button>
                    <button v-else type="button" @click="emit('delete', page.slug)" :disabled="isBusy"
                        class="px-2.5 py-1 text-xs font-medium rounded-lg bg-red-600 text-white hover:bg-red-700">
                        Confirm Delete
                    </button>
                </div>
            </div>

            <div class="markdown-prose text-sm max-w-none text-slate-800" @click="handleBodyClick" v-html="renderedBodyHtml"></div>

            <!-- Metadata Footer: Backlinks & Sources -->
            <div v-if="page.backlinks.length || page.source_refs.length || page.aliases.length"
                class="border-t border-stone-100 pt-3 grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
                <div v-if="page.backlinks.length">
                    <div class="text-[11px] font-semibold text-stone-500 uppercase tracking-wide mb-1">Backlinks</div>
                    <div class="flex flex-wrap gap-1.5">
                        <button v-for="bl in page.backlinks" :key="bl" type="button"
                            @click="emit('select-slug', bl)"
                            class="px-2 py-0.5 rounded bg-stone-100 hover:bg-stone-200 text-slate-700 font-mono text-[11px]">
                            {{ bl }}
                        </button>
                    </div>
                </div>
                <div v-if="page.source_refs.length">
                    <div class="text-[11px] font-semibold text-stone-500 uppercase tracking-wide mb-1">Sources</div>
                    <div class="flex flex-wrap gap-1.5">
                        <template v-for="sourceRef in page.source_refs" :key="sourceRef.source_type + ':' + sourceRef.source_key">
                            <button v-if="isSourceClickable(sourceRef)" type="button"
                                @click="handleOpenSource(sourceRef)"
                                :title="formatSourceRef(sourceRef).tooltip"
                                class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-stone-100 hover:bg-stone-200 text-slate-700 hover:text-slate-900 text-[11px] font-medium transition-colors max-w-full">
                                <span class="truncate">{{ formatSourceRef(sourceRef).label }}</span>
                            </button>
                            <span v-else
                                :title="formatSourceRef(sourceRef).tooltip"
                                :class="sourceRef.is_source_deleted ? 'bg-red-50 text-red-700 line-through' : 'bg-stone-100 text-stone-500'"
                                class="px-2 py-0.5 rounded text-[11px] max-w-full truncate">
                                {{ formatSourceRef(sourceRef).label }}
                            </span>
                        </template>
                    </div>
                </div>
                <div v-if="page.aliases.length" class="sm:col-span-2">
                    <div class="text-[11px] font-semibold text-stone-500 uppercase tracking-wide mb-1">Aliases</div>
                    <div class="flex flex-wrap gap-1.5">
                        <span v-for="alias in page.aliases" :key="alias"
                            class="px-2 py-0.5 rounded bg-stone-100 text-stone-600 text-[11px]">
                            {{ alias }}
                        </span>
                    </div>
                </div>
            </div>
        </article>
    `,
};
