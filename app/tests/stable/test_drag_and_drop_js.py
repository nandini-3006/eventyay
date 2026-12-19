"""Behaviour of the drag-and-drop scripts (issue #8551), run in Node.js against a tiny fake DOM.

Covered: Sortable.js wiring, keyboard reordering (arrow keys, Home/End), touch/pointer handling of
the handle, CSRF token lookup, per-category save groups, coalescing of queued saves, rollback with
an error message when a save fails, live-region announcements and formset ORDER renumbering.
"""

import shutil
import subprocess
from pathlib import Path


STATIC_DIR = Path(__file__).resolve().parents[2] / 'eventyay' / 'static'
DRAGNDROPLIST_JS = STATIC_DIR / 'pretixcontrol/js/ui/dragndroplist.js'
DRAGSORT_JS = STATIC_DIR / 'orga/js/dragsort.js'

FAKE_DOM = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

function parseSelector(selector) {
    return selector.split(',').map((part) => {
        const compound = part.trim();
        const tag = (compound.match(/^[a-zA-Z]+/) || [null])[0];
        const classes = [...compound.matchAll(/\.([\w-]+)/g)].map((m) => m[1]);
        const attrs = [...compound.matchAll(/\[([\w-]+)(?:([$]?=)"([^"]*)")?\]/g)].map((m) => ({
            name: m[1], op: m[2], value: m[3],
        }));
        return { tag, classes, attrs };
    });
}

