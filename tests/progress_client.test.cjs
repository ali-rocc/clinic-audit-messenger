// DOM contract tests for the real client script; no browser or npm packages required.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const {webcrypto} = require('node:crypto');
const source = fs.readFileSync(path.join(__dirname, '../app/static/app.js'), 'utf8');

class Element {
  constructor() {
    this.dataset = {}; this.style = {}; this.attributes = {}; this.listeners = {};
    this.nodes = {}; this.lists = {}; this.value = ''; this.checked = false;
    const classes = new Set();
    this.classList = {
      add: value => classes.add(value), remove: value => classes.delete(value),
      contains: value => classes.has(value),
      toggle: (value, enabled) => enabled ? classes.add(value) : classes.delete(value),
    };
  }
  querySelector(selector) { return this.nodes[selector] || null; }
  querySelectorAll(selector) { return this.lists[selector] || []; }
  addEventListener(name, action) { (this.listeners[name] ||= []).push(action); }
  async emit(name) { for (const action of this.listeners[name] || []) await action({target: this, preventDefault() {}}); }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name] || null; }
  removeAttribute(name) { delete this.attributes[name]; }
  replaceChildren(...values) { this.children = values; this.textContent = values.map(String).join(''); }
  append(...items) { (this.children ||= []).push(...items); this.lastChild = this.children.at(-1); }
  focus() { this.focused = true; }
  click() { this.clicked = true; }
  remove() {}
}

function setup(kind = 'messages', lang = 'en') {
  const document = new Element();
  document.documentElement = {lang, dir: lang === 'ar' ? 'rtl' : 'ltr'};
  const downloads = [];
  document.body = {append: item => downloads.push(item)};
  document.createElement = () => new Element();
  document.createTextNode = value => value;
  function add(selector) { return document.nodes[selector] = new Element(); }
  add('meta[name="csrf-token"]').content = 'test-token';
  const steps = [1, 2, 3, 4].map(number => {
    const step = new Element(); step.dataset.workflowStep = String(number); return step;
  });
  document.lists['[data-workflow-step]'] = steps;
  let editor, checkbox, form, button;
  if (kind === 'messages') {
    add('.message-list').dataset.runId = 'run';
    add('#save-state'); add('#reviewed-count'); add('#export-result');
    form = add('#export-form'); form.action = '/runs/run/export';
    button = form.nodes.button = new Element();
    editor = new Element(); editor.dataset = {doctorId: '7', version: '1'}; editor.value = 'Original';
    checkbox = new Element();
    const card = new Element(); card.nodes['.message-reviewed'] = checkbox;
    editor.closest = () => card;
    document.lists['.message-editor'] = [editor];
    document.lists['.message-reviewed'] = [checkbox];
  } else if (kind === 'agreement-upload') {
    form = add('#agreement-upload'); form.action = '/agreements'; form.dataset.maxBytes = '1000';
    button = form.nodes.button = new Element();
    add('#agreement-file').files = [{name: 'agreements_20260928.xlsx', size: 900}];
    const reportDate = add('#agreement-date'); reportDate.dataset.today = '2026-10-01'; reportDate.value = '2026-10-01';
    add('#agreement-upload-error');
  } else {
    const grid = add('#audit-grid'); grid.dataset = {version: '1', draftId: 'draft', editable: '1'};
    form = add('#finalize-audit'); form.submit = () => { form.submitted = true; };
    button = add('#finalize-audit button'); form.nodes.button = button;
    add('#initial-progress').textContent = JSON.stringify({selected: 1, completed: 1, remaining: 0, percent: 100,
      completed_doctors: 1, total_doctors: 1, doctors: [{doctor: 'Doctor A', selected: 1, completed: 1, percent: 100}]});
    const state = add('#grid-save-state'); state.nodes.strong = new Element();
    ['#completed-count', '#remaining-count', '#completion-percent', '#completion-bar', '#completed-doctors', '#filter-doctor'].forEach(add);
    const doctor = new Element(); doctor.dataset.progressDoctor = 'Doctor A';
    doctor.nodes['.doctor-progress-count'] = new Element(); doctor.nodes.progress = new Element();
    document.lists['[data-progress-doctor]'] = [doctor];
  }
  const requests = [];
  const handlers = [];
  let requestId = 0;
  const context = vm.createContext({document, console, setTimeout: () => {}, crypto: {randomUUID: () => `request-${++requestId}`},
    window: {location: {assign: value => { document.location = value; }}},
    URL: {createObjectURL: () => 'blob:download', revokeObjectURL() {}}, FormData: class {},
    fetch: async (url, options) => {
      requests.push({url, options});
      assert.ok(handlers.length, 'Unexpected request');
      return handlers.shift()(url, options);
    },
  });
  vm.runInContext(source, context);
  return {document, context, add, editor, checkbox, form, button, requests, handlers, steps, downloads,
    evaluate: code => vm.runInContext(code, context),
    settle: () => vm.runInContext(kind === 'messages' ? 'messageQueue' : 'gridSaveQueue', context)};
}

