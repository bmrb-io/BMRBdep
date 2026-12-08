import {Component, inject, ChangeDetectionStrategy} from '@angular/core';
import {
  MAT_DIALOG_DATA, MatDialogActions, MatDialogContent, MatDialogRef, MatDialogTitle
} from '@angular/material/dialog';
import {MatRadioButton, MatRadioGroup} from '@angular/material/radio';
import {MatButton} from '@angular/material/button';
import {FormsModule} from '@angular/forms';

export interface UnlockAccessDialogData {
  // The deposition's contact-person e-mail addresses, as reported by /unlock-status.
  emails: string[];
}

/**
 * Asks a depositor who isn't signed in as a contact person which contact e-mail address to send an
 * unlock sign-in link to. Closes with the chosen address, or undefined if cancelled.
 */
@Component({
  selector: 'app-unlock-access-dialog',
  templateUrl: './unlock-access-dialog.component.html',
  styleUrls: ['./unlock-access-dialog.component.css'],
  standalone: true,
  changeDetection: ChangeDetectionStrategy.Eager,
  imports: [MatDialogTitle, MatDialogContent, MatDialogActions, MatRadioGroup, MatRadioButton, MatButton, FormsModule]
})
export class UnlockAccessDialogComponent {
  dialogRef = inject<MatDialogRef<UnlockAccessDialogComponent, string>>(MatDialogRef);
  data = inject<UnlockAccessDialogData>(MAT_DIALOG_DATA);

  // Preselect when there's only one choice; otherwise make the depositor pick deliberately.
  selected: string | null = this.data.emails.length === 1 ? this.data.emails[0] : null;
}
