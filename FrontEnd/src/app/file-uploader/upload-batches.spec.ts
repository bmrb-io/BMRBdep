import {batchFilePercents, planUploadBatches, UploadItem} from './upload-batches';

function item(path: string, size: number): UploadItem {
    // Only the size matters for planning, so avoid allocating real file contents.
    const file = new File([], path.split('/').pop());
    Object.defineProperty(file, 'size', {value: size});
    return {file, path};
}

function paths(batches: UploadItem[][]): string[][] {
    return batches.map(batch => batch.map(i => i.path));
}

describe('planUploadBatches', () => {
    it('packs small files into one batch, preserving order and paths', () => {
        const items = [item('exp/1/fid', 10), item('exp/1/acqus', 5), item('exp/2/fid', 10)];
        expect(paths(planUploadBatches(items, 100, 10))).toEqual([['exp/1/fid', 'exp/1/acqus', 'exp/2/fid']]);
    });

    it('sends files at or above the byte cap on their own', () => {
        const items = [item('a', 10), item('big', 100), item('b', 10), item('huge', 500)];
        expect(paths(planUploadBatches(items, 100, 10))).toEqual([['big'], ['huge'], ['a', 'b']]);
    });

    it('starts a new batch rather than exceeding the byte cap', () => {
        const items = [item('a', 60), item('b', 30), item('c', 20), item('d', 99)];
        expect(paths(planUploadBatches(items, 100, 10))).toEqual([['a', 'b'], ['c'], ['d']]);
    });

    it('starts a new batch once the file count cap is reached', () => {
        const items = [item('a', 1), item('b', 1), item('c', 1), item('d', 1), item('e', 1)];
        expect(paths(planUploadBatches(items, 100, 2))).toEqual([['a', 'b'], ['c', 'd'], ['e']]);
    });

    it('returns no batches for no files', () => {
        expect(planUploadBatches([], 100, 10)).toEqual([]);
    });
});

describe('batchFilePercents', () => {
    it('fills files in the order they are sent', () => {
        // 300 payload bytes, 30 bytes of multipart framing.
        expect(batchFilePercents([100, 200], 0, 330)).toEqual([0, 0]);
        expect(batchFilePercents([100, 200], 55, 330)).toEqual([50, 0]);
        expect(batchFilePercents([100, 200], 220, 330)).toEqual([100, 50]);
        expect(batchFilePercents([100, 200], 330, 330)).toEqual([100, 100]);
    });

    it('handles zero-byte files and an unknown total', () => {
        expect(batchFilePercents([0, 100], 0, 110)).toEqual([100, 0]);
        expect(batchFilePercents([100], 50, 0)).toEqual([0]);
    });
});
