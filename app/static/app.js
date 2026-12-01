const fileInput = document.querySelector('#audit_file');
if (fileInput) {
  fileInput.addEventListener('change', () => {
    const target = document.querySelector('#file-name');
    target.textContent = fileInput.files[0]?.name || '';
  });
}

const rawFileInput = document.querySelector('#raw_file');
if (rawFileInput) {
  rawFileInput.addEventListener('change', () => {
    const target = document.querySelector('#raw-file-name');
    target.textContent = rawFileInput.files[0]?.name || '';
  });
}

const newCriterionPanel = document.querySelector('#new-criterion-panel');
document.querySelector('#show-new-criterion')?.addEventListener('click', () => {
  newCriterionPanel.hidden = false;
  newCriterionPanel.scrollIntoView({behavior: 'smooth', block: 'start'});
  newCriterionPanel.querySelector('input[name="label_en"]')?.focus();
});
document.querySelector('#hide-new-criterion')?.addEventListener('click', () => { newCriterionPanel.hidden = true; });

const editors = [...document.querySelectorAll('.message-editor')];
const saveState = document.querySelector('#save-state');
const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
const messageList = document.querySelector('.message-list');
const exportForm = document.querySelector('#export-form');
let messageQueue = Promise.resolve();
let messagePending = 0;
let messageFailed = false;
let exportConsumed = false;
let exporting = false;

function setWorkflowStep(step) {
  document.querySelectorAll('[data-workflow-step]').forEach(item => {
    const number = Number(item.dataset.workflowStep);
    item.classList.toggle('done', number < step);
    item.classList.toggle('current', number === step);
    const state = item.querySelector('.workflow-state');
    if (state) state.textContent = number < step ? gridText('Complete', 'مكتمل') : (number === step ? gridText('Current', 'الحالي') : gridText('Pending', 'قادم'));
    if (number === step) item.setAttribute('aria-current', 'step');
    else item.removeAttribute('aria-current');
  });
}

function refreshMessageProgress() {
  if (!messageList) return;
  const reviewed = editors.filter(editor => !editor.dataset.dirty && editor.closest('.message-card').querySelector('.message-reviewed').checked).length;
  document.querySelector('#reviewed-count').textContent = reviewed;
  const ready = editors.length > 0 && reviewed === editors.length && !messagePending && !messageFailed;
  exportForm.querySelector('button').disabled = !ready || exporting || exportConsumed;
  const reviewStep = Number(messageList.dataset.reviewStep || 3);
  const exportStep = Number(messageList.dataset.exportStep || 4);
  setWorkflowStep(exportConsumed ? exportStep + 1 : (ready ? exportStep : reviewStep));
}

async function messageRequest(url, body) {
  const response = await fetch(url, {
    method: 'PUT', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
    body: JSON.stringify(body)
  });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.detail || gridText('Unable to save. Try again.', 'تعذر الحفظ. حاول مجدداً.'));
  }
  return response.json();
}

function queueMessageAction(action, onError) {
  messagePending++;
  refreshMessageProgress();
  messageQueue = messageQueue.then(action).then(() => {
    messageFailed = false;
    saveState.textContent = gridText('Saved', 'تم الحفظ');
    saveState.classList.remove('error-text');
  }).catch(error => {
    messageFailed = true;
    onError?.();
    saveState.textContent = gridText('Save failed — ', 'فشل الحفظ — ') + error.message;
    saveState.classList.add('error-text');
  }).finally(() => { messagePending--; refreshMessageProgress(); });
  return messageQueue;
}

async function saveEditor(editor) {
  if (!editor.dataset.dirty) return;
  saveState.textContent = gridText('Saving…', 'جارٍ الحفظ…');
  const value = editor.value;
  const result = await messageRequest(`/runs/${messageList.dataset.runId}/messages/${editor.dataset.doctorId}`, {
    message: value, version: Number(editor.dataset.version)
  });
  editor.dataset.version = result.version;
  if (editor.value === value) delete editor.dataset.dirty;
  editor.closest('.message-card').querySelector('.message-reviewed').checked = result.reviewed && !editor.dataset.dirty;
}

