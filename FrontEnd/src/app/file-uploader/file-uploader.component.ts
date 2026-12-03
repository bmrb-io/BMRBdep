import {Component, ElementRef, Input, OnDestroy, OnInit, ViewChild} from '@angular/core';
import {ApiService} from '../api.service';
import {HttpEventType, HttpResponse} from '@angular/common/http';
import {Message, MessagesService, MessageType} from '../messages.service';
import {Entry} from '../nmrstar/entry';
import {environment} from '../../environments/environment';
import {ActivatedRoute, Params, RouterLink} from '@angular/router';
import {Subscription} from 'rxjs';
import {DataFile} from '../nmrstar/dataStore';
import {
    batchFilePercents,
    MAX_CONCURRENT_UPLOADS,
    planUploadBatches,
    UploadItem
} from './upload-batches';
import {ConfirmationDialogComponent} from '../confirmation-dialog/confirmation-dialog.component';
import {MatDialog, MatDialogRef} from '@angular/material/dialog';
import {MatButton} from '@angular/material/button';
import {MatProgressBar} from '@angular/material/progress-bar';

@Component({
    selector: 'app-file-uploader',
    templateUrl: './file-uploader.component.html',
    styleUrls: ['./file-uploader.component.scss'],
    imports: [MatButton, RouterLink, MatProgressBar]
})
export class FileUploaderComponent implements OnInit, OnDestroy {

    @Input() entry: Entry;
    @ViewChild('inputFile') fileUploadElement: ElementRef;
    serverURL: String = null;
    showCategoryLink: boolean;
    // Maps the path of each file that is queued or uploading to the batch carrying it.
    uploadSubscriptionDict$: Record<string, UploadBatch>;
    subscription$: Subscription;
    public activeUploads: number;
    private uploadQueue: UploadBatch[];
    private dialogRef: MatDialogRef<ConfirmationDialogComponent>;

    constructor(private api: ApiService,
                private messagesService: MessagesService,
                private route: ActivatedRoute,
                private dialog: MatDialog) {
        this.showCategoryLink = true;
        this.uploadSubscriptionDict$ = {};
        this.activeUploads = 0;
        this.uploadQueue = [];
    }

    ngOnInit() {
        this.serverURL = environment.serverURL;
        this.subscription$ = this.route.params.subscribe({
            next: (params: Params) => {
                if (params['saveframe_category'] === 'deposited_data_files') {
                    this.showCategoryLink = false;
                }
            }
        });

        this.subscription$.add(this.api.entrySubject.subscribe({
            next: entry => {
                if (entry) {
                    for (const file of entry.dataStore.dataFiles) {
                        if (entry.deposited) {
                            file.control.disable();
                        } else {
                            file.control.enable();
                        }
                    }
                }
            }
        }));
    }

    ngOnDestroy() {
        if (this.subscription$) {
            this.subscription$.unsubscribe();
        }
    }

    openInput() {
        this.fileUploadElement.nativeElement.click();
    }

    updateAndSaveDataFiles() {
        this.entry.updateUploadedData();
        this.entry.refresh();
        this.api.storeEntry(true);
    }

    // At the drag drop area
    // (drop)="onDropFile($event)"
    onDropFile(event: DragEvent) {
        event.preventDefault();
        if (this.entry && !this.entry.deposited) {
            this.processUploadEventAndUpload(event);
        }
    }

    // At the drag drop area
    // (dragover)="onDragOverFile($event)"
    onDragOverFile(event) {
        event.stopPropagation();
        event.preventDefault();
    }

    // At the file input element
    // (change)="selectFile($event)"
    selectFile(event) {
        this.uploadFiles(event.target.files);
        this.fileUploadElement.nativeElement.value = '';
    }

    logFileUploadSaveframe() {
        console.log(this.entry.getLoopsByCategory('_Upload_data')[0]);
    }

