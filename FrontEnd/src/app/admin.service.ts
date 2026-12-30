import {inject, Injectable} from '@angular/core';
import {HttpClient, HttpErrorResponse} from '@angular/common/http';
import {Observable, of, throwError} from 'rxjs';
import {catchError} from 'rxjs/operators';
import {environment} from '../environments/environment';
import {ApiErrorHandler} from './api-error-handler.service';

export interface AdminDeposition {
  deposition_id: string;
  nickname: string | null;
  author_emails: string[];
  author_orcids: string[];
  author_names: string[];
  bmrbnum: number | null;
  creation_date: string | null;
  email_validated: boolean;
  entry_deposited: boolean;
  // Whether a deposited entry can still be unlocked (ETS status still 'nd', i.e. annotation has
  // not begun). Mirrors the depositor-facing unlock-status gate.
  unlockable: boolean;
}

export interface UnlockResponse {
  commit: string;
  entry_deposited: boolean;
}

export interface ValidateEmailResponse {
  commit: string;
  email_validated: boolean;
}

export interface MailMessage {
  // Unix time, in seconds. When it was queued, or for a failure, when it failed.
  at: number;
  recipients: string[];
  subject: string;
  error: string | null;
}

export interface MailStatus {
  problem: string | null;
  // Why the server can't connect to the mail relay, if it can't
  relay_error: string | null;
  waiting: MailMessage[];
  failures: MailMessage[];
}

@Injectable({providedIn: 'root'})
export class AdminService {
  private http = inject(HttpClient);
  private errorHandler = inject(ApiErrorHandler);

  search(query: string): Observable<AdminDeposition[]> {
    const apiEndPoint = `${environment.serverURL}/admin/search`;
    return this.http.get<AdminDeposition[]>(apiEndPoint, {
      params: {q: query},
      withCredentials: true,
    }).pipe(
      catchError((error: HttpErrorResponse) => {
        this.errorHandler.handle(error);
        return of([]);
      })
    );
  }

  mailStatus(): Observable<MailStatus | null> {
    return this.http.get<MailStatus>(`${environment.serverURL}/admin/mail`, {withCredentials: true}).pipe(
      catchError((error: HttpErrorResponse) => {
        this.errorHandler.handle(error);
        return of(null);
      })
    );
  }

  unlockDeposition(depositionId: string): Observable<UnlockResponse> {
    const apiEndPoint = `${environment.serverURL}/admin/deposition/${depositionId}/unlock`;
    return this.http.post<UnlockResponse>(apiEndPoint, {}, {withCredentials: true})
      .pipe(
        catchError((error: HttpErrorResponse) => {
          this.errorHandler.handle(error);
          return throwError(() => error);
        })
      );
  }

  validateEmail(depositionId: string): Observable<ValidateEmailResponse> {
    const apiEndPoint = `${environment.serverURL}/admin/deposition/${depositionId}/validate-email`;
    return this.http.post<ValidateEmailResponse>(apiEndPoint, {}, {withCredentials: true})
      .pipe(
        catchError((error: HttpErrorResponse) => {
          this.errorHandler.handle(error);
          return throwError(() => error);
        })
      );
  }
}