class FakeElement {
    constructor(tag, attrs = {}) {
        this.tagName = tag.toUpperCase();
        this.attributes = new Map();
        this.children = [];
        this.parentElement = null;
        this.listeners = {};
        this.textContent = '';
        this.value = '';
        this.draggable = false;
        for (const [name, value] of Object.entries(attrs)) this.setAttribute(name, value);
    }
    get className() { return this.getAttribute('class') || ''; }
    set className(value) { this.setAttribute('class', value); }
    get classList() {
        const el = this;
        return {
            contains: (c) => el.className.split(/\s+/).includes(c),
            add: (...cs) => { el.className = [...new Set([...el.className.split(/\s+/), ...cs])].join(' ').trim(); },
            remove: (...cs) => { el.className = el.className.split(/\s+/).filter((c) => !cs.includes(c)).join(' '); },
        };
    }
    get dataset() {
        const data = {};
        for (const [name, value] of this.attributes) {
            if (name.startsWith('data-')) {
                data[name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = value;
            }
        }
        return data;
    }
    getAttribute(name) { return this.attributes.has(name) ? this.attributes.get(name) : null; }
    setAttribute(name, value) {
        this.attributes.set(name, String(value));
        if (name === 'draggable') this.draggable = value === 'true' || value === true;
        if (name === 'value') this.value = String(value);
    }
    hasAttribute(name) { return this.attributes.has(name); }
    removeAttribute(name) { this.attributes.delete(name); }
    matchesCompound({ tag, classes, attrs }) {
        if (tag && this.tagName !== tag.toUpperCase()) return false;
        if (!classes.every((c) => this.classList.contains(c))) return false;
        return attrs.every(({ name, op, value }) => {
            if (!this.hasAttribute(name)) return false;
            const actual = name === 'value' ? this.value : this.getAttribute(name);
            if (op === '=') return actual === value;
            if (op === '$=') return actual.endsWith(value);
            return true;
        });
    }
    matches(selector) { return parseSelector(selector).some((c) => this.matchesCompound(c)); }
    *descendants() {
        for (const child of this.children) {
            yield child;
            yield* child.descendants();
        }
    }
    querySelectorAll(selector) { return [...this.descendants()].filter((el) => el.matches(selector)); }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
    closest(selector) {
        for (let el = this; el; el = el.parentElement) if (el.matches(selector)) return el;
        return null;
    }
    detach() {
        if (this.parentElement) {
            const siblings = this.parentElement.children;
            siblings.splice(siblings.indexOf(this), 1);
            this.parentElement = null;
        }
    }
    appendChild(child) { child.detach(); child.parentElement = this; this.children.push(child); return child; }
    remove() { this.detach(); }
    insertAdjacentElement(where, el) {
        el.detach();
        const siblings = this.parentElement.children;
        const index = siblings.indexOf(this) + (where === 'afterend' ? 1 : 0);
        siblings.splice(index, 0, el);
        el.parentElement = this.parentElement;
        return el;
    }
    get previousElementSibling() {
        const s = this.parentElement.children; return s[s.indexOf(this) - 1] || null;
    }
    get nextElementSibling() {
        const s = this.parentElement.children; return s[s.indexOf(this) + 1] || null;
    }
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
    removeEventListener(type, fn) {
        this.listeners[type] = (this.listeners[type] || []).filter((f) => f !== fn);
    }
    dispatch(type, init = {}) {
        const evt = {
            type, target: this, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...init,
        };
        for (let el = this; el; el = el.parentElement) for (const fn of el.listeners[type] || []) fn(evt);
        for (const fn of document.listeners[type] || []) fn(evt);
        return evt;
    }
    focus() { document.activeElement = this; }
    getBoundingClientRect() { return { left: 0, top: 0, right: 10, bottom: 10 }; }
}

function h(tag, attrs = {}, children = []) {
    const el = new FakeElement(tag, attrs);
    for (const child of children) el.appendChild(child);
    return el;
}

const html = h('html', {}, [h('body')]);
global.document = {
    cookie: 'other=1; eventyay_csrftoken=cookie-token',
    readyState: 'complete',
    listeners: {},
    activeElement: null,
    body: html.children[0],
    createElement: (tag) => new FakeElement(tag),
    querySelector: (sel) => (sel === 'body' ? html.children[0] : html.querySelector(sel)),
    querySelectorAll: (sel) => html.querySelectorAll(sel),
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
    removeEventListener() {},
};
global.window = global;
global.scrollX = 0;
global.scrollY = 0;
global.alert = () => { throw new Error('window.alert must not be used'); };
console.error = () => {};

const sortables = [];
global.Sortable = { create(el, options) { sortables.push({ el, options }); return {}; } };

/* fetch() whose responses are resolved by the test, one request at a time. */
const requests = [];
global.fetch = (url, options) => new Promise((resolve, reject) => {
    requests.push({ url, options, resolve, reject });
});
const jsonResponse = (status, data) => ({
    ok: status >= 200 && status < 300,
    status,
    redirected: false,
    headers: { get: () => 'application/json' },
    json: async () => data,
});
const flush = async () => { for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r)); };
const ids = (list, attr = 'data-dnd-id') =>
    list.children.filter((r) => r.hasAttribute(attr)).map((r) => r.getAttribute(attr));
const liveText = () => (document.body.querySelector('[aria-live="polite"]') || {}).textContent;

function load(path) {
    vm.runInThisContext(fs.readFileSync(path, 'utf8'), { filename: path });
}
"""

DRAGNDROPLIST_SCENARIOS = r"""
function row(id, extra = []) {
    return h('tr', { 'data-dnd-id': id }, [
        h('td', {}, [h('button', { class: 'dragsort-button dragsort-handle', type: 'button', draggable: 'true' })]),
        ...extra,
    ]);
}
function list(url, group, rowIds) {
    const attrs = { 'data-dnd-url': url };
    if (group !== null) attrs['data-dnd-group'] = group;
    return h('tbody', attrs, rowIds.map((id) => row(id)));
}
const handleOf = (r) => r.querySelector('.dragsort-handle');
const key = (r, k) => handleOf(r).dispatch('keydown', { key: k });

