"""Final commercial scenario, with opening history distinct from receipts."""
import csv
import io
import logging
import secrets
from unittest.mock import patch
from lxml import etree

from odoo.tests import tagged
from odoo.tests.common import HttpCase
from odoo.exceptions import AccessError, ValidationError
from odoo.service.model import call_kw
from .common import CatchWeightCase
from .test_inventory_execution import TestInventoryExecution

_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install', 'gt_cw_release')
class TestRelease(CatchWeightCase):
    activate = TestInventoryExecution.activate
    adjustment = TestInventoryExecution.adjustment
    operation = TestInventoryExecution.operation
    complete = TestInventoryExecution.complete
    stock = TestInventoryExecution.stock
    assert_stock = TestInventoryExecution.assert_stock
    exception = TestInventoryExecution.exception

    def setUp(self):
        super().setUp()
        self.supplier = self.env.ref('stock.stock_location_suppliers')
        self.customer = self.env.ref('stock.stock_location_customers')
        self.target_warehouse = self.env['stock.warehouse'].create({
            'name': 'Release Warehouse B', 'code': 'R6B', 'company_id': self.company.id})
        self.target = self.target_warehouse.lot_stock_id
        self.config = self.configs.create(self.config_values())
        self.config.action_request_pending()

    def test_release_opening_lifecycle_dashboard_and_csv(self):
        opening = self.activate(100, 986.5)
        self.assert_stock(self.location, 100, 986.5)
        self.complete(20, 198.5)
        self.assert_stock(self.location, 120, 1185)
        delivery, move, line = self.complete(30, 294.7, source=self.location, dest=self.customer)
        self.assert_stock(self.location, 90, 890.3)
        weight = self.adjustment(90, 887)
        weight.with_user(self.manager).action_post()
        self.assert_stock(self.location, 90, 887)
        dual = self.adjustment(88, 867.2, 'dual')
        dual.with_user(self.manager).action_post()
        self.assert_stock(self.location, 88, 867.2)
        self.complete(20, 197.1, source=self.location, dest=self.target)
        self.assert_stock(self.location, 68, 670.1)
        self.assert_stock(self.target, 20, 197.1)
        self.complete(5, 49.2, source=self.customer, dest=self.target, original=move)
        self.assert_stock(self.target, 25, 246.3)
        report = self.env['gt.cw.dashboard'].with_user(self.auditor).with_context(allowed_company_ids=self.company.ids)
        filters = {'product_id': self.product.id}
        data = report.get_dashboard(filters)
        self.assertEqual(data['pieces'], 93)
        self.assert_weight(data['known_weight_kg'], 916.4)
        self.assertFalse(data['incomplete'])
        movements = data['movements']
        for kind, pieces, kg in [('opening', 100, 986.5), ('receipt', 20, 198.5),
                                  ('delivery', 30, 294.7), ('customer_return', 5, 49.2),
                                  ('internal', 20, 197.1)]:
            # Opening is a signed control entry, not physical movement volume.
            self.assert_weight(movements[kind]['net_kg'] if kind == 'opening' else movements[kind]['weight_kg'], kg)
            self.assertEqual(movements[kind]['net_pieces'] if kind == 'opening' else movements[kind]['pieces'], pieces)
        self.assertEqual(movements['internal']['net_kg'], 0)
        self.assertEqual(movements['internal']['net_pieces'], 0)
        self.assert_weight(sum(movements[k]['correction_kg'] for k in ('inventory', 'correction')), -23.1)
        events = self.env['gt.cw.ledger'].search([('company_id', '=', self.company.id), ('product_id', '=', self.product.id)])
        self.assertEqual(len(events), 7)
        self.assertEqual(len(set(events.mapped('event_key'))), 7)
        self.assertEqual(opening.approved_by_id, self.manager)
        self.assertEqual(weight.approved_by_id, self.manager)
        self.assertEqual(dual.approved_by_id, self.manager)
        for warehouse, pieces, kg in [(self.warehouse, 68, 670.1), (self.target_warehouse, 25, 246.3)]:
            scoped = report.get_dashboard(dict(filters, warehouse_id=warehouse.id))
            self.assertEqual(scoped['pieces'], pieces)
            self.assert_weight(scoped['known_weight_kg'], kg)
        history = self.env['gt.cw.inventory']._history(self.config)
        self.assertEqual(sum(p for p, kg in history.values()), 93)
        self.assert_weight(float(sum(kg for p, kg in history.values())), 916.4)
        for kind in ('stock', 'movements', 'variance', 'corrections', 'returns', 'reconciliation', 'exceptions'):
            result = report.export_csv(kind, filters)
            rows = list(csv.reader(io.StringIO(result['content'].lstrip('\ufeff'))))
            self.assertTrue(rows[0])
        details = delivery.with_user(self.operator)._cw_delivery_details()
        self.assertEqual(sum(d['pieces'] for d in details), 30)
        self.assert_weight(sum(d['weight_kg'] for d in details), 294.7)
        _logger.info('RELEASE ACTUAL: A 68 PCS / 670.10 KG; B 25 PCS / 246.30 KG; company 93 PCS / 916.40 KG; opening 986.50 KG; receipt 198.50 KG; corrections -23.10 KG; internal net zero.')

    def test_release_opening_activation_audit_failure_is_atomic(self):
        self.env['stock.quant'].create({'product_id': self.product.id, 'location_id': self.location.id, 'quantity': 10})
        opening = self.env['gt.cw.opening'].with_user(self.operator).create({
            'company_id': self.company.id, 'config_id': self.config.id,
            'assigned_user_id': self.manager.id, 'reason': 'Release activation rollback boundary'})
        opening.action_prepare()
        opening.line_ids.write({'measured_actual_weight': 99})
        opening.action_submit()
        opening.with_user(self.manager).action_approve()
        model = type(self.env['gt.cw.inventory'])
        with patch.object(model, '_invalidate_products', side_effect=RuntimeError('test-only late activation failure')):
            with self.assertRaises(RuntimeError):
                opening.with_user(self.manager).action_post()
        self.assertEqual(self.config.state, 'pending')
        self.assertEqual(opening.state, 'approved')
        domain = [('product_id', '=', self.product.id)]
        self.assertFalse(self.env['gt.cw.balance'].search(domain))
        self.assertFalse(self.env['gt.cw.ledger'].search(domain))
        self.assertFalse(self.env['gt.cw.activation'].search(domain))
        opening.with_user(self.manager).action_post()
        self.assert_stock(self.location, 10, 99)

    def test_release_actual_import_and_rpc_dispatch_guards(self):
        self.activate(10, 100)
        context = {'allowed_company_ids': self.company.ids, 'skip_catch_weight': True,
                   'force_weight_posting': True, 'default_state': 'approved'}
        for name in ('gt.cw.balance', 'gt.cw.ledger'):
            model = self.env[name].with_user(self.manager).with_context(context)
            for method, args in [('create', [{'weight_kg': 999}]),
                                 ('write', [model.search([]).ids, {'weight_kg': 999}]),
                                 ('unlink', [model.search([]).ids])]:
                with self.assertRaises(AccessError):
                    call_kw(model, method, args, {})
            try:
                result = model.load(['weight_kg'], [['999']])
            except AccessError:
                pass
            else:
                self.assertFalse(result['ids'])
                self.assertTrue(any(m['type'] == 'error' for m in result['messages']))
        config = self.config.with_user(self.manager).with_context(context)
        result = config.load(['.id', 'state'], [[str(config.id), 'active']])
        self.assertFalse(result['ids'])
        self.assertTrue(any(m['type'] == 'error' for m in result['messages']))
        result = self.configs.with_context(context).load(
            ['product_id/.id', 'company_id/.id', 'nominal_weight_per_piece', 'state'],
            [[str(self.normal_product.id), str(self.company.id), '10', 'active']])
        self.assertFalse(result['ids'])
        self.assertTrue(any(m['type'] == 'error' for m in result['messages']))
        self.assertFalse(self.configs.search([('product_id', '=', self.normal_product.id)]))
        self.assert_stock(self.location, 10, 100)

    def test_release_each_movement_late_failure_and_safe_retry(self):
        self.activate(100, 1000)
        completed = {}
        engine = type(self.env['gt.cw.engine'])

        def snapshot():
            self.env.flush_all()
            domain = [('product_id', '=', self.product.id)]
            return (
                [(q.id, q.quantity, q.reserved_quantity) for q in self.env['stock.quant'].search(domain, order='id')],
                [(b.id, b.weight_kg, b.last_ledger_id.id) for b in self.env['gt.cw.balance'].search(domain, order='id')],
                self.env['gt.cw.ledger'].search(domain, order='id').ids)

        for kind in ('receipt', 'delivery', 'internal', 'customer_return', 'vendor_return', 'scrap'):
            source, dest, original, scrap = self.supplier, self.location, None, False
            qty = 10
            if kind == 'delivery':
                source, dest = self.location, self.customer
            elif kind == 'internal':
                source, dest = self.location, self.target
            elif kind == 'customer_return':
                source, dest, original, qty = self.customer, self.location, completed['delivery'], 5
            elif kind == 'vendor_return':
                source, dest, original, qty = self.location, self.supplier, completed['receipt'], 5
            elif kind == 'scrap':
                source, dest, qty, scrap = self.location, self.company.scrap_location_id, 2, True
            picking, move, line = self.operation(qty, qty * 10, source=source, dest=dest, original=original, scrap=scrap)
            before = snapshot()
            with patch.object(engine, '_verify_quantities', side_effect=RuntimeError('test-only late ' + kind)):
                with self.assertRaises(RuntimeError):
                    move._action_done()
            self.assertEqual(snapshot(), before, kind)
            self.assertFalse(line.cw_ledger_id)
            self.assertNotEqual(move.state, 'done')
            move._action_done()
            self.assertEqual(line.cw_ledger_id.transaction_type, kind)
            completed[kind] = move

    def test_release_weight_compensation_and_dual_late_state_rollback(self):
        self.activate(10, 100)
        original = None
        for kind, qty, kg in [('weight', 10, 99), ('compensating', 10, 100), ('dual', 9, 90)]:
            request = self.adjustment(qty, kg, kind, original if kind == 'compensating' else None)
            before = self.stock(self.location)
            domain = [('product_id', '=', self.product.id)]
            history_ids = self.env['gt.cw.ledger'].search(domain).ids
            moves = self.env['stock.move'].search(domain).ids
            model = type(request)
            set_values = model._set

            def fail_after_post(record, values):
                result = set_values(record, values)
                if values.get('state') == 'posted':
                    raise RuntimeError('test-only failure after final request state')
                return result

            with patch.object(model, '_set', fail_after_post):
                with self.assertRaises(RuntimeError):
                    request.with_user(self.manager).action_post()
            self.assertEqual(self.stock(self.location), before)
            self.assertEqual(request.state, 'approved')
            self.assertEqual(self.env['gt.cw.ledger'].search(domain).ids, history_ids)
            self.assertEqual(self.env['stock.move'].search(domain).ids, moves)
            request.with_user(self.manager).action_post()
            self.assert_stock(self.location, qty, kg)
            if kind == 'weight':
                original = request

    def test_release_all_role_view_architectures_and_field_metadata(self):
        references = self.env['ir.model.data'].search([
            ('module', '=', 'gt_catch_weight_inventory'), ('model', '=', 'ir.ui.view')])
        views = self.env['ir.ui.view'].browse(references.mapped('res_id')).exists()
        count = 0
        for user in (self.operator, self.supervisor, self.manager, self.auditor):
            for view in views.filtered(lambda v: v.type in ('list', 'form', 'search', 'pivot', 'graph')):
                contract = self.env[view.model].with_user(user).get_view(view.id, view.type)
                etree.fromstring(contract['arch'])
                count += 1
        self.assertGreater(count, 40)
        for model, fields in [('gt.cw.config', ['company_id', 'product_id', 'display_weight_uom_id']),
                              ('gt.cw.opening', ['company_id', 'config_id', 'assigned_user_id']),
                              ('gt.cw.control.line', ['company_id', 'product_id', 'location_id', 'weight_uom_id'])]:
            metadata = self.env[model].with_user(self.operator).fields_get(fields)
            self.assertTrue(all(metadata[name]['required'] for name in fields))
        _logger.info('RELEASE UI CONTRACT actual: %s role/view architectures parsed; required relation metadata verified; visual rendering is a separate check.', count)

    def test_release_other_company_standard_move_preserves_approval(self):
        self.activate(10, 100)
        correction = self.adjustment(10, 99)
        foreign = self.env['stock.move'].with_user(self.multi_manager).with_context(
            allowed_company_ids=[self.company.id, self.other_company.id])
        picking = foreign.env['stock.picking'].create({'company_id': self.other_company.id,
            'picking_type_id': self.other_warehouse.in_type_id.id, 'location_id': self.supplier.id,
            'location_dest_id': self.other_location.id})
        move = foreign.create({'company_id': self.other_company.id, 'product_id': self.product.id,
            'uom_id': self.unit.id, 'product_uom_qty': 1, 'picking_id': picking.id,
            'location_id': self.supplier.id, 'location_dest_id': self.other_location.id})
        move._action_confirm(merge=False)
        move.quantity = 1
        move.picked = True
        move._action_done()
        self.assertEqual(move.state, 'done')
        self.assertFalse(move.move_line_ids.cw_ledger_id)
        self.assert_stock(self.location, 10, 100)
        self.assertEqual(correction.state, 'approved',
                         'A standard movement in another company must not invalidate this company approval')

    def test_release_package_protection_is_company_specific(self):
        self.activate(0, 0)
        foreign = self.env['stock.package'].with_user(self.multi_manager).with_context(
            allowed_company_ids=self.other_company.ids)
        package = foreign.create({'name': 'Ordinary stock in company B'})
        parent = foreign.create({'name': 'Ordinary company B outer package'})
        foreign.env['stock.quant'].create({'product_id': self.product.id,
            'location_id': self.other_location.id, 'package_id': package.id, 'quantity': 1})
        self.assertEqual(package.company_id, self.other_company)
        package.write({'parent_package_id': parent.id})
        self.assertEqual(package.parent_package_id, parent,
                         'Operational tracking in A must not change ordinary package behavior in B')