editors.forEach(editor => {
  editor.addEventListener('input', () => {
    editor.dataset.dirty = '1';
    editor.closest('.message-card').querySelector('.message-reviewed').checked = false;
    saveState.textContent = gridText('Unsaved changes', 'تغييرات غير محفوظة');
    refreshMessageProgress();
  });
  editor.addEventListener('blur', () => queueMessageAction(() => saveEditor(editor)));
  const checkbox = editor.closest('.message-card').querySelector('.message-reviewed');
  checkbox.addEventListener('change', () => {
    const reviewed = checkbox.checked;
    checkbox.disabled = true;
    editor.readOnly = true;
    queueMessageAction(async () => {
      await saveEditor(editor);
      const result = await messageRequest(`/runs/${messageList.dataset.runId}/messages/${editor.dataset.doctorId}/review`, {
        reviewed, version: Number(editor.dataset.version)
      });
      checkbox.checked = result.reviewed;
    }, () => { checkbox.checked = false; }).finally(() => {
      checkbox.disabled = exportConsumed;
      editor.readOnly = exportConsumed;
    });
  });
});

if (exportForm) {
  exportForm.addEventListener('submit', async event => {
    event.preventDefault();
    if (exportConsumed || exporting) return;
    exporting = true;
    refreshMessageProgress();
    try {
      await messageQueue;
      if (messageFailed || editors.some(editor => editor.dataset.dirty || !editor.closest('.message-card').querySelector('.message-reviewed').checked)) {
        throw new Error(gridText('Save and review every message first.', 'احفظ جميع الرسائل وراجعها أولاً.'));
      }
      editors.forEach(editor => { editor.readOnly = true; });
      document.querySelectorAll('.message-reviewed').forEach(input => { input.disabled = true; });
      const response = await fetch(exportForm.action, {method: 'POST', body: new FormData(exportForm)});
      if (!response.ok || !response.headers.get('Content-Type')?.includes('spreadsheetml')) {
        const data = await response.json().catch(() => ({}));
        throw new Error(data.detail || gridText('Export failed. Try again.', 'فشل التصدير. حاول مجدداً.'));
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = response.headers.get('Content-Disposition')?.match(/filename="([^"]+)"/)?.[1] || 'WAPlusSender.xlsx';
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
      exportConsumed = true;
      const doctorExports = document.querySelector('#agreement-doctor-exports');
      if (doctorExports) doctorExports.hidden = true;
      const result = document.querySelector('#export-result');
      result.hidden = false;
      result.className = 'alert success';
      result.textContent = gridText('Export complete — workbook generated.', 'اكتمل التصدير — تم إنشاء الملف.');
    } catch (error) {
      saveState.textContent = error.message;
      saveState.classList.add('error-text');
    } finally {
      exporting = false;
      editors.forEach(editor => { editor.readOnly = exportConsumed; });
      document.querySelectorAll('.message-reviewed').forEach(input => { input.disabled = exportConsumed; });
      refreshMessageProgress();
    }
  });
}
refreshMessageProgress();

const agreementUpload = document.querySelector('#agreement-upload');
if (agreementUpload) {
  const input = document.querySelector('#agreement-file');
  const reportDate = document.querySelector('#agreement-date');
  const errorBox = document.querySelector('#agreement-upload-error');
  const button = agreementUpload.querySelector('button');
  input.addEventListener('change', () => {
    const match = input.files[0]?.name.match(/^agreements_(\d{4})(\d{2})(\d{2})\.xlsx$/i);
    const proposed = match ? `${match[1]}-${match[2]}-${match[3]}` : '';
    const parsed = proposed ? new Date(proposed + 'T00:00:00Z') : null;
    reportDate.value = parsed && !Number.isNaN(parsed.getTime()) && parsed.toISOString().slice(0, 10) === proposed
      ? proposed : reportDate.dataset.today;
  });
  agreementUpload.addEventListener('submit', async event => {
    event.preventDefault();
    const file = input.files[0];
    if (!file || button.disabled) return;
    errorBox.hidden = true;
    button.disabled = true;
    input.disabled = true;
    reportDate.disabled = true;
    try {
      if (file.size > Number(agreementUpload.dataset.maxBytes)) {
        throw new Error(gridText('The workbook exceeds the upload size limit.', 'حجم الملف يتجاوز الحد المسموح.'));
      }
      const response = await fetch(agreementUpload.action, {
        method: 'POST',
        headers: {'Content-Type': 'application/octet-stream', 'X-CSRF-Token': csrf,
          'X-Workbook-Name': encodeURIComponent(file.name), 'X-Report-Date': reportDate.value},
        body: file,
      });
      const data = await response.json();
      if (!response.ok) {
        const issues = (data.issues || []).map(issue => `${issue.sheet} · ${issue.row} · ${issue.column}: ${issue.message}`);
        throw new Error([data.detail || 'Upload failed.', ...issues].join('\n'));
      }
      window.location.assign(data.location);
    } catch (error) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
      button.disabled = false;
      input.disabled = false;
      reportDate.disabled = false;
    }
  });
}

