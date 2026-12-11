import { Injectable, inject } from '@angular/core';
import { WodService } from './wod.service';

@Injectable({
  providedIn: 'root'
})
export class RemoteControlService {
  private wodService = inject(WodService);

  private resolveKey(event: KeyboardEvent): string {
    if (event.key && event.key !== 'Unidentified') {
      return event.key;
    }

    const code = event.keyCode;
    if (code >= 48 && code <= 57) return String(code - 48);
    if (code >= 96 && code <= 105) return String(code - 96);
    if (code === 37) return 'ArrowLeft';
    if (code === 39) return 'ArrowRight';
    if (code === 13) return 'Enter';
    if (code === 32) return ' ';
    if (code === 27) return 'Escape';
    if (code === 8) return 'Backspace';
    return '';
  }

  public handleKeyDown(event: KeyboardEvent): void {
    // Avoid triggering when user is typing in form inputs (e.g. in Admin view)
    const target = event.target as HTMLElement;
    if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable)) {
      return;
    }

    const key = this.resolveKey(event);
    if (!key) return;

    const consume = () => {
      event.preventDefault();
      event.stopPropagation();
    };

    if (key === '7') {
      consume();
      this.wodService.toggleMode('miraflores');
      return;
    }

    if (key === '8') {
      consume();
      this.wodService.toggleMode('calacoto');
      return;
    }

    if (key === '9') {
      consume();
      this.wodService.toggleMode('wgirls');
      return;
    }

    if (key === '0') {
      consume();
      this.wodService.toggleFullView();
      return;
    }

    if (this.wodService.isFullViewMode() && (key === 'Escape' || key === 'Backspace')) {
      consume();
      this.wodService.toggleFullView();
      return;
    }

    if (key >= '1' && key <= '6') {
      consume();
      const targetIndex = parseInt(key, 10) - 1;
      this.wodService.goToSlide(targetIndex);
      return;
    }

    if (key === 'ArrowLeft' || key === 'PageUp' || key === 'ChannelDown') {
      consume();
      this.wodService.prevSlide();
      return;
    }

    if (key === 'ArrowRight' || key === 'Enter' || key === ' ' || key === 'PageDown' || key === 'ChannelUp') {
      consume();
      this.wodService.nextSlide();
      return;
    }
  }
}