@tagged('post_install', '-at_install', 'gt_cw_release')
class TestReleaseHttp(CatchWeightCase, HttpCase):
    def test_release_real_rpc_endpoint_rejects_forgery_and_company_leaks(self):
        password = secrets.token_urlsafe(24)
        self.operator.write({'password': password})
        self.authenticate(self.operator.login, password)
        requests = [
            ('gt.cw.balance', 'create', [{'weight_kg': 999}]),
            ('gt.cw.ledger', 'create', [{'event_key': 'forged-rpc-event', 'weight_kg': 999}]),
            ('gt.cw.dashboard', 'get_dashboard', [{'company_id': self.other_company.id}]),
            ('gt.cw.dashboard', 'export_csv', ['stock', {'company_id': self.other_company.id}]),
            ('gt.cw.engine', '_create_ledger', [{'weight_kg': 999}]),
        ]
        for model, method, args in requests:
            response = self.url_open('/web/dataset/call_kw', json={
                'jsonrpc': '2.0', 'method': 'call', 'id': 1,
                'params': {'model': model, 'method': method, 'args': args,
                           'kwargs': {'context': {'allowed_company_ids': self.company.ids,
                                                   'skip_catch_weight': True, 'test_mode': True}}}})
            payload = response.json()
            self.assertIn('error', payload, (model, method, payload))
            self.assertNotIn('result', payload)
        self.assertFalse(self.env['gt.cw.ledger'].search([('event_key', '=', 'forged-rpc-event')]))