const auditGrid = document.querySelector('#audit-grid');
let gridSaveQueue = Promise.resolve();
let lastBulkChange = null;
let gridPending = 0;
let gridFailed = false;
let savedProgress = JSON.parse(document.querySelector('#initial-progress')?.textContent || 'null');

function gridText(en, ar) {
  return document.documentElement.lang === 'ar' ? ar : en;
}

function setGridSaveState(kind, text) {
  const state = document.querySelector('#grid-save-state');
  if (!state) return;
  state.className = `sheet-save-indicator ${kind || ''}`;
  state.querySelector('strong').textContent = text;
}

function paintAnswer(select) {
  select.className = `audit-answer value-${select.value || 'blank'}`;
}

function refreshGridProgress(result = null) {
  if (!auditGrid) return;
  const rows = [...auditGrid.querySelectorAll('.audit-row')];
  rows.forEach(row => {
    const complete = [...row.querySelectorAll('.audit-answer')].every(select => Boolean(select.value));
    row.classList.toggle('is-complete', complete);
    const badge = row.querySelector('.row-status');
    badge.classList.toggle('complete', complete);
    badge.textContent = complete ? gridText('Complete', 'مكتمل') : gridText('Incomplete', 'غير مكتمل');
  });
  if (result?.progress) savedProgress = result.progress;
  const completed = savedProgress?.completed ?? 0;
  const selected = savedProgress?.selected ?? rows.length;
  const percent = savedProgress?.percent ?? 0;
  document.querySelector('#completed-count')?.replaceChildren(String(completed));
  document.querySelector('#bottom-progress')?.replaceChildren(`${completed} / ${selected}`);
  const progress = document.querySelector('#audit-progress');
  if (progress) progress.style.width = `${percent}%`;
  const finalize = document.querySelector('#finalize-audit button');
  if (result?.first_checks) {
    auditGrid.dataset.confirmed = result.first_checks.confirmed;
    if (typeof acceptFirstChecks === 'function') acceptFirstChecks(result.first_checks);
  }
  if (finalize) finalize.disabled = !selected || completed !== selected || gridPending > 0 || gridFailed ||
    (auditGrid.dataset.firstCheckRequired === '1' && Number(auditGrid.dataset.confirmed) !== selected);
  document.querySelector('#completion-percent')?.replaceChildren(String(percent));
  document.querySelector('#remaining-count')?.replaceChildren(String(selected - completed));
  document.querySelector('#completed-doctors')?.replaceChildren(`${savedProgress?.completed_doctors ?? 0} / ${savedProgress?.total_doctors ?? 0}`);
  const bar = document.querySelector('#completion-bar');
  if (bar) { bar.value = completed; bar.max = selected || 1; }
  document.querySelectorAll('[data-progress-doctor]').forEach(button => {
    const doctor = savedProgress?.doctors.find(item => item.doctor === button.dataset.progressDoctor);
    if (!doctor) return;
    button.querySelector('.doctor-progress-count').textContent = `${doctor.completed} / ${doctor.selected} · ${doctor.percent}%`;
    button.querySelector('progress').value = doctor.completed;
  });
  if (result?.export_state) {
    document.querySelectorAll('[data-export-state]').forEach(status => {
      status.dataset.exportState = result.export_state;
      if (result.export_state === 'outdated') status.textContent = gridText('Export needs updating', 'يلزم تحديث التصدير');
    });
    if (result.export_state === 'outdated') setWorkflowStep(3);
  }
  applyGridFilters();
  if (typeof refreshFirstCheckControls === 'function') refreshFirstCheckControls();
}