    processUploadEventAndUpload(event: DragEvent) {
        const items = event.dataTransfer.items;
        if (!items.length || (typeof items[0].webkitGetAsEntry !== 'function' &&
            typeof (items[0] as any).getAsEntry !== 'function')) {
            // Fall back to just uploading the top level files
            this.uploadFiles(event.dataTransfer.files);
            return;
        }

        // Grab the FileSystemEntry roots synchronously - the DataTransferItemList is
        // only valid for the duration of the drop event handler.
        const roots = [];
        for (let i = 0; i < items.length; i++) {
            let entry = null;
            try {
                entry = items[i].webkitGetAsEntry();
            } catch {
                try {
                    entry = (items[i] as any).getAsEntry();
                } catch {
                    // Help the compiler not get upset about the current lack of getAsEntry()
                    console.error('In theory, this error state is impossible.');
                }
            }
            if (entry) {
                roots.push(entry);
            }
        }

        // Walk the whole tree first, so the files can be packed into batches.
        Promise.all(roots.map(entry => this.collectFileTree(entry, '')))
            .then(nested => this.enqueueUploads([].concat(...nested)));
    }

    collectFileTree(item, path: string): Promise<UploadItem[]> {
        // Recursively walk a dropped File/Directory tree, resolving to every file found along with
        // its folder-relative path. The FileSystemEntry APIs are callback based, so promisify them.

        if (item.isFile) {
            return new Promise<UploadItem[]>(resolve => {
                item.file(
                    (file: File) => {
                        // Don't upload hidden files, this will just confuse the user
                        resolve(file.name.startsWith('.') ? [] : [{file: file, path: path + file.name}]);
                    },
                    () => resolve([]));
            });
        } else if (item.isDirectory) {
            const dirReader = item.createReader();
            const dirPath = path + item.name + '/';

            // readEntries() returns a directory in batches (~100 entries), so it must be called
            // repeatedly until it yields an empty array, or files in large folders are lost.
            const readAllEntries = (): Promise<any[]> => new Promise(resolve => {
                const all = [];
                const readBatch = () => {
                    dirReader.readEntries(
                        entries => {
                            if (entries.length === 0) {
                                resolve(all);
                            } else {
                                all.push(...entries);
                                readBatch();
                            }
                        },
                        () => resolve(all));
                };
                readBatch();
            });

            return readAllEntries()
                .then(entries => Promise.all(entries.map(entry => this.collectFileTree(entry, dirPath))))
                .then(nested => [].concat(...nested));
        }
        return Promise.resolve([]);
    }

    uploadFiles(files: FileList) {
        const items: UploadItem[] = [];
        for (let i = 0; i < files.length; i++) {
            if (!files[i].size) {
                this.messagesService.sendMessage(new Message(`It appears that you attempted to upload one or more folders or zero byte
        files. At the current time, uploading folders is only supported on modern browsers, and only via "drag and drop". Please either use
        a newer browser and drag and drop your folder(s), or tar or zip up your directory and then upload it. Uploading multiple files is
        supported in all browsers.`,
                    MessageType.NotificationMessage));
                continue;
            }
            items.push({file: files[i], path: files[i].webkitRelativePath || files[i].name});
        }
        this.enqueueUploads(items);
    }

    enqueueUploads(items: UploadItem[]) {
        for (const batchItems of planUploadBatches(items)) {
            this.queueBatch(batchItems);
        }
        this.startQueuedUploads();
    }

    private queueBatch(items: UploadItem[]) {
        // Register every file in the data store up front, so each gets a row (and a progress bar)
        // straight away, even while its batch waits in the queue.
        const batch: UploadBatch = {items, dataFiles: items.map(item => this.entry.dataStore.addFile(item.path))};
        for (const item of items) {
            this.uploadSubscriptionDict$[item.path] = batch;
        }
        this.uploadQueue.push(batch);
    }

    private startQueuedUploads() {
        while (this.activeUploads < MAX_CONCURRENT_UPLOADS && this.uploadQueue.length) {
            this.startBatch(this.uploadQueue.shift());
        }
    }

