const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function makeElement(id) {
  const classes = new Set();
  return {
    id,
    children: [],
    value: '',
    textContent: '',
    disabled: false,
    checked: false,
    type: '',
    placeholder: '',
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      toggle(c, on) { if (on) classes.add(c); else classes.delete(c); },
      contains(c) { return classes.has(c); },
    },
    append(...els) { this.children.push(...els); },
    replaceChildren(...els) { this.children = els; },
    cloneNode() { return makeElement(''); },
    setAttribute(k, v) { this[k] = v; },
    querySelectorAll() { return []; },
    addEventListener(ev, fn) { this['on_' + ev] = fn; },
    click() { if (this.on_click) return this.on_click(); },
    close() { this.open = false; },
    showModal() { this.open = true; },
  };
}

function harness() {
  const elements = new Map();
  function getEl(id) {
    if (!elements.has(id)) {
      elements.set(id, makeElement(id));
    }
    return elements.get(id);
  }
  const roleCbs = ['main', 'teacher', 'student', 'reviewer'].map((v) => {
    const c = makeElement('cb_' + v);
    c.type = 'checkbox';
    c.value = v;
    c.checked = true;
    return c;
  });
  getEl('pool-allowed-roles').querySelectorAll = () => roleCbs;

  const calls = [];
  const samplePool = {
    schema_version: 'goaltree.model_pool.v1',
    models: [
      { registry_id: 'ds-flash', display_name: 'DeepSeek Flash', model_id: 'deepseek-v4-1-flash-261017', base_url: 'https://ark.cn-beijing.volces.com/api/v3', auth_mode: 'bearer', has_key: true, enabled: true, preset: true, status_badge: 'verified', allowed_roles: ['main', 'teacher', 'student', 'reviewer'], privacy_scope: 'general' },
      { registry_id: 'qwen35-9b', display_name: 'Qwen3.5-9B', model_id: 'Qwen/Qwen3.5-9B', base_url: 'https://api.siliconflow.cn/v1', auth_mode: 'bearer', has_key: false, enabled: true, preset: true, status_badge: 'unconfigured', allowed_roles: ['main', 'student'], privacy_scope: 'general' },
    ],
    role_bindings: { main: 'ds-flash', teacher: null, student: 'qwen35-9b', reviewer: null },
    routing: { strategy: 'balanced', require_independent_reviewer: false },
  };

  const sandbox = {
    _calls: calls,
    _samplePool: samplePool,
    document: {
      getElementById: getEl,
      createElement: (tag) => {
        if (!/^[a-zA-Z][a-zA-Z0-9-]*$/.test(String(tag || ''))) {
          throw new Error(`Invalid HTML tag name: ${tag}`);
        }
        return makeElement('');
      },
      createDocumentFragment: () => makeElement('frag'),
      addEventListener() {},
      querySelector: () => null,
    },
    location: { href: 'http://127.0.0.1:8765/' },
    URL,
    setTimeout,
    clearTimeout,
    toast() {},
    renderConnection() {},
    poll() {},
    renderJob() {},
    adoptGoal() {},
    selectNode: async () => {},
    refreshTree: async () => {},
    renderRecovery: async () => {},
    renderPending: async () => {},
  };
  vm.createContext(sandbox);
  const src = fs.readFileSync(path.join(__dirname, '../kernel/web_assets/app.js'), 'utf8');
  vm.runInContext(src.slice(0, src.lastIndexOf('init();')) + `
    api = async (p, body) => {
      _calls.push({ path: p, body });
      if (p === '/api/models/pool/upsert') {
        const added = { ...body, status_badge: 'unverified', has_key: false, enabled: true, preset: false };
        return { ok: true, model: added, pool: { ..._samplePool, models: [..._samplePool.models, added] } };
      }
      if (p === '/api/models/pool/roles') {
        return { ok: true, pool: { ..._samplePool, ...body } };
      }
      if (p === '/api/config') return { configured: true, repeatable: [], workflows: [] };
      return {};
    };
    globalThis.m42 = { state, fillPool, openPoolEditor, savePoolModel, saveRoleBindings, renderRepeatable };
  `, sandbox);
  return { elements, getEl, calls, samplePool, m42: sandbox.m42 };
}

