let firstCheckData = JSON.parse(document.querySelector('#initial-first-checks')?.textContent || 'null');
let firstCheckRow = null;
const firstCheckPanel = document.querySelector('#first-check-inspector');
const firstCheckRequestIds = new Map();

function newFirstCheckRequestId() {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  // HTTP LAN addresses lack randomUUID; getRandomValues still provides secure randomness.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function firstLabel(value) {
  return ({yes: gridText('Yes', 'نعم'), no: gridText('No', 'لا'), na: 'N/A'})[value] || '—';
}
function outcomeLabel(value) {
  return ({unknown: gridText('Unknown', 'غير معروف'),
    no_reminder_recorded: gridText('No reminder recorded', 'لا يوجد تذكير مسجل'),
    after_reminder: gridText('Verified completed after reminder', 'تم التحقق من الإكمال بعد التذكير')})[value] || '';
}
function riyadhTime(value) {
  return new Intl.DateTimeFormat(document.documentElement.lang, {
    timeZone: 'Asia/Riyadh', dateStyle: 'short', timeStyle: 'short'
  }).format(new Date(value));
}
function currentFirstSample() { return firstCheckData?.samples[firstCheckRow?.dataset.sampleId]; }
function currentFirstCells(row = firstCheckRow) { return [...(row?.querySelectorAll('.audit-cell') || [])]; }
function criterionLabel(cell) { return cell.querySelector('.audit-answer').getAttribute('aria-label'); }
function addOption(select, value, label) {
  const option = document.createElement('option'); option.value = value; option.textContent = label; select.append(option);
}
function acceptFirstChecks(data) {
  firstCheckData = data;
  const autoConfirm = document.querySelector('#auto-confirm-first-check');
  if (autoConfirm) autoConfirm.checked = Boolean(data.auto_confirm);
  document.querySelector('#first-check-count')?.replaceChildren(`${data.confirmed} / ${data.total}`);
  if (firstCheckRow) showFirstCheck(firstCheckRow);
}
function refreshFirstCheckControls() {
  const autoConfirm = document.querySelector('#auto-confirm-first-check');
  if (autoConfirm) autoConfirm.disabled = gridPending > 0 || gridFailed;
  if (!firstCheckPanel || !firstCheckRow) return;
  const first = currentFirstSample()?.first_check;
  const busy = gridPending > 0 || gridFailed;
  const complete = currentFirstCells().every(cell => Boolean(cell.querySelector('.audit-answer').value));
  const confirmButton = document.querySelector('#confirm-first-check');
  if (confirmButton) { confirmButton.hidden = Boolean(first); confirmButton.disabled = busy || !complete; }
  firstCheckPanel.querySelectorAll('form button').forEach(button => { button.disabled = busy || !first; });
  const outcomeButton = document.querySelector('#followup-form button');
  if (outcomeButton) outcomeButton.disabled ||= !document.querySelector('#followup-criterion').value;
}
function showFirstCheck(row) {
  if (!firstCheckPanel) return;
  firstCheckRow = row;
  const sample = currentFirstSample();
  const first = sample?.first_check;
  document.querySelector('#first-check-status').textContent = first
    ? (first.confirmation_method === 'automatic'
        ? gridText('Automatically confirmed: ', 'تم التأكيد تلقائياً: ')
        : gridText('Confirmed: ', 'تم التأكيد: ')) + riyadhTime(first.confirmed_at)
    : gridText('Review all answers, then confirm this patient’s first check.', 'راجع جميع الإجابات ثم أكد الفحص الأول لهذا المريض.');
  const body = document.querySelector('#first-check-values'); body.replaceChildren();
  const followupSelect = document.querySelector('#followup-criterion'); followupSelect?.replaceChildren();
  const targets = document.querySelector('#reminder-targets'); targets?.replaceChildren();
  for (const cell of currentFirstCells()) {
    const key = cell.dataset.criterionId;
    const current = cell.querySelector('.audit-answer').value;
    const initial = first?.answers[key];
    const tr = document.createElement('tr');
    for (const value of [criterionLabel(cell), firstLabel(initial), firstLabel(current)]) {
      const td = document.createElement('td'); td.textContent = value; tr.append(td);
    }
    if (initial === 'no' && current === 'yes') {
      const badge = document.createElement('small'); badge.className = 'followup-badge';
      badge.textContent = gridText('Completed later', 'اكتمل لاحقاً') + ' · ' + outcomeLabel(sample.followups[key]?.outcome || 'unknown');
      tr.lastChild.append(badge);
      if (followupSelect) addOption(followupSelect, key, criterionLabel(cell));
    }
    body.append(tr);
    if (initial === 'no' && ['no', 'yes'].includes(current) && targets) {
      const label = document.createElement('label'); label.className = 'checkbox-field';
      const check = document.createElement('input'); check.type = 'checkbox'; check.value = key;
      label.append(check, document.createTextNode(criterionLabel(cell))); targets.append(label);
    }
  }
  document.querySelector('#remind-doctor') && (document.querySelector('#remind-doctor').checked = false);
  updateFollowupReminders();
  const history = document.querySelector('#first-check-history'); history.replaceChildren();
  if (first) {
    const original = document.createElement('p');
    original.textContent = gridText('Original results: ', 'النتائج الأصلية: ') + currentFirstCells().map(cell =>
      `${criterionLabel(cell)}: ${firstLabel(first.original_answers[cell.dataset.criterionId])}`).join(' · ');
    history.append(original);
    for (const amendment of first.amendments) {
      const item = document.createElement('p');
      item.textContent = `${riyadhTime(amendment.at)} · ${gridText('User', 'المستخدم')} ${amendment.user_id} · ${amendment.reason} · ` +
        Object.entries(amendment.changes).map(([key, change]) => `${key}: ${firstLabel(change.previous)} → ${firstLabel(change.value)}`).join(' · ');
      history.append(item);
    }
  }
  refreshFirstCheckControls();
}
function updateFollowupReminders() {
  const select = document.querySelector('#followup-reminder');
  if (!select || !firstCheckRow) return;
  const criterion = document.querySelector('#followup-criterion').value;
  select.replaceChildren(); addOption(select, '', '—');
  for (const reminder of firstCheckData.reminders) {
    if (reminder.targets.some(target => target.sample_id === firstCheckRow.dataset.sampleId && target.criterion_id === criterion)) {
      addOption(select, reminder.id, riyadhTime(reminder.sent_at));
    }
  }
  const evidence = currentFirstSample()?.followups[criterion];
  document.querySelector('#followup-outcome').value = evidence?.outcome || 'unknown';
  select.value = evidence?.reminder_id || '';
  document.querySelector('#followup-verified').checked = evidence?.outcome === 'after_reminder';
}
function recordFirstAction(url, method, values, idempotent = false, feedbackSelector = '#first-check-feedback') {
  const key = JSON.stringify([url, values]);
  if (idempotent && !firstCheckRequestIds.has(key)) firstCheckRequestIds.set(key, newFirstCheckRequestId());
  const feedback = document.querySelector(feedbackSelector); feedback.textContent = '';
  const previousFailure = gridFailed;
  let recoverableFailure = false;
  return queueGridSave(async () => {
    setGridSaveState('saving', gridText('Saving…', 'جارٍ الحفظ…'));
    const response = await fetch(url, {method, headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
      body: JSON.stringify({...values, version: Number(auditGrid.dataset.version),
        ...(idempotent ? {request_id: firstCheckRequestIds.get(key)} : {})})});
    const result = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(result.detail || gridText('Unable to save. Try again.', 'تعذر الحفظ. حاول مجدداً.'));
      error.conflict = response.status === 409; throw error;
    }
    firstCheckRequestIds.delete(key);
    auditGrid.dataset.version = result.version;
    refreshGridProgress(result);
    setGridSaveState('saved', gridText('All changes saved', 'تم حفظ التغييرات'));
    feedback.textContent = gridText('Saved', 'تم الحفظ');
  }, error => {
    recoverableFailure = !error.conflict;
    feedback.textContent = error.message + ' ';
    const retry = document.createElement('button'); retry.type = 'button'; retry.className = 'button secondary small';
    retry.textContent = error.conflict ? gridText('Reload', 'إعادة تحميل') : gridText('Retry', 'إعادة المحاولة');
    retry.addEventListener('click', () => error.conflict ? location.reload() : recordFirstAction(url, method, values, idempotent, feedbackSelector));
    feedback.append(retry);
  }).then(() => {
    // A rejected evidence form must remain editable so its inputs can be corrected.
    if (recoverableFailure) { gridFailed = previousFailure; refreshGridProgress(); }
  });
}
document.querySelector('#auto-confirm-first-check')?.addEventListener('change', event => {
  const control = event.target;
  if (gridPending || gridFailed) { control.checked = Boolean(firstCheckData?.auto_confirm); return; }
  return recordFirstAction(`/raw-audits/${auditGrid.dataset.draftId}/first-check/auto-confirm`, 'PUT',
    {enabled: control.checked}, true, '#auto-first-check-feedback').then(() => {
      control.checked = Boolean(firstCheckData?.auto_confirm);
    });
});
refreshFirstCheckControls();
if (firstCheckPanel) {
  document.querySelector('#confirm-first-check')?.addEventListener('click', () => {
    if (!firstCheckRow || gridPending || gridFailed) return;
    recordFirstAction(`/raw-audits/${auditGrid.dataset.draftId}/samples/${firstCheckRow.dataset.sampleId}/first-check`, 'PUT', {}, true);
  });
  document.querySelector('#followup-criterion')?.addEventListener('change', updateFollowupReminders);
  document.querySelector('#followup-form')?.addEventListener('submit', event => {
    event.preventDefault(); if (gridPending || gridFailed) return;
    const criterion = document.querySelector('#followup-criterion').value;
    if (!criterion) return;
    const outcome = document.querySelector('#followup-outcome').value;
    const evidence = {outcome, reminder_id: outcome === 'after_reminder' ? document.querySelector('#followup-reminder').value : null,
      verified: document.querySelector('#followup-verified').checked};
    recordFirstAction(`/raw-audits/${auditGrid.dataset.draftId}/samples/${firstCheckRow.dataset.sampleId}`, 'PUT',
      {answers: {[criterion]: 'yes'}, followups: {[criterion]: evidence}});
  });
  document.querySelector('#reminder-form')?.addEventListener('submit', event => {
    event.preventDefault(); if (gridPending || gridFailed) return;
    let targets = [...document.querySelectorAll('#reminder-targets input:checked')].map(input =>
      ({sample_id: firstCheckRow.dataset.sampleId, criterion_id: input.value}));
    if (document.querySelector('#remind-doctor').checked) {
      targets = [];
      for (const row of auditGrid.querySelectorAll('.audit-row')) {
        if (row.dataset.doctor !== firstCheckRow.dataset.doctor) continue;
        const first = firstCheckData.samples[row.dataset.sampleId]?.first_check;
        for (const cell of currentFirstCells(row)) {
          if (first?.answers[cell.dataset.criterionId] === 'no' && cell.querySelector('.audit-answer').value === 'no') {
            targets.push({sample_id: row.dataset.sampleId, criterion_id: cell.dataset.criterionId});
          }
        }
      }
    }
    const local = document.querySelector('#reminder-sent-at').value;
    if (!targets.length || !local) {
      document.querySelector('#first-check-feedback').textContent = gridText('Select missing items and the actual sent time.', 'حدد البنود الناقصة ووقت الإرسال الفعلي.'); return;
    }
    recordFirstAction(`/raw-audits/${auditGrid.dataset.draftId}/reminders`, 'POST', {targets, sent_at: local + (local.length === 16 ? ':00' : '') + '+03:00'}, true);
  });
  document.querySelector('#amend-first-check')?.addEventListener('submit', event => {
    event.preventDefault(); if (gridPending || gridFailed) return;
    recordFirstAction(`/raw-audits/${auditGrid.dataset.draftId}/samples/${firstCheckRow.dataset.sampleId}/first-check/amend`, 'PUT',
      {answers: {[document.querySelector('#amend-criterion').value]: document.querySelector('#amend-value').value}, reason: document.querySelector('#amend-reason').value});
  });
}
