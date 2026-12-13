/**
 * Inline create/edit form for an LLM Wiki page.
 */

import { ref, watch } from 'vue';

/**
 * @typedef {Object} WikiPageDraft
 * @property {string} slug
 * @property {string} title
 * @property {string} page_kind
 * @property {string} summary
 * @property {string} body_md
 */

export default {
    name: 'WikiPageEditor',
    props: {
        isCreating: {
            type: Boolean,
            default: false,
        },
        initialPage: {
            type: Object,
            default: null,
        },
        isBusy: {
            type: Boolean,
            default: false,
        },
    },
    emits: ['save', 'cancel'],
    /**
     * @param {{
     *   isCreating: boolean,
     *   initialPage: import('../../api/wiki.js').WikiPage | null,
     *   isBusy: boolean,
     * }} props
     * @param {{
     *   emit: {
     *     (event: 'save', draft: WikiPageDraft): void,
     *     (event: 'cancel'): void,
     *   }
     * }} ctx
     */
    setup(props, { emit }) {
        const editSlug = ref('');
        const editTitle = ref('');
        const editKind = ref('topic');
        const editSummary = ref('');
        const editBody = ref('');

        function syncFromProps() {
            if (props.isCreating || !props.initialPage) {
                editSlug.value = 'topics/new-page';
                editTitle.value = '';
                editKind.value = 'topic';
                editSummary.value = '';
                editBody.value = '';
            } else {
                editSlug.value = props.initialPage.slug;
                editTitle.value = props.initialPage.title;
                editKind.value = props.initialPage.page_kind;
                editSummary.value = props.initialPage.summary;
                editBody.value = props.initialPage.body_md;
            }
        }

        // Re-initialize only when switching create/edit mode or target slug so
        // 409 version-refresh updates on the same page preserve unsaved edits.
        watch([() => props.isCreating, () => props.initialPage?.slug], syncFromProps, {
            immediate: true,
        });

        function handleSubmit() {
            emit('save', {
                slug: editSlug.value,
                title: editTitle.value,
                page_kind: editKind.value,
                summary: editSummary.value,
                body_md: editBody.value,
            });
        }

        return {
            editSlug,
            editTitle,
            editKind,
            editSummary,
            editBody,
            handleSubmit,
            emit,
        };
    },
    template: `
        <form @submit.prevent="handleSubmit"
            class="bg-white border border-stone-200/80 rounded-xl p-5 shadow-sm space-y-3">
            <div class="flex items-center justify-between">
                <h3 class="text-sm font-semibold text-slate-900">{{ isCreating ? 'Create Wiki Page' : 'Edit Wiki Page' }}</h3>
                <button type="button" @click="emit('cancel')" class="text-xs text-stone-500 hover:text-slate-900">Cancel</button>
            </div>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <label class="block">
                    <span class="text-[11px] font-medium text-stone-600">Slug</span>
                    <input v-model="editSlug" :disabled="!isCreating" required
                        class="mt-1 w-full px-2.5 py-1.5 text-xs border border-stone-200 rounded-lg bg-stone-50 disabled:opacity-60" />
                </label>
                <label class="block">
                    <span class="text-[11px] font-medium text-stone-600">Kind</span>
                    <select v-model="editKind" class="mt-1 w-full px-2.5 py-1.5 text-xs border border-stone-200 rounded-lg bg-white">
                        <option value="project">project</option>
                        <option value="entity">entity</option>
                        <option value="topic">topic</option>
                        <option value="source_digest">source_digest</option>
                        <option value="index">index</option>
                        <option value="log">log</option>
                    </select>
                </label>
            </div>
            <label class="block">
                <span class="text-[11px] font-medium text-stone-600">Title</span>
                <input v-model="editTitle" required
                    class="mt-1 w-full px-2.5 py-1.5 text-xs border border-stone-200 rounded-lg" />
            </label>
            <label class="block">
                <span class="text-[11px] font-medium text-stone-600">Summary</span>
                <input v-model="editSummary"
                    class="mt-1 w-full px-2.5 py-1.5 text-xs border border-stone-200 rounded-lg" />
            </label>
            <label class="block">
                <span class="text-[11px] font-medium text-stone-600">Markdown Body (supports [[slug]] wikilinks)</span>
                <textarea v-model="editBody" rows="12"
                    class="mt-1 w-full px-3 py-2 text-xs font-mono border border-stone-200 rounded-lg"></textarea>
            </label>
            <div class="flex justify-end gap-2">
                <button type="button" @click="emit('cancel')"
                    class="px-3 py-1.5 text-xs rounded-lg border border-stone-200 text-stone-600 hover:bg-stone-50">Cancel</button>
                <button type="submit" :disabled="isBusy"
                    class="px-3.5 py-1.5 text-xs font-medium rounded-lg bg-slate-900 text-white hover:bg-slate-800 disabled:opacity-50">
                    Save Page
                </button>
            </div>
        </form>
    `,
};