    private startBatch(batch: UploadBatch) {
        const sizes = batch.items.map(item => item.file.size);

        this.activeUploads += 1;
        batch.subscription = this.api.uploadFiles(batch.items)
            .subscribe({
                next: event => {
                    if (event.type === HttpEventType.UploadProgress) {
                        const percents = batchFilePercents(sizes, event.loaded, event.total);
                        batch.dataFiles.forEach((dataFile, i) => {
                            // Hold at 99% until the server confirms the file is stored - 100% shows the download link.
                            dataFile.percent = Math.min(percents[i], 99);
                        });
                    } else if (event instanceof HttpResponse) {
                        this.entry.addCommit(event.body['commit'] as string);
                        const filenames: string[] = event.body['filenames'];
                        batch.dataFiles.forEach((dataFile, i) => {
                            dataFile.percent = 100;
                            // The server may have sanitized the name; adopt whatever it stored.
                            if (filenames[i]) {
                                this.entry.dataStore.updateName(dataFile, filenames[i]);
                            }
                        });
                        if (!event.body['changed']) {
                            const what = batch.items.length === 1 ? `The file '${filenames[0]}' was` :
                                `These ${batch.items.length} files were`;
                            this.messagesService.sendMessage(new Message(`${what} already present on
                the server with the same contents.`, MessageType.NotificationMessage));
                        }
                    }
                },
                error: () => {
                    for (const dataFile of batch.dataFiles) {
                        this.entry.dataStore.deleteFile(dataFile.fileName);
                    }
                    const what = batch.items.length === 1 ? `file ${batch.items[0].path}` : `${batch.items.length} files`;
                    this.messagesService.sendMessage(new Message(`Failed to upload ${what}, please retry.`,
                        MessageType.ErrorMessage, 15000));
                    this.finishBatch(batch);
                },
                complete: () => {
                    this.finishBatch(batch);
                }
            });
    }

    private finishBatch(batch: UploadBatch) {
        for (const item of batch.items) {
            if (this.uploadSubscriptionDict$[item.path] === batch) {
                delete this.uploadSubscriptionDict$[item.path];
            }
        }
        this.activeUploads -= 1;
        this.startQueuedUploads();
        if (this.activeUploads === 0 && !this.uploadQueue.length) {
            this.updateAndSaveDataFiles();
        }
    }

    private cancelUpload(fileName: string) {
        // Stop uploading a single file, without losing the other files sharing its batch.
        const batch = this.uploadSubscriptionDict$[fileName];
        delete this.uploadSubscriptionDict$[fileName];

        const index = batch.items.findIndex(item => item.path === fileName);
        const remaining = batch.items.filter((item, i) => i !== index);
        const remainingDataFiles = batch.dataFiles.filter((dataFile, i) => i !== index);

        if (!batch.subscription) {
            // Still queued: just drop the file from its batch.
            batch.items = remaining;
            batch.dataFiles = remainingDataFiles;
            if (!remaining.length) {
                this.uploadQueue.splice(this.uploadQueue.indexOf(batch), 1);
            }
            return;
        }

        // In flight: abort the request and send the rest of the batch again, ahead of the queue.
        batch.subscription.unsubscribe();
        if (remaining.length) {
            const retry: UploadBatch = {items: remaining, dataFiles: remainingDataFiles};
            for (const item of remaining) {
                this.uploadSubscriptionDict$[item.path] = retry;
            }
            this.uploadQueue.unshift(retry);
        }
        this.finishBatch(batch);
    }

    deleteFile(fileName: string): void {

        this.dialogRef = this.dialog.open(ConfirmationDialogComponent, {
            disableClose: false
        });
        this.dialogRef.componentInstance.confirmMessage = `Are you sure you want to delete the file '${fileName}'?`;

        this.dialogRef.afterClosed().subscribe({
            next: result => {
                if (result) {
                    if (fileName in this.uploadSubscriptionDict$) {
                        this.cancelUpload(fileName);
                        this.api.deleteFile(fileName, true);
                    } else {
                        this.api.deleteFile(fileName);
                    }
                }
                this.dialogRef = null;
            }
        });
    }
}

interface UploadBatch {
    items: UploadItem[];
    // The data store row for each item, in the same order.
    dataFiles: DataFile[];
    // Set once the batch's request has been started.
    subscription?: Subscription;
}