// Products page: one list per category, all saved to the same endpoint.
const catA = list('/products/reorder', '1', ['a1', 'a2', 'a3']);
const catB = list('/products/reorder', '2', ['b1', 'b2']);
const productTable = h('table', {}, [catA, catB]);
// Order forms page: two sections that are saved together (no group attribute).
const customer = list('/questions/reorder', null, ['order_email', 'q1']);
const attendee = list('/questions/reorder', null, ['attendee_email', 'q2']);
// A formset: ORDER inputs are renumbered, nothing is sent.
function formRow(i, deleted = false) {
    const attrs = { 'data-formset-form': '' };
    if (deleted) attrs['data-formset-form-deleted'] = '';
    return h('div', attrs, [
        h('input', { name: `variations-${i}-ORDER`, value: String(i + 1) }),
        h('button', { class: 'dragsort-handle', type: 'button', draggable: 'true' }),
    ]);
}
const formsetBody = h(
    'div', { 'data-formset-body': '', 'data-dnd-formset': '' }, [formRow(0), formRow(1, true), formRow(2), formRow(3)],
);
const parentForm = h('form', {}, [h('div', {}, [formsetBody])]);
for (const el of [productTable, h('table', {}, [customer, attendee]), parentForm]) document.body.appendChild(el);

load(process.argv[1]);