function response(data, status = 200) {
  return {ok: status === 200, status, json: async () => data};
}

test('agreement upload uses raw bytes, report date and CSRF, then opens review', async () => {
  const h = setup('agreement-upload');
  const file = h.document.nodes['#agreement-file'];
  const date = h.document.nodes['#agreement-date'];
  await file.emit('change');
  assert.equal(date.value, '2026-09-28');
  h.handlers.push(() => response({location: '/runs/agreement'}));
  await h.form.emit('submit');
  assert.equal(h.requests[0].options.body, file.files[0]);
  assert.equal(h.requests[0].options.headers['Content-Type'], 'application/octet-stream');
  assert.equal(h.requests[0].options.headers['X-Report-Date'], '2026-09-28');
  assert.equal(h.requests[0].options.headers['X-CSRF-Token'], 'test-token');
  assert.equal(h.document.location, '/runs/agreement');
});

test('agreement upload exposes row errors, supports retry and rejects oversized files', async () => {
  const h = setup('agreement-upload');
  const file = h.document.nodes['#agreement-file'];
  const date = h.document.nodes['#agreement-date'];
  file.files[0].name = 'agreements_20260230.xlsx';
  await file.emit('change');
  assert.equal(date.value, '2026-10-01');
  h.handlers.push(() => response({detail: 'Invalid rows', issues: [{sheet: 'Balances', row: 2, column: 'Remained', message: 'Numeric amount required'}]}, 422));
  await h.form.emit('submit');
  assert.equal(h.button.disabled, false);
  assert.equal(file.disabled, false);
  assert.match(h.document.nodes['#agreement-upload-error'].textContent, /Balances · 2 · Remained/);
  file.files[0].size = 1001;
  await h.form.emit('submit');
  assert.equal(h.requests.length, 1);
  assert.match(h.document.nodes['#agreement-upload-error'].textContent, /size limit/);
});

test('agreement clinic message uses the special recipient key and three-step review', async () => {
  const h = setup();
  h.document.nodes['.message-list'].dataset.reviewStep = '2';
  h.document.nodes['.message-list'].dataset.exportStep = '3';
  h.editor.dataset.doctorId = 'clinic';
  h.evaluate('refreshMessageProgress()');
  assert.equal(h.steps[1].attributes['aria-current'], 'step');
  h.handlers.push(() => response({version: 1, reviewed: true}));
  h.checkbox.checked = true;
  await h.checkbox.emit('change'); await h.settle();
  assert.equal(h.requests[0].url, '/runs/run/messages/clinic/review');
  assert.equal(h.button.disabled, false);
  assert.equal(h.steps[2].attributes['aria-current'], 'step');
});

test('message review waits for saved content; edits clear review and block export', async () => {
  const h = setup();
  assert.equal(h.button.disabled, true);
  h.editor.value = 'Changed'; await h.editor.emit('input');
  h.handlers.push(() => response({version: 2, reviewed: false}));
  h.handlers.push(() => response({version: 2, reviewed: true}));
  h.checkbox.checked = true; await h.checkbox.emit('change'); await h.settle();
  assert.deepEqual(h.requests.map(r => JSON.parse(r.options.body)), [
    {message: 'Changed', version: 1}, {reviewed: true, version: 2},
  ]);
  assert.equal(h.button.disabled, false);
  assert.equal(h.steps[3].attributes['aria-current'], 'step');
  h.editor.value = 'Changed again'; await h.editor.emit('input');
  assert.equal(h.checkbox.checked, false);
  assert.equal(h.button.disabled, true);
});

