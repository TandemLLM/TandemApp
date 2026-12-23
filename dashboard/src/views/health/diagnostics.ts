// <qse-diagnostics-dialog>: one-click sanitized diagnostic bundle export (P1.3).
// Calls POST /v1/fleet/diagnostics with privacy toggles and user note; falls back to a
// browser-only snapshot when the controller is unreachable.

import { html, nothing } from 'lit';
import { customElement, state } from 'lit/decorators.js';
import { describeError } from '../../api/client';
import { fleet, type DiagnosticsBundle } from '../../api/fleet';
import { LightElement } from '../../ui/base';
import { icon } from '../../ui/bits';

@customElement('qse-diagnostics-dialog')
export class QseDiagnosticsDialog extends LightElement {
  @state() private isOpen = false;
  @state() private includeLogs = true;
  @state() private includeNetwork = false;
  @state() private note = '';
  @state() private loading = false;
  @state() private bundle: DiagnosticsBundle | null = null;
  @state() private fallbackText = '';
  @state() private error = '';
  @state() private copied = '';

  private get dialog(): HTMLDialogElement | null {
    return this.querySelector('dialog');
  }

  open(): void {
    this.isOpen = true;
    this.error = '';
    this.copied = '';
    this.fallbackText = '';
    void this.updateComplete.then(() => {
      if (this.dialog && !this.dialog.open) this.dialog.showModal();
    });
    void this.collect();
  }

  close(): void {
    this.isOpen = false;
    if (this.dialog?.open) this.dialog.close();
  }

  private async collect(): Promise<void> {
    this.loading = true;
    this.error = '';
    this.copied = '';
    this.fallbackText = '';
    try {
      this.bundle = await fleet.diagnostics({
        include_logs: this.includeLogs,
        include_network_details: this.includeNetwork,
        note: this.note.trim() || undefined,
      });
    } catch (e) {
      const d = describeError(e);
      this.bundle = null;
      this.error = `Controller did not return a bundle (${d.message}). A browser-side fallback snapshot is ready below.`;
      const safeNote = this.note
        .trim()
        .replace(/(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+/gi, '[redacted]')
        .replace(/sk-[A-Za-z0-9_-]{8,}/g, '[redacted]')
        .replace(/(?:token|password|secret|api[_-]?key)\s*[:=]\s*[^\s,;]+/gi, '[redacted]');
      this.fallbackText = [
        '### TandemApp Browser Diagnostics (Controller Unreachable)',
        `- Generated: ${new Date().toISOString()}`,
        this.includeNetwork ? `- Location: ${location.href}` : `- Route: ${location.hash || '#/health'}`,
        `- Error: ${d.message}`,
        safeNote ? `- Note: ${safeNote}` : '',
      ]
        .filter(Boolean)
        .join('\n');
    } finally {
      this.loading = false;
    }
  }

  private async copyMarkdown(): Promise<void> {
    const text = this.bundle?.markdown ?? this.fallbackText;
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      this.copied = 'Copied Markdown summary to clipboard.';
    } catch {
      this.copied = 'Clipboard write was blocked; select and copy the preview below.';
    }
  }

  private downloadJson(): void {
    const payload = this.bundle ?? { generated_at: new Date().toISOString(), fallback_markdown: this.fallbackText, error: this.error };
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `tandem-diagnostics-${new Date().toISOString().replace(/[:.]/g, '-')}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  render() {
    const preview = this.bundle?.markdown ?? this.fallbackText;
    return html`<dialog class="act-dialog diag-dialog" aria-labelledby="diag-title" data-dialog="diagnostics" @close=${() => (this.isOpen = false)}>
      ${this.isOpen
        ? html`<div class="act-body">
            <header class="act-head">
              <h2 id="diag-title">Export diagnostics</h2>
              <button type="button" class="btn btn-ghost btn-icon" aria-label="Close" @click=${() => this.close()}>${icon('x')}</button>
            </header>
            <p class="small muted">Builds a sanitized support bundle with secrets, tokens, keys, and prompt text stripped. Review before sharing.</p>
            <div class="diag-opts">
              <label class="small"><input type="checkbox" data-diag-logs .checked=${this.includeLogs} @change=${(e: Event) => ((this.includeLogs = (e.target as HTMLInputElement).checked), void this.collect())} /> Include recent redacted logs</label>
              <label class="small"><input type="checkbox" data-diag-net .checked=${this.includeNetwork} @change=${(e: Event) => ((this.includeNetwork = (e.target as HTMLInputElement).checked), void this.collect())} /> Include LAN IP / network details</label>
            </div>
            <label class="field">
              <span>Optional note for the issue report</span>
              <input data-diag-note placeholder="What were you trying to do?" .value=${this.note} @input=${(e: Event) => (this.note = (e.target as HTMLInputElement).value)} @change=${() => void this.collect()} />
            </label>
            ${this.error ? html`<p class="small warn-ink" role="status">${this.error}</p>` : nothing}
            ${this.loading ? html`<div class="skeleton" style="height:140px"></div>` : preview ? html`<pre class="diag-preview xs" data-diag-preview>${preview}</pre>` : nothing}
            ${this.copied ? html`<p class="xs ok-ink" role="status">${this.copied}</p>` : nothing}
            <footer class="act-foot">
              <button type="button" class="btn btn-ghost" @click=${() => this.close()}>Close</button>
              <button type="button" class="btn" data-diag-copy ?disabled=${this.loading || !preview} @click=${() => void this.copyMarkdown()}>Copy Markdown</button>
              <button type="button" class="btn btn-primary" data-diag-download ?disabled=${this.loading || !preview} @click=${() => this.downloadJson()}>Download JSON</button>
            </footer>
          </div>`
        : nothing}
    </dialog>`;
  }
}

declare global {
  interface HTMLElementTagNameMap {
    'qse-diagnostics-dialog': QseDiagnosticsDialog;
  }
}
