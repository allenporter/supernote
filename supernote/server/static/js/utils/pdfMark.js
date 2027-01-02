/**
 * Group same-directory PDF and `.pdf.mark` pairs as one browser item.
 * @param {FileItem[]} files
 * @returns {FileItem[]}
 */
export function groupPdfMarkFiles(files) {
    const filesByName = new Map(
        files.filter((file) => !file.isDirectory).map((file) => [file.name, file]),
    );
    const pairedMarkIds = new Set();
    const pairedPdfById = new Map();

    for (const pdf of files) {
        if (pdf.isDirectory || !String(pdf.name).toLowerCase().endsWith('.pdf')) continue;
        const mark = filesByName.get(`${pdf.name}.mark`);
        if (!mark) continue;
        pairedMarkIds.add(String(mark.id));
        pairedPdfById.set(String(pdf.id), {
            ...pdf,
            isPdfMarked: true,
            pdfMarkFileId: String(mark.id),
        });
    }

    return files.flatMap((file) => {
        if (pairedMarkIds.has(String(file.id))) return [];
        return [pairedPdfById.get(String(file.id)) || file];
    });
}