test('failed save cannot confirm a message; retry saves before reviewing', async () => {
  const h = setup('messages', 'ar');
  h.editor.value = 'Edited'; await h.editor.emit('input');
  h.handlers.push(() => response({detail: 'Offline'}, 500));
  h.checkbox.checked = true; await h.checkbox.emit('change'); await h.settle();
  assert.equal(h.requests.length, 1);
  assert.equal(h.checkbox.checked, false);
  assert.equal(h.button.disabled, true);
  assert.match(h.document.nodes['#save-state'].textContent, /فشل الحفظ/);
  h.handlers.push(() => response({version: 2, reviewed: false}), () => response({version: 2, reviewed: true}));
  h.checkbox.checked = true; await h.checkbox.emit('change'); await h.settle();
  assert.equal(h.button.disabled, false);
});

test('typing during an outstanding save keeps the newer value dirty', async () => {
  const h = setup();
  let release;
  h.handlers.push(() => new Promise(resolve => { release = resolve; }));
  h.editor.value = 'First edit'; await h.editor.emit('input');
  const pending = h.editor.emit('blur');
  await new Promise(resolve => setImmediate(resolve));
  h.editor.value = 'Newer edit'; await h.editor.emit('input');
  release(response({version: 2, reviewed: false}));
  await pending; await h.settle();
  assert.equal(h.editor.dataset.dirty, '1');
  assert.equal(h.editor.value, 'Newer edit');
  assert.equal(h.button.disabled, true);
});

