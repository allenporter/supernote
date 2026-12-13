/**
 * API Client for Supernote Backend
 */

import { getFileExtension, normalizeEpochMs } from '../utils/format.js';
import { apiRequest, triggerBrowserDownload } from './http.js';

const DEFAULT_FILE_PAGE_SIZE = 100;
const MAX_DIRECTORY_PAGES = 100;

/**
 * @param {Record<string, any>} file
 * @returns {FileItem}
 */
function mapUserFileVO(file) {
    const isDirectory = file.isFolder === 'Y' || file.isFolder === true || file.isFolder === 1;
    const ext = isDirectory ? null : getFileExtension(file.fileName) || null;
    return {
        id: String(file.id),
        name: file.fileName,
        isDirectory,
        size: file.size,
        updatedAt: file.updateTime,
        extension: ext,
    };
}

/**
 * @param {string | number} directoryId
 * @param {number} pageNo
 * @param {number} pageSize
 */
function fetchFilesPage(directoryId, pageNo, pageSize) {
    return apiRequest('/api/file/list/query', {
        body: {
            directoryId, // Pass as string/raw to preserve 64-bit VFS ID precision
            pageNo,
            pageSize,
            order: 'filename',
            sequence: 'asc',
        },
        errorPrefix: 'Failed to fetch files',
    });
}

/**
 * Fetch all files and folders for a given directory across pages.
 * @param {string | number} [directoryId='0']
 * @param {number} [pageSize]
 * @returns {Promise<FileItem[]>}
 */
export async function fetchFiles(directoryId = '0', pageSize = DEFAULT_FILE_PAGE_SIZE) {
    const firstPage = await fetchFilesPage(directoryId, 1, pageSize);
    const items = (firstPage.userFileVOList || []).map(mapUserFileVO);
    const totalPages = Math.min(MAX_DIRECTORY_PAGES, Math.max(1, Number(firstPage.pages) || 1));

    for (let pageNo = 2; pageNo <= totalPages; pageNo++) {
        const nextPage = await fetchFilesPage(directoryId, pageNo, pageSize);
        const pageItems = nextPage.userFileVOList || [];
        if (pageItems.length === 0) break;
        items.push(...pageItems.map(mapUserFileVO));
    }

    return items;
}

/**
 * Query path and ID path for a file or folder.
 * @param {string | number} nodeId
 * @returns {Promise<PathInfo>}
 */
export async function fetchPathInfo(nodeId) {
    const data = await apiRequest('/api/file/path/query', {
        body: { id: String(nodeId) },
        errorPrefix: 'Path query failed',
    });
    return {
        path: data?.path || '',
        idPath: data?.idPath || '',
    };
}

/**
 * Search files and folders by keyword and map `EntriesVO` payloads into `SearchFileMatch` items.
 * @param {string} keyword
 * @returns {Promise<SearchFileMatch[]>}
 */
export async function searchFiles(keyword) {
    const data = await apiRequest('/api/file/label/list/search', {
        body: { keyword },
        fallbackValue: null,
    });
    /** @type {Array<Record<string, any>>} */
    const entries = Array.isArray(data?.entries) ? data.entries : [];
    return entries.map((f) => {
        const fileName = String(f.name || f.fileName || '');
        const isDirectory = f.tag === 'folder' || Boolean(f.isDirectory);
        const ext = isDirectory ? null : getFileExtension(fileName) || null;
        return {
            id: String(f.id),
            name: fileName,
            path: String(f.path_display || f.parent_path || fileName),
            isDirectory,
            size: typeof f.size === 'number' ? f.size : 0,
            updatedAt: f.lastUpdateTime || 0,
            extension: ext,
        };
    });
}

/**
 * Create a new folder.
 * @param {string | number} directoryId
 * @param {string} folderName
 * @returns {Promise<void>}
 */
export async function createFolder(directoryId, folderName) {
    await apiRequest('/api/file/folder/add', {
        body: { directoryId, fileName: folderName },
        errorPrefix: 'Failed to create folder',
    });
}

/**
 * Delete items (files or folders).
 * @param {string | number} directoryId
 * @param {Array<string | number>} idList
 * @returns {Promise<void>}
 */
export async function deleteItems(directoryId, idList) {
    await apiRequest('/api/file/delete', {
        body: { directoryId, idList },
        errorPrefix: 'Failed to delete items',
    });
}

