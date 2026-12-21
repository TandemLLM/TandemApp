// <qse-ocr-compose>: Multi-Model OCR & Document Intelligence workspace inside Fleet -> OCR.
// Lazy-loaded chunk with presets, 1-3 ordered OCR model picker, async stage progress,
// PDF + Markdown synchronized preview, editable Markdown, per-model source diff, discrepancy
// review & manual resolution, and .md/.json downloads.

import { html, nothing, type TemplateResult } from 'lit';
import { customElement, property, state } from 'lit/decorators.js';
import { describeError } from '../api/client';
import {
  ocrApi,
  type ComposeDiscrepancy,
  type ComposeJobStatus,
  type ComposeResult,
  type OcrModelStatus,
  type OcrProfilesResponse,
} from '../api/ocr';
import { compact, fixed, ms } from '../lib/format';
import { LightElement } from '../ui/base';
import { copyButton, emptyState, icon, panel, statTile } from '../ui/bits';

type Preset = 'recommended' | 'fast' | 'visual' | 'custom';
type ResTab = 'split' | 'raw' | 'meta' | 'sources' | 'discrepancies' | 'stats';

function downloadText(filename: string, text: string, mime = 'text/markdown;charset=utf-8'): void {
  const blob = new Blob([text], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}

@customElement('qse-ocr-compose')
export class QseOcrCompose extends LightElement {
  @property({ attribute: false }) models: OcrModelStatus[] = [];

  @state() private profiles: OcrProfilesResponse | null = null;
  @state() private preset: Preset = 'recommended';
  @state() private model1 = 'lightonocr-3-4b';
  @state() private model2 = 'ocria-1';
  @state() private model3 = '';
  @state() private composerModel = 'TandemLLM';
  @state() private composerInput = 'text_only';
  @state() private reasoningEffort = 'high';
  @state() private pagesSpec = '';
  @state() private language = 'auto';
  @state() private profile = 'familienablage';
  @state() private hintPerson = '';
  @state() private hintCategory = '';
  @state() private hintSubcategory = '';

  @state() private verify = false;
  @state() private targetedReocr = false;
  @state() private detectHandwriting = true;
  @state() private detectCheckboxes = true;
  @state() private preserveTables = true;
  @state() private generateSummary = true;
  @state() private generateFrontmatter = true;
  @state() private returnSources = true;
  @state() private allowPartial = false;
  @state() private showAdvanced = false;
  @state() private existingMd = '';
  @state() private mergeStrategy = 'preserve_user_content';

  @state() private file: File | null = null;
  @state() private fileUrl: string | null = null;
  @state() private job: ComposeJobStatus | null = null;
  @state() private result: ComposeResult | null = null;
  @state() private editedMd = '';
  @state() private err: string | null = null;
  @state() private resTab: ResTab = 'split';
  @state() private selectedPageIdx = 0;
  @state() private sevFilter: string = 'all';

  private pollTimer: ReturnType<typeof setInterval> | null = null;
  private mount = 0;
  private mounted = false;
  private composeSeq = 0;

  connectedCallback(): void {
    super.connectedCallback();
    this.mounted = true;
    this.mount += 1;
    void this.loadProfiles();
  }

  disconnectedCallback(): void {
    this.mounted = false;
    this.mount += 1;
    this.composeSeq += 1;
    super.disconnectedCallback();
    this.stopPoll();
    if (this.fileUrl) {
      URL.revokeObjectURL(this.fileUrl);
      this.fileUrl = null;
    }
  }

  private async loadProfiles(): Promise<void> {
    const mount = this.mount;
    try {
      const p = await ocrApi.profiles();
      if (mount !== this.mount || !this.mounted) return;
      this.profiles = p;
      if (p.composer?.model) this.composerModel = p.composer.model;
    } catch {
      /* non-fatal; defaults apply */
    }
  }

  private stopPoll(): void {
    if (this.pollTimer) {
      clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
  }

  private applyPreset(p: Preset): void {
    this.preset = p;
    if (p === 'recommended') {
      this.model1 = 'lightonocr-3-4b';
      this.model2 = 'ocria-1';
      this.model3 = '';
      this.composerInput = 'text_only';
      this.reasoningEffort = 'high';
      this.verify = false;
      this.targetedReocr = false;
    } else if (p === 'fast') {
      this.model1 = 'lightonocr-3-1b';
      this.model2 = '';
      this.model3 = '';
      this.composerInput = 'text_only';
      this.reasoningEffort = 'medium';
      this.verify = false;
      this.targetedReocr = false;
    } else if (p === 'visual') {
      this.model1 = 'lightonocr-3-4b';
      this.model2 = 'ocria-1';
      this.model3 = '';
      this.composerInput = 'with_images';
      this.reasoningEffort = 'high';
      this.verify = true;
      this.targetedReocr = true;
    }
  }

  private selectedModels(): string[] {
    const out: string[] = [];
    for (const m of [this.model1, this.model2, this.model3]) {
      if (m && !out.includes(m)) out.push(m);
    }
    return out;
  }

  private onFileChange(f: File | null): void {
    if (this.fileUrl) URL.revokeObjectURL(this.fileUrl);
    this.file = f;
    this.fileUrl = f ? URL.createObjectURL(f) : null;
  }

  private async startCompose(e: Event, overridePages?: string): Promise<void> {
    e.preventDefault();
    if (!this.mounted) return;
    if (!this.file) return;
    const mods = this.selectedModels();
    if (!mods.length) {
      this.err = 'Select at least one OCR model.';
      return;
    }
    const mount = this.mount;
    const seq = ++this.composeSeq;
    this.stopPoll();
    this.err = null;
    this.result = null;
    const hints: Record<string, string> = {};
    if (this.hintPerson.trim()) hints.person = this.hintPerson.trim();
    if (this.hintCategory.trim()) hints.category = this.hintCategory.trim();
    if (this.hintSubcategory.trim()) hints.subcategory = this.hintSubcategory.trim();

    try {
      const job = await ocrApi.composeSubmit({
        file: this.file,
        models: mods,
        composer_model: this.composerModel,
        composer_input: this.composerInput,
        reasoning_effort: this.reasoningEffort,
        temperature: 0.0,
        pages: overridePages ?? this.pagesSpec,
        language: this.language,
        profile: this.profile,
        metadata_hints: hints,
        verify: this.verify,
        targeted_reocr: this.targetedReocr,
        detect_handwriting: this.detectHandwriting,
        detect_corrections: this.detectHandwriting,
        detect_checkboxes: this.detectCheckboxes,
        preserve_tables: this.preserveTables,
        generate_summary: this.generateSummary,
        generate_frontmatter: this.generateFrontmatter,
        return_sources: this.returnSources,
        return_discrepancies: true,
        return_page_markdown: true,
        allow_partial_results: this.allowPartial,
        existing_markdown: this.existingMd,
        merge_strategy: this.mergeStrategy,
      });
      if (mount !== this.mount || seq !== this.composeSeq || !this.mounted) return;
      this.stopPoll();
      this.job = job;
      this.pollTimer = setInterval(() => void this.pollJob(job.id, mount, seq), 1500);
    } catch (ex) {
      if (mount !== this.mount || seq !== this.composeSeq || !this.mounted) return;
      this.err = describeError(ex).message;
    }
  }

  private async pollJob(jobId: string, mount = this.mount, seq = this.composeSeq): Promise<void> {
    const current = () => mount === this.mount && seq === this.composeSeq && this.mounted && this.job?.id === jobId;
    try {
      const st = await ocrApi.composeStatus(jobId);
      if (!current()) return;
      this.job = st;
      if (st.stage === 'COMPLETED' || st.stage === 'COMPLETED_WITH_WARNINGS') {
        this.stopPoll();
        const res = await ocrApi.composeResult(jobId);
        if (!current()) return;
        this.result = res;
        this.editedMd = res.markdown;
        this.selectedPageIdx = res.document.processed_pages[0] ?? 0;
        this.dispatchEvent(new CustomEvent('ocr-compose-done', { bubbles: true, composed: true }));
      } else if (st.stage === 'FAILED' || st.stage === 'CANCELLED') {
        this.stopPoll();
        this.err = st.error?.message || `Job ${st.status}`;
      }
    } catch (ex) {
      if (!current()) return;
      this.stopPoll();
      this.err = describeError(ex).message;
    }
  }

  private async cancelJob(): Promise<void> {
    if (!this.mounted || !this.job) return;
    const jobId = this.job.id;
    const mount = this.mount;
    const seq = ++this.composeSeq;
    this.stopPoll();
    try {
      await ocrApi.composeCancel(jobId);
      if (mount !== this.mount || seq !== this.composeSeq || !this.mounted || this.job?.id !== jobId) return;
      this.job = { ...this.job, stage: 'CANCELLED', status: 'cancelled' };
    } catch (ex) {
      if (mount !== this.mount || seq !== this.composeSeq || !this.mounted || this.job?.id !== jobId) return;
      this.err = describeError(ex).message;
    }
  }

  private applyManualResolution(d: ComposeDiscrepancy, chosenValue: string): void {
    // Allow user to apply chosen candidate value into the editable Markdown & mark locally resolved
    const otherVals = d.candidates
      .map((c) => (typeof c.value === 'string' ? c.value : ''))
      .filter((v) => v && v !== chosenValue);
    let next = this.editedMd;
    for (const ov of otherVals) {
      if (next.includes(ov)) {
        next = next.replace(ov, chosenValue);
        break;
      }
    }
    this.editedMd = next;
    d.resolution = { status: 'resolved', selected_value: chosenValue, method: 'manual_user_override' };
    this.requestUpdate();
  }

  render(): TemplateResult {
    const enabledModels = this.models.filter((m) => m.enabled !== false);
    const activeJob =
      this.job && !['COMPLETED', 'COMPLETED_WITH_WARNINGS', 'FAILED', 'CANCELLED'].includes(this.job.stage);
    const efforts = this.profiles?.composer?.effort_levels ?? ['off', 'low', 'medium', 'high', 'xhigh'];
    const categories = this.profiles?.profiles?.[0]?.categories ?? [];

    return html`
      ${panel(
        'Multi-Model OCR & Document Intelligence',
        html`
          <div class="ocr-bar" style="margin-bottom:14px">
            <span class="small muted">Preset:</span>
            <div class="seg" role="group" aria-label="Composition presets">
              <button type="button" class="seg-btn ${this.preset === 'recommended' ? 'is-on' : ''}" @click=${() => this.applyPreset('recommended')}>Recommended (Text-Only)</button>
              <button type="button" class="seg-btn ${this.preset === 'fast' ? 'is-on' : ''}" @click=${() => this.applyPreset('fast')}>Fast (1B)</button>
              <button type="button" class="seg-btn ${this.preset === 'visual' ? 'is-on' : ''}" @click=${() => this.applyPreset('visual')}>Visual Verify</button>
              <button type="button" class="seg-btn ${this.preset === 'custom' ? 'is-on' : ''}" @click=${() => (this.preset = 'custom')}>Custom</button>
            </div>
            <span class="ocr-badge ${this.composerInput === 'text_only' ? 'is-ok' : 'is-warn'}" title="Controls whether TandemLLM receives only OCR text (fast, no double vision work) or original PDF page/crop images">
              Composer Input: ${this.composerInput}
            </span>
          </div>

          <form @submit=${(e: Event) => this.startCompose(e)}>
            <div class="ocr-form">
              <div class="ocr-field">
                <label for="cmp-file">Document (PDF or Image)</label>
                <input id="cmp-file" type="file" accept=".pdf,image/*" @change=${(e: Event) => this.onFileChange((e.target as HTMLInputElement).files?.[0] ?? null)} />
                <span class="ocr-hint">100% local private processing; no content logged</span>
              </div>

              <div class="ocr-field">
                <label for="cmp-m1">Primary OCR Model</label>
                <select id="cmp-m1" .value=${this.model1} @change=${(e: Event) => { this.model1 = (e.target as HTMLSelectElement).value; this.preset = 'custom'; }}>
                  ${enabledModels.map((m) => html`<option value=${m.id} ?selected=${this.model1 === m.id}>${m.label} (${m.id})</option>`)}
                </select>
              </div>

              <div class="ocr-field">
                <label for="cmp-m2">Secondary Verification Model</label>
                <select id="cmp-m2" .value=${this.model2} @change=${(e: Event) => { this.model2 = (e.target as HTMLSelectElement).value; this.preset = 'custom'; }}>
                  <option value="" ?selected=${!this.model2}>None (single-model)</option>
                  ${enabledModels.filter((m) => m.id !== this.model1).map((m) => html`<option value=${m.id} ?selected=${this.model2 === m.id}>${m.label} (${m.id})</option>`)}
                </select>
              </div>

              <div class="ocr-field">
                <label for="cmp-m3">Third OCR Model (optional)</label>
                <select id="cmp-m3" .value=${this.model3} @change=${(e: Event) => { this.model3 = (e.target as HTMLSelectElement).value; this.preset = 'custom'; }}>
                  <option value="" ?selected=${!this.model3}>None</option>
                  ${enabledModels.filter((m) => m.id !== this.model1 && m.id !== this.model2).map((m) => html`<option value=${m.id} ?selected=${this.model3 === m.id}>${m.label} (${m.id})</option>`)}
                </select>
              </div>

              <div class="ocr-field">
                <label for="cmp-composer">Composer Model</label>
                <input id="cmp-composer" type="text" .value=${this.composerModel} @input=${(e: Event) => (this.composerModel = (e.target as HTMLInputElement).value)} />
              </div>

              <div class="ocr-field">
                <label for="cmp-cinput">Composer Input</label>
                <select id="cmp-cinput" .value=${this.composerInput} @change=${(e: Event) => { this.composerInput = (e.target as HTMLSelectElement).value; this.preset = 'custom'; }}>
                  <option value="text_only" ?selected=${this.composerInput === 'text_only'}>text_only (OCR texts only — fast)</option>
                  <option value="with_images" ?selected=${this.composerInput === 'with_images'}>with_images (attach PDF page/crop images)</option>
                  <option value="auto" ?selected=${this.composerInput === 'auto'}>auto (images only with re-OCR)</option>
                </select>
              </div>

              <div class="ocr-field">
                <label for="cmp-effort">Reasoning Effort</label>
                <select id="cmp-effort" .value=${this.reasoningEffort} @change=${(e: Event) => { this.reasoningEffort = (e.target as HTMLSelectElement).value; this.preset = 'custom'; }}>
                  ${efforts.map((lv) => html`<option value=${lv} ?selected=${this.reasoningEffort === lv}>${lv}</option>`)}
                </select>
              </div>

              <div class="ocr-field">
                <label for="cmp-lang">Language</label>
                <select id="cmp-lang" .value=${this.language} @change=${(e: Event) => (this.language = (e.target as HTMLSelectElement).value)}>
                  <option value="auto" ?selected=${this.language === 'auto'}>Auto-detect</option>
                  <option value="de" ?selected=${this.language === 'de'}>Deutsch (de)</option>
                  <option value="en" ?selected=${this.language === 'en'}>English (en)</option>
                  <option value="ar" ?selected=${this.language === 'ar'}>Arabic (ar)</option>
                </select>
              </div>

              <div class="ocr-field">
                <label for="cmp-pages">Pages (0-based, optional)</label>
                <input id="cmp-pages" type="text" placeholder="All pages (e.g. 0,2-3)" .value=${this.pagesSpec} @input=${(e: Event) => (this.pagesSpec = (e.target as HTMLInputElement).value)} />
              </div>
            </div>

            <div class="ocr-toggles">
              <label><input type="checkbox" .checked=${this.verify} @change=${(e: Event) => (this.verify = (e.target as HTMLInputElement).checked)} /> Discrepancy detection</label>
              <label><input type="checkbox" .checked=${this.targetedReocr} @change=${(e: Event) => (this.targetedReocr = (e.target as HTMLInputElement).checked)} /> Targeted high-res re-OCR</label>
              <label><input type="checkbox" .checked=${this.detectHandwriting} @change=${(e: Event) => (this.detectHandwriting = (e.target as HTMLInputElement).checked)} /> Handwriting &amp; corrections</label>
              <label><input type="checkbox" .checked=${this.detectCheckboxes} @change=${(e: Event) => (this.detectCheckboxes = (e.target as HTMLInputElement).checked)} /> Checkboxes</label>
              <label><input type="checkbox" .checked=${this.preserveTables} @change=${(e: Event) => (this.preserveTables = (e.target as HTMLInputElement).checked)} /> Preserve tables</label>
              <label><input type="checkbox" .checked=${this.generateSummary} @change=${(e: Event) => (this.generateSummary = (e.target as HTMLInputElement).checked)} /> Summary</label>
              <label><input type="checkbox" .checked=${this.generateFrontmatter} @change=${(e: Event) => (this.generateFrontmatter = (e.target as HTMLInputElement).checked)} /> YAML frontmatter</label>
              <label><input type="checkbox" .checked=${this.returnSources} @change=${(e: Event) => (this.returnSources = (e.target as HTMLInputElement).checked)} /> Return raw model OCRs</label>
            </div>

            <div style="margin-top:10px">
              <button type="button" class="btn btn-ghost btn-sm" @click=${() => (this.showAdvanced = !this.showAdvanced)}>
                ${this.showAdvanced ? 'Hide' : 'Show'} metadata hints &amp; existing Markdown merge
              </button>
            </div>

            ${this.showAdvanced
              ? html`<div class="ocr-form" style="margin-top:10px">
                  <div class="ocr-field">
                    <label>Person hint</label>
                    <input type="text" placeholder="Optional" .value=${this.hintPerson} @input=${(e: Event) => (this.hintPerson = (e.target as HTMLInputElement).value)} />
                  </div>
                  <div class="ocr-field">
                    <label>Category hint</label>
                    <select .value=${this.hintCategory} @change=${(e: Event) => (this.hintCategory = (e.target as HTMLSelectElement).value)}>
                      <option value="">Auto-classify</option>
                      ${categories.map((c) => html`<option value=${c} ?selected=${this.hintCategory === c}>${c}</option>`)}
                    </select>
                  </div>
                  <div class="ocr-field">
                    <label>Subcategory hint</label>
                    <input type="text" placeholder="Optional" .value=${this.hintSubcategory} @input=${(e: Event) => (this.hintSubcategory = (e.target as HTMLInputElement).value)} />
                  </div>
                  <div class="ocr-field">
                    <label>Merge strategy (with existing .md)</label>
                    <select .value=${this.mergeStrategy} @change=${(e: Event) => (this.mergeStrategy = (e.target as HTMLSelectElement).value)}>
                      <option value="preserve_user_content">preserve_user_content</option>
                      <option value="replace_generated_sections">replace_generated_sections</option>
                      <option value="generate_new">generate_new</option>
                    </select>
                  </div>
                  <div class="ocr-field">
                    <label class="ocr-check"><input type="checkbox" .checked=${this.allowPartial} @change=${(e: Event) => (this.allowPartial = (e.target as HTMLInputElement).checked)} /> Allow partial results on secondary model failure</label>
                  </div>
                  <div class="ocr-field is-wide">
                    <label>Existing Markdown companion (optional)</label>
                    <textarea placeholder="Paste existing .md content to preserve user notes and custom YAML fields" .value=${this.existingMd} @input=${(e: Event) => (this.existingMd = (e.target as HTMLTextAreaElement).value)}></textarea>
                  </div>
                </div>`
              : nothing}

            <div class="ocr-form-acts">
              <button type="submit" class="btn btn-primary btn-sm" ?disabled=${!this.file || !!activeJob}>
                ${activeJob ? `Running (${this.job?.stage})…` : 'Run Multi-Model OCR'}
              </button>
              ${activeJob
                ? html`<button type="button" class="btn btn-sm" @click=${() => this.cancelJob()}>Cancel Job</button>`
                : nothing}
              ${this.file ? html`<span class="small muted">${this.file.name} (${(this.file.size / 1024).toFixed(1)} KB)</span>` : nothing}
            </div>
          </form>
        `,
        { sub: 'Runs 1–3 independent OCR models and reconciles their text outputs via TandemLLM (text_only by default; optional deterministic diff, high-res re-OCR, and vision)' },
      )}

      ${this.err ? html`<div class="banner banner-offline" role="alert">${icon('warn')} ${this.err}</div>` : nothing}
      ${activeJob && this.job ? this.renderProgress(this.job) : nothing}
      ${this.result ? this.renderResult(this.result) : nothing}
    `;
  }

  private renderProgress(j: ComposeJobStatus): TemplateResult {
    const p = j.progress;
    return panel(
      `Processing · ${j.stage}`,
      html`
        <div class="ocr-stats">
          ${statTile({ label: 'Stage', value: j.stage, sub: j.elapsed_ms != null ? `${fixed(j.elapsed_ms / 1000, 1)} s elapsed` : '' })}
          ${statTile({ label: 'OCR Models', value: `${p.models_completed} / ${p.models_total}` })}
          ${statTile({ label: 'Pages Extracted', value: `${p.pages_extracted} / ${p.pages_total || '?'}` })}
          ${statTile({ label: 'Pages Reconciled', value: `${p.pages_verified} / ${p.pages_total || '?'}` })}
          ${statTile({ label: 'Discrepancies', value: `${p.discrepancies_resolved} / ${p.discrepancies_detected}`, sub: 'resolved / detected' })}
        </div>
      `,
      { sub: `Job ID: ${j.id}` },
    );
  }

  private renderResult(r: ComposeResult): TemplateResult {
    const q = r.quality;
    const u = r.usage_info;
    const tab = this.resTab;
    const procs = r.document.processed_pages;
    const filteredDiscs = r.discrepancies.filter((d) => this.sevFilter === 'all' || d.severity === this.sevFilter);

    return html`
      ${q.review_required
        ? html`<div class="banner banner-offline" role="alert">
            ${icon('warn')} <b>Manual Review Required:</b> ${q.review_reasons.join(', ') || 'unresolved findings'}
            (${q.discrepancies_unresolved} unresolved / ${q.critical_unresolved} critical)
          </div>`
        : html`<div class="banner" role="status">
            ${icon('check')} Verified cleanly · ${q.pages_verified} page(s) · ${q.discrepancies_resolved}/${q.discrepancies_total} discrepancies resolved · mode: <code>${u.execution_mode}</code>
          </div>`}

      ${r.warnings.length
        ? html`<div class="banner" role="status">${icon('info')} ${r.warnings.join(' · ')}</div>`
        : nothing}

      ${panel(
        `${r.document.title} (${r.output_filename})`,
        html`
          <div class="ocr-bar" style="margin-bottom:12px">
            <div class="seg" role="tablist">
              <button type="button" class="seg-btn ${tab === 'split' ? 'is-on' : ''}" @click=${() => (this.resTab = 'split')}>PDF &amp; Markdown</button>
              <button type="button" class="seg-btn ${tab === 'raw' ? 'is-on' : ''}" @click=${() => (this.resTab = 'raw')}>Edit Markdown</button>
              <button type="button" class="seg-btn ${tab === 'meta' ? 'is-on' : ''}" @click=${() => (this.resTab = 'meta')}>YAML &amp; Summary</button>
              <button type="button" class="seg-btn ${tab === 'sources' ? 'is-on' : ''}" @click=${() => (this.resTab = 'sources')}>Source OCRs (${r.sources?.length ?? 0})</button>
              <button type="button" class="seg-btn ${tab === 'discrepancies' ? 'is-on' : ''}" @click=${() => (this.resTab = 'discrepancies')}>Discrepancies (${r.discrepancies.length})</button>
              <button type="button" class="seg-btn ${tab === 'stats' ? 'is-on' : ''}" @click=${() => (this.resTab = 'stats')}>Stats</button>
            </div>
            <div class="ocr-bar-right">
              <button type="button" class="btn btn-primary btn-sm" @click=${() => downloadText(r.output_filename, this.editedMd)}>Download ${r.output_filename}</button>
              <button type="button" class="btn btn-sm" @click=${() => downloadText(`${r.output_filename}.json`, JSON.stringify(r, null, 2), 'application/json')}>JSON</button>
              ${r.sources?.length
                ? html`<button type="button" class="btn btn-sm" @click=${() => downloadText(`${r.output_filename}.sources.json`, JSON.stringify(r.sources, null, 2), 'application/json')}>Sources</button>`
                : nothing}
              ${copyButton(this.editedMd, 'Copy Markdown')}
            </div>
          </div>

          ${tab === 'split'
            ? html`<div class="ocr-compose-split">
                ${this.fileUrl
                  ? html`<div class="ocr-pdf-pane">
                      <div class="small muted" style="margin-bottom:6px">Original Document (${r.filename})</div>
                      ${this.file?.type === 'application/pdf' || r.filename.toLowerCase().endsWith('.pdf')
                        ? html`<iframe class="ocr-pdf-frame" src=${this.fileUrl} title="Original PDF"></iframe>`
                        : html`<img class="ocr-img-frame" src=${this.fileUrl} alt="Original document" />`}
                    </div>`
                  : nothing}
                <div class="ocr-md-pane">
                  <div class="small muted" style="margin-bottom:6px">Composed Archival Markdown</div>
                  <pre class="ocr-md-out" style="max-height:680px">${this.editedMd}</pre>
                </div>
              </div>`
            : tab === 'raw'
              ? html`<div class="ocr-field is-wide">
                  <label>Editable Final Markdown (saved on download)</label>
                  <textarea class="ocr-edit-md" .value=${this.editedMd} @input=${(e: Event) => (this.editedMd = (e.target as HTMLTextAreaElement).value)}></textarea>
                </div>`
              : tab === 'meta'
                ? html`<div class="ocr-split">
                    <div>
                      <h3 class="small muted" style="margin-bottom:8px">YAML Frontmatter</h3>
                      <dl class="ocr-kv">
                        ${Object.entries(r.frontmatter).map(([k, v]) => html`<div><dt>${k}</dt><dd>${Array.isArray(v) ? v.join(', ') || '—' : String(v ?? '—')}</dd></div>`)}
                      </dl>
                    </div>
                    <div>
                      <h3 class="small muted" style="margin-bottom:8px">Factual Summary</h3>
                      <pre class="ocr-md-out">${r.summary || '(no summary generated)'}</pre>
                    </div>
                  </div>`
                : tab === 'sources'
                  ? html`
                      <div class="ocr-bar" style="margin-bottom:10px">
                        <span class="small muted">Page:</span>
                        <div class="seg">
                          ${procs.map((pIdx) => html`<button type="button" class="seg-btn ${this.selectedPageIdx === pIdx ? 'is-on' : ''}" @click=${() => (this.selectedPageIdx = pIdx)}>Page ${pIdx + 1}</button>`)}
                        </div>
                        <button type="button" class="btn btn-sm" @click=${(e: Event) => this.startCompose(e, String(this.selectedPageIdx))}>Reprocess Page ${this.selectedPageIdx + 1}</button>
                      </div>
                      ${r.sources?.length
                        ? html`<div class="ocr-sources-grid">
                            ${r.sources.map((src) => {
                              const pg = src.pages.find((x) => x.index === this.selectedPageIdx);
                              return html`<div class="ocr-card">
                                <div class="ocr-card-head">
                                  <div class="ocr-card-name"><code>${src.model}</code></div>
                                  <span class="ocr-badge ${src.status === 'completed' ? 'is-ok' : 'is-err'}">${src.status}</span>
                                </div>
                                <pre class="ocr-md-out" style="max-height:520px">${pg?.markdown || '(empty)'}</pre>
                              </div>`;
                            })}
                          </div>`
                        : emptyState('Independent sources were not requested', 'Enable "Return raw model OCRs" to compare models side by side.')}
                    `
                  : tab === 'discrepancies'
                    ? html`
                        <div class="ocr-bar" style="margin-bottom:10px">
                          <span class="small muted">Severity:</span>
                          <div class="seg">
                            ${['all', 'critical', 'high', 'medium', 'low'].map((s) => html`<button type="button" class="seg-btn ${this.sevFilter === s ? 'is-on' : ''}" @click=${() => (this.sevFilter = s)}>${s}</button>`)}
                          </div>
                        </div>
                        ${filteredDiscs.length
                          ? html`<div class="ocr-tbl-wrap"><table class="ocr-tbl">
                              <thead><tr><th>ID</th><th>Page</th><th>Severity</th><th>Type</th><th>Candidates</th><th>Resolution</th><th>Manual Override</th></tr></thead>
                              <tbody>
                                ${filteredDiscs.map(
                                  (d) => html`<tr>
                                    <td class="mono small">${d.id}</td>
                                    <td class="num">${d.page_index + 1}</td>
                                    <td><span class="ocr-badge ${d.severity === 'critical' ? 'is-err' : d.severity === 'high' ? 'is-warn' : ''}">${d.severity}</span></td>
                                    <td class="mono small">${d.type}</td>
                                    <td style="white-space:normal;max-width:340px">
                                      ${d.candidates.map((c) => html`<div class="small"><code>${c.model}</code>: ${String(c.value ?? '∅')}</div>`)}
                                      ${d.reocr_results?.length ? html`<div class="small muted">re-OCR (${d.reocr_results[0].dpi} DPI): ${d.reocr_results[0].text.slice(0, 120)}</div>` : nothing}
                                    </td>
                                    <td>
                                      <span class="ocr-badge ${d.resolution.status === 'resolved' ? 'is-ok' : 'is-warn'}">${d.resolution.status}</span>
                                      ${d.resolution.selected_value ? html`<div class="small mono">${String(d.resolution.selected_value).slice(0, 60)}</div>` : nothing}
                                    </td>
                                    <td>
                                      <div style="display:flex;gap:4px;flex-wrap:wrap">
                                        ${d.candidates.filter((c) => typeof c.value === 'string' && c.value).map((c) => html`<button type="button" class="btn btn-ghost btn-sm" @click=${() => this.applyManualResolution(d, String(c.value))}>Use ${c.model}</button>`)}
                                      </div>
                                    </td>
                                  </tr>`,
                                )}
                              </tbody>
                            </table></div>`
                          : emptyState('No discrepancies in this filter')}
                      `
                    : html`
                        <div class="ocr-stats" style="margin-bottom:14px">
                          ${statTile({ label: 'Total Wall', value: `${fixed(u.elapsed_ms / 1000, 1)} s`, sub: `mode: ${u.execution_mode}` })}
                          ${statTile({ label: 'Render', value: ms(u.render_ms) })}
                          ${statTile({ label: 'OCR Stage', value: `${fixed(u.ocr_ms / 1000, 1)} s`, sub: `queue ${ms(u.queue_ms)}` })}
                          ${statTile({ label: 'Compare + Re-OCR', value: `${fixed((u.comparison_ms + u.reocr_ms) / 1000, 1)} s`, sub: `${q.reocr_regions} crop(s)` })}
                          ${statTile({ label: 'Composer', value: `${fixed(u.composer_ms / 1000, 1)} s`, sub: `${r.composer_model} (${r.reasoning_effort} · ${u.composer_input || r.composer_input || 'text_only'} · ${u.composer_images_sent ?? 0} img · ${u.composer_passes ?? '?'} pass)` })}
                          ${statTile({ label: 'Total Tokens', value: compact(u.total_tokens), sub: `in ${compact(u.prompt_tokens)} · out ${compact(u.completion_tokens)}` })}
                        </div>
                        <div class="ocr-tbl-wrap"><table class="ocr-tbl">
                          <thead><tr><th>Model</th><th>Status</th><th class="num">Load</th><th class="num">Queue</th><th class="num">Elapsed</th><th class="num">Pages</th><th class="num">Tokens In/Out</th><th class="num">Concurrency</th></tr></thead>
                          <tbody>
                            ${u.model_usage.map(
                              (mu) => html`<tr>
                                <td><code>${mu.model}</code> ${mu.role ? html`<span class="ocr-badge">${mu.role}</span>` : nothing}</td>
                                <td><span class="ocr-badge ${mu.status === 'completed' ? 'is-ok' : 'is-err'}">${mu.status}</span></td>
                                <td class="num">${mu.load_ms != null ? ms(mu.load_ms) : '—'}</td>
                                <td class="num">${mu.queue_ms != null ? ms(mu.queue_ms) : '—'}</td>
                                <td class="num">${ms(mu.elapsed_ms)}</td>
                                <td class="num">${mu.pages_processed}</td>
                                <td class="num">${compact(mu.prompt_tokens)} / ${compact(mu.completion_tokens)}</td>
                                <td class="num">${mu.effective_concurrency != null ? `${mu.effective_concurrency}/${mu.requested_concurrency}` : `${mu.composer_input || (mu.vision_used ? 'with_images' : 'text_only')} (${mu.images_sent ?? 0} img)`}</td>
                              </tr>`,
                            )}
                          </tbody>
                        </table></div>
                      `}
        `,
        { sub: `Models: ${r.models.join(' + ')} → ${r.composer_model} (${r.reasoning_effort}) · Pages: ${r.document.processed_pages.map((i) => i + 1).join(', ')} of ${r.document.pages}` },
      )}
    `;
  }
}
