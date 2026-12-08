import {Component, inject, ChangeDetectionStrategy} from '@angular/core';
import {MatDialogActions, MatDialogContent, MatDialogRef, MatDialogTitle} from '@angular/material/dialog';
import {MatFormField, MatLabel} from '@angular/material/select';
import {MatInput} from '@angular/material/input';
import {FormsModule} from '@angular/forms';
import {MatButton} from '@angular/material/button';

@Component({
  selector: 'app-confirmation-dialog',
  templateUrl: 'confirmation-dialog.component.html',
  styleUrls: ['./confirmation-dialog.component.scss'],
  standalone: true,
  changeDetection: ChangeDetectionStrategy.Eager,
  imports: [MatDialogTitle, MatDialogContent, MatFormField, MatLabel, MatInput, FormsModule, MatDialogActions, MatButton]
})
export class ConfirmationDialogComponent {
  dialogRef = inject<MatDialogRef<ConfirmationDialogComponent>>(MatDialogRef);

  public title = 'Confirm Action';
  public confirmMessage = '';
  public proceedMessage: string;
  // Set to null to show a single-button (informational) dialog.
  public cancelMessage: string | null;
  public inputBoxText: string | null;
  public name = '';

  constructor() {
    this.proceedMessage = 'Proceed';
    this.cancelMessage = 'Cancel';
    this.inputBoxText = null;
  }
}