(async () => {
    // --- Wiring: Sortable on every list, dragging only by the handle, native drag disabled.
    assert.strictEqual(sortables.length, 5);
    for (const { options } of sortables) {
        assert.strictEqual(options.handle, '.dragsort-handle');
        assert.ok(options.ghostClass, 'a drop placeholder must be styled');
    }
    assert.deepStrictEqual(sortables.slice(0, 4).map((s) => s.options.draggable), Array(4).fill('[data-dnd-id]'));
    assert.strictEqual(sortables[4].options.draggable, '[data-formset-form]');
    assert.ok(catA.querySelectorAll('.dragsort-handle').every((b) => b.draggable === false));

    // Touch / pointer: a handle added later (e.g. a new formset row) must not start a native drag.
    const lateRow = formRow(4);
    formsetBody.appendChild(lateRow);
    assert.strictEqual(handleOf(lateRow).draggable, true);
    handleOf(lateRow).dispatch('touchstart');
    assert.strictEqual(handleOf(lateRow).draggable, false);
    lateRow.remove();

    // --- Keyboard move: ArrowDown on a1 saves only category A, with the CSRF cookie.
    let evt = key(catA.children[0], 'ArrowDown');
    assert.ok(evt.defaultPrevented);
    assert.deepStrictEqual(ids(catA), ['a2', 'a1', 'a3']);
    assert.strictEqual(document.activeElement, handleOf(catA.children[1]), 'focus stays on the moved handle');
    assert.strictEqual(liveText(), 'Moved to position 2 of 3.');
    assert.strictEqual(requests.length, 1);
    assert.strictEqual(requests[0].url, '/products/reorder');
    assert.strictEqual(requests[0].options.method, 'POST');
    assert.strictEqual(requests[0].options.headers['X-CSRFToken'], 'cookie-token');
    assert.strictEqual(requests[0].options.headers['Content-Type'], 'application/json');
    assert.deepStrictEqual(JSON.parse(requests[0].options.body), { ids: ['a2', 'a1', 'a3'] });

    // --- Rapid moves while the save is in flight are coalesced into one follow-up request.
    key(catA.children[1], 'End');   // a1 -> last
    key(catA.children[0], 'ArrowDown'); // a2 -> middle
    assert.deepStrictEqual(ids(catA), ['a3', 'a2', 'a1']);
    assert.strictEqual(requests.length, 1, 'no second request while the first is in flight');
    requests[0].resolve(jsonResponse(200, { ok: true }));
    await flush();
    assert.strictEqual(requests.length, 2);
    assert.deepStrictEqual(JSON.parse(requests[1].options.body), { ids: ['a3', 'a2', 'a1'] });
    requests[1].resolve(jsonResponse(200, { ok: true }));
    await flush();
    assert.strictEqual(requests.length, 2);

    // --- A failed save restores the last confirmed order and shows an error.
    key(catA.children[2], 'Home');
    assert.deepStrictEqual(ids(catA), ['a1', 'a3', 'a2']);
    key(catA.children[1], 'ArrowUp'); // queued on top of the failing request
    requests[2].resolve(jsonResponse(400, { ok: false, error: 'nope' }));
    await flush();
    assert.deepStrictEqual(ids(catA), ['a3', 'a2', 'a1'], 'restored to the confirmed order');
    assert.strictEqual(requests.length, 3, 'queued moves are dropped after a failure');
    const error = document.body.querySelector('.dnd-save-error');
    assert.ok(error, 'an error message is shown');
    assert.strictEqual(error.getAttribute('role'), 'alert');
    assert.strictEqual(productTable.previousElementSibling, error, 'shown right above the table');
    assert.deepStrictEqual(ids(catB), ['b1', 'b2'], 'other categories are untouched');

    // Network errors and {ok: false} with HTTP 200 are failures, too.
    key(catA.children[0], 'ArrowDown');
    requests[3].reject(new TypeError('offline'));
    await flush();
    assert.deepStrictEqual(ids(catA), ['a3', 'a2', 'a1']);
    key(catA.children[0], 'ArrowDown');
    requests[4].resolve(jsonResponse(200, { ok: false, error: 'conflict' }));
    await flush();
    assert.deepStrictEqual(ids(catA), ['a3', 'a2', 'a1']);

    // A later successful save removes the error message.
    key(catA.children[0], 'ArrowDown');
    requests[5].resolve(jsonResponse(200, { ok: true }));
    await flush();
    assert.strictEqual(document.body.querySelector('.dnd-save-error'), null);
    assert.deepStrictEqual(ids(catA), ['a2', 'a3', 'a1']);

    // --- Drag and drop (Sortable onUpdate) in category B sends only category B.
    catB.children[1].insertAdjacentElement('afterend', catB.children[0]);
    sortables[1].options.onUpdate({ item: catB.children[1] });
    assert.deepStrictEqual(JSON.parse(requests[6].options.body), { ids: ['b2', 'b1'] });
    assert.strictEqual(liveText(), 'Moved to position 2 of 2.');
    requests[6].resolve(jsonResponse(200, { ok: true }));
    await flush();

    // Keys at the edges and unrelated keys do nothing.
    key(catB.children[0], 'ArrowUp');
    key(catB.children[0], 'Home');
    key(catB.children[1], 'End');
    evt = key(catB.children[0], 'Enter');
    assert.ok(!evt.defaultPrevented);
    assert.strictEqual(requests.length, 7);

    // --- Order forms: both sections share one endpoint and are saved together.
    key(attendee.children[1], 'ArrowUp');
    assert.deepStrictEqual(
        JSON.parse(requests[7].options.body), { ids: ['order_email', 'q1', 'q2', 'attendee_email'] },
    );
    requests[7].resolve(jsonResponse(200, {}));
    await flush();

    // --- Formsets: ORDER follows the DOM order, deleted (hidden) rows are skipped by the keyboard.
    const orders = () => formsetBody.children.map((f) => f.querySelector('input').value);
    const names = () => formsetBody.children.map((f) => f.querySelector('input').getAttribute('name'));
    key(formsetBody.children[2], 'ArrowUp'); // row 2 jumps over the deleted row 1, above row 0
    assert.deepStrictEqual(names(), ['2', '0', '1', '3'].map((i) => `variations-${i}-ORDER`));
    assert.deepStrictEqual(orders(), ['1', '2', '3', '4']);
    assert.strictEqual(liveText(), 'Moved to position 1 of 3.');
    formsetBody.children[3].insertAdjacentElement('beforebegin', formsetBody.children[0]);
    sortables[4].options.onUpdate({ item: formsetBody.children[2] });
    assert.deepStrictEqual(names(), ['0', '1', '2', '3'].map((i) => `variations-${i}-ORDER`));
    assert.deepStrictEqual(orders(), ['1', '2', '3', '4']);
    assert.strictEqual(requests.length, 8, 'formsets are saved with their form, not via fetch');

    // --- CSRF: falls back to the hidden input when the cookie is not readable.
    document.cookie = '';
    document.body.appendChild(h('input', { name: 'csrfmiddlewaretoken', value: 'input-token' }));
    assert.strictEqual(window.eventyayDragAndDrop.getCsrfToken(), 'input-token');
})().catch((err) => { console.log(err); process.exit(1); });
"""

DRAGSORT_SCENARIOS = r"""
function row(id) {
    const handle = h('button', { class: 'dragsort-button dragsort-handle', type: 'button' });
    return h('tr', { 'dragsort-id': id }, [h('td', {}, [handle])]);
}
const tbody = h('tbody', { 'dragsort-url': '/orga/tracks/' }, ['t1', 't2', 't3'].map(row));
const table = h('table', {}, [tbody]);
document.body.appendChild(table);
global.onReady = undefined;

