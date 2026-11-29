/**
 * Modal for authoring or importing Markdown/text and publishing it as an e-ink
 * EPUB, A5 PDF, editable `.note`, or raw text file via `POST /api/extended/files/upload`.
 */

import { computed, nextTick, onMounted, ref } from 'vue';
import { useModalEscape } from '../composables/useModalEscape.js';

/**
 * Derive the default destination VFS path from the current breadcrumb trail.
 * Root (`Cloud`) defaults to `/INBOX`; nested directories resolve to `/A/B`.
 * @param {BreadcrumbItem[]} breadcrumbs
 * @returns {string}
 */
export function resolveDefaultDirectoryPath(breadcrumbs) {
    if (!Array.isArray(breadcrumbs) || breadcrumbs.length <= 1) {
        return '/INBOX';
    }
    const segments = breadcrumbs
        .slice(1)
        .map((c) => String(c?.name || '').trim())
        .filter(Boolean);
    return segments.length > 0 ? `/${segments.join('/')}` : '/INBOX';
}

/**
 * Strip a trailing `.md` / `.markdown` / `.txt` extension to prefill a document title.
 * @param {string} filename
 * @returns {string}
 */
export function titleFromFilename(filename) {
    return String(filename || '')
        .replace(/\.(md|markdown|txt)$/i, '')
        .trim();
}

/** @type {Array<{ id: DocumentFormat, label: string, hint: string }>} */
const FORMAT_OPTIONS = [
    { id: 'epub', label: 'EPUB', hint: 'Reflowable e-ink book' },
    { id: 'pdf', label: 'PDF', hint: 'A5 e-ink layout' },
    { id: 'note', label: 'Note', hint: 'Editable .note pages' },
    { id: 'raw', label: 'Raw', hint: 'Plain UTF-8 / .md' },
];

