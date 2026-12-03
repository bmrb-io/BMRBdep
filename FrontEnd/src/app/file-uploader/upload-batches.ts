// Helpers for splitting a set of files into upload requests.
//
// BMRbig deposits can be very large, so the uploader avoids both extremes: one request per
// file (a folder of thousands of small files means thousands of serialized git commits on the
// server) and one request per drop (a single dropped connection loses the whole upload, and one
// request may be hundreds of GB). Small files are packed together into size-capped batches, and
// any file at or above the cap is sent on its own.

export interface UploadItem {
    file: File;
    // Folder-relative path to store the file under (e.g. 'myfolder/sub/fid').
    // For a plain file selection this is just the file name.
    path: string;
}

// A batch is closed once it reaches either limit.
export const MAX_BATCH_BYTES = 1024 * 1024 * 1024;
export const MAX_BATCH_FILES = 200;
// How many upload requests may be in flight at once.
export const MAX_CONCURRENT_UPLOADS = 3;

export function planUploadBatches(items: UploadItem[],
                                  maxBytes: number = MAX_BATCH_BYTES,
                                  maxFiles: number = MAX_BATCH_FILES): UploadItem[][] {
    const batches: UploadItem[][] = [];
    let current: UploadItem[] = [];
    let currentBytes = 0;

    for (const item of items) {
        // Large files always travel alone, so a failure only costs that one file.
        if (item.file.size >= maxBytes) {
            batches.push([item]);
            continue;
        }
        if (current.length && (currentBytes + item.file.size > maxBytes || current.length >= maxFiles)) {
            batches.push(current);
            current = [];
            currentBytes = 0;
        }
        current.push(item);
        currentBytes += item.file.size;
    }
    if (current.length) {
        batches.push(current);
    }
    return batches;
}

// Estimate each file's percent complete from the progress of the whole multipart request. The
// files are sent in order, so file i is in flight once the bytes before it have been sent. The
// multipart framing adds a little overhead to `total`, so scale `loaded` to the file payload.
export function batchFilePercents(sizes: number[], loaded: number, total: number): number[] {
    const payload = sizes.reduce((sum, size) => sum + size, 0);
    const sent = total ? loaded * (payload / total) : 0;

    let offset = 0;
    return sizes.map(size => {
        const start = offset;
        offset += size;
        if (size === 0) {
            return sent >= start ? 100 : 0;
        }
        return Math.round(100 * Math.min(1, Math.max(0, (sent - start) / size)));
    });
}
