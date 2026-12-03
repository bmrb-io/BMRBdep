import {ComponentFixture, TestBed, waitForAsync} from '@angular/core/testing';

import {FileUploaderComponent} from './file-uploader.component';
import {HttpRequest, provideHttpClient} from '@angular/common/http';
import {HttpTestingController, provideHttpClientTesting, TestRequest} from '@angular/common/http/testing';
import {provideRouter} from '@angular/router';
import {ApiService} from '../api.service';
import {DataFileStore} from '../nmrstar/dataStore';
import {Entry} from '../nmrstar/entry';
import {MAX_BATCH_BYTES, UploadItem} from './upload-batches';

describe('FileUploaderComponent', () => {
    let component: FileUploaderComponent;
    let fixture: ComponentFixture<FileUploaderComponent>;

    beforeEach(waitForAsync(() => {
        TestBed.configureTestingModule({
            imports: [FileUploaderComponent],
            providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])]
        })
            .compileComponents();
    }));

    beforeEach(() => {
        fixture = TestBed.createComponent(FileUploaderComponent);
        component = fixture.componentInstance;
        fixture.detectChanges();
    });

    it('should create', () => {
        expect(component).toBeTruthy();
    });

    describe('uploading', () => {
        const uploadURL = (req: HttpRequest<unknown>) => req.method === 'POST' && req.url.endsWith('/test-entry/file');
        let http: HttpTestingController;
        let api: ApiService;
        let commits: string[];

        function item(path: string, size: number): UploadItem {
            const file = new File([], path.split('/').pop());
            Object.defineProperty(file, 'size', {value: size});
            return {file, path};
        }

        function sentPaths(request: TestRequest): string[] {
            return (request.request.body as FormData).getAll('file').map(f => (f as File).name);
        }

        function respond(request: TestRequest) {
            request.flush({filenames: sentPaths(request), changed: true, commit: 'c' + commits.length});
        }

        beforeEach(() => {
            http = TestBed.inject(HttpTestingController);
            api = TestBed.inject(ApiService);
            (api as any).cachedEntry = {entryID: 'test-entry'};
            spyOn(api, 'storeEntry');

            commits = [];
            component.entry = {
                dataStore: new DataFileStore([], []),
                addCommit: (commit: string) => commits.push(commit),
                updateUploadedData: () => {},
                refresh: () => {}
            } as unknown as Entry;
        });

        it('batches small files, keeping their folder paths', () => {
            component.enqueueUploads([item('exp/1/fid', 10), item('exp/1/pdata/1/procs', 5), item('notes.txt', 3)]);

            const request = http.expectOne(uploadURL);
            expect(sentPaths(request)).toEqual(['exp/1/fid', 'exp/1/pdata/1/procs', 'notes.txt']);
            expect(component.entry.dataStore.dataFiles.map(f => f.percent)).toEqual([0, 0, 0]);

            respond(request);
            expect(component.entry.dataStore.dataFiles.map(f => f.percent)).toEqual([100, 100, 100]);
            expect(commits).toEqual(['c0']);
            expect(api.storeEntry).toHaveBeenCalledTimes(1);
            http.verify();
        });

        it('limits concurrent requests and saves the entry once all are done', () => {
            component.enqueueUploads([1, 2, 3, 4].map(i => item(`big${i}`, MAX_BATCH_BYTES)));

            let inFlight = http.match(uploadURL);
            expect(inFlight.map(sentPaths)).toEqual([['big1'], ['big2'], ['big3']]);

            respond(inFlight[0]);
            const next = http.match(uploadURL);
            expect(next.map(sentPaths)).toEqual([['big4']]);
            expect(api.storeEntry).not.toHaveBeenCalled();

            inFlight = inFlight.slice(1).concat(next);
            inFlight.forEach(respond);
            expect(api.storeEntry).toHaveBeenCalledTimes(1);
            http.verify();
        });

        it('cancelling one file of an in-flight batch re-sends the rest', () => {
            component.enqueueUploads([item('a', 1), item('b', 1), item('c', 1)]);
            const first = http.expectOne(uploadURL);

            (component as any).cancelUpload('b');
            expect(first.cancelled).toBeTrue();

            const retry = http.expectOne(uploadURL);
            expect(sentPaths(retry)).toEqual(['a', 'c']);
            respond(retry);
            expect(api.storeEntry).toHaveBeenCalledTimes(1);
            http.verify();
        });

        it('cancelling a queued file drops it without disturbing in-flight uploads', () => {
            component.enqueueUploads([1, 2, 3, 4].map(i => item(`big${i}`, MAX_BATCH_BYTES)));
            const inFlight = http.match(uploadURL);

            (component as any).cancelUpload('big4');
            inFlight.forEach(respond);
            http.expectNone(uploadURL);
            expect(api.storeEntry).toHaveBeenCalledTimes(1);
            http.verify();
        });

        it('a failed batch removes only its own files', () => {
            component.enqueueUploads([item('big', MAX_BATCH_BYTES), item('small', 1)]);
            const [big, small] = http.match(uploadURL);

            big.flush(null, {status: 400, statusText: 'Bad Request'});
            respond(small);
            expect(component.entry.dataStore.dataFiles.map(f => f.fileName)).toEqual(['small']);
            expect(api.storeEntry).toHaveBeenCalledTimes(1);
        });
    });
});
