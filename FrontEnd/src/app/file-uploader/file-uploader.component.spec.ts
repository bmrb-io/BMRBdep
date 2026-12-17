import {ComponentFixture, TestBed} from '@angular/core/testing';
import {HttpErrorResponse, HttpEvent, HttpEventType, HttpResponse} from '@angular/common/http';
import {provideNoopAnimations} from '@angular/platform-browser/animations';
import {provideRouter} from '@angular/router';
import {Observable, Subject} from 'rxjs';

import {FileUploaderComponent} from './file-uploader.component';
import {DepositionPersistenceService, FileUploadResponse, UploadItem} from '../deposition-persistence.service';
import {MessagesService} from '../messages.service';
import {DataFileStore} from '../nmrstar/dataStore';
import {Entry} from '../nmrstar/entry';
import {MAX_BATCH_BYTES} from './upload-batches';

interface FakeRequest {
  paths: string[];
  events: Subject<HttpEvent<FileUploadResponse>>;
  cancelled: boolean;
}

describe('FileUploaderComponent uploads', () => {
  let fixture: ComponentFixture<FileUploaderComponent>;
  let component: FileUploaderComponent;
  let requests: FakeRequest[];
  let saves: number;
  let commits: string[];

  function item(path: string, size: number): UploadItem {
    const file = new File([], path.split('/').pop()!);
    Object.defineProperty(file, 'size', {value: size});
    return {file, path};
  }

  function open(): FakeRequest[] {
    return requests.filter(r => !r.cancelled && !r.events.isStopped);
  }

  function respond(request: FakeRequest) {
    request.events.next(new HttpResponse({body: {filenames: request.paths, changed: true, commit: 'c' + commits.length}}));
    request.events.complete();
  }

  beforeEach(async () => {
    requests = [];
    saves = 0;
    commits = [];
    const persistence = {
      entrySubject: new Subject<Entry | null>(),
      storeEntry: () => { saves += 1; },
      deleteFile: () => undefined,
      uploadFile: (items: UploadItem[]) => {
        const request: FakeRequest = {paths: items.map(i => i.path), events: new Subject(), cancelled: false};
        requests.push(request);
        return new Observable<HttpEvent<FileUploadResponse>>(observer => {
          const sub = request.events.subscribe(observer);
          return () => {
            // Unsubscribing before the request finished means the upload was aborted.
            if (!request.events.isStopped) {
              request.cancelled = true;
            }
            sub.unsubscribe();
          };
        });
      }
    };

    await TestBed.configureTestingModule({
      imports: [FileUploaderComponent],
      providers: [provideNoopAnimations(), provideRouter([]), {provide: DepositionPersistenceService, useValue: persistence}]
    }).compileComponents();

    fixture = TestBed.createComponent(FileUploaderComponent);
    component = fixture.componentInstance;
    component.entry = {
      dataStore: new DataFileStore([], []),
      deposited: false,
      emailValidated: true,
      addCommit: (commit: string) => commits.push(commit),
      updateUploadedData: () => undefined,
      refresh: () => undefined
    } as unknown as Entry;
  });

  it('batches small files, keeping their folder paths', () => {
    component.enqueueUploads([item('exp/1/fid', 10), item('exp/1/pdata/1/procs', 5), item('notes.txt', 3)]);

    expect(open().map(r => r.paths)).toEqual([['exp/1/fid', 'exp/1/pdata/1/procs', 'notes.txt']]);
    expect(component.entry.dataStore.dataFiles.map(f => f.percent)).toEqual([0, 0, 0]);

    open()[0].events.next({type: HttpEventType.UploadProgress, loaded: 18, total: 18});
    expect(component.entry.dataStore.dataFiles.map(f => f.percent)).toEqual([99, 99, 99]);

    respond(open()[0]);
    expect(component.entry.dataStore.dataFiles.map(f => f.percent)).toEqual([100, 100, 100]);
    expect(commits).toEqual(['c0']);
    expect(saves).toBe(1);
  });

  it('limits concurrent requests and saves the entry once all are done', () => {
    component.enqueueUploads([1, 2, 3, 4].map(i => item(`big${i}`, MAX_BATCH_BYTES)));
    expect(open().map(r => r.paths)).toEqual([['big1'], ['big2'], ['big3']]);

    respond(open()[0]);
    expect(open().map(r => r.paths)).toEqual([['big2'], ['big3'], ['big4']]);
    expect(saves).toBe(0);

    open().forEach(respond);
    expect(saves).toBe(1);
  });

  it('cancelling one file of an in-flight batch re-sends the rest', () => {
    component.enqueueUploads([item('a', 1), item('b', 1), item('c', 1)]);
    const first = open()[0];

    (component as unknown as {cancelUpload(name: string): void}).cancelUpload('b');
    expect(first.cancelled).toBe(true);
    expect(open().map(r => r.paths)).toEqual([['a', 'c']]);

    respond(open()[0]);
    expect(saves).toBe(1);
  });

  it('cancelling a queued file drops it without disturbing in-flight uploads', () => {
    component.enqueueUploads([1, 2, 3, 4].map(i => item(`big${i}`, MAX_BATCH_BYTES)));
    (component as unknown as {cancelUpload(name: string): void}).cancelUpload('big4');

    open().forEach(respond);
    expect(requests.length).toBe(3);
    expect(saves).toBe(1);
  });

  it('a failed batch removes only its own files', () => {
    component.enqueueUploads([item('big', MAX_BATCH_BYTES), item('small', 1)]);
    const [big, small] = open();

    big.events.error(new Error('400'));
    respond(small);
    expect(component.entry.dataStore.dataFiles.map(f => f.fileName)).toEqual(['small']);
    expect(saves).toBe(1);
  });

  it('shows why the server refused an upload', () => {
    const sendMessage = vi.spyOn(TestBed.inject(MessagesService), 'sendMessage');
    component.enqueueUploads([item('a.txt', 1)]);
    open()[0].events.error(new HttpErrorResponse({status: 413, error: {error: 'Out of space.'}}));
    expect(sendMessage.mock.lastCall![0].messageBody).toBe('Failed to upload the file a.txt: Out of space.');
  });

  it('does not offer uploads until the e-mail is validated', () => {
    const button = () => fixture.nativeElement.querySelector('#fileUploadButton') as HTMLButtonElement;
    component.entry.emailValidated = false;
    fixture.detectChanges();
    expect(button().disabled).toBe(true);
    expect(fixture.nativeElement.textContent).toContain('validate your e-mail');
  });
});
