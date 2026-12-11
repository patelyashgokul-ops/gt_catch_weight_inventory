// Non-browser unit checks of the shipped client action's request state machine.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const path = require('node:path');
let Dashboard;
const services = {};
const sandbox = {
    Component: class {}, proxy: v => v, useProps: () => ({}), standardActionServiceProps: {},
    onWillStart: () => {}, onWillDestroy: () => {},
    useService: name => services[name],
    registry: {category: () => ({add: (name, component) => { Dashboard = component; }})},
    URL, Blob, setTimeout, _t: value => value,
};
const source = fs.readFileSync(path.join(__dirname, '../static/src/reporting/dashboard.js'), 'utf8')
    .replace(/^import .*;\r?\n/gm, '').replace('export class', 'class');
vm.runInNewContext(source, sandbox);
function deferred() { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return {promise, resolve, reject}; }
function create(orm) {
    services.orm = orm; services.action = {doAction: () => {}}; services.notification = {add: () => {}};
    const instance = new Dashboard(); instance.setup(); return instance;
}
(async () => {
    const failed = create({call: async () => { throw new Error('Denied'); }});
    await failed.load();
    assert.equal(failed.state.data, null); assert.equal(failed.state.error, 'Denied'); assert.equal(failed.state.loading, false);
    const first = deferred(), second = deferred(); let calls = 0;
    const instance = create({call: async (model, method) => method === 'get_filter_options' ? {} : (++calls === 1 ? first.promise : second.promise)});
    const oldRequest = instance.load(); const newRequest = instance.load();
    second.resolve({filters: {company_id: 2}, pieces: 9}); await newRequest;
    first.resolve({filters: {company_id: 1}, pieces: 1}); await oldRequest;
    assert.equal(instance.state.data.pieces, 9); assert.equal(instance.state.filters.company_id, 2);
    const pageResult = deferred(); instance.orm = {call: () => pageResult.promise};
    const oldPage = instance.page(100); instance.generation++; pageResult.resolve({rows: ['stale']}); await oldPage;
    assert.equal(instance.state.page, null);
    const next = deferred(), previous = deferred(); let pageCalls = 0;
    const paging = create({call: () => ++pageCalls === 1 ? next.promise : previous.promise});
    paging.state.data = {filters: {company_id: 1}}; paging.state.offset = 100;
    const oldNext = paging.page(100), latestPrevious = paging.page(-100);
    previous.resolve({rows: ['latest previous']}); await latestPrevious;
    next.resolve({rows: ['obsolete next']}); await oldNext;
    assert.equal(paging.state.offset, 0); assert.equal(paging.state.page.rows[0], 'latest previous');
    const obsoleteError = deferred(), currentPage = deferred(); pageCalls = 0;
    paging.orm = {call: () => ++pageCalls === 1 ? obsoleteError.promise : currentPage.promise};
    const notices = []; paging.notification = {add: text => notices.push(text)};
    const rejectedOldPage = paging.page(100), acceptedNewPage = paging.page(200);
    currentPage.resolve({rows: ['latest next']}); await acceptedNewPage;
    obsoleteError.reject(new Error('Obsolete failure')); await rejectedOldPage;
    assert.equal(notices.length, 0); assert.equal(paging.state.offset, 200);
    paging.orm = {call: async () => { throw new Error('Current failure'); }};
    await paging.page(100); assert.equal(notices[0], 'Current failure');
    assert.equal(instance.number(null), 'Unknown'); assert.equal(instance.number(0), '0');
    console.log('PASS: failure state, newer request wins, stale and out-of-order pagination ignored, current failures reported, unknown versus zero. No browser rendering claimed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
