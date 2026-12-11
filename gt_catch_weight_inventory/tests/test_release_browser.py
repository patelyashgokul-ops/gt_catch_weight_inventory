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

    def _capture(self, label, action, expected, user=None, field=None, button=None):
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
                const buttonName = %s;
                if (buttonName) {
                    const present = name => [...document.querySelectorAll('button[name="' + name + '"]')].find(el => el.getClientRects().length);
                    const visible = name => { const node = present(name); return node && !node.disabled ? node : null; };
                    for (let i = 0; i < 100 && !visible(buttonName); i++) await pause(200);
                    if (!visible(buttonName)) throw new Error('Authorized workflow button missing: ' + buttonName);
                    visible(buttonName).click();
                    await pause(500);
                    for (let i = 0; i < 150; i++) {
                        if (document.querySelector('.o_error_dialog')) throw new Error('Workflow raised an application error');
                        const process = visible('process');
                        if (process && document.querySelector('.modal')) { process.click(); await pause(500); continue; }
                        // A disabled button only means its RPC is pending.
                        // Wait for actual refresh and any backorder dialog.
                        if (!present(buttonName) && !document.querySelector('.modal')) {
                            await pause(500);
                            if (!present(buttonName) && !document.querySelector('.modal')) break;
                        }
                        if (i === 149) throw new Error('Workflow button did not complete: ' + buttonName);
                        await pause(200);
                    }
                }
                await pause(1500);
                for (let i = 0; i < 50; i++) {
                    const loading = document.querySelector('.o_loading_indicator');
                    if (!loading || !loading.getClientRects().length) break;
                    await pause(200);
                }
                const field = %s;
                if (field) {
                    const node = field.startsWith('css:') ? document.querySelector(field.slice(4)) : document.querySelector('[name="' + field + '"]');
                    if (!node) throw new Error('Expected field missing: ' + field);
                    node.scrollIntoView({block: 'center'});
                    await pause(500);
                }
                if (document.querySelector('.o_error_dialog')) throw new Error('Release screen error dialog');
                if (buttonName && document.querySelector('.modal')) throw new Error('Workflow confirmation is still pending');
                const categories = [...document.querySelectorAll('.o_gt_cw_dashboard tbody td:first-child small')];
                if (categories.some(el => el.textContent.trim() === 'false')) throw new Error('Empty category rendered as a boolean');
                console.log('test successful');
            })();
        """ % (json.dumps(expected), json.dumps(button), json.dumps(field))
        self._headless(action, code, user=user)
        files = sorted(set(folder.rglob('phase5_*.png')) - before)
        self.assertEqual(len(files), 1)
        record = root / '.test/release/fresh_screenshot_provenance.json'
        entries = json.loads(record.read_text(encoding='utf-8')) if record.exists() else []
        entries.append({'label': label, 'source': str(files[0]), 'test': self._testMethodName,
                        'kind': 'Actual isolated headless Odoo application; synthetic data',
                        'verification': 'Actual browser button ' + button if button else 'Screen loaded and field/content assertions; fixture prepared through backend ORM'})
        record.write_text(json.dumps(entries, indent=2), encoding='utf-8')

    def _form(self, label, record, expected, user=None, field=None, button=None, view=None):
        values = {'name': label.replace('_', ' ').title(),
            'res_model': record._name, 'view_mode': 'form', 'res_id': record.id}
        if view:
            values['view_id'] = self.env.ref(view).id
        action = self.env['ir.actions.act_window'].create(values)
        self._capture(label, action.id, expected, user=user or self.auditor, field=field, button=button)
        self.env.invalidate_all()

    def test_release_genuine_application_screens(self):
        self.browser_size = '1920x1080'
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
        self._form('08_warehouse_transfer', iline, 'Actual Weight', field='cw_actual_weight_kg')
        returned, move, line = self.complete(5, 49.2, source=self.customer, dest=self.target, original=dmove)
        self._form('13_customer_return', line, 'Actual Weight', field='cw_actual_weight_kg')
        self._capture('01_dashboard', 'gt_catch_weight_inventory.action_cw_dashboard', '916.4')
        self._capture('07_stock_register', 'gt_catch_weight_inventory.action_cw_dashboard', 'Current stock', field='css:.table-responsive')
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

    def test_release_public_browser_business_actions(self):
        self.config.action_reset_draft()
        self._form('configuration_pending', self.config, 'Nominal KG', self.manager, button='action_request_pending')
        self.assertEqual(self.config.state, 'pending')
        self.env['stock.quant'].create({'product_id': self.product.id, 'location_id': self.location.id, 'quantity': 100})
        opening = self.env['gt.cw.opening'].with_user(self.operator).create({
            'company_id': self.company.id, 'config_id': self.config.id,
            'assigned_user_id': self.manager.id, 'reason': 'Independently measured browser opening stock'})
        self._form('opening_prepare', opening, 'Opening', self.operator, button='action_prepare')
        self.assertTrue(opening.line_ids)
        opening.line_ids.write({'measured_actual_weight': 1000})
        for button, role, expected in [('action_submit', self.operator, 'submitted'),
                                        ('action_approve', self.manager, 'approved'), ('action_post', self.manager, 'posted')]:
            self._form('opening_' + expected, opening, 'Opening', role, button=button)
            self.assertEqual(opening.state, expected)
        self.assertEqual(self.config.state, 'active')

        def validate(label, qty, kg, **kwargs):
            picking, move, line = self.operation(qty, kg, **kwargs)
            if kwargs.get('scrap'):
                self._form(label, move, 'Scrap', self.operator, button='action_scrap', view='stock.view_scrap_move_form')
            else:
                self._form(label, picking, picking.name, self.operator, button='button_validate')
            self.assertEqual(move.state, 'done')
            self.assertTrue(line.cw_ledger_id)
            return picking, move, line

        receipt, original_receipt, line = validate('receipt_validated', 20, 200)
        delivery, original_delivery, line = validate('delivery_validated', 30, 300, source=self.location, dest=self.customer)
        for kind, qty, kg in [('weight', 90, 899), ('dual', 88, 879)]:
            request = self.adjustment(qty, kg, kind)
            self._form(kind + '_correction_posted', request, 'Correction', self.manager, button='action_post')
            self.assertEqual(request.state, 'posted')
        validate('internal_transfer_validated', 20, 200, source=self.location, dest=self.target)
        validate('customer_return_validated', 5, 50, source=self.customer, dest=self.location, original=original_delivery)
        validate('vendor_return_validated', 5, 50, source=self.location, dest=self.supplier, original=original_receipt)
        validate('scrap_validated', 2, 20, source=self.location, dest=self.company.scrap_location_id, scrap=True)
        partial, move, line = validate('partial_receipt_validated', 2, 20, demand=5)
        backorder = partial.backorder_ids
        self.assertTrue(backorder)
        self.assertFalse(backorder.move_line_ids.cw_measured_at)
        backorder.move_ids.quantity = 3
        backorder.move_ids.picked = True
        backorder.move_line_ids.with_user(self.operator).write({'cw_actual_weight': 30})
        self._form('backorder_validated', backorder, backorder.name, self.operator, button='button_validate')
        self.assertEqual(backorder.state, 'done')
        partial, move, line = validate('partial_delivery_validated', 2, 20,
            source=self.location, dest=self.customer, demand=5)
        backorder = partial.backorder_ids
        self.assertTrue(backorder)
        self.assertFalse(backorder.move_line_ids.cw_measured_at)
        backorder.move_ids.quantity = 3
        backorder.move_ids.picked = True
        backorder.move_line_ids.with_user(self.operator).write({'cw_actual_weight': 30})
        self._form('delivery_backorder_validated', backorder, backorder.name, self.operator, button='button_validate')
        self.assertEqual(backorder.state, 'done')
        rec = self.env['gt.cw.reconciliation'].with_user(self.supervisor).create({
            'company_id': self.company.id, 'config_id': self.config.id})
        self._form('reconciliation_checked', rec, 'Stock Reconciliation', self.supervisor, button='action_check')
        self.assertTrue(rec.checked_at)
        for product, tracking in [(self.lot_product, 'lot'), (self.serial_product, 'serial')]:
            self.product = product
            self.config = self.configs.create(self.config_values(product_id=product.id))
            self.config.action_request_pending()
            self.activate(0, 0)
            lot = self.env['stock.lot'].create({'name': 'Release Browser ' + tracking,
                'product_id': product.id, 'company_id': self.company.id})
            qty, kg = (3, 30) if tracking == 'lot' else (1, 9.9)
            package = self.env['stock.package'].create({'name': 'Release Browser measured package'}) if tracking == 'lot' else None
            validate(tracking + '_receipt_validated', qty, kg, lot=lot, result_package=package)
            validate(tracking + '_transfer_validated', qty, kg, lot=lot, source=self.location, dest=self.target,
                     package=package, result_package=package)
            self._capture('09_lot_register' if tracking == 'lot' else '10_serial_register',
                'gt_catch_weight_inventory.action_cw_register_lot', 'Current stock', field='css:.table-responsive')
            if package:
                self._capture('11_package_stock', 'gt_catch_weight_inventory.action_cw_register_package',
                    'Current stock', field='css:.table-responsive')
            if tracking == 'serial':
                validate('serial_delivery_validated', qty, kg, lot=lot, source=self.target, dest=self.customer)
        self.product = self.env['product.product'].create({'name': 'Release Browser tolerance product',
            'type': 'consu', 'is_storable': True, 'uom_id': self.unit.id})
        self.config = self.configs.create(self.config_values(product_id=self.product.id,
            tolerance_enabled=True, minimum_weight_per_piece=9.5, maximum_weight_per_piece=10.5,
            tolerance_policy='approval'))
        self.config.action_request_pending()
        self.activate(0, 0)
        picking, move, line = self.operation(20, 215)
        request = self.env['gt.cw.exception'].with_user(self.operator).create({'company_id': self.company.id,
            'config_id': self.config.id, 'assigned_user_id': self.manager.id, 'move_line_id': line.id,
            'reason': 'Independent browser tolerance exception review'})
        self._form('19_weight_exception', request, 'Weight', self.operator, button='action_submit')
        self.assertEqual(request.state, 'submitted')
        self._form('exception_manager_approved', request, 'Weight', self.manager, button='action_approve')
        self.assertEqual(request.state, 'approved')
        self._form('approved_exception_consumed', picking, picking.name, self.operator, button='button_validate')
        self.assertEqual(request.state, 'consumed')