test('failed download can be retried; successful download consumes review controls', async () => {
  const h = setup();
  h.handlers.push(() => response({version: 1, reviewed: true}));
  h.checkbox.checked = true; await h.checkbox.emit('change'); await h.settle();
  h.handlers.push(() => response({detail: 'Export unavailable'}, 500));
  await h.form.emit('submit');
  assert.equal(h.button.disabled, false);
  assert.equal(h.checkbox.disabled, false);
  h.handlers.push(() => ({ok: true, headers: {get: name => name === 'Content-Type'
    ? 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' : 'attachment; filename="audit.xlsx"'}, blob: async () => ({})}));
  await h.form.emit('submit');
  assert.equal(h.downloads[0].download, 'audit.xlsx');
  assert.equal(h.button.disabled, true);
  assert.equal(h.checkbox.disabled, true);
  assert.equal(h.editor.readOnly, true);
  assert.equal(h.document.nodes['#export-result'].hidden, false);
  assert.ok(h.steps.every(step => step.classList.contains('done')));
});

test('doctor filtering keeps global totals; pending and failed saves block finalization', async () => {
  const h = setup('grid');
  assert.equal(h.button.disabled, false);
  await h.document.lists['[data-progress-doctor]'][0].emit('click');
  assert.equal(h.document.nodes['#filter-doctor'].value, 'Doctor A');
  assert.equal(h.document.nodes['#completed-count'].textContent, '1');
  h.evaluate('globalThis.releaseSave = null; queueGridSave(() => new Promise(resolve => { releaseSave = resolve; }))');
  assert.equal(h.button.disabled, true);
  await new Promise(resolve => setImmediate(resolve));
  h.evaluate('releaseSave()'); await h.settle();
  assert.equal(h.button.disabled, false);
  await h.evaluate('queueGridSave(() => Promise.reject(new Error("Offline")))');
  assert.equal(h.button.disabled, true);
  await h.form.emit('submit');
  assert.notEqual(h.form.submitted, true);
  await h.evaluate('queueGridSave(() => Promise.resolve())');
  await h.form.emit('submit');
  assert.equal(h.form.submitted, true);
});

function setupFirstChecks(confirmed = false, lang = 'en', httpLan = false) {
  const h = setup('grid', lang);
  // HTTP network origins expose getRandomValues, but not randomUUID.
  if (httpLan) h.context.crypto = {getRandomValues: array => webcrypto.getRandomValues(array)};
  const grid = h.document.nodes['#audit-grid'];
  grid.dataset.firstCheckRequired = '1'; grid.dataset.confirmed = confirmed ? '1' : '0';
  const first = confirmed ? {answers: {plan: 'no'}, original_answers: {plan: 'no'},
    confirmed_at: '2026-09-20T08:00:00+00:00', confirmed_by: 1, amendments: []} : null;
  const data = {enabled: true, confirmed: confirmed ? 1 : 0, total: 1,
    samples: {'sample-1': {first_check: first, followups: {}}}, reminders: []};
  h.add('#initial-first-checks').textContent = JSON.stringify(data);
  const panel = h.add('#first-check-inspector');
  ['#first-check-count', '#first-check-feedback', '#confirm-first-check', '#first-check-status', '#first-check-values',
    '#first-check-history', '#reminder-targets', '#remind-doctor', '#reminder-sent-at', '#reminder-form',
    '#followup-form', '#followup-criterion', '#followup-outcome', '#followup-reminder', '#followup-verified',
    '#auto-confirm-first-check', '#auto-first-check-feedback'].forEach(h.add);
  const followupButton = h.add('#followup-form button');
  panel.lists['form button'] = [followupButton];
  const row = new Element(); row.dataset = {sampleId: 'sample-1', doctor: 'Doctor A'};
  const cell = new Element(); cell.dataset.criterionId = 'plan';
  const answer = new Element(); answer.value = 'no'; answer.setAttribute('aria-label', 'Plan');
  cell.nodes['.audit-answer'] = answer; row.lists['.audit-cell'] = [cell];
  h.context.testFirstRow = row;
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../app/static/first_checks.js'), 'utf8'), h.context);
  h.evaluate('showFirstCheck(testFirstRow); refreshGridProgress()');
  return {...h, firstData: data, row, answer};
}

for (const httpLan of [false, true]) {
  const origin = httpLan ? 'HTTP LAN' : 'localhost/HTTPS';

  test(`first-check confirmation gates finalization and reuses request identifier after failure (${origin})`, async () => {
    const h = setupFirstChecks(false, 'en', httpLan);
    const confirm = h.document.nodes['#confirm-first-check'];
    assert.equal(h.button.disabled, true);
    assert.equal(confirm.disabled, false);
    h.handlers.push(() => response({detail: 'Temporary failure'}, 500));
    await confirm.emit('click'); await h.settle();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(h.button.disabled, true);
    assert.equal(confirm.disabled, false);
    const data = {...h.firstData, confirmed: 1, samples: {'sample-1': {followups: {}, first_check: {
      answers: {plan: 'no'}, original_answers: {plan: 'no'}, confirmed_at: '2026-09-20T08:00:00+00:00', amendments: []}}}};
    h.handlers.push(() => response({version: 2, first_checks: data}));
    await confirm.emit('click'); await h.settle();
    assert.equal(JSON.parse(h.requests[0].options.body).request_id, JSON.parse(h.requests[1].options.body).request_id);
    assert.equal(h.button.disabled, false);
    assert.equal(confirm.hidden, true);
    assert.equal(h.document.nodes['#first-check-count'].textContent, '1 / 1');
  });

  test(`reminder form records Riyadh time and target without inferring follow-up completion (${origin})`, async () => {
    const h = setupFirstChecks(true, 'ar', httpLan);
    const selected = new Element(); selected.value = 'plan';
    h.document.lists['#reminder-targets input:checked'] = [selected];
    h.document.nodes['#reminder-sent-at'].value = '2026-09-20T11:04:32';
    h.handlers.push(() => response({version: 2, first_checks: {...h.firstData, reminders: [{id: 'reminder-1',
      sent_at: '2026-09-20T08:04:32+00:00', targets: [{sample_id: 'sample-1', criterion_id: 'plan'}]}]}}));
    await h.document.nodes['#reminder-form'].emit('submit'); await h.settle();
    const body = JSON.parse(h.requests[0].options.body);
    assert.equal(body.sent_at, '2026-09-20T11:04:32+03:00');
    assert.deepEqual(body.targets, [{sample_id: 'sample-1', criterion_id: 'plan'}]);
    assert.equal(h.answer.value, 'no');
    assert.equal(h.document.nodes['#followup-outcome'].value, 'unknown');
  });

  test(`auto confirmation toggles without an inspected row and refreshes the finalize gate (${origin})`, async () => {
    const h = setupFirstChecks(false, 'en', httpLan);
    h.evaluate('firstCheckRow = null; refreshFirstCheckControls()');
    const control = h.document.nodes['#auto-confirm-first-check'];
    assert.equal(control.disabled, false);
    let release;
    h.handlers.push(() => new Promise(resolve => { release = resolve; }));
    control.checked = true;
    const pending = control.emit('change');
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(control.disabled, true);
    assert.equal(h.button.disabled, true);
    const body = JSON.parse(h.requests[0].options.body);
    assert.equal(h.requests[0].url, '/raw-audits/draft/first-check/auto-confirm');
    assert.equal(body.enabled, true);
    assert.equal(body.version, 1);
    if (httpLan) assert.match(body.request_id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    assert.equal(h.requests[0].options.headers['X-CSRF-Token'], 'test-token');
    release(response({version: 2, first_checks: {...h.firstData, auto_confirm: true, confirmed: 1}}));
    await pending; await h.settle();
    assert.equal(control.checked, true);
    assert.equal(control.disabled, false);
    assert.equal(h.button.disabled, false);
    h.handlers.push(() => response({version: 3, first_checks: {...h.firstData, auto_confirm: false, confirmed: 1}}));
    control.checked = false;
    await control.emit('change'); await h.settle();
    assert.equal(control.checked, false);
    assert.equal(h.button.disabled, false); // Disabling keeps confirmations.
    assert.notEqual(JSON.parse(h.requests[1].options.body).request_id, body.request_id);
    h.handlers.push(() => response({version: 4, first_checks: {...h.firstData, auto_confirm: true, confirmed: 1}}));
    control.checked = true;
    await control.emit('change'); await h.settle();
    assert.equal(control.checked, true);
    assert.notEqual(JSON.parse(h.requests[2].options.body).request_id, body.request_id);
  });

  test(`failed auto switch restores saved state and retry preserves the request identifier (${origin})`, async () => {
    const h = setupFirstChecks(false, 'en', httpLan);
    const control = h.document.nodes['#auto-confirm-first-check'];
    const feedback = h.document.nodes['#auto-first-check-feedback'];
    h.handlers.push(() => response({detail: 'Temporary failure'}, 500));
    control.checked = true;
    await control.emit('change'); await h.settle();
    assert.equal(control.checked, false);
    assert.equal(control.disabled, false);
    assert.equal(h.button.disabled, true);
    assert.match(feedback.textContent, /Temporary failure/);
    const retry = feedback.children.at(-1);
    h.handlers.push(() => response({version: 2, first_checks: {...h.firstData, auto_confirm: true, confirmed: 1}}));
    await retry.emit('click'); await h.settle();
    assert.equal(JSON.parse(h.requests[0].options.body).request_id, JSON.parse(h.requests[1].options.body).request_id);
    assert.equal(control.checked, true);
    assert.equal(h.button.disabled, false);
  });
}

test('automatic confirmation from an answer save updates counts and inspector status', async () => {
  const h = setupFirstChecks(false, 'ar');
  const first = {answers: {plan: 'no'}, original_answers: {plan: 'no'}, confirmation_method: 'automatic',
    confirmed_at: '2026-09-20T08:00:00+00:00', confirmed_by: 1, amendments: []};
  h.handlers.push(() => response({version: 2, first_checks: {...h.firstData, auto_confirm: true, confirmed: 1,
    samples: {'sample-1': {first_check: first, followups: {}}}}}));
  await h.evaluate("queueGridSave(() => sendGridUpdate('/raw-audits/draft/samples/sample-1', {version: 1, answers: {plan: 'no'}}))");
  await h.settle();
  assert.equal(h.requests.length, 1); // Confirmation happens with the save, with no extra request.
  assert.equal(h.document.nodes['#first-check-count'].textContent, '1 / 1');
  assert.match(h.document.nodes['#first-check-status'].textContent, /تم التأكيد تلقائياً/);
  assert.equal(h.document.nodes['#confirm-first-check'].hidden, true);
  assert.equal(h.button.disabled, false);
});
