"""Opt-in isolated headless captures; never attach to the interactive browser."""
from pathlib import Path
import json

from odoo.tests import tagged
from odoo.tests.common import HttpCase
from .common import CatchWeightCase
from .test_release import TestRelease
from .test_reporting_browser import TestReportingBrowser


@tagged('post_install', '-at_install', 'gt_cw_phase5_browser', '-standard')
class TestReleaseBrowser(CatchWeightCase, HttpCase):
    def setUp(self):
        super().setUp()
        self.supplier = self.env.ref('stock.stock_location_suppliers')
        self.customer = self.env.ref('stock.stock_location_customers')
        self.target_warehouse = self.env['stock.warehouse'].create({
            'name': 'Release Warehouse B', 'code': 'R6B', 'company_id': self.company.id})
        self.target = self.target_warehouse.lot_stock_id
        self.config = self.configs.create(self.config_values())
        self.config.action_request_pending()
    activate = TestRelease.activate
    adjustment = TestRelease.adjustment
    operation = TestRelease.operation
    complete = TestRelease.complete
    stock = TestRelease.stock
    assert_stock = TestRelease.assert_stock
    exception = TestRelease.exception
    _headless = TestReportingBrowser._headless

    def _capture(self, label, action, expected, user=None, field=None):
        root = Path(__file__).resolve().parents[1]
        folder = root / '.test/release/screenshots'
        before = set(folder.rglob('phase5_*.png'))
        code = """
            (async () => {
                const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
                const expected = %s;
                for (let i = 0; i < 300; i++) {
                    if (document.body.innerText.includes(expected) &&
                        (document.querySelector('.o_form_view') || document.querySelector('.o_gt_cw_dashboard') || document.querySelector('.o_list_view'))) break;
                    if (i === 299) throw new Error('Expected release screen did not load: ' + expected);
                    await pause(200);
                }
                await pause(1500);
                const field = %s;
                if (field) {
                    const node = document.querySelector('[name="' + field + '"]');
                    if (!node) throw new Error('Expected field missing: ' + field);
                    node.scrollIntoView({block: 'center'});
                    await pause(500);
                }
                if (document.querySelector('.o_error_dialog')) throw new Error('Release screen error dialog');
                console.log('test successful');
            })();
        """ % (json.dumps(expected), json.dumps(field))
        self._headless(action, code, user=user)
        files = sorted(set(folder.rglob('phase5_*.png')) - before)
        self.assertEqual(len(files), 1)
        record = root / '.test/release/fresh_screenshot_provenance.json'
        entries = json.loads(record.read_text(encoding='utf-8')) if record.exists() else []
        entries.append({'label': label, 'source': str(files[0]), 'test': self._testMethodName,
                        'kind': 'Actual isolated headless Odoo application; synthetic data',
                        'verification': 'Screen loaded and field/content assertions; business posting uses backend ORM'})
        record.write_text(json.dumps(entries, indent=2), encoding='utf-8')

    def _form(self, label, record, expected, user=None, field=None):
        action = self.env['ir.actions.act_window'].create({'name': label.replace('_', ' ').title(),
            'res_model': record._name, 'view_mode': 'form', 'res_id': record.id})
        self._capture(label, action.id, expected, user=user or self.auditor, field=field)

    def test_release_genuine_application_screens(self):
        opening = self.activate(100, 986.5)
        self._form('02_product_configuration', self.config, 'Nominal KG', field='nominal_weight_per_piece')
        self._form('03_opening_balance', opening, 'Opening', field='line_ids')
        receipt, rmove, rline = self.operation(20, 198.5)
        self._form('05_receipt_measurement', rline, 'Actual Weight', user=self.operator, field='cw_actual_weight')
        rmove._action_done()
        delivery, dmove, dline = self.operation(30, 294.7, source=self.location, dest=self.customer)
        self._form('06_delivery_measurement', dline, 'Actual Weight', user=self.operator, field='cw_actual_weight')
        dmove._action_done()
        weight = self.adjustment(90, 887)
        self._form('20_manager_approval', weight, 'Approve', user=self.manager)
        weight.with_user(self.manager).action_post()
        self._form('18_weight_only_correction', weight, 'Posted', field='line_ids')
        dual = self.adjustment(88, 867.2, 'dual')
        dual.with_user(self.manager).action_post()
        self._form('17_inventory_adjustment', dual, 'Posted', field='line_ids')
        transfer, imove, iline = self.complete(20, 197.1, source=self.location, dest=self.target)
        self._form('08_warehouse_transfer', iline, 'Actual Weight', field='cw_actual_weight')
        returned, move, line = self.complete(5, 49.2, source=self.customer, dest=self.target, original=dmove)
        self._form('13_customer_return', line, 'Actual Weight', field='cw_actual_weight')
        self._capture('01_dashboard', 'gt_catch_weight_inventory.action_cw_dashboard', '916.4')
        self._capture('07_stock_register', 'gt_catch_weight_inventory.action_cw_dashboard', 'Current stock', field=None)
        reconciliation = self.env['gt.cw.reconciliation'].with_user(self.supervisor).create({
            'company_id': self.company.id, 'config_id': self.config.id})
        reconciliation.action_check()
        self._form('16_stock_reconciliation', reconciliation, 'Stock Reconciliation', field='line_ids')
        event = dline.cw_ledger_id
        self._form('21_transaction_ledger', event, '294.7', field='weight_kg')
        for label, action in [('22_weight_variance_report', 'variance'), ('24_correction_report', 'corrections')]:
            self._capture(label, 'gt_catch_weight_inventory.action_cw_report_' + action, 'Weight' if action == 'variance' else 'Correction')
        self.assert_stock(self.location, 68, 670.1)
        self.assert_stock(self.target, 25, 246.3)

    def test_release_local_static_listing_desktop_and_narrow(self):
        for size in ('1440x1000', '390x844'):
            self.browser_size = size
            self._headless(None, """
                (async () => {
                    for (let i = 0; i < 100; i++) {
                        if ([...document.images].every(img => img.complete && img.naturalWidth > 0)) break;
                        if (i === 99) throw new Error('Listing image failed to load');
                        await new Promise(resolve => setTimeout(resolve, 200));
                    }
                    if (document.querySelectorAll('h1').length !== 1) throw new Error('Listing heading hierarchy missing');
                    if (!document.body.innerText.includes('Track Every Piece. Know Its Actual Weight.')) throw new Error('Listing content missing');
                    if (document.documentElement.scrollWidth > innerWidth + 1) throw new Error('Local listing overflows viewport');
                    if (document.querySelector('script[src],link[rel=stylesheet],iframe')) throw new Error('Unexpected external listing dependency');
                    console.log('test successful');
                })();
            """, path='/gt_catch_weight_inventory/static/description/index.html')
