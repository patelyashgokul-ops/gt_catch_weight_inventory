"""Phase 5 reporting contracts through real stock workflows and secured ORM."""
import csv
import io
import logging
import secrets
from pathlib import Path
from time import perf_counter

from lxml import etree
from odoo import Command
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import HttpCase
from odoo.tools.pdf import PdfReader
from odoo.addons.http_routing.tests.common import MockRequest

from .common import CatchWeightCase
from .test_inventory_execution import TestInventoryExecution
from ..models.foundation import ProtectedWeightRecord

_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install', 'gt_cw_phase5')
class TestReporting(CatchWeightCase, HttpCase):
    # Reuse fixture helpers, without inheriting and re-running all Phase 4 tests.
    def setUp(self):
        super().setUp()
        self.supplier = self.env.ref('stock.stock_location_suppliers')
        self.customer = self.env.ref('stock.stock_location_customers')
        self.target_warehouse = self.env['stock.warehouse'].create({'name': 'Phase 5 Warehouse B',
            'code': 'P5B', 'company_id': self.company.id})
        self.target = self.target_warehouse.lot_stock_id
        self.config = self.configs.create(self.config_values())
        self.config.action_request_pending()
    activate = TestInventoryExecution.activate
    adjustment = TestInventoryExecution.adjustment
    operation = TestInventoryExecution.operation
    complete = TestInventoryExecution.complete
    stock = TestInventoryExecution.stock
    assert_stock = TestInventoryExecution.assert_stock
    exception = TestInventoryExecution.exception

    def report(self, user=None):
        return self.env['gt.cw.dashboard'].with_user(user or self.auditor).with_context(
            allowed_company_ids=self.company.ids)

    def test_p5_integrated_lifecycle_reports_and_csv(self):
        self.activate(0, 0)
        self.complete(100, 986.5)
        self.complete(20, 198.5)
        delivery, move, line = self.complete(30, 294.7, source=self.location, dest=self.customer)
        self.adjustment(90, 887).with_user(self.manager).action_post()
        self.adjustment(88, 867.2, 'dual').with_user(self.manager).action_post()
        self.complete(20, 197.1, source=self.location, dest=self.target)
        self.complete(5, 49.2, source=self.customer, dest=self.target, original=move)
        report = self.report()
        filters = {'product_id': self.product.id}
        data = report.get_dashboard(filters)
        self.assertEqual(data['active_products'], 1)
        self.assertEqual(data['pieces'], 93)
        self.assertEqual(data['pieces'], sum(self.env['stock.quant'].search([
            ('company_id', '=', self.company.id), ('product_id', '=', self.product.id),
            ('location_id.usage', '=', 'internal'), ('owner_id', '=', False)]).mapped('quantity')))
        self.assert_weight(data['known_weight_kg'], 916.4)
        self.assertFalse(data['incomplete'])
        self.assert_weight(data['movements']['receipt']['weight_kg'], 1185)
        self.assert_weight(data['movements']['delivery']['weight_kg'], 294.7)
        self.assert_weight(data['movements']['customer_return']['weight_kg'], 49.2)
        self.assert_weight(sum(data['movements'][k]['correction_kg'] for k in ['inventory', 'correction']), -23.1)
        self.assertEqual(data['movements']['correction']['pieces'], 0)
        self.assertEqual(data['movements']['correction']['weight_kg'], 0)
        self.assertEqual(data['movements']['inventory']['net_pieces'], -2)
        self.assert_weight(data['movements']['internal']['weight_kg'], 197.1)
        self.assertEqual(data['movements']['internal']['net_kg'], 0)
        ledger = self.env['gt.cw.ledger'].with_user(self.auditor)
        sums = ledger._read_group([('company_id', '=', self.company.id), ('product_id', '=', self.product.id)], [],
            ['report_net_pieces:sum', 'report_net_kg:sum', 'report_movement_pieces:sum',
             'report_movement_kg:sum', 'report_expected_kg:sum', 'report_variance_kg:sum'])[0]
        self.assertEqual(sums[0], 93)
        self.assert_weight(sums[1], 916.4)
        self.assertEqual(sums[2], 175)
        self.assert_weight(sums[3], 1726)
        self.assertEqual(sums[4], 1750)
        self.assert_weight(sums[5], -24)
        for name in ('piece_quantity', 'weight_kg', 'nominal_weight_kg', 'original_measurement'):
            self.assertFalse(ledger._fields[name].aggregator, 'Raw snapshots must not create misleading native grouped totals')
        self.assertEqual(data['variance']['expected_kg'], 1750)
        self.assert_weight(data['variance']['actual_kg'], 1726)
        self.assertEqual(sum(r['pieces'] for r in data['rows']), 93)
        self.assert_weight(sum(v['weight_kg'] for v in data['distribution']['warehouse'].values()), 916.4)
        filtered = report.get_dashboard(dict(filters, warehouse_id=self.target_warehouse.id))
        self.assertEqual(filtered['pieces'], 25)
        self.assert_weight(filtered['known_weight_kg'], 246.3)
        dated = report.get_dashboard(dict(filters, date_from='2000-01-01', date_to='2000-01-31'))
        self.assertFalse(dated['movements'])
        self.assertEqual(dated['pieces'], 93)
        self.assertIn('Current', dated['current_label'])
        lb = report.get_dashboard(dict(filters, unit='lb'))
        self.assert_weight(lb['known_weight_kg'], 916.4)
        self.assertAlmostEqual(lb['factor'] * 0.45359237, 1)
        for key, action in data['actions'].items():
            count = self.env[action['res_model']].with_user(self.auditor).search_count(action['domain'])
            expected = {'products': 1, 'exceptions': data['pending_exceptions'],
                        'corrections': data['pending_corrections'], 'openings': data['pending_openings'],
                        'movements': 7, 'review': 0}[key]
            self.assertEqual(count, expected)
        for kind in ['stock', 'movements', 'variance', 'corrections', 'returns', 'reconciliation', 'exceptions']:
            exported = report.export_csv(kind, filters)
            self.assertTrue(exported['content'].startswith('\ufeff'))
            parsed = list(csv.reader(io.StringIO(exported['content'].lstrip('\ufeff'))))
            self.assertTrue(parsed[0])
            if kind == 'stock':
                self.assertEqual(len(parsed), 3)
                self.assert_weight(sum(float(r[parsed[0].index('Weight Kg')]) for r in parsed[1:]), 916.4)
        # Subsequent returns do not rewrite the completed original delivery.
        slip = delivery.with_user(self.operator)._cw_delivery_details()
        self.assertEqual(sum(r['pieces'] for r in slip), 30)
        self.assert_weight(sum(r['weight_kg'] for r in slip), 294.7)
        returned = self.env['gt.cw.ledger'].search([('transaction_type', '=', 'customer_return'),
            ('product_id', '=', self.product.id)])
        self.assertFalse(returned.report_complete_return)
        self.assertEqual(returned.report_original_kg, 294.7)
        _logger.info('P5 ACTUAL: company 93 PCS / 916.40 KG; receipts 1185 KG; delivery 294.70 KG; returns 49.20 KG; corrections -23.10 KG; internal net 0 KG')

    def test_p5_empty_missing_orphan_reserved_and_csv_text(self):
        self.assertEqual(self.report().get_dashboard()['active_products'], 0)
        self.assertFalse(self.report().get_dashboard()['rows'])
        self.activate(10, 100)
        report = self.report()
        row = report.get_stock_register()['rows'][0]
        self.assertEqual(row['average_kg'], 10)
        self.assertEqual(row['unreserved'], row['pieces'] - row['reserved'])
        self.operation(3, None, source=self.location, dest=self.customer)
        row = report.get_stock_register()['rows'][0]
        self.assertEqual(row['pieces'], 10)
        self.assertEqual(row['reserved'], 3)
        self.assertEqual(row['unreserved'], 7)
        self.assertEqual(row['weight_kg'], 100)
        for name in ['=HYPERLINK("malicious")', '+SUM(1,1)', '-SUM(1,1)', '@SUM(1,1)',
                     '   =SUM(1,1)', '\t=SUM(1,1)']:
            self.product.write({'name': name})
            csv_rows = list(csv.reader(io.StringIO(report.export_csv('stock')['content'].lstrip('\ufeff'))))
            self.assertTrue(csv_rows[1][0].startswith("'"), 'Untrusted spreadsheet formula must be text')
        # Isolated corruption fixtures: reporting must retain both unmatched sides.
        self.env['gt.cw.balance'].flush_model()
        self.cr.execute('UPDATE gt_cw_balance SET location_id=%s WHERE product_id=%s', [self.target.id, self.product.id])
        self.env.invalidate_all()
        data = report.get_dashboard()
        self.assertTrue(data['incomplete'])
        self.assertEqual(data['discrepancies'], 2)
        self.assertIsNone(next(r for r in data['rows'] if r['location_id'] == self.location.id)['weight_kg'])
        self.assertTrue(any(r['location_id'] == self.target.id and r['weight_kg'] == 100 for r in data['rows']))
        for unused in range(2):
            investigation = self.env['gt.cw.reconciliation'].with_user(self.supervisor).create({
                'company_id': self.company.id, 'config_id': self.config.id})
            investigation.action_check()
        self.assertEqual(report.get_dashboard()['discrepancies'], 2,
                         'Repeated evidence for the same two identities must not multiply current issues')
        narrowed = report.get_dashboard({'discrepancies_only': True})
        self.assertEqual(narrowed['row_count'], narrowed['discrepancies'])

    def test_p5_physical_discrepancy_is_separate_from_current_balance(self):
        self.activate(10, 100)
        for unused in range(2):
            investigation = self.env['gt.cw.reconciliation'].with_user(self.supervisor).create({
                'company_id': self.company.id, 'config_id': self.config.id})
            investigation.action_check()
            self.assertEqual(investigation.line_ids.system_status, 'balanced')
            investigation.line_ids.write({'counted_piece_quantity': 9, 'measured_actual_weight': 90})
            investigation.line_ids.action_record_physical()
        data = self.report().get_dashboard()
        self.assertEqual(data['pieces'], 10)
        self.assertEqual(data['known_weight_kg'], 100)
        self.assertFalse(data['incomplete'])
        self.assertEqual(data['discrepancies'], 1)
        self.assertTrue(data['rows'][0]['last_physical_count'])
        self.assertEqual(data['rows'][0]['reconciliation_status'], 'piece_difference')
        recorded_date = data['rows'][0]['last_physical_count']
        pending = self.env['gt.cw.reconciliation'].with_user(self.supervisor).create({
            'company_id': self.company.id, 'config_id': self.config.id})
        pending.action_check()
        data = self.report().get_dashboard()
        self.assertEqual(data['discrepancies'], 1, 'A new uncounted investigation must not clear an unresolved physical issue')
        self.assertEqual(data['rows'][0]['last_physical_count'], recorded_date)

    def test_p5_snapshot_variance_and_weighted_aggregation(self):
        self.activate(0, 0)
        self.complete(10, 90)
        self.complete(10, 110)
        self.complete(20, 210)
        report = self.report()
        variance = report.get_dashboard()['variance']
        self.assertEqual(variance['expected_kg'], 400)
        self.assertEqual(variance['actual_kg'], 410)
        self.assertEqual(variance['net_kg'], 10)
        self.assertEqual(variance['absolute_kg'], 30)
        self.assertEqual(variance['percent'], 2.5)
        self.assertEqual(variance['underweight'], 1)
        self.assertEqual(variance['overweight'], 2)
        self.cr.execute('UPDATE gt_cw_config SET nominal_weight_per_piece=999 WHERE id=%s', [self.config.id])
        self.env.invalidate_all()
        self.assertEqual(report.get_dashboard()['variance'], variance)

    def test_p5_mixed_kg_lb_canonical_aggregation(self):
        self.activate(0, 0)
        self.complete(1, 10)
        self.product = self.normal_product
        self.config = self.configs.create(self.config_values(display_weight_uom_id=self.lb.id,
            nominal_weight_per_piece=0.45359237))
        self.config.action_request_pending()
        self.activate(0, 0)
        unused, move, line = self.operation(1, None)
        line.with_user(self.operator).write({'cw_actual_weight': 1, 'cw_weight_uom_id': self.lb.id})
        move._action_done()
        self.assertEqual(line.cw_ledger_id.original_uom_id, self.lb)
        self.assertEqual(line.cw_ledger_id.original_measurement, 1)
        data = self.report().get_dashboard()
        self.assertEqual(data['pieces'], 2)
        self.assert_weight(data['known_weight_kg'], 10.45359237)
        self.assert_weight(data['movements']['receipt']['weight_kg'], 10.45359237)
        pounds = self.report().get_dashboard({'unit': 'lb'})
        self.assertAlmostEqual(pounds['known_weight_kg'] * pounds['factor'], 10 / 0.45359237 + 1)

    def test_p5_actionable_queues_and_snapshot_exception_counts(self):
        self.config.write({'tolerance_enabled': True, 'minimum_weight_per_piece': 9,
                           'maximum_weight_per_piece': 11, 'tolerance_policy': 'approval'})
        self.activate(0, 0)
        picking, move, line = self.operation(10, 80)
        request = self.env['gt.cw.exception'].with_user(self.operator).create({
            'company_id': self.company.id, 'config_id': self.config.id, 'move_line_id': line.id,
            'assigned_user_id': self.manager.id, 'reason': 'Independent measured underweight request'})
        self.assertEqual(self.report().get_dashboard()['pending_exceptions'], 1)
        request.action_submit()
        request.with_user(self.manager).action_approve()
        self.assertEqual(self.report().get_dashboard()['pending_exceptions'], 1)
        move._action_done()
        data = self.report().get_dashboard()
        self.assertEqual(data['pending_exceptions'], 0)
        self.assertEqual(data['variance']['out_of_tolerance'], 1)
        self.assertEqual(data['variance']['approved_exceptions'], 1)
        self.assertEqual(data['review_states']['consumed'], 1)
        self.assertEqual(data['recent_decisions'][0]['state'], 'consumed')
        correction = self.adjustment(10, 81)
        self.assertEqual(self.report().get_dashboard()['pending_corrections'], 1)
        correction.with_user(self.manager).action_post()
        self.assertEqual(self.report().get_dashboard()['pending_corrections'], 0)

    def test_p5_reporting_filters_security_and_readonly(self):
        self.activate(10, 100)
        report = self.report()
        for filters in [{'company_id': self.other_company.id}, {'warehouse_id': self.other_warehouse.id},
                        {'location_id': self.other_location.id}, {'company_id': True}]:
            with self.assertRaises(AccessError):
                report.get_dashboard(filters)
            with self.assertRaises(AccessError):
                report.export_csv('stock', filters)
        for filters in [{'domain': []}, {'unit': 'ounces'}, {'date_from': 'invalid'},
                        {'movement_type': 'fake'}, {'date_from': '2026-12-31', 'date_to': '2026-01-01'}]:
            with self.assertRaises(ValidationError):
                report.get_dashboard(filters)
        with self.assertRaises(AccessError):
            self.report(self.outsider).get_dashboard()
        with self.assertRaises(ValidationError):
            report.get_stock_register(limit=10001)
        with self.assertRaises(AccessError):
            self.env['gt.cw.balance'].with_user(self.auditor).search([]).write({'weight_kg': 1})
        # An independent related-product rule must stop aggregate disclosure.
        rule = self.env['ir.access'].create({'name': 'P5 deny product',
            'model_id': self.env['ir.model']._get_id('product.product'), 'operation': 'r',
            'domain': "[('id', '!=', %s)]" % self.product.id})
        hidden = report.get_dashboard()
        self.assertEqual(hidden['pieces'], 0)
        self.assertEqual(hidden['known_weight_kg'], 0)
        self.assertEqual(hidden['active_products'], 0)
        native_total = self.env['gt.cw.ledger'].with_user(self.auditor)._read_group(
            [('company_id', '=', self.company.id)], [], ['report_net_kg:sum'])[0][0]
        self.assertEqual(native_total, 0, 'Native report aggregates must not expose a restricted product through its ledger')
        self.assertFalse(self.env['gt.cw.balance'].with_user(self.auditor).search([
            ('company_id', '=', self.company.id)]))
        self.assertFalse(self.env['gt.cw.opening'].with_user(self.auditor).search([
            ('company_id', '=', self.company.id)]))
        rule.unlink()
        # Header totals and native aggregates must also honor a denied child
        # location, even though the product and parent document remain readable.
        location_rule = self.env['ir.access'].create({'name': 'P5 deny location',
            'model_id': self.env['ir.model']._get_id('stock.location'), 'operation': 'r',
            'domain': "[('id', '!=', %s)]" % self.location.id})
        ledger = self.env['gt.cw.ledger'].with_user(self.auditor)
        self.assertEqual(ledger._read_group([('company_id', '=', self.company.id)],
            [], ['report_net_kg:sum'])[0][0], 0)
        self.assertFalse(self.env['gt.cw.opening'].with_user(self.auditor).search([
            ('company_id', '=', self.company.id)]))
        self.assertFalse(self.env['gt.cw.balance'].with_user(self.auditor).search([
            ('company_id', '=', self.company.id)]))
        self.assertEqual(report.get_dashboard()['known_weight_kg'], 0)
        location_rule.unlink()

    def test_p5_lot_serial_package_register_identities(self):
        for product, quantities, weights in [(self.lot_product, [10, 10], [99, 98]),
                                               (self.serial_product, [1, 1], [10.1, 9.9])]:
            self.product = product
            self.config = self.configs.create(self.config_values(product_id=product.id))
            self.config.action_request_pending()
            self.activate(0, 0)
            packages = []
            for index, (qty, kg) in enumerate(zip(quantities, weights)):
                lot = self.env['stock.lot'].create({'name': 'P5-%s-%s' % (product.id, index),
                    'product_id': product.id, 'company_id': self.company.id})
                package = self.env['stock.package'].create({'name': 'P5 package %s %s' % (product.id, index)})
                packages.append(package)
                self.complete(qty, kg, lot=lot, result_package=package)
            filters = {'product_id': product.id, 'identity_kind': 'lot'}
            rows = self.report().get_stock_register(filters)['rows']
            self.assertEqual(len(rows), 2)
            self.assertEqual(sorted(r['weight_kg'] for r in rows), sorted(weights))
            self.assertEqual(len({r['lot_id'] for r in rows}), 2)
            self.assertEqual(len({r['package_id'] for r in rows}), 2)
            row = self.report().get_stock_register(dict(filters, package_id=packages[0].id))['rows'][0]
            self.assertEqual(row['weight_kg'], weights[0])
            self.assertEqual(row['pieces'], quantities[0])

    def test_p5_complete_return_discrepancy_keeps_original(self):
        self.activate(0, 0)
        self.complete(10, 100)
        delivery, original, unused = self.complete(10, 100, source=self.location, dest=self.customer)
        returned, move, line = self.operation(10, 97, source=self.customer, dest=self.location, original=original)
        self.exception(line)
        move._action_done()
        event = line.cw_ledger_id.with_user(self.auditor)
        self.assertEqual(event.report_original_kg, 100)
        self.assertEqual(event.report_original_pieces, 10)
        self.assertTrue(event.report_complete_return)
        self.assertEqual(event.report_return_difference_kg, -3)
        self.assertEqual(event.report_remaining_pieces, 0)
        self.assertEqual(delivery._cw_delivery_details()[0]['weight_kg'], 100)
        self.assertEqual(self.report().get_dashboard()['known_weight_kg'], 97)

    def test_p5_backend_role_views_assets_and_delivery_html(self):
        self.activate(0, 0)
        self.complete(10, 99)
        delivery, move, line = self.complete(3, 29.7, source=self.location, dest=self.customer, demand=5)
        for user in (self.operator, self.supervisor, self.manager, self.auditor):
            data = self.report(user).get_dashboard()
            self.assertEqual(data['pieces'], 7)
            for xmlid in ['view_cw_movement_report_list', 'view_cw_movement_report_search',
                          'view_cw_movement_report_pivot', 'view_cw_movement_report_graph']:
                view = self.env.ref('gt_catch_weight_inventory.' + xmlid)
                result = self.env['gt.cw.ledger'].with_user(user).get_view(view.id, view.type)
                etree.fromstring(result['arch'])
        html, kind = self.env['ir.actions.report'].with_user(self.operator)._render_qweb_html(
            'stock.action_report_delivery', delivery.ids)
        self.assertIn(b'Catch-weight delivery details', html)
        self.assertIn(b'29.70', html)
        self.assertNotIn(b'Independent physical', html)
        self.assertEqual(sum(r['pieces'] for r in delivery._cw_delivery_details()), 3)

    def test_p5_delivery_pdf(self):
        self.activate(0, 0)
        self.complete(10, 99)
        delivery, move, line = self.complete(3, 29.7, source=self.location, dest=self.customer, demand=5)
        start = perf_counter()
        password = secrets.token_urlsafe(24)
        self.operator.write({'password': password})
        reports = self.env['ir.actions.report'].with_user(self.operator)
        # Use the isolated Odoo HTTP test server for real CSS/font/image requests,
        # with the same authenticated actor as the report. Never use port 8069.
        self.env['ir.config_parameter'].set_str('report.url', self.base_url())
        with MockRequest(reports.env) as request:
            request.session = self.authenticate(self.operator.login, password)
            pdf, kind = reports.with_context(force_report_rendering=True)._render_qweb_pdf(
                'stock.action_report_delivery', delivery.ids)
        self.assertTrue(pdf.startswith(b'%PDF'), 'Must generate actual PDF, not test-mode HTML fallback')
        reader = PdfReader(io.BytesIO(pdf))
        self.assertIn('29.70', '\n'.join(page.extract_text() for page in reader.pages))
        fonts = {str(font.get_object().get('/BaseFont')) for page in reader.pages
                 for font in (page['/Resources'].get_object().get('/Font') or {}).values()}
        self.assertTrue(any('Times' not in font for font in fonts), 'Report CSS/font assets must load from the isolated test server')
        destination = Path(__file__).resolve().parents[1] / '.test/phase_05_reports'
        destination.mkdir(exist_ok=True)
        (destination / 'delivery.pdf').write_bytes(pdf)
        _logger.info('P5 PDF actual: %s bytes, %.3f seconds', len(pdf), perf_counter()-start)

    def test_p5_ordinary_stock_user_delivery_report_still_prints(self):
        stock_user = self.make_user('p5_stock_only', 'stock.group_stock_user', [self.company])
        picking, move, line = self.operation(1, None, product=self.normal_product,
                                              source=self.supplier, dest=self.customer)
        move._action_done()
        self.assertEqual(picking.state, 'done')
        self.assertFalse(picking.with_user(stock_user)._cw_delivery_details())
        html, kind = self.env['ir.actions.report'].with_user(stock_user)._render_qweb_html(
            'stock.action_report_delivery', picking.ids)
        self.assertIn(b'Normal Product', html)
        self.assertNotIn(b'Catch-weight delivery details', html)

    def test_p5_mixed_lot_serial_package_delivery_pdf(self):
        identities = []
        for product, amounts in [(self.lot_product, [(2, 20), (3, 30)]),
                                  (self.serial_product, [(1, 9.9), (1, 10.1)])]:
            self.product = product
            self.config = self.configs.create(self.config_values(product_id=product.id))
            self.config.action_request_pending()
            self.activate(0, 0)
            for index, (qty, kg) in enumerate(amounts):
                lot = self.env['stock.lot'].create({'name': 'PDF-%s-%s' % (product.id, index),
                    'product_id': product.id, 'company_id': self.company.id})
                package = self.env['stock.package'].create({'name': 'PDF package %s %s' % (product.id, index)})
                self.complete(qty, kg, product=product, lot=lot, result_package=package)
                identities.append((product, lot, package, qty, kg))
        unused, normal_receipt, unused_line = self.operation(4, None, product=self.normal_product)
        normal_receipt._action_done()
        picking = self.env['stock.picking'].create({'company_id': self.company.id,
            'picking_type_id': self.warehouse.out_type_id.id, 'location_id': self.location.id,
            'location_dest_id': self.customer.id})
        outgoing = self.env['stock.move']
        measurements = []
        for product, lot, package, qty, kg in identities:
            unused, move, line = self.operation(qty, None, product=product, lot=lot, package=package,
                source=self.location, dest=self.customer, picking=picking)
            measurements.append((line, kg))
            outgoing |= move
        unused, move, line = self.operation(4, None, product=self.normal_product,
                                             source=self.location, dest=self.customer, picking=picking)
        outgoing |= move
        # Adding detailed operations may invalidate earlier snapshots. Measure
        # only after the complete document's identities and quantities exist.
        for measured_line, kg in measurements:
            measured_line.with_user(self.operator).write({'cw_actual_weight': kg})
        outgoing._action_done()
        self.assertEqual(picking.state, 'done')
        details = picking.with_user(self.operator)._cw_delivery_details()
        self.assertEqual(len(details), 4)
        self.assertEqual(sum(row['pieces'] for row in details), 7)
        self.assert_weight(sum(row['weight_kg'] for row in details), 70)
        self.assertEqual({row['lot'] for row in details}, {lot.name for p, lot, package, qty, kg in identities})
        self.assertTrue(all(row['package'] for row in details))
        password = secrets.token_urlsafe(24)
        self.operator.write({'password': password})
        reports = self.env['ir.actions.report'].with_user(self.operator)
        self.env['ir.config_parameter'].set_str('report.url', self.base_url())
        with MockRequest(reports.env) as request:
            request.session = self.authenticate(self.operator.login, password)
            pdf, kind = reports.with_context(force_report_rendering=True)._render_qweb_pdf(
                'stock.action_report_delivery', picking.ids)
        self.assertTrue(pdf.startswith(b'%PDF'))
        text = '\n'.join(page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages)
        self.assertIn('Normal', text)
        self.assertIn('70.00', text)
        self.assertNotIn('Opening independently measured inventory', text)
        for product, lot, package, qty, kg in identities:
            self.assertIn(lot.name, text)
            self.assertIn(package.name, text)
        destination = Path(__file__).resolve().parents[1] / '.test/phase_05_reports'
        destination.mkdir(exist_ok=True)
        (destination / 'delivery_mixed.pdf').write_bytes(pdf)
        _logger.info('P5 MIXED PDF actual: 4 measured identities; 7 tracked PCS / 70.00 KG; ordinary product preserved; %s bytes', len(pdf))

    def test_p5_large_isolated_reporting_fixture(self):
        """Valid isolated synthetic history across two authorized companies."""
        companies = [self.company, self.other_company]
        warehouses = [self.warehouse, self.other_warehouse]
        products = self.env['product.product'].create([{'name': 'P5 benchmark %03d' % i,
            'type': 'consu', 'is_storable': True, 'uom_id': self.unit.id,
            'tracking': 'serial' if i < 2 else 'lot' if i < 5 else False} for i in range(100)])
        locations = [self.env['stock.location'].create([{'name': 'P5 benchmark location %s %02d' % (c.id, i),
            'usage': 'internal', 'company_id': c.id, 'location_id': w.view_location_id.id} for i in range(10)])
            for c, w in zip(companies, warehouses)]
        configs = self.env['gt.cw.config'].with_user(self.multi_manager).with_context(
            allowed_company_ids=[c.id for c in companies]).create([
                self.config_values(product_id=p.id, company_id=companies[i % 2].id) for i, p in enumerate(products)])
        identities, quant_values, balance_values, event_values = [], [], [], []
        for index, product in enumerate(products):
            company = companies[index % 2]
            for place, location in enumerate(locations[index % 2]):
                ordinal = index * 10 + place
                serial = index < 2
                # Serial histories alternate ten receipts and nine deliveries,
                # ending with exactly one measured serial in one identity.
                # 180 ordinary/lot identities have nine receipts instead of ten,
                # maintaining an exact total of 10,000 valid whole-piece events.
                count = 19 if serial else 9 if ordinal < 200 else 10
                pieces = 1 if serial else count
                lot = self.env['stock.lot']
                if product.tracking:
                    lot = lot.create({'name': 'P5 BENCH LOT %s' % ordinal,
                        'company_id': company.id, 'product_id': product.id})
                package = self.env['stock.package']
                if ordinal < 100:
                    package = package.create({'name': 'P5 BENCH PACKAGE %s' % ordinal})
                identity = {'company_id': company.id, 'product_id': product.id,
                            'location_id': location.id, 'lot_id': lot.id, 'package_id': package.id}
                quant_values.append(dict(identity, quantity=pieces))
                balance_values.append(dict(identity, weight_kg=pieces * 10))
                for event_index in range(count):
                    outgoing = serial and event_index % 2 == 1
                    event_values.append({'company_id': company.id, 'product_id': product.id,
                        'location_id': location.id if outgoing else self.supplier.id,
                        'location_dest_id': self.customer.id if outgoing else location.id,
                        'package_id': package.id if outgoing else False,
                        'result_package_id': package.id if not outgoing else False, 'lot_id': lot.id,
                        'event_key': 'P5-BENCH-%s-%s' % (ordinal, event_index),
                        'transaction_type': 'delivery' if outgoing else 'receipt', 'piece_quantity': 1,
                        'weight_kg': 10, 'original_measurement': 10, 'original_uom_id': self.kg.id,
                        'nominal_weight_kg': 10, 'expected_weight_kg': 10,
                        'user_id': self.multi_manager.id, 'measured_by_id': self.multi_manager.id})
        self.assertEqual(len(quant_values), 1000)
        self.assertEqual(len(event_values), 10000)
        self.env['stock.quant'].create(quant_values)
        # Trusted fixture construction only; no production RPC can invoke it.
        balances = super(ProtectedWeightRecord, self.env['gt.cw.balance']).create(balance_values)
        events = super(ProtectedWeightRecord, self.env['gt.cw.ledger']).create(event_values)
        self.env.flush_all()
        self.cr.execute("UPDATE gt_cw_config SET state='active' WHERE id=ANY(%s)", [configs.ids])
        self.env.invalidate_all()
        auditor = self.make_user('p5_performance_multi_auditor', 'group_cw_auditor', companies)
        report = self.env['gt.cw.dashboard'].with_user(auditor).with_context(allowed_company_ids=[c.id for c in companies])
        total_pieces, total_kg = 0, 0
        observations = []
        for company in companies:
            before, start = self.cr.sql_log_count, perf_counter()
            data = report.get_dashboard({'company_id': company.id})
            elapsed, queries = perf_counter()-start, self.cr.sql_log_count-before
            self.assertEqual(data['active_products'], 50)
            self.assertEqual(data['row_count'], 500)
            self.assertEqual(data['pieces'], 4820)
            self.assertEqual(data['known_weight_kg'], 48200)
            self.assertEqual(data['movements']['receipt']['count'], 4910)
            self.assertEqual(data['movements']['delivery']['count'], 90)
            start = perf_counter()
            exported = report.export_csv('movements', {'company_id': company.id})
            export_elapsed = perf_counter()-start
            self.assertEqual(len(list(csv.reader(io.StringIO(exported['content'].lstrip('\ufeff'))))), 5001)
            total_pieces += data['pieces']; total_kg += data['known_weight_kg']
            observations.append((company.id, elapsed, queries, export_elapsed, len(exported['content'].encode('utf-8'))))
            start, before = perf_counter(), self.cr.sql_log_count
            page = report.get_stock_register({'company_id': company.id}, limit=100)
            self.assertEqual(page['count'], 500)
            self.assertEqual(len(page['rows']), 100)
            _logger.info('RELEASE BENCH stock register: company=%s seconds=%.4f queries=%s rows=100/500',
                         company.id, perf_counter()-start, self.cr.sql_log_count-before)
            start, before = perf_counter(), self.cr.sql_log_count
            filtered = report.get_dashboard({'company_id': company.id, 'movement_type': 'receipt'})
            self.assertEqual(filtered['variance']['expected_kg'], 49100)
            _logger.info('RELEASE BENCH receipt filtering/variance: company=%s seconds=%.4f queries=%s events=4910',
                         company.id, perf_counter()-start, self.cr.sql_log_count-before)
            config = configs.filtered(lambda c: c.company_id == company)[:1]
            reconciliation = self.env['gt.cw.reconciliation'].with_user(self.multi_manager).with_context(
                allowed_company_ids=[c.id for c in companies]).create({
                    'company_id': company.id, 'config_id': config.id})
            start, before = perf_counter(), self.cr.sql_log_count
            reconciliation.action_check()
            self.assertEqual(len(reconciliation.line_ids), 10)
            self.assertTrue(all(l.system_status == 'balanced' for l in reconciliation.line_ids))
            _logger.info('RELEASE BENCH reconciliation: company=%s seconds=%.4f queries=%s identities=10',
                         company.id, perf_counter()-start, self.cr.sql_log_count-before)
        self.assertEqual(total_pieces, 9640)
        self.assertEqual(total_kg, 96400)
        _logger.info('P5 BENCH actual: 100 products, %s balances, %s ledger events; two authorized companies; 20 serial identities, 30 lot identities, 100 packages; company/dashboard seconds/queries/CSV seconds/bytes: %s',
                     len(balances), len(events), observations)