load(process.argv[1]);

const key = (r, k) => r.querySelector('.dragsort-button').dispatch('keydown', { key: k });
const textResponse = (status) => ({ ok: status < 400, status, redirected: false, headers: { get: () => 'text/html' } });

(async () => {
    key(tbody.children[0], 'ArrowDown');
    assert.deepStrictEqual(ids(tbody, 'dragsort-id'), ['t2', 't1', 't3']);
    assert.strictEqual(liveText(), 'Moved to position 2 of 3.');
    assert.strictEqual(requests.length, 1);
    assert.strictEqual(requests[0].options.body.get('order'), 't2,t1,t3');
    assert.strictEqual(requests[0].options.headers['X-CSRFToken'], 'cookie-token');

    // Queued while in flight: coalesced into one follow-up request with the latest order.
    key(tbody.children[1], 'ArrowDown');
    key(tbody.children[0], 'ArrowDown');
    assert.strictEqual(requests.length, 1);
    requests[0].resolve(textResponse(200));
    await flush();
    assert.strictEqual(requests.length, 2);
    assert.strictEqual(requests[1].options.body.get('order'), 't3,t2,t1');
    requests[1].resolve(textResponse(200));
    await flush();

    // Failure: restore the confirmed order and show an inline error instead of an alert().
    key(tbody.children[2], 'ArrowUp');
    assert.deepStrictEqual(ids(tbody, 'dragsort-id'), ['t3', 't1', 't2']);
    requests[2].resolve(textResponse(500));
    await flush();
    assert.deepStrictEqual(ids(tbody, 'dragsort-id'), ['t3', 't2', 't1']);
    const error = document.body.querySelector('.dragsort-save-error');
    assert.ok(error);
    assert.strictEqual(error.getAttribute('role'), 'alert');
    assert.strictEqual(table.previousElementSibling, error);

    key(tbody.children[0], 'ArrowDown');
    requests[3].resolve(textResponse(200));
    await flush();
    assert.strictEqual(document.body.querySelector('.dragsort-save-error'), null);
})().catch((err) => { console.log(err); process.exit(1); });
"""


def run_node(script, path):
    node = shutil.which('node')
    assert node, 'Node.js is required to test the drag-and-drop scripts.'
    result = subprocess.run([node, '-e', FAKE_DOM + script, str(path)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_dragndroplist_reordering_behaviour():
    run_node(DRAGNDROPLIST_SCENARIOS, DRAGNDROPLIST_JS)


def test_dragsort_restores_order_and_coalesces_saves():
    run_node(DRAGSORT_SCENARIOS, DRAGSORT_JS)