export default {
    name: 'NewDocumentModal',
    props: {
        defaultDirectoryPath: {
            type: String,
            default: '/INBOX',
        },
        isSubmitting: {
            type: Boolean,
            default: false,
        },
        errorMessage: {
            type: String,
            default: null,
        },
    },
    emits: ['close', 'submit'],
    /**
     * @param {{
     *   defaultDirectoryPath: string,
     *   isSubmitting: boolean,
     *   errorMessage: string | null
     * }} props
     * @param {{ emit: (event: string, ...args: any[]) => void }} context
     */
    setup(props, { emit }) {
        /** @type {import('vue').Ref<DocumentFormat>} */
        const format = ref('epub');
        const title = ref('');
        const author = ref('');
        const fileName = ref('');
        const directoryPath = ref(props.defaultDirectoryPath || '/INBOX');
        const content = ref('');
        const overwrite = ref(false);
        /** @type {import('vue').Ref<HTMLInputElement | null>} */
        const primaryInput = ref(null);
        /** @type {import('vue').Ref<HTMLInputElement | null>} */
        const importFileInput = ref(null);
        /** @type {import('vue').Ref<string | null>} */
        const localError = ref(null);

        const isRaw = computed(() => format.value === 'raw');
        const supportsAuthor = computed(() => format.value === 'epub' || format.value === 'pdf');

        const canSubmit = computed(() => {
            if (props.isSubmitting) return false;
            if (!content.value.trim()) return false;
            if (isRaw.value) {
                return Boolean(fileName.value.trim());
            }
            return Boolean(title.value.trim() || fileName.value.trim());
        });

        const submitLabel = computed(() => {
            if (props.isSubmitting) return 'Creating...';
            if (format.value === 'epub') return 'Create EPUB';
            if (format.value === 'pdf') return 'Create PDF';
            if (format.value === 'note') return 'Create Note';
            return 'Upload Text';
        });

        const displayedError = computed(() => localError.value || props.errorMessage);

        useModalEscape(() => {
            if (!props.isSubmitting) emit('close');
        });

        onMounted(() => {
            nextTick(() => {
                primaryInput.value?.focus();
            });
        });

        function triggerImportFile() {
            importFileInput.value?.click();
        }

        /**
         * @param {Event & { target: HTMLInputElement }} event
         */
        async function handleImportFile(event) {
            const file = event.target.files?.[0];
            if (!file) return;
            localError.value = null;
            try {
                const text = await file.text();
                content.value = text;
                if (isRaw.value && !fileName.value.trim()) {
                    fileName.value = file.name;
                } else if (!isRaw.value && !title.value.trim()) {
                    title.value = titleFromFilename(file.name);
                }
            } catch {
                localError.value = 'Could not read the selected file as UTF-8 text.';
            } finally {
                event.target.value = '';
            }
        }

        function handleSubmit() {
            if (!canSubmit.value) return;
            localError.value = null;
            const trimmedDir = directoryPath.value.trim() || '/INBOX';
            /** @type {UploadDocumentRequest} */
            const payload = {
                content: content.value,
                directoryPath: trimmedDir.startsWith('/') ? trimmedDir : `/${trimmedDir}`,
                format: format.value,
                overwrite: overwrite.value,
            };
            if (isRaw.value) {
                payload.fileName = fileName.value.trim();
            } else {
                const trimmedTitle = title.value.trim();
                const trimmedName = fileName.value.trim();
                if (trimmedTitle) payload.title = trimmedTitle;
                if (trimmedName) payload.fileName = trimmedName;
                if (supportsAuthor.value && author.value.trim()) {
                    payload.author = author.value.trim();
                }
            }
            emit('submit', payload);
        }

        return {
            FORMAT_OPTIONS,
            format,
            title,
            author,
            fileName,
            directoryPath,
            content,
            overwrite,
            primaryInput,
            importFileInput,
            isRaw,
            supportsAuthor,
            canSubmit,
            submitLabel,
            displayedError,
            triggerImportFile,
            handleImportFile,
            handleSubmit,
        };
    },
    template: `
        <div class="fixed inset-0 z-[100] flex items-center justify-center p-3 sm:p-4 bg-slate-900/40 backdrop-blur-[2px] animate-fade-in overflow-y-auto"
            @click.self="!isSubmitting && $emit('close')">
            <form @submit.prevent="handleSubmit" role="dialog" aria-modal="true" aria-label="New Document"
                class="bg-white border border-stone-200 rounded-2xl shadow-2xl w-full max-w-2xl p-5 sm:p-6 my-auto max-h-[92vh] overflow-y-auto">
                <div class="flex items-start justify-between gap-3 mb-4">
                    <div>
                        <h3 class="text-base font-bold text-slate-900">New Document</h3>
                        <p class="text-xs text-stone-500 mt-0.5">Write or paste Markdown and convert it for your Supernote tablet.</p>
                    </div>
                    <button @click="$emit('close')" :disabled="isSubmitting" type="button"
                        aria-label="Close modal"
                        class="p-1.5 text-stone-400 hover:text-slate-900 rounded-lg hover:bg-stone-100 transition-colors disabled:opacity-40">
                        <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12"></path>
                        </svg>
                    </button>
                </div>

                <!-- Inline Error Banner -->
                <div v-if="displayedError" role="alert"
                    class="mb-4 px-3.5 py-2.5 bg-rose-50 border border-rose-200 text-rose-700 rounded-xl text-xs leading-relaxed">
                    {{ displayedError }}
                </div>

                <!-- Output Format Selector -->
                <div class="mb-4">
                    <span class="block text-xs font-semibold text-slate-700 mb-1.5">Format</span>
                    <div class="grid grid-cols-2 sm:grid-cols-4 gap-2" role="radiogroup" aria-label="Document format">
                        <button v-for="opt in FORMAT_OPTIONS" :key="opt.id" type="button"
                            role="radio" :aria-checked="format === opt.id"
                            :disabled="isSubmitting"
                            @click="format = opt.id"
                            :class="format === opt.id
                                ? 'bg-slate-900 text-white border-slate-900 shadow-sm'
                                : 'bg-stone-50 text-slate-700 border-stone-200 hover:bg-stone-100'"
                            class="px-3 py-2 rounded-xl border text-left transition-all disabled:opacity-60">
                            <div class="text-xs font-bold">{{ opt.label }}</div>
                            <div :class="format === opt.id ? 'text-stone-300' : 'text-stone-500'"
                                class="text-[11px] leading-tight mt-0.5 truncate">{{ opt.hint }}</div>
                        </button>
                    </div>
                </div>

                <!-- Metadata Fields -->
                <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 mb-4">
                    <div v-if="!isRaw" :class="supportsAuthor ? '' : 'sm:col-span-2'">
                        <label for="doc-title-input" class="block text-xs font-semibold text-slate-700 mb-1">
                            Title <span class="text-rose-500">*</span>
                        </label>
                        <input id="doc-title-input" ref="primaryInput" v-model="title" type="text"
                            placeholder="e.g. Architecture Notes"
                            :disabled="isSubmitting"
                            class="w-full px-3 py-2 bg-stone-50 border border-stone-200 rounded-xl text-sm focus:ring-2 focus:ring-slate-900 focus:border-slate-900 outline-none transition-all disabled:opacity-60">
                    </div>

                    <div v-if="supportsAuthor">
                        <label for="doc-author-input" class="block text-xs font-semibold text-slate-700 mb-1">
                            Author <span class="font-normal text-stone-400">(optional)</span>
                        </label>
                        <input id="doc-author-input" v-model="author" type="text"
                            placeholder="e.g. Jane Doe"
                            :disabled="isSubmitting"
                            class="w-full px-3 py-2 bg-stone-50 border border-stone-200 rounded-xl text-sm focus:ring-2 focus:ring-slate-900 focus:border-slate-900 outline-none transition-all disabled:opacity-60">
                    </div>

                    <div v-if="isRaw">
                        <label for="doc-filename-input" class="block text-xs font-semibold text-slate-700 mb-1">
                            File Name <span class="text-rose-500">*</span>
                        </label>
                        <input id="doc-filename-input" ref="primaryInput" v-model="fileName" type="text"
                            placeholder="e.g. notes.md"
                            :disabled="isSubmitting"
                            class="w-full px-3 py-2 bg-stone-50 border border-stone-200 rounded-xl text-sm focus:ring-2 focus:ring-slate-900 focus:border-slate-900 outline-none transition-all disabled:opacity-60">
                    </div>

                    <div :class="isRaw ? '' : 'sm:col-span-2'">
                        <label for="doc-dir-input" class="block text-xs font-semibold text-slate-700 mb-1">
                            Destination Folder
                        </label>
                        <input id="doc-dir-input" v-model="directoryPath" type="text"
                            placeholder="/INBOX"
                            :disabled="isSubmitting"
                            class="w-full px-3 py-2 bg-stone-50 border border-stone-200 rounded-xl text-xs font-mono focus:ring-2 focus:ring-slate-900 focus:border-slate-900 outline-none transition-all disabled:opacity-60">
                    </div>
                </div>

                <!-- Content Textarea -->
                <div class="mb-4">
                    <div class="flex items-center justify-between gap-2 mb-1">
                        <label for="doc-content-input" class="text-xs font-semibold text-slate-700">
                            {{ isRaw ? 'Text Content' : 'Markdown Content' }} <span class="text-rose-500">*</span>
                        </label>
                        <button @click="triggerImportFile" :disabled="isSubmitting" type="button"
                            class="text-xs font-medium text-stone-600 hover:text-slate-900 underline underline-offset-2 disabled:opacity-40">
                            Load .md / .txt file
                        </button>
                    </div>
                    <input ref="importFileInput" type="file" accept=".md,.markdown,.txt,text/markdown,text/plain"
                        class="hidden" @change="handleImportFile">
                    <textarea id="doc-content-input" v-model="content" rows="7"
                        :disabled="isSubmitting"
                        :placeholder="isRaw ? 'Paste or type UTF-8 text...' : '# Heading\\n\\nWrite or paste Markdown here.\\n\\nUse <!-- pagebreak --> on its own line for manual page breaks.'"
                        class="w-full px-3.5 py-2.5 bg-stone-50 border border-stone-200 rounded-xl text-xs font-mono leading-relaxed focus:ring-2 focus:ring-slate-900 focus:border-slate-900 outline-none transition-all resize-y disabled:opacity-60"></textarea>
                </div>

                <!-- Footer Controls -->
                <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3 pt-1">
                    <label for="doc-overwrite-input" class="inline-flex items-center gap-2 text-xs text-stone-600 cursor-pointer select-none">
                        <input id="doc-overwrite-input" v-model="overwrite" type="checkbox" :disabled="isSubmitting"
                            class="rounded border-stone-300 text-slate-900 focus:ring-slate-900">
                        <span>Overwrite if file already exists</span>
                    </label>
                    <div class="flex items-center justify-end gap-2.5">
                        <button @click="$emit('close')" :disabled="isSubmitting" type="button"
                            class="px-4 py-2 text-xs text-stone-600 hover:text-slate-900 font-semibold disabled:opacity-40">
                            Cancel
                        </button>
                        <button type="submit" :disabled="!canSubmit"
                            class="px-5 py-2 bg-slate-900 hover:bg-slate-800 disabled:opacity-40 text-white rounded-xl text-xs font-semibold transition-all">
                            {{ submitLabel }}
                        </button>
                    </div>
                </div>
            </form>
        </div>
    `,
};