/**
 * @param {Record<string, any>} item
 * @returns {RecycleItem}
 */
function mapRecycleFileVO(item) {
    const isDirectory = item.isFolder === 'Y' || item.isFolder === true || item.isFolder === 1;
    const name = String(item.fileName || '');
    const ext = isDirectory ? null : getFileExtension(name) || null;
    return {
        id: String(item.fileId),
        name,
        isDirectory,
        size: Number(item.size) || 0,
        deletedAt: normalizeEpochMs(item.updateTime),
        extension: ext,
    };
}

/**
 * @param {number} pageNo
 * @param {number} pageSize
 */
function fetchRecycleBinPage(pageNo, pageSize) {
    return apiRequest('/api/file/recycle/list/query', {
        body: {
            order: 'time',
            sequence: 'desc',
            pageNo,
            pageSize,
        },
        errorPrefix: 'Failed to fetch recycle bin',
    });
}

/**
 * Fetch all soft-deleted items in the Recycle Bin across pages.
 * @param {number} [pageSize]
 * @returns {Promise<RecycleItem[]>}
 */
export async function fetchRecycleBin(pageSize = DEFAULT_FILE_PAGE_SIZE) {
    const firstPage = await fetchRecycleBinPage(1, pageSize);
    const items = (firstPage.recycleFileVOList || []).map(mapRecycleFileVO);
    const total = Number(firstPage.total) || items.length;
    const totalPages = Math.min(MAX_DIRECTORY_PAGES, Math.max(1, Math.ceil(total / pageSize)));

    for (let pageNo = 2; pageNo <= totalPages; pageNo++) {
        const nextPage = await fetchRecycleBinPage(pageNo, pageSize);
        const pageItems = nextPage.recycleFileVOList || [];
        if (pageItems.length === 0) break;
        items.push(...pageItems.map(mapRecycleFileVO));
    }

    return items;
}

/**
 * Restore soft-deleted items from the Recycle Bin.
 * @param {Array<string | number>} idList
 * @returns {Promise<void>}
 */
export async function revertRecycleItems(idList) {
    await apiRequest('/api/file/recycle/revert', {
        body: { idList: idList.map(String) },
        errorPrefix: 'Failed to restore items',
    });
}

/**
 * Permanently delete specific items from the Recycle Bin.
 * @param {Array<string | number>} idList
 * @returns {Promise<void>}
 */
export async function deleteRecycleItems(idList) {
    await apiRequest('/api/file/recycle/delete', {
        body: { idList: idList.map(String) },
        errorPrefix: 'Failed to permanently delete items',
    });
}

/**
 * Permanently empty all items in the Recycle Bin.
 * @returns {Promise<void>}
 */
export async function clearRecycleBin() {
    await apiRequest('/api/file/recycle/clear', {
        body: {},
        errorPrefix: 'Failed to empty recycle bin',
    });
}

/**
 * Move items to a new directory.
 * @param {Array<string | number>} idList
 * @param {string | number} targetDirectoryId
 * @returns {Promise<void>}
 */
export async function moveItems(idList, targetDirectoryId) {
    await apiRequest('/api/file/move', {
        body: {
            idList,
            directoryId: '0', // Not strictly required for move, included for official DTO compliance
            goDirectoryId: targetDirectoryId,
        },
        errorPrefix: 'Failed to move items',
    });
}

/**
 * Rename an item.
 * @param {string | number} id
 * @param {string} newName
 * @returns {Promise<void>}
 */
export async function renameItem(id, newName) {
    await apiRequest('/api/file/rename', {
        body: { id, newName },
        errorPrefix: 'Failed to rename item',
    });
}

/**
 * File Upload: Apply for signed OSS upload URL.
 * @param {string | number} directoryId
 * @param {string} fileName
 * @param {number} size
 * @param {string} md5
 * @returns {Promise<{ fullUploadUrl: string, innerName: string }>}
 */
function uploadApply(directoryId, fileName, size, md5) {
    return apiRequest('/api/file/upload/apply', {
        body: { directoryId, fileName, size, md5 },
        errorPrefix: 'Upload apply failed',
    });
}

/**
 * File Upload: Commit uploaded blob in VFS.
 * @param {string | number} directoryId
 * @param {string} fileName
 * @param {number} size
 * @param {string} md5
 * @param {string} innerName
 * @returns {Promise<void>}
 */