test('model pool UI adds 7th model and binds independent roles without resetting main', async () => {
  const h = harness();
  h.m42.fillPool(h.samplePool);
  h.m42.openPoolEditor(null);
  h.getEl('pool-registry-id').value = 'plug-ui-7';
  h.getEl('pool-display-name').value = 'Plug UI 7';
  h.getEl('pool-base-url').value = 'http://127.0.0.1:9001/v1';
  h.getEl('pool-model-id').value = 'plug7-wire';
  h.getEl('pool-auth-mode').value = 'none';
  await h.m42.savePoolModel();

  const upsertCall = h.calls.find((c) => c.path === '/api/models/pool/upsert');
  assert.ok(upsertCall);
  assert.equal(upsertCall.body.registry_id, 'plug-ui-7');
  assert.equal(upsertCall.body.auth_mode, 'none');
  assert.equal(h.elements.get('pool-list').children.length, 3);

  h.getEl('role-main-select').value = 'ds-flash';
  h.getEl('role-teacher-select').value = '';
  h.getEl('role-student-select').value = 'plug-ui-7';
  h.getEl('role-reviewer-select').value = 'ds-flash';
  await h.m42.saveRoleBindings();

  const roleCall = h.calls.find((c) => c.path === '/api/models/pool/roles');
  assert.equal(roleCall.body.role_bindings.main, 'ds-flash');
  assert.equal(roleCall.body.role_bindings.teacher, null);
  assert.equal(roleCall.body.role_bindings.student, 'plug-ui-7');
  assert.equal(roleCall.body.role_bindings.reviewer, 'ds-flash');
});

test('model pool UI swaps Teacher and Student independently and shows deployment provenance', async () => {
  const h = harness();
  h.m42.fillPool(h.samplePool);
  h.getEl('role-main-select').value = 'ds-flash';
  h.getEl('role-teacher-select').value = 'ds-flash';
  h.getEl('role-student-select').value = 'qwen35-9b';
  h.getEl('role-reviewer-select').value = '';
  await h.m42.saveRoleBindings();
  const call = h.calls.find((c) => c.path === '/api/models/pool/roles');
  assert.equal(call.body.role_bindings.teacher, 'ds-flash');
  assert.equal(call.body.role_bindings.student, 'qwen35-9b');
  // Swap only Teacher, keeping Student fixed
  h.getEl('role-teacher-select').value = '';
  h.getEl('role-student-select').value = 'qwen35-9b';
  await h.m42.saveRoleBindings();
  const calls = h.calls.filter((c) => c.path === '/api/models/pool/roles');
  assert.equal(calls[calls.length - 1].body.role_bindings.teacher, null);
  assert.equal(calls[calls.length - 1].body.role_bindings.student, 'qwen35-9b');
  // Deployment provenance is displayed in repeat-detail role decision card
  h.m42.state.config = {
    workflows: [],
    repeatable: [{
      workflow: { name: 'retail_after_sales', version: 1 }, status: 'completed', usage_reported: true,
      input_tokens: 10, output_tokens: 5, duration_ms: 100, stages: [{ stage: 'retail_extract', model: 'plug7-wire' }],
      role_decision: { teacher_needed: true, decisions: {
        teacher: { selected: 'dep-t', reason: 'manual_pin', selected_meta: {
          model_id: 'wire-t', endpoint_origin: 'http://127.0.0.1:9001', deployment_fingerprint: 'abcdef1234567890' } },
        student: { selected: 'dep-s', reason: 'evidence_ranked:balanced', selected_meta: {
          model_id: 'wire-s', endpoint_origin: 'http://127.0.0.1:9002', deployment_fingerprint: '0123456789abcdef' } },
      } },
    }],
  };
  h.m42.renderRepeatable();
  const serialized = JSON.stringify(h.getEl('repeat-detail').children);
  assert.match(serialized, /dep-t/);
  assert.match(serialized, /http:\/\/127\.0\.0\.1:9001/);
  assert.match(serialized, /abcdef12/);
  assert.match(serialized, /evidence_ranked:balanced/);
});

test('repeat-detail renders role_decision provenance card cleanly', () => {
  const h = harness();
  h.m42.state.config = {
    workflows: [],
    repeatable: [{
      workflow: { name: 'retail_after_sales', version: 1 },
      status: 'completed',
      usage_reported: true,
      input_tokens: 120,
      output_tokens: 30,
      duration_ms: 2000,
      stages: [{ stage: 'extract', model: 'plug7-wire' }],
      role_decision: {
        teacher_needed: false,
        teacher_skip_reason: 'admitted_student_standalone',
        decisions: { student: { selected: 'plug-ui-7', reason: 'evidence_ranked:balanced' } },
      },
    }],
  };
  h.m42.renderRepeatable();
  const panel = h.getEl('repeat-detail');
  assert.equal(panel.classList.contains('hidden'), false);
  const serialized = JSON.stringify(panel.children);
  assert.match(serialized, /plug-ui-7/);
  assert.match(serialized, /跳过 Teacher/);
});
