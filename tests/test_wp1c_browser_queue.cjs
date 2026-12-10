const assert = require('node:assert/strict');
const { randomUUID } = require('node:crypto');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');

const source = readFileSync(path.join(__dirname, '../app/static/work.js'), 'utf8');
const employee = { role: 'employee', username: 'synthetic-worker' };
const storeA = { id: 'store-a', name: 'Synthetic A' };
const storeB = { id: 'store-b', name: 'Synthetic B' };
const assignmentA1 = '9007199254740993';
const assignmentB = '9007199254740994';
const assignmentA2 = '9007199254740995';
const prefix = 'beautyledger-work:synthetic-worker:';
const slot = (store, assignment) => `${prefix}${store.id}:assignment:${assignment}`;
const flush = () => new Promise(resolve => setImmediate(resolve));

class Element {
  constructor(text = '') {
    this.textContent = text;
    this.value = '';
    this.children = [];
    this.listeners = {};
  }

  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  get childElementCount() { return this.children.length; }
  get options() { return this.children; }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  fire(name) { return this.listeners[name]({preventDefault() {}}); }
  querySelector() { return {}; }
  reset() {}
  focus() {}
}

function testPage(storage, assignment, send, persistent = new Map()) {
  const elements = new Map();
  const byId = id => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const fields = Object.fromEntries([
    'business_date', 'service_id', 'amount', 'discount', 'second_employee_id',
    'gift_reason', 'booking_reference', 'note',
  ].map(name => [name, new Element()]));
  byId('work-form').elements = fields;
  const app = runInNewContext(source + '\nworkLedger;', {
    AbortSignal, Option: Element, crypto: {randomUUID}, location: {hash: ''},
    byId, addLink() {}, storeHash: store => store.id, showStatus() {}, showLogin() {},
    setText: (id, value) => { byId(id).textContent = value; },
    addText: (parent, _tag, value) => {
      const element = new Element(value);
      parent.append(element);
      return element;
    },
    sessionStorage: {
      get length() { return storage.size; },
      key: index => [...storage.keys()][index] ?? null,
      getItem: key => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key),
    },
    localStorage: {
      get length() { return persistent.size; },
      key: index => [...persistent.keys()][index] ?? null,
      getItem: key => persistent.get(key) ?? null,
    },
    async api(url, options) {
      if (url.endsWith('/options')) {
        return {assignment_id: assignment, can_record: true, employee: 'Synthetic', colleagues: [],
                services: [{service_name: 'Synthetic', id: 'care-60', list_price_cents: 1500}]};
      }
      if (options?.method === 'POST') return send(JSON.parse(JSON.stringify(options.body)));
      return {records: []};
    },
  });
  app.setup();
  function openDraft() {
    byId('work-add').fire('click');
    fields.business_date.value = '2026-12-01';
    fields.service_id.value = 'care-60';
    fields.amount.value = '15.00';
    fields.note.value = 'Synthetic draft';
  }
  function saveDraft() {
    byId('work-form').fire('submit');
  }
  return { app, byId, openDraft, saveDraft, submitDraft() { openDraft(); saveDraft(); } };
}

