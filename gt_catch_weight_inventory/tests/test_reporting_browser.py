"""Non-interfering Odoo headless browser checks; never Computer Use.

The core harness creates a separate temporary Chrome profile with --headless.
It does not attach to any existing browser or use the interactive desktop.
"""
from unittest.mock import patch
from pathlib import Path
from threading import RLock
import json
import time

import psutil

from odoo.tests import tagged
from odoo.tests.common import ChromeBrowser, HttpCase
from odoo.http.session import SessionStore
from odoo.addons.base.models import ir_http as base_ir_http

from .common import CatchWeightCase
from .test_inventory_execution import TestInventoryExecution


@tagged('post_install', '-at_install', 'gt_cw_phase5_browser', '-standard')
class TestReportingBrowser(CatchWeightCase, HttpCase):
    activate = TestInventoryExecution.activate
    operation = TestInventoryExecution.operation
    complete = TestInventoryExecution.complete
    stock = TestInventoryExecution.stock
    assert_stock = TestInventoryExecution.assert_stock
    adjustment = TestInventoryExecution.adjustment

    def setUp(self):
        super().setUp()
        self.supplier = self.env.ref('stock.stock_location_suppliers')
        self.customer = self.env.ref('stock.stock_location_customers')
        self.config = self.configs.create(self.config_values())
        self.config.action_request_pending()

    def _headless(self, action, code, user=None, path=None):
        user = user or self.auditor
        # HttpCase authenticates through its isolated test credential patch.
        # Rotating passwords here also changes session-token state while the
        # shared test cursor serves concurrent asset/RPC requests.
        original = ChromeBrowser._wait_code_ok
        completed = False
        owned_processes = []
        session_io_lock = RLock()
        native_save, native_get = SessionStore.save, SessionStore.get
        native_check = base_ir_http.check

        def observed_session_check(session, request_or_env):
            try:
                return native_check(session, request_or_env)
            except Exception as exc:
                self._logger.warning('Headless native session validation failed: %s: %s', type(exc).__name__, str(exc))
                raise

        def verified_session_save(store, session):
            # Core's Windows filesystem writer suppresses replace errors. Keep
            # its real JSON/session/token semantics, but serialize test HTTP
            # readers/writers and require the session to reach the disk.
            expected = json.loads(json.dumps(dict(session)))
            with session_io_lock:
                for attempt in range(20):
                    native_save(store, session)
                    try:
                        actual = json.loads(Path(store.get_session_path(session.sid)).read_text(encoding='utf-8'))
                    except (OSError, ValueError):
                        actual = None
                    if actual == expected:
                        if attempt:
                            self._logger.warning('Headless test session persistence required %s Windows I/O retries', attempt)
                        return
                    time.sleep(.05)
                raise AssertionError('Native filesystem session was not persisted; authentication is not bypassed')

        def locked_session_get(store, *args, **kwargs):
            with session_io_lock:
                return native_get(store, *args, **kwargs)

        def capture(browser, *args, **kwargs):
            nonlocal completed
            result = original(browser, *args, **kwargs)
            self.assertFalse(browser._result.cancelled(), 'Browser must signal actual success')
            self.assertTrue(browser._result.result(timeout=0))
            self.assertFalse(browser.had_failure)
            future = browser.take_screenshot(prefix='phase5_')
            if future:
                self.assertTrue(future.result(timeout=20).get('data'))
            process = psutil.Process(browser.chrome.pid)
            owned_processes.extend([process, *process.children(recursive=True)])
            completed = True
            return result

        # Core success screenshots are optional; explicitly retain actual evidence.
        try:
            with patch.object(ChromeBrowser, '_wait_code_ok', capture), \
                    patch('odoo.tests.common.CHECK_BROWSER_ITERATIONS', 600), \
                    patch.object(SessionStore, 'save', verified_session_save), \
                    patch.object(SessionStore, 'get', locked_session_get), \
                    patch.object(base_ir_http, 'check', observed_session_check):
                if path is None:
                    action_id = action if isinstance(action, int) else self.env.ref(action).id
                    path = '/odoo/action-%s' % action_id
                self.browser_js(path, code,
                                login=user.login, timeout=120, watch=False, debug=False)
        except psutil.NoSuchProcess:
            if not completed:
                raise
            # Odoo's Windows teardown can inspect a child that exited between
            # wait_procs and name/status. Only tolerate this AFTER real success
            # and a nonempty screenshot; never catch application assertions.
            for process in owned_processes:
                try:
                    if process.is_running():
                        process.terminate()
                except psutil.NoSuchProcess:
                    pass
            unused, alive = psutil.wait_procs(owned_processes, timeout=3)
            for process in alive:
                try:
                    process.kill()
                except psutil.NoSuchProcess:
                    pass
            psutil.wait_procs(alive, timeout=3)
            self._logger.warning('P5 headless assertions and screenshot passed; tolerated only the Windows exited-child teardown race')

    def test_p5_headless_dashboard_filters_and_empty_history(self):
        self.activate(0, 0)
        self.complete(10, 99)
        self._headless('gt_catch_weight_inventory.action_cw_dashboard', """
            (async () => {
                const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
                const wait = async predicate => {
                    for (let i = 0; i < 300; i++) { if (predicate()) return; await pause(200); }
                    throw new Error('Dashboard condition timed out: ' + document.body.innerText);
                };
                const values = () => [...document.querySelectorAll('.cw-kpis strong')].map(e => e.textContent.trim());
                await wait(() => document.querySelectorAll('.cw-kpis strong').length === 6);
                if (/[\u00c3\u00c2]/.test(document.querySelector('.o_gt_cw_dashboard header span').textContent)) {
                    throw new Error('Dashboard heading contains corrupted text encoding');
                }
                if (values()[0] !== '1' || values()[1] !== '10' || !values()[2].startsWith('99')) {
                    throw new Error('Incorrect actual dashboard values: ' + values());
                }
                const change = (name, value) => {
                    const input = document.querySelector('[name="' + name + '"]');
                    input.value = value; input.dispatchEvent(new Event('change', {bubbles: true}));
                };
                change('date_from', '2000-01-01'); change('date_to', '2000-01-31');
                document.querySelector('.o_gt_cw_dashboard form').requestSubmit();
                await wait(() => document.body.innerText.includes('No posted movements for this period.'));
                if (values()[1] !== '10' || !values()[2].startsWith('99')) throw new Error('Date changed current stock');
                document.querySelector('.o_gt_cw_dashboard header button').click();
                await wait(() => document.querySelectorAll('.cw-kpis strong').length === 6 &&
                    !document.querySelector('[name=date_from]').value && document.body.innerText.toLowerCase().includes('receipt'));
                change('unit', 'lb'); document.querySelector('.o_gt_cw_dashboard form').requestSubmit();
                await wait(() => values()[2]?.includes('LB'));
                if (!values()[2].startsWith('218.26')) throw new Error('LB display does not match canonical total: ' + values()[2]);
                document.querySelector('.o_gt_cw_dashboard header button').click();
                await wait(() => values()[2]?.includes('KG'));
                let exportedBlob, exportedName;
                const originalURL = URL.createObjectURL.bind(URL);
                const originalClick = HTMLAnchorElement.prototype.click;
                URL.createObjectURL = blob => { exportedBlob = blob; return originalURL(blob); };
                HTMLAnchorElement.prototype.click = function () {
                    if (this.download) { exportedName = this.download; return; }
                    return originalClick.call(this);
                };
                const exportSelect = document.querySelector('select:not([name])');
                exportSelect.value = 'movements'; exportSelect.dispatchEvent(new Event('change', {bubbles: true}));
                [...document.querySelectorAll('button')].find(button => button.textContent.trim() === 'Export CSV').click();
                await wait(() => exportedBlob && exportedName);
                const bytes = new Uint8Array(await exportedBlob.arrayBuffer());
                if (bytes[0] !== 239 || bytes[1] !== 187 || bytes[2] !== 191) throw new Error('CSV has no UTF-8 BOM');
                if (exportedName !== 'catch_weight_movements.csv' || !(await exportedBlob.text()).includes('CW Product')) {
                    throw new Error('CSV UI exported the wrong report');
                }
                URL.createObjectURL = originalURL; HTMLAnchorElement.prototype.click = originalClick;
                // Prevent a filesystem download in this headless test; the real
                // UI's generated Blob and filename have been checked above.
                const unit = document.querySelector('[name=unit]');
                unit.add(new Option('Invalid test unit', 'invalid'));
                change('unit', 'invalid'); document.querySelector('.o_gt_cw_dashboard form').requestSubmit();
                await wait(() => document.body.innerText.includes('Report unavailable.'));
                if (document.querySelector('.cw-kpis')) throw new Error('Failure was shown as successful stock totals');
                document.querySelector('.o_gt_cw_dashboard header button').click();
                await wait(() => values()[2]?.includes('KG'));
                console.log('test successful');
            })();
        """)

    def test_p5_headless_authorized_drilldown(self):
        self.activate(0, 0)
        self.complete(10, 99)
        self._headless('gt_catch_weight_inventory.action_cw_dashboard', """
            (async () => {
                const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
                const wait = async predicate => {
                    for (let i = 0; i < 300; i++) { if (predicate()) return; await pause(200); }
                    throw new Error('Drill-down condition timed out: ' + document.body.innerText);
                };
                await wait(() => document.querySelector('.cw-kpis button'));
                document.querySelector('.cw-kpis button').click();
                await wait(() => document.querySelector('.o_data_row'));
                if (!document.querySelector('.o_list_view').textContent.includes('CW Product')) throw new Error('Wrong product domain');
                document.querySelector('.o_data_row .o_data_cell').click();
                await wait(() => document.querySelector('.o_form_view [name=nominal_weight_per_piece]'));
                if (document.querySelector('.o_form_view [name=nominal_weight_per_piece] input:not([readonly]):not([disabled])')) {
                    throw new Error('Auditor gained editable configuration');
                }
                console.log('test successful');
            })();
        """)

    def test_p5_headless_empty_dashboard(self):
        self._headless('gt_catch_weight_inventory.action_cw_dashboard', """
            (async () => {
                for (let i = 0; i < 300; i++) {
                    if (document.querySelectorAll('.cw-kpis strong').length === 6) break;
                    await new Promise(resolve => setTimeout(resolve, 200));
                }
                if (!document.body.innerText.includes('No authorized current stock for these filters.')) {
                    throw new Error('Missing valid empty dashboard state: ' + document.body.innerText);
                }
                if (document.body.innerText.includes('Report unavailable.')) throw new Error('Empty data was treated as failure');
                console.log('test successful');
            })();
        """)

    def _native_form(self, action, field, user, extra=''):
        self._headless(action, """
            (async () => {
                const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
                const wait = async predicate => {
                    for (let i = 0; i < 150; i++) { if (predicate()) return; await pause(200); }
                    throw new Error('Native form condition timed out: ' + document.body.innerText);
                };
                await wait(() => document.querySelector('.o_form_view') || document.querySelector('.o_data_row'));
                if (!document.querySelector('.o_form_view')) document.querySelector('.o_data_row .o_data_cell').click();
                await wait(() => document.querySelector('.o_form_view [name=%s]'));
                %s
                console.log('test successful');
            })();
        """ % (field, extra), user=user)

    def test_p5_headless_native_workflows_and_reports(self):
        self.config.write({'tolerance_enabled': True, 'minimum_weight_per_piece': 9,
                           'maximum_weight_per_piece': 11, 'tolerance_policy': 'approval'})
        self.activate(10, 100)
        correction = self.adjustment(10, 99)
        picking, move, line = self.operation(10, 120)
        exception = self.env['gt.cw.exception'].with_user(self.operator).create({
            'company_id': self.company.id, 'config_id': self.config.id, 'move_line_id': line.id,
            'assigned_user_id': self.manager.id, 'reason': 'Independent measured browser exception review'})
        exception.action_submit()
        exception.with_user(self.manager).action_review()
        reconciliation = self.env['gt.cw.reconciliation'].with_user(self.supervisor).create({
            'company_id': self.company.id, 'config_id': self.config.id})
        reconciliation.action_check()
        self._native_form('gt_catch_weight_inventory.action_cw_opening', 'config_id', self.operator)
        self._native_form('gt_catch_weight_inventory.action_cw_exception', 'config_id', self.operator,
            "if (document.querySelector('button[name=action_approve]')) throw new Error('Operator gained approval shortcut');")
        self._native_form('gt_catch_weight_inventory.action_cw_exception', 'config_id', self.manager,
            "if (!document.querySelector('button[name=action_approve]')) throw new Error('Independent review action missing');")
        self._native_form('gt_catch_weight_inventory.action_cw_reconciliation', 'config_id', self.supervisor)
        self._native_form('gt_catch_weight_inventory.action_cw_adjustment', 'config_id', self.manager, """
            const post = document.querySelector('button[name=action_post]');
            if (!post) throw new Error('Approved correction has no authorized posting action');
            post.click();
            await wait(() => !document.querySelector('button[name=action_post]'));
        """)
        self.env.invalidate_all()
        self.assertEqual(correction.state, 'posted')
        self.assertEqual(exception.state, 'invalidated')
        self.assert_stock(self.location, 10, 99)
        action = self.env['ir.actions.act_window'].create({'name': 'Isolated measured operation',
            'res_model': 'stock.move.line', 'view_mode': 'form', 'res_id': line.id,
            'view_id': self.env.ref('stock.view_move_line_form').id})
        self._native_form(action.id, 'cw_actual_weight', self.operator, """
            const input = document.querySelector('[name=cw_actual_weight] input');
            if (!input || input.disabled || input.readOnly) throw new Error('Measurement entry is not usable');
            input.value = '119';
            input.dispatchEvent(new Event('input', {bubbles: true}));
            input.dispatchEvent(new Event('change', {bubbles: true}));
            await wait(() => document.querySelector('.o_form_status_indicator_buttons:not(.invisible) .o_form_button_save'));
            document.querySelector('.o_form_status_indicator_buttons:not(.invisible) .o_form_button_save').click();
            await wait(() => document.querySelector('.o_form_status_indicator_buttons.invisible'));
        """)
        self.env.invalidate_all()
        self.assertEqual(line.cw_actual_weight_kg, 119)
        self.assertNotEqual(picking.state, 'done')
        for report in ['movements', 'variance', 'corrections', 'returns', 'reconciliation']:
            self._headless('gt_catch_weight_inventory.action_cw_report_' + report, """
                (async () => {
                    for (let i = 0; i < 150; i++) {
                        if (document.querySelector('.o_list_view')) { console.log('test successful'); return; }
                        await new Promise(resolve => setTimeout(resolve, 200));
                    }
                    throw new Error('Authorized native report did not load: ' + document.body.innerText);
                })();
            """)
        grouped = self.env['ir.actions.act_window'].create({'name': 'Isolated grouped movement report',
            'res_model': 'gt.cw.ledger', 'view_mode': 'list,form',
            'view_id': self.env.ref('gt_catch_weight_inventory.view_cw_movement_report_list').id,
            'domain': repr([('company_id', '=', self.company.id), ('product_id', '=', self.product.id)]),
            'context': "{'group_by': ['product_id']}"})
        self._headless(grouped.id, """
            (async () => {
                for (let i = 0; i < 150; i++) {
                    const table = document.querySelector('.o_list_table');
                    const row = table?.querySelector('.o_group_header');
                    if (row && row.textContent.includes('CW Product')) {
                        const headers = [...table.tHead.rows[0].cells];
                        const aggregate = name => {
                            const index = headers.findIndex(cell => cell.dataset.name === name);
                            if (index < 0) return NaN;
                            let cursor = 0;
                            for (const cell of row.cells) {
                                const width = cell.colSpan || 1;
                                if (index >= cursor && index < cursor + width) {
                                    return Number(cell.textContent.trim().replaceAll(',', ''));
                                }
                                cursor += width;
                            }
                            return NaN;
                        };
                        if (aggregate('report_net_kg') === 99 && aggregate('report_net_pieces') === 10 &&
                            aggregate('report_movement_kg') === 0 && aggregate('report_movement_pieces') === 0) {
                            console.log('test successful'); return;
                        }
                    }
                    await new Promise(resolve => setTimeout(resolve, 200));
                }
                throw new Error('Grouped ledger does not show the posted net 99 KG: ' + document.body.innerText);
            })();
        """)

    def test_p5_headless_mobile_dashboard(self):
        self.activate(0, 0)
        self.complete(10, 99)
        self.browser_size = '390x844'
        self._headless('gt_catch_weight_inventory.action_cw_dashboard', """
            (async () => {
                for (let i = 0; i < 150; i++) {
                    if (document.querySelectorAll('.cw-kpis strong').length === 6) break;
                    await new Promise(resolve => setTimeout(resolve, 200));
                }
                const root = document.querySelector('.o_gt_cw_dashboard');
                if (!root || root.scrollWidth > root.clientWidth + 1) throw new Error('Mobile dashboard overflows its viewport');
                document.querySelector('.cw-kpis').scrollIntoView({block: 'start'});
                console.log('test successful');
            })();
        """)