async function sendGridUpdate(url, body) {
  setGridSaveState('saving', gridText('Saving…', 'جارٍ الحفظ…'));
  const response = await fetch(url, {
    method: 'PUT',
    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
    body: JSON.stringify(body)
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    const error = new Error(payload.detail || gridText('Save failed', 'فشل الحفظ'));
    error.conflict = response.status === 409;
    throw error;
  }
  const result = await response.json();
  auditGrid.dataset.version = result.version;
  refreshGridProgress(result);
  setGridSaveState('saved', gridText('All changes saved', 'تم حفظ التغييرات'));
  return result;
}

function queueGridSave(action, onError) {
  gridPending++;
  refreshGridProgress();
  gridSaveQueue = gridSaveQueue.then(action).then(result => {
    gridFailed = false;
    return result;
  }).catch(error => {
    gridFailed = true;
    onError?.(error);
    setGridSaveState('failed', error.conflict ? gridText('Changed elsewhere — reload', 'تم التغيير في مكان آخر — أعد التحميل') : gridText('Save failed — try again', 'فشل الحفظ — حاول مرة أخرى'));
  }).finally(() => { gridPending--; refreshGridProgress(); });
  return gridSaveQueue;
}

function visibleRows() {
  return [...auditGrid.querySelectorAll('.audit-row')].filter(row => !row.hidden);
}

function refreshSelection() {
  if (!auditGrid) return;
  const count = auditGrid.querySelectorAll('.row-select:checked').length;
  document.querySelector('#selected-row-count')?.replaceChildren(String(count));
  const apply = document.querySelector('#bulk-apply');
  if (apply) apply.disabled = !count || !document.querySelector('#bulk-criterion').value || !document.querySelector('#bulk-value').value;
  const visible = visibleRows();
  const selectedVisible = visible.filter(row => row.querySelector('.row-select').checked).length;
  const selectAll = document.querySelector('#select-visible');
  if (selectAll) {
    selectAll.checked = visible.length > 0 && selectedVisible === visible.length;
    selectAll.indeterminate = selectedVisible > 0 && selectedVisible < visible.length;
  }
}

function applyGridFilters() {
  if (!auditGrid) return;
  const doctor = document.querySelector('#filter-doctor')?.value || '';
  const date = document.querySelector('#filter-date')?.value || '';
  const incomplete = document.querySelector('#filter-incomplete')?.checked;
  const criterion = document.querySelector('#filter-criterion')?.value || '';
  const answer = document.querySelector('#filter-answer')?.value || '';
  const rows = [...auditGrid.querySelectorAll('.audit-row')];
  let shown = 0;
  rows.forEach(row => {
    const answerMatch = !answer || [...row.querySelectorAll('.audit-cell')].some(cell =>
      (!criterion || cell.dataset.criterionId === criterion) &&
      cell.querySelector('.audit-answer').value === (answer === 'unanswered' ? '' : answer)
    );
    const match = (!doctor || row.dataset.doctor === doctor) && (!date || row.dataset.date === date) && (!incomplete || !row.classList.contains('is-complete')) && answerMatch;
    row.hidden = !match;
    if (!match) {
      row.querySelector('.row-select').checked = false;
      row.querySelectorAll('.clipboard-selected').forEach(cell => cell.classList.remove('clipboard-selected'));
    }
    if (match) shown += 1;
  });
  const empty = auditGrid.querySelector('.empty-filter-state');
  if (empty) empty.hidden = Boolean(shown);
  document.querySelector('#filter-row-count')?.replaceChildren(gridText(`Showing ${shown} of ${rows.length} patients`, `عرض ${shown} من ${rows.length} مريض`));
  refreshSelection();
}

function openInspector(row) {
  auditGrid.querySelectorAll('.audit-row.is-inspected').forEach(item => item.classList.remove('is-inspected'));
  row.classList.add('is-inspected');
  const inspector = document.querySelector('#patient-inspector');
  inspector.scrollTop = 0;
  inspector.querySelector('.inspector-empty').hidden = true;
  inspector.querySelector('.inspector-content').hidden = false;
  ['patient', 'doctor', 'file', 'date', 'treated', 'calling', 'entry', 'exit'].forEach(field => {
    const target = inspector.querySelector(`#detail-${field}`);
    if (target) target.textContent = field === 'file' ? `#${row.dataset[field]}` : row.dataset[field];
  });
  const form = inspector.querySelector('#replace-sample-form');
  if (form) {
    form.hidden = row.dataset.hasReserve !== '1';
    form.action = `/raw-audits/${auditGrid.dataset.draftId}/samples/${row.dataset.sampleId}/replace`;
  }
  if (typeof showFirstCheck === 'function') showFirstCheck(row);
}

if (auditGrid) {
  let clipboardAnchor = null;
  let internalClipboard = '';

  function orderedAuditCells(cells) {
    const rows = [...auditGrid.querySelectorAll('.audit-row')];
    return [...cells].sort((left, right) => {
      const leftRow = rows.indexOf(left.closest('.audit-row'));
      const rightRow = rows.indexOf(right.closest('.audit-row'));
      if (leftRow !== rightRow) return leftRow - rightRow;
      return [...left.closest('tr').querySelectorAll('.audit-cell')].indexOf(left) - [...right.closest('tr').querySelectorAll('.audit-cell')].indexOf(right);
    });
  }

  function selectAuditRectangle(start, end, additive = false) {
    if (!start || !end) return;
    const rows = visibleRows();
    const startRow = rows.indexOf(start.closest('.audit-row'));
    const endRow = rows.indexOf(end.closest('.audit-row'));
    const startColumn = [...start.closest('tr').querySelectorAll('.audit-cell')].indexOf(start);
    const endColumn = [...end.closest('tr').querySelectorAll('.audit-cell')].indexOf(end);
    if (startRow < 0 || endRow < 0 || startColumn < 0 || endColumn < 0) return;
    if (!additive) auditGrid.querySelectorAll('.audit-cell.clipboard-selected').forEach(cell => cell.classList.remove('clipboard-selected'));
    for (let rowIndex = Math.min(startRow, endRow); rowIndex <= Math.max(startRow, endRow); rowIndex += 1) {
      const cells = rows[rowIndex].querySelectorAll('.audit-cell');
      for (let column = Math.min(startColumn, endColumn); column <= Math.max(startColumn, endColumn); column += 1) cells[column]?.classList.add('clipboard-selected');
    }
  }

  function clipboardCells() {
    const selected = auditGrid.querySelectorAll('.audit-cell.clipboard-selected');
    if (selected.length) return orderedAuditCells(selected);
    const checkedRows = [...auditGrid.querySelectorAll('.row-select:checked')].map(input => input.closest('.audit-row'));
    if (checkedRows.length === 1) return [...checkedRows[0].querySelectorAll('.audit-cell')];
    return clipboardAnchor && !clipboardAnchor.closest('.audit-row').hidden ? [clipboardAnchor] : [];
  }

  function cellsToClipboardText(cells) {
    const grouped = [];
    cells.forEach(cell => {
      const row = cell.closest('.audit-row');
      let group = grouped.find(item => item.row === row);
      if (!group) { group = {row, values: []}; grouped.push(group); }
      group.values.push(cell.querySelector('.audit-answer').value || '');
    });
    return grouped.map(group => group.values.join('\t')).join('\n');
  }

  async function copyAuditValues() {
    const cells = clipboardCells();
    if (!cells.length) {
      setGridSaveState('failed', gridText('Select checklist cells or one patient row first', 'حدد خلايا التدقيق أو صف مريض واحد أولاً'));
      return;
    }
    internalClipboard = cellsToClipboardText(cells);
    try { await navigator.clipboard.writeText(internalClipboard); } catch (_) { /* Internal clipboard remains available. */ }
    setGridSaveState('saved', gridText(`${cells.length} answer value(s) copied`, `تم نسخ ${cells.length} قيمة`));
  }

  function parseAuditClipboard(text) {
    const rows = String(text || '').trim().split(/\r?\n/).map(row => row.split('\t').map(value => value.trim().toLowerCase()));
    if (!rows.length || rows.some(row => !row.length || row.some(value => !['yes', 'no', 'na'].includes(value)))) {
      throw new Error(gridText('Clipboard must contain only yes, no, or na values', 'يجب أن تحتوي الحافظة فقط على yes أو no أو na'));
    }
    if (rows.some(row => row.length !== rows[0].length)) throw new Error(gridText('Clipboard rows must have the same width', 'يجب أن تكون صفوف الحافظة بنفس العرض'));
    return rows;
  }

  function pasteTargets(matrix) {
    const checkedRows = [...auditGrid.querySelectorAll('.row-select:checked')].map(input => input.closest('.audit-row'));
    if (checkedRows.length && matrix.length === 1 && matrix[0].length === checkedRows[0].querySelectorAll('.audit-cell').length) {
      return checkedRows.flatMap(row => [...row.querySelectorAll('.audit-cell')].map((cell, index) => ({cell, value: matrix[0][index]})));
    }
    let cells = orderedAuditCells(auditGrid.querySelectorAll('.audit-cell.clipboard-selected'));
    if (!cells.length && clipboardAnchor && !clipboardAnchor.closest('.audit-row').hidden) cells = [clipboardAnchor];
    if (!cells.length) throw new Error(gridText('Select target checklist cells or patient rows first', 'حدد خلايا التدقيق أو صفوف المرضى المستهدفة أولاً'));
    if (matrix.length === 1 && matrix[0].length === 1) return cells.map(cell => ({cell, value: matrix[0][0]}));
    if (cells.length === matrix.length * matrix[0].length) return cells.map((cell, index) => ({cell, value: matrix[Math.floor(index / matrix[0].length)][index % matrix[0].length]}));
    const targetRows = [...new Set(cells.map(cell => cell.closest('.audit-row')))];
    if (matrix.length === 1 && targetRows.every(row => cells.filter(cell => cell.closest('.audit-row') === row).length === matrix[0].length)) {
      return targetRows.flatMap(row => cells.filter(cell => cell.closest('.audit-row') === row).map((cell, index) => ({cell, value: matrix[0][index]})));
    }
    throw new Error(gridText('The copied range does not fit the selected target', 'النطاق المنسوخ لا يناسب التحديد المستهدف'));
  }

  function applyPastedValues(text) {
    let targets;
    try { targets = pasteTargets(parseAuditClipboard(text)); }
    catch (error) { setGridSaveState('failed', error.message); return; }
    const unique = new Map();
    targets.forEach(({cell, value}) => {
      const row = cell.closest('.audit-row');
      const criterionId = cell.dataset.criterionId;
      unique.set(`${row.dataset.sampleId}:${criterionId}`, {row, select: cell.querySelector('.audit-answer'), sample_id: row.dataset.sampleId, criterion_id: criterionId, value});
    });
    const changes = [...unique.values()].map(change => ({...change, previous: change.select.value || null})).filter(change => change.previous !== change.value);
    if (!changes.length) return;
    const patientCount = new Set(changes.map(change => change.sample_id)).size;
    if (!confirm(gridText(`Paste ${changes.length} answer(s) into ${patientCount} patient(s)?`, `لصق ${changes.length} إجابة في ${patientCount} مريض؟`))) return;
    changes.forEach(change => { change.select.value = change.value; paintAnswer(change.select); });
    refreshGridProgress();
    queueGridSave(async () => {
      const result = await sendGridUpdate(`/raw-audits/${auditGrid.dataset.draftId}/answers`, {
        version: Number(auditGrid.dataset.version), updates: changes.map(({sample_id, criterion_id, value}) => ({sample_id, criterion_id, value}))
      });
      changes.forEach(change => { change.select.dataset.savedValue = change.value; });
      lastBulkChange = changes;
      const undo = document.querySelector('#grid-undo');
      undo.hidden = false;
      document.querySelector('#undo-message').textContent = gridText(`${changes.length} pasted cells`, `تم لصق ${changes.length} خلية`);
      return result;
    }, () => {
      changes.forEach(change => { change.select.value = change.previous || ''; paintAnswer(change.select); });
      refreshGridProgress();
    });
  }

  auditGrid.querySelectorAll('.audit-answer').forEach(select => {
    select.dataset.savedValue = select.value;
    select.addEventListener('change', () => {
      paintAnswer(select);
      refreshGridProgress();
      const row = select.closest('.audit-row');
      const criterionId = select.closest('.audit-cell').dataset.criterionId;
      const previous = select.dataset.savedValue;
      const value = select.value || null;
      queueGridSave(
        async () => {
          const result = await sendGridUpdate(`/raw-audits/${auditGrid.dataset.draftId}/samples/${row.dataset.sampleId}`, {
            answers: {[criterionId]: value}, version: Number(auditGrid.dataset.version)
          });
          select.dataset.savedValue = value || '';
          return result;
        },
        () => { select.value = previous; paintAnswer(select); refreshGridProgress(); }
      );
    });
    select.addEventListener('keydown', event => {
      const keyValues = {y: 'yes', n: 'no', a: 'na'};
      const value = keyValues[event.key.toLowerCase()];
      if (value) {
        event.preventDefault();
        select.value = value;
        select.dispatchEvent(new Event('change', {bubbles: true}));
        return;
      }
      if (event.key === 'Enter' || event.key === ' ') {
        if (typeof select.showPicker === 'function') {
          event.preventDefault();
          select.showPicker();
        }
        return;
      }
      if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(event.key) && !event.altKey) {
        event.preventDefault();
        const cell = select.closest('.audit-cell');
        const row = select.closest('.audit-row');
        const cells = [...row.querySelectorAll('.audit-cell')];
        const column = cells.indexOf(cell);
        let target = null;
        if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
          const rtl = document.documentElement.dir === 'rtl';
          const visualStep = event.key === 'ArrowRight' ? 1 : -1;
          target = cells[column + (rtl ? -visualStep : visualStep)]?.querySelector('.audit-answer');
        } else {
          const rows = visibleRows();
          const rowIndex = rows.indexOf(row);
          const nextRow = rows[rowIndex + (event.key === 'ArrowDown' ? 1 : -1)];
          target = nextRow?.querySelectorAll('.audit-cell')[column]?.querySelector('.audit-answer');
        }
        target?.focus();
      }
    });
    select.addEventListener('click', event => {
      const cell = select.closest('.audit-cell');
      if (event.shiftKey && clipboardAnchor) selectAuditRectangle(clipboardAnchor, cell, event.ctrlKey || event.metaKey);
      else {
        selectAuditRectangle(cell, cell, event.ctrlKey || event.metaKey);
        clipboardAnchor = cell;
      }
    });
  });

  let dragStart = null;
  auditGrid.querySelectorAll('.audit-cell').forEach(cell => {
    cell.addEventListener('mousedown', event => {
      if (event.target !== cell || event.button !== 0) return;
      dragStart = cell;
      clipboardAnchor = cell;
      selectAuditRectangle(cell, cell, event.ctrlKey || event.metaKey);
      event.preventDefault();
    });
    cell.addEventListener('mouseenter', event => {
      if (dragStart && event.buttons === 1) selectAuditRectangle(dragStart, cell);
    });
  });
  document.addEventListener('mouseup', () => { dragStart = null; });
  document.querySelector('#copy-grid-values')?.addEventListener('click', copyAuditValues);
  document.querySelector('#paste-grid-values')?.addEventListener('click', async () => {
    let text = internalClipboard;
    try { text = await navigator.clipboard.readText() || text; } catch (_) { /* Use internal clipboard. */ }
    applyPastedValues(text);
  });
  document.addEventListener('keydown', event => {
    if (!(event.ctrlKey || event.metaKey) || !auditGrid.dataset.editable || auditGrid.dataset.editable !== '1') return;
    if (event.key.toLowerCase() === 'c' && document.activeElement?.closest('#audit-grid')) { event.preventDefault(); copyAuditValues(); }
  });
  document.addEventListener('paste', event => {
    if (auditGrid.dataset.editable !== '1' || !document.activeElement?.closest('#audit-grid')) return;
    const text = event.clipboardData?.getData('text/plain');
    if (text) { event.preventDefault(); internalClipboard = text; applyPastedValues(text); }
  });

  auditGrid.querySelectorAll('.row-select').forEach(input => input.addEventListener('change', () => {
    if (input.checked) {
      auditGrid.querySelectorAll('.audit-cell.clipboard-selected').forEach(cell => cell.classList.remove('clipboard-selected'));
      clipboardAnchor = null;
    }
    refreshSelection();
  }));
  auditGrid.querySelectorAll('.row-inspect').forEach(button => button.addEventListener('click', () => openInspector(button.closest('.audit-row'))));
  auditGrid.querySelector('tbody')?.addEventListener('click', event => {
    if (event.target.closest('select,input,button')) return;
    const row = event.target.closest('.audit-row');
    if (row) openInspector(row);
  });
  document.querySelector('#close-inspector')?.addEventListener('click', () => {
    document.querySelector('#patient-inspector .inspector-content').hidden = true;
    document.querySelector('#patient-inspector .inspector-empty').hidden = false;
    auditGrid.querySelectorAll('.is-inspected').forEach(row => row.classList.remove('is-inspected'));
  });
  ['#filter-doctor', '#filter-date', '#filter-incomplete', '#filter-criterion', '#filter-answer'].forEach(selector => document.querySelector(selector)?.addEventListener('change', applyGridFilters));
  document.querySelectorAll('[data-progress-doctor]').forEach(button => button.addEventListener('click', () => {
    document.querySelector('#filter-doctor').value = button.dataset.progressDoctor;
    applyGridFilters();
    document.querySelector('#filter-doctor').focus();
  }));
  document.querySelector('#clear-grid-filters')?.addEventListener('click', () => {
    document.querySelector('#filter-doctor').value = '';
    document.querySelector('#filter-date').value = '';
    document.querySelector('#filter-incomplete').checked = false;
    document.querySelector('#filter-criterion').value = '';
    document.querySelector('#filter-answer').value = '';
    applyGridFilters();
  });
  document.querySelector('#select-visible')?.addEventListener('change', event => {
    visibleRows().forEach(row => { row.querySelector('.row-select').checked = event.target.checked; });
    refreshSelection();
  });
  ['#bulk-criterion', '#bulk-value'].forEach(selector => document.querySelector(selector)?.addEventListener('change', refreshSelection));

  document.querySelector('#bulk-apply')?.addEventListener('click', () => {
    const rows = [...auditGrid.querySelectorAll('.row-select:checked')].map(input => input.closest('.audit-row'));
    const criterionId = document.querySelector('#bulk-criterion').value;
    const value = document.querySelector('#bulk-value').value;
    if (!rows.length || !criterionId || !value) return;
    if (!confirm(gridText(`Fill ${rows.length} selected row(s)?`, `تعبئة ${rows.length} صف محدد؟`))) return;
    const changes = rows.map(row => {
      const select = row.querySelector(`.audit-cell[data-criterion-id="${criterionId}"] .audit-answer`);
      return {row, select, sample_id: row.dataset.sampleId, criterion_id: criterionId, value, previous: select.value || null};
    });
    changes.forEach(change => { change.select.value = value; paintAnswer(change.select); });
    refreshGridProgress();
    queueGridSave(async () => {
      const result = await sendGridUpdate(`/raw-audits/${auditGrid.dataset.draftId}/answers`, {
        version: Number(auditGrid.dataset.version),
        updates: changes.map(({sample_id, criterion_id, value}) => ({sample_id, criterion_id, value}))
      });
      changes.forEach(change => { change.select.dataset.savedValue = value; });
      lastBulkChange = changes;
      const undo = document.querySelector('#grid-undo');
      undo.hidden = false;
      document.querySelector('#undo-message').textContent = gridText(`${changes.length} cells updated`, `تم تحديث ${changes.length} خلية`);
      return result;
    }, () => {
      changes.forEach(change => { change.select.value = change.previous || ''; paintAnswer(change.select); });
      refreshGridProgress();
    });
  });

  document.querySelector('#undo-bulk')?.addEventListener('click', () => {
    if (!lastBulkChange) return;
    const changes = lastBulkChange;
    lastBulkChange = null;
    changes.forEach(change => { change.select.value = change.previous || ''; paintAnswer(change.select); });
    refreshGridProgress();
    queueGridSave(async () => {
      const result = await sendGridUpdate(`/raw-audits/${auditGrid.dataset.draftId}/answers`, {
        version: Number(auditGrid.dataset.version),
        updates: changes.map(change => ({sample_id: change.sample_id, criterion_id: change.criterion_id, value: change.previous}))
      });
      changes.forEach(change => { change.select.dataset.savedValue = change.previous || ''; });
      document.querySelector('#grid-undo').hidden = true;
      return result;
    }, () => {
      changes.forEach(change => { change.select.value = change.value || ''; paintAnswer(change.select); });
      lastBulkChange = changes;
      refreshGridProgress();
    });
  });
  applyGridFilters();
  refreshGridProgress();
}

const finalizeAudit = document.querySelector('#finalize-audit');
if (finalizeAudit) {
  finalizeAudit.addEventListener('submit', async event => {
    event.preventDefault();
    await gridSaveQueue;
    if (!finalizeAudit.querySelector('button').disabled) finalizeAudit.submit();
  });
}