async function uploadFinish(directoryId, fileName, size, md5, innerName) {
    await apiRequest('/api/file/upload/finish', {
        body: {
            directoryId,
            fileName,
            fileSize: size,
            md5,
            innerName,
            type: '2', // CLOUD
        },
        errorPrefix: 'Upload finish failed',
    });
}

/**
 * Upload a file (orchestrates apply, put, and finish).
 * @param {string | number} directoryId
 * @param {File} file
 * @returns {Promise<void>}
 */
export async function uploadFile(directoryId, file) {
    // Calculate MD5 digest used for apply/finish integrity verification
    const md5 = await calculateFileMd5(file);

    // Apply for signed OSS upload URL
    const { fullUploadUrl, innerName } = await uploadApply(directoryId, file.name, file.size, md5);

    // Upload binary to blob storage as multipart FormData
    const formData = new FormData();
    formData.append('file', file);

    const uploadResp = await fetch(fullUploadUrl, {
        method: 'POST', // Both POST and PUT are supported by oss.py handle_oss_upload
        body: formData,
        // Note: Do NOT set Content-Type header; fetch sets it with the multipart boundary
    });

    if (!uploadResp.ok) {
        throw new Error(`File binary upload failed: ${uploadResp.statusText}`);
    }

    // Commit uploaded blob into the VFS
    await uploadFinish(directoryId, file.name, file.size, md5, innerName);
}

/**
 * Upload raw UTF-8 text or convert Markdown into an e-ink EPUB, A5 PDF, or editable `.note`
 * file via `POST /api/extended/files/upload`.
 * @param {UploadDocumentRequest} options
 * @returns {Promise<UploadedDocumentResult>}
 */
export async function uploadDocument(options) {
    /** @type {Record<string, unknown>} */
    const body = {
        content: options.content,
        directory_path: options.directoryPath || '/INBOX',
        format: options.format || 'epub',
    };
    if (options.fileName) body.file_name = options.fileName;
    if (options.title) body.title = options.title;
    if (options.author) body.author = options.author;
    if (options.overwrite) body.overwrite = true;

    const data = await apiRequest('/api/extended/files/upload', {
        body,
        errorPrefix: 'Failed to publish document',
    });
    const raw = data?.file || {};
    const name = String(raw.name || '');
    const isDirectory = Boolean(raw.is_folder);
    const ext = isDirectory ? null : getFileExtension(name) || null;
    /** @type {DocumentFormat} */
    const format =
        data?.format === 'epub' ||
        data?.format === 'pdf' ||
        data?.format === 'note' ||
        data?.format === 'raw'
            ? data.format
            : options.format || 'epub';
    return {
        file: {
            id: String(raw.file_id ?? ''),
            parentId: String(raw.parent_id ?? '0'),
            name,
            path: String(raw.path || ''),
            isDirectory,
            size: typeof raw.size === 'number' ? raw.size : 0,
            updatedAt: raw.update_time ?? undefined,
            extension: ext,
        },
        format,
        mediaType: typeof data?.media_type === 'string' ? data.media_type : null,
    };
}

/**
 * @param {Blob} file
 * @returns {Promise<string>}
 */
function calculateFileMd5(file) {
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => {
            if (!(reader.result instanceof ArrayBuffer)) {
                reject(new Error('Expected ArrayBuffer from FileReader'));
                return;
            }
            const hash = SparkMD5.ArrayBuffer.hash(reader.result);
            resolve(hash);
        };
        reader.onerror = reject;
        reader.readAsArrayBuffer(file);
    });
}

/**
 * Get a signed download URL for a stored file.
 * @param {string | number} fileId
 * @returns {Promise<string>}
 */
export async function fetchDownloadUrl(fileId) {
    const data = await apiRequest('/api/file/download/url', {
        body: { id: fileId },
        errorPrefix: 'Download failed',
    });
    if (!data.url) throw new Error('No download URL returned');
    return data.url;
}

/**
 * Trigger a browser download of a stored file.
 *
 * Navigates to the signed URL rather than fetching the bytes into a Blob the
 * way the .ics export does: a notebook can be hundreds of megabytes, and this
 * way the browser streams it to disk with a progress bar and the server never
 * holds it in memory. The signature carries the identity, so no header is
 * needed on the request that actually moves the file.
 *
 * @param {string | number} fileId
 */
export async function downloadFile(fileId) {
    const url = await fetchDownloadUrl(fileId);
    triggerBrowserDownload(url);
}