test('a pending A1 draft retries after refresh in A1 and remains recoverable after A to B to A', async () => {
  const storage = new Map();
  const sent = [];
  const noDelivery = body => {
    sent.push(body);
    throw Error('Synthetic offline check');
  };
  const first = testPage(storage, assignmentA1, noDelivery);
  await first.app.navigate(employee, [storeA]);
  first.submitDraft();
  await flush();
  const original = storage.get(slot(storeA, assignmentA1));
  assert.equal(sent[0].expected_assignment_id, assignmentA1);

  const refreshed = testPage(storage, assignmentA1, noDelivery);
  await refreshed.app.navigate(employee, [storeA]);
  await flush();
  assert.deepEqual(sent, [sent[0], sent[0]]);
  const away = testPage(storage, assignmentB, noDelivery);
  await away.app.navigate(employee, [storeB]);
  const returned = testPage(storage, assignmentA2, noDelivery);
  await returned.app.navigate(employee, [storeA]);
  assert.equal(sent.length, 2);
  const recovered = returned.byId('work-recovery-items').children[0].children[1];
  assert.equal(recovered.value, original);
  assert.equal(recovered.readOnly, true);
  assert.equal(storage.get(slot(storeA, assignmentA1)), original);
  returned.submitDraft();
  await flush();
  assert.equal(sent[2].expected_assignment_id, assignmentA2);
  assert.notEqual(sent[2].request_key, sent[0].request_key);
  assert.equal(storage.get(slot(storeA, assignmentA1)), original);
  returned.app.clear();
  assert.equal(returned.byId('work-recovery-items').childElementCount, 0);
});

test('legacy snapshots stay byte-for-byte intact and are not posted', async () => {
  const legacy = `{  "action":"create", "payload":{"business_date":"2026-12-01", "service_id":"care-60",
    "amount_cents":1500, "request_key":"${'a'.repeat(32)}", "note":"synthetic legacy draft"} }`;
  const storage = new Map([[prefix + storeA.id, legacy], ['beautyledger-work:other:store-a', 'other']]);
  const posts = [];
  const persistent = new Map([[slot(storeA, assignmentA2), legacy]]);
  const page = testPage(storage, assignmentA2, body => { posts.push(body); }, persistent);
  await page.app.navigate(employee, [storeA]);
  await flush();
  const items = page.byId('work-recovery-items');
  assert.deepEqual(posts, []);
  assert.equal(items.childElementCount, 2);
  assert.equal(items.children[0].children[1].value, legacy);
  assert.equal(items.children[1].children[1].value, legacy);
  assert.equal(storage.get(prefix + storeA.id), legacy);
  assert.equal(persistent.get(slot(storeA, assignmentA2)), legacy);
});

test('a form opened before transfer still submits its initially captured assignment', async () => {
  const storage = new Map();
  const sent = [];
  let serverAssignment = assignmentA1;
  const page = testPage(storage, assignmentA1, request => {
    sent.push(request);
    if (request.expected_assignment_id !== serverAssignment) {
      throw Object.assign(Error('CURRENT_ASSIGNMENT_CHANGED'), {status: 409});
    }
  });
  await page.app.navigate(employee, [storeA]);
  page.openDraft();
  serverAssignment = assignmentA2;
  page.saveDraft();
  await flush();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].expected_assignment_id, assignmentA1);
  const recovered = page.byId('work-recovery-items').children[0].children[1];
  assert.deepEqual(JSON.parse(recovered.value).payload, sent[0]);
});

for (const [status, code] of [[409, 'CURRENT_ASSIGNMENT_CHANGED'], [428, 'RECORD_ASSIGNMENT_REQUIRED']]) {
  test(`assignment error ${status} preserves the original request for review`, async () => {
    const storage = new Map();
    const page = testPage(storage, assignmentA1, request => {
      assert.equal(request.expected_assignment_id, assignmentA1);
      throw Object.assign(Error(code), {status});
    });
    await page.app.navigate(employee, [storeA]);
    page.submitDraft();
    const original = storage.get(slot(storeA, assignmentA1));
    await flush();
    const items = page.byId('work-recovery-items');
    assert.equal(items.childElementCount, 1);
    assert.equal(items.children[0].children[1].value, original);
    assert.equal(storage.has(slot(storeA, assignmentA1)), false);
    assert.equal([...storage.values()][0], original);
    const posts = [];
    const refreshed = testPage(storage, assignmentA1, body => { posts.push(body); });
    await refreshed.app.navigate(employee, [storeA]);
    await flush();
    assert.deepEqual(posts, []);
    assert.equal(refreshed.byId('work-recovery-items').children[0].children[1].value, original);
  });
}
