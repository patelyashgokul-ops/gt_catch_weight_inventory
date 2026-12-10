"""Real stock transactions; operational fixtures exist only in rolled-back tests."""
from unittest.mock import patch
import logging
import time

from lxml import etree
from odoo import Command
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged

from .common import CatchWeightCase

_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install', 'gt_cw_phase2')
class TestStockEngine(CatchWeightCase):
    def setUp(self):
        super().setUp()
        self.config = self.configs.create(self.config_values())
        # No activation API in production: trusted test-only SQL fixture.
        self.env.flush_all()
        self.cr.execute("UPDATE gt_cw_config SET state='active' WHERE id=%s", [self.config.id])
        self.env.invalidate_all()
        self.supplier = self.env.ref('stock.stock_location_suppliers')
        self.customer = self.env.ref('stock.stock_location_customers')

    def movement(self, pieces=100, weight=None, delivery=False, product=None, demand=None):
        source, dest, kind = ((self.location, self.customer, self.warehouse.out_type_id) if delivery
                              else (self.supplier, self.location, self.warehouse.in_type_id))
        picking = self.env['stock.picking'].create({'picking_type_id': kind.id, 'location_id': source.id,
                    'location_dest_id': dest.id, 'company_id': self.company.id})
        move = self.env['stock.move'].create({'product_id': (product or self.product).id,
                'product_uom_qty': demand if demand is not None else pieces, 'uom_id': self.unit.id,
                'location_id': source.id, 'location_dest_id': dest.id,
                'company_id': self.company.id, 'picking_id': picking.id})
        move._action_confirm()
        move.quantity = pieces
        move.picked = True
        line = move.move_line_ids
        if len(line) > 1:
            # Explicit forced execution fixture, rather than standard automatic
            # decomposition into available and unavailable reservation lines.
            line.unlink()
            line = self.env['stock.move.line'].create({'move_id': move.id, 'picking_id': picking.id,
                'product_id': move.product_id.id, 'uom_id': self.unit.id, 'quantity': pieces,
                'location_id': source.id, 'location_dest_id': dest.id, 'picked': True})
        self.assertEqual(len(line), 1)
        if weight is not None:
            line.with_user(self.operator).write({'cw_actual_weight': weight})
        return picking, move, line

    def balance(self):
        return self.env['gt.cw.balance'].search([('product_id', '=', self.product.id), ('company_id', '=', self.company.id)])

    def pieces(self):
        return sum(self.env['stock.quant'].search([('product_id', '=', self.product.id),
                    ('location_id', '=', self.location.id), ('owner_id', '=', False)]).mapped('quantity'))

    def receive(self, pieces=100, weight=986.5):
        p, m, l = self.movement(pieces, weight)
        p.button_validate()
        self.assertEqual(p.state, 'done')
        return p, m, l

    def test_p2_t01_t03_t06_t14_t16_t43_exact_scenario(self):
        p, m, l = self.receive()
        self.assertEqual(l.cw_measurement_state, 'posted')
        self.assert_weight(l.cw_expected_weight_kg, 1000)
        self.assert_weight(l.cw_weight_variance_kg, -13.5)
        self.assert_weight(l.cw_weight_variance_percent, -1.35)
        self.assert_weight(l.cw_average_weight_per_piece, 9.865)
        ledger = l.cw_ledger_id
        self.assertEqual(ledger.original_uom_id, self.kg)
        self.assertEqual(ledger.measured_by_id, self.operator)
        self.assertTrue(ledger.measured_at)
        self.assertEqual(ledger.original_measurement, 986.5)
        self.assertEqual(ledger.user_id, self.env.user)
        p2, m2, l2 = self.movement(30, 294.7, delivery=True)
        p2.button_validate()
        self.assertEqual(self.pieces(), 70)
        self.assert_weight(self.balance().weight_kg, 691.8)
        self.assert_weight(l2.cw_ledger_id.balance_before_kg, 986.5)
        self.assert_weight(l2.cw_ledger_id.balance_after_kg, 691.8)
        _logger.info('P2 SCENARIO: receipt 100 PCS / 986.50 KG; delivery 30 PCS / 294.70 KG; final %s PCS / %.2f KG', self.pieces(), self.balance().weight_kg)

    def test_p2_t02_t09_t13_measurement_validation(self):
        p, m, l = self.movement()
        self.assertEqual(l.cw_measurement_state, 'missing')
        self.assertTrue(p.cw_measurements_incomplete)
        with self.assertRaises(ValidationError):
            p.button_validate()
        self.assertEqual(self.pieces(), 0)
        self.assertFalse(self.balance())
        for value in (-1, 0, float('inf'), float('-inf'), float('nan'), 'NaN', False):
            with self.assertRaises(ValidationError):
                l.with_user(self.operator).write({'cw_actual_weight': value})
        l.with_user(self.operator).write({'cw_actual_weight': 1000, 'cw_weight_uom_id': self.lb.id})
        self.assert_weight(l.cw_actual_weight_kg, 453.59237)
        self.assertEqual(l.cw_measured_by_id, self.operator)
        self.assertFalse(p.cw_measurements_incomplete)
        self.assert_weight(p.cw_total_actual_kg, 453.59237)
        p.button_validate()
        self.assertEqual(l.cw_ledger_id.original_uom_id, self.lb)
        self.assertEqual(l.cw_ledger_id.original_measurement, 1000)
        self.assert_weight(l.cw_ledger_id.weight_kg, 453.59237)
        with self.assertRaises(AccessError):
            l.with_user(self.operator).write({'cw_actual_weight_kg': 999})

    def test_p2_t04_multiple_receipts_and_positive_variance(self):
        self.receive(10, 101)
        p, m, l = self.receive(5, 51)
        self.assert_weight(self.balance().weight_kg, 152)
        self.assertEqual(self.pieces(), 15)
        self.assertGreater(l.cw_weight_variance_kg, 0)
        self.assertEqual(self.env['gt.cw.ledger'].search_count([('product_id', '=', self.product.id)]), 2)

    def test_p2_t07_t08_t39_t41_outbound_consistency(self):
        self.receive()
        for qty, weight in [(101, 900), (30, 1000), (100, 980), (30, 986.5)]:
            p, m, l = self.movement(qty, weight, delivery=True)
            with self.assertRaises(ValidationError):
                m._action_done()
            self.assertEqual(self.pieces(), 100)
            self.assert_weight(self.balance().weight_kg, 986.5)
            m.picked = False
            m.move_line_ids.picked = False
            m._do_unreserve()
            m._action_cancel()
        # A valid standard piece quant without weight is never estimated.
        balance = self.balance()
        self.cr.execute('UPDATE gt_cw_balance SET weight_kg=0 WHERE id=%s', [balance.id])
        self.env.invalidate_all()
        p, m, l = self.movement(10, 100, delivery=True)
        with self.assertRaises(ValidationError):
            p.button_validate()

    def test_p2_t17_t18_t19_measurement_invalidation(self):
        self.cr.execute('UPDATE gt_cw_config SET tolerance_enabled=true, minimum_weight_per_piece=9, maximum_weight_per_piece=11 WHERE id=%s', [self.config.id])
        self.env.invalidate_all()
        p, m, l = self.movement(100, 800)
        with self.assertRaises(ValidationError):
            p.button_validate()
        l.quantity = 99
        self.assertFalse(l.cw_measured_at)
        self.assertEqual(l.cw_actual_weight_kg, 0)
        l.with_user(self.operator).write({'cw_actual_weight': 990})
        alternate = self.env['stock.location'].create({'name': 'CW other shelf', 'usage': 'internal',
                      'location_id': self.location.id, 'company_id': self.company.id})
        l.location_dest_id = alternate
        self.assertFalse(l.cw_measured_at)
        self.assertEqual(l.cw_measurement_state, 'missing')

    def test_p2_t20_t24_immutability_idempotency(self):
        p, m, l = self.receive()
        l._action_done()
        m._action_done()
        p.button_validate()
        self.assertEqual(self.pieces(), 100)
        self.assert_weight(self.balance().weight_kg, 986.5)
        self.assertEqual(self.env['gt.cw.ledger'].search_count([('move_line_id', '=', l.id)]), 1)
        for user in (self.operator, self.manager, self.supervisor, self.auditor):
            with self.assertRaises((AccessError, ValidationError)):
                l.with_user(user).write({'cw_actual_weight': 999})
            with self.assertRaises((AccessError, ValidationError)):
                l.cw_ledger_id.with_user(user).write({'weight_kg': 999})
            with self.assertRaises((AccessError, ValidationError)):
                l.cw_ledger_id.with_user(user).unlink()
            with self.assertRaises(AccessError):
                self.balance().with_user(user).write({'weight_kg': 999})
        for action in (lambda: l.write({'quantity': 99}), l.unlink, l._action_reset_to_progress,
                       lambda: m.write({'state': 'confirmed'})):
            with self.assertRaises(ValidationError):
                action()
        p2, m2, l2 = self.movement(30, 294.7, delivery=True)
        p2.button_validate()
        l2._action_done()
        self.assert_weight(self.balance().weight_kg, 691.8)
        # Trusted corruption simulation: repeat processing must detect discrepancy.
        self.cr.execute('UPDATE stock_move_line SET cw_actual_weight_kg=1 WHERE id=%s', [l2.id])
        self.env.invalidate_all()
        with self.assertRaises(ValidationError):
            l2._action_done()

    def test_p2_t25_t27_rollback_failures(self):
        p, m, l = self.movement(100, 986.5)
        engine_type = type(self.env['gt.cw.engine'])
        with patch.object(engine_type, '_create_ledger', side_effect=RuntimeError('test-only ledger failure')):
            with self.assertRaises(RuntimeError):
                p.button_validate()
        self.assertEqual(self.pieces(), 0)
        self.assertFalse(self.balance())
        self.assertNotEqual(p.state, 'done')
        p.button_validate()
        p2, m2, l2 = self.movement(30, 294.7, delivery=True)
        # Fail AFTER standard quant synchronization, during the outer move flow.
        move_type = type(m2)
        with patch.object(move_type, '_check_quantity', side_effect=RuntimeError('test-only standard late failure')):
            with self.assertRaises(RuntimeError):
                m2._action_done()
        self.assertEqual(self.pieces(), 100)
        self.assert_weight(self.balance().weight_kg, 986.5)
        self.assertFalse(l2.cw_ledger_id)
        self.assertNotEqual(m2.state, 'done')
        p2.button_validate()
        self.assert_weight(self.balance().weight_kg, 691.8)

    def test_p2_t32_partial_fails_closed(self):
        p, m, l = self.movement(40, 397.2, demand=100)
        with self.assertRaises(ValidationError):
            m._action_done()
        self.assertEqual(self.pieces(), 0)
        self.assertFalse(self.balance())
        clone = l.copy()
        self.assertFalse(clone.cw_measured_at)
        self.assertEqual(clone.cw_actual_weight, 0)
        original, original_move, original_line = self.movement(10, 100)
        self.env['stock.picking'].create({'backorder_id': original.id,
            'picking_type_id': original.picking_type_id.id, 'company_id': self.company.id,
            'location_id': self.supplier.id, 'location_dest_id': self.location.id})
        with self.assertRaises(ValidationError):
            original_move._action_done()
        self.assertFalse(original_line.cw_ledger_id)
        self.assertEqual(self.pieces(), 0)

    def test_p2_t33_t38_unsupported_routes_and_quant_edits(self):
        p, m, l = self.movement(10, 100)
        l.location_id = self.location
        l.with_user(self.operator).write({'cw_actual_weight': 100})
        with self.assertRaises(ValidationError):
            l._action_done()
        self.assertFalse(self.balance())
        quant = self.env['stock.quant']
        for context in ({}, {'skip_catch_weight': True, 'force_weight_posting': True, 'test_mode': True}):
            with self.assertRaises(ValidationError):
                quant.with_context(**context)._update_available_quantity(self.product, self.location, 10)
        with self.assertRaises(ValidationError):
            quant.create({'product_id': self.product.id, 'location_id': self.location.id, 'quantity': 10})
        self.receive()
        q = quant.search([('product_id', '=', self.product.id), ('location_id', '=', self.location.id)])
        for vals in ({'quantity': 1}, {'inventory_quantity': 2}, {'package_id': False}):
            with self.assertRaises(ValidationError):
                q.sudo().write(vals)
        with self.assertRaises(ValidationError):
            self.env['stock.move.line'].create({'move_id': self.env['stock.move'].search([
                ('product_id', '=', self.product.id), ('state', '=', 'done')], limit=1).id,
                'quantity': 1, 'uom_id': self.unit.id, 'product_id': self.product.id,
                'location_id': self.supplier.id, 'location_dest_id': self.location.id})
        self.assertEqual(self.pieces(), 100)

    def test_p2_t34_reservation_and_unreservation(self):
        self.receive()
        p, m, l = self.movement(30, delivery=True)
        m._action_assign()
        self.assertEqual(sum(self.env['stock.quant'].search([('product_id', '=', self.product.id),
                         ('location_id', '=', self.location.id)]).mapped('reserved_quantity')), 30)
        m.picked = False
        m.move_line_ids.picked = False
        m._do_unreserve()
        self.assertEqual(self.pieces(), 100)
        self.assertEqual(sum(self.env['stock.quant'].search([('product_id', '=', self.product.id),
                         ('location_id', '=', self.location.id)]).mapped('reserved_quantity')), 0)
        self.assert_weight(self.balance().weight_kg, 986.5)

    def test_p2_t35_t37_standard_pending_activation(self):
        self.cr.execute("UPDATE gt_cw_config SET state='pending' WHERE id=%s", [self.config.id])
        self.env.invalidate_all()
        p, m, l = self.movement()
        p.button_validate()
        self.assertEqual(self.pieces(), 100)
        self.assertFalse(self.balance())
        delivery, unused, unused_line = self.movement(30, delivery=True)
        delivery.button_validate()
        self.assertEqual(self.pieces(), 70)
        self.assertFalse(self.balance())
        with self.assertRaises(ValidationError):
            self.config.with_context(test_mode=True, force_weight_posting=True).write({'state': 'active'})
        p, m, l = self.movement(10, product=self.normal_product)
        p.button_validate()
        self.assertEqual(p.state, 'done')

    def test_p2_t42_historical_snapshot(self):
        p, m, l = self.receive()
        self.cr.execute('UPDATE gt_cw_config SET nominal_weight_per_piece=20 WHERE id=%s', [self.config.id])
        self.env.invalidate_all()
        self.assertEqual(l.cw_expected_weight_kg, 1000)
        self.assertEqual(l.cw_ledger_id.nominal_weight_kg, 10)
        self.assertEqual(l.cw_weight_variance_kg, -13.5)

    def test_p2_t31_t44_roles_and_views(self):
        for user in (self.operator, self.supervisor, self.manager, self.auditor):
            for suffix, kind in [('operations','list'), ('history','list'), ('form','form')]:
                arch = self.env['stock.move.line'].with_user(user).get_view(
                    self.env.ref('gt_catch_weight_inventory.view_cw_stock_line_' + suffix).id, kind)['arch']
                tree = etree.fromstring(arch)
                self.assertTrue(tree.xpath("//field[@name='cw_measurement_state']"))
                for audit_node in tree.xpath("//field[@name='cw_measured_by_id' or @name='cw_measured_at']"):
                    self.assertEqual(audit_node.get('readonly'), '1')
                if user != self.auditor:
                    node = tree.xpath("//field[@name='cw_actual_weight']")[0]
                    self.assertIn('done', node.get('readonly'))
            search_arch = self.env['stock.move.line'].with_user(user).get_view(
                self.env.ref('stock.stock_move_line_view_search').id, 'search')['arch']
            self.assertEqual(etree.fromstring(search_arch).tag, 'search')
            metadata = self.env['stock.move.line'].with_user(user).fields_get(
                ['cw_actual_weight_kg', 'cw_measured_at', 'cw_measured_by_id'])
            self.assertEqual(tuple(metadata['cw_actual_weight_kg']['digits']), (24, 9))
            self.assertTrue(metadata['cw_measured_at']['readonly'])
            self.assertTrue(metadata['cw_measured_by_id']['readonly'])
            arch = self.env['stock.picking'].with_user(user).get_view(
                self.env.ref('stock.view_picking_form').id, 'form')['arch']
            self.assertIn('cw_measurements_incomplete', arch)
        p, m, l = self.movement()
        with self.assertRaises(AccessError):
            l.with_user(self.auditor).write({'cw_actual_weight': 1000})
        with self.assertRaises(AccessError):
            l.with_user(self.outsider).write({'cw_actual_weight': 1000})
        with self.assertRaises(AccessError):
            l.with_user(self.operator).write({'cw_measured_by_id': self.manager.id})
        self.receive()
        for model in ('gt.cw.balance', 'gt.cw.ledger'):
            foreign = self.env[model].with_user(self.multi_manager).with_context(allowed_company_ids=self.other_company.ids)
            self.assertFalse(foreign.search([('company_id', '=', self.company.id)]))

    def test_p2_batch_performance(self):
        start = time.perf_counter()
        p, m, l = self.movement(1, 10)
        for index in range(19):
            move = self.env['stock.move'].create({'product_id': self.product.id, 'product_uom_qty': 1,
                'uom_id': self.unit.id, 'location_id': self.supplier.id, 'location_dest_id': self.location.id,
                'company_id': self.company.id, 'picking_id': p.id})
            move._action_confirm(merge=False)
            move.quantity = 1
            move.picked = True
            move.move_line_ids.with_user(self.operator).write({'cw_actual_weight': 10})
        p.button_validate()
        self.assertEqual(self.pieces(), 20)
        self.assert_weight(self.balance().weight_kg, 200)
        self.assertEqual(len(p.move_line_ids.cw_ledger_id), 20)
        _logger.info('P2 PERFORMANCE: 20 independent measured lines, including fixture creation: %.3fs', time.perf_counter()-start)
    def test_p2_t39_missing_balance(self):
        self.cr.execute("UPDATE gt_cw_config SET state='pending' WHERE id=%s", [self.config.id])
        self.env.invalidate_all()
        self.env['stock.quant']._update_available_quantity(self.product, self.location, 100)
        self.cr.execute("UPDATE gt_cw_config SET state='active' WHERE id=%s", [self.config.id])
        self.env.invalidate_all()
        p, m, l = self.movement(10, 100, delivery=True)
        with self.assertRaisesRegex(ValidationError, 'balance is missing'):
            p.button_validate()
        self.assertEqual(self.pieces(), 100)
        self.assertFalse(self.balance())

    def test_p2_routes_dimensions_and_direct_state_guards(self):
        for change in ('owner', 'package', 'lot', 'serial', 'scrap', 'inventory', 'return', 'transit', 'chain'):
            with self.cr.savepoint() as scope:
                p, m, l = self.movement(10)
                if change == 'owner':
                    l.owner_id = self.env['res.partner'].create({'name': 'CW Owner'})
                elif change == 'package':
                    l.result_package_id = self.env['stock.package'].create({'name': 'CW package'})
                elif change in ('lot', 'serial'):
                    self.cr.execute('UPDATE product_template SET tracking=%s WHERE id=%s', [change, self.product.product_tmpl_id.id])
                    self.env.invalidate_all()
                elif change == 'scrap':
                    m.is_scrap = True
                elif change == 'inventory':
                    m.is_inventory = True
                elif change == 'return':
                    m.origin_returned_move_id = m
                elif change == 'transit':
                    l.location_dest_id = self.env['stock.location'].create({'name': 'CW transit', 'usage': 'transit', 'company_id': self.company.id})
                elif change == 'chain':
                    other = self.env['stock.move'].create({'product_id': self.product.id, 'product_uom_qty': 10,
                        'uom_id': self.unit.id, 'location_id': self.location.id, 'location_dest_id': self.customer.id,
                        'company_id': self.company.id})
                    m.move_dest_ids = [Command.link(other.id)]
                l.with_user(self.operator).write({'cw_actual_weight': 100})
                with self.assertRaises(ValidationError):
                    m._action_done()
                self.assertEqual(self.pieces(), 0)
                self.assertFalse(self.balance())
                scope.rollback()
        p, m, l = self.movement(10, 100)
        with self.assertRaises(ValidationError):
            m.with_context(skip_catch_weight=True).write({'state': 'done'})
        self.assertFalse(l.cw_ledger_id)
        with self.assertRaises(AccessError):
            l.write({'cw_enabled': False})
        for field in ('cw_expected_weight_kg', 'cw_actual_weight_kg', 'cw_measured_at', 'cw_ledger_id'):
            with self.assertRaises(AccessError):
                l.write({field: False})

    def test_p2_multiline_invalid_atomic_and_receipt_late_failure(self):
        p, m, l = self.movement(100, 986.5)
        extra = self.env['stock.move'].create({'product_id': self.product.id, 'product_uom_qty': 1,
            'uom_id': self.unit.id, 'location_id': self.supplier.id, 'location_dest_id': self.location.id,
            'company_id': self.company.id, 'picking_id': p.id})
        extra._action_confirm(merge=False)
        extra.quantity = 1
        extra.picked = True
        with self.assertRaises(ValidationError):
            p.button_validate()
        self.assertEqual(self.pieces(), 0)
        self.assertFalse(self.balance())
        self.assertFalse(l.cw_ledger_id)
        extra.move_line_ids.with_user(self.operator).write({'cw_actual_weight': 10})
        with patch.object(type(m), '_check_quantity', side_effect=RuntimeError('late receipt failure')):
            with self.assertRaises(RuntimeError):
                p.button_validate()
        self.assertEqual(self.pieces(), 0)
        self.assertFalse(self.balance())
        p.button_validate()
        self.assertEqual(self.pieces(), 101)
        self.assert_weight(self.balance().weight_kg, 996.5)

    def test_p2_cross_company_pending_standard_stock(self):
        # Operational state in A must not affect a pending configuration in B
        # for the same shared product, including standard quant mutation.
        other_config = self.env['gt.cw.config'].with_user(self.multi_manager).with_context(
            allowed_company_ids=self.other_company.ids).create(self.config_values(company_id=self.other_company.id))
        other_config.action_request_pending()
        quant = self.env['stock.quant'].with_context(allowed_company_ids=self.other_company.ids)
        quant._update_available_quantity(self.product, self.other_location, 10)
        self.assertEqual(sum(quant.search([('product_id', '=', self.product.id),
                                         ('location_id', '=', self.other_location.id)]).mapped('quantity')), 10)
    def test_p2_whole_piece_precision_and_identity_changes(self):
        for qty in (0.5, 1.0001):
            p, m, l = self.movement(1)
            with self.assertRaises(ValidationError):
                l.with_user(self.operator).write({'quantity': qty, 'cw_actual_weight': 10})
        p, m, l = self.movement(10, 100)
        l.write({'quantity': 10})
        self.assertTrue(l.cw_measured_at)
        for field, value in [('owner_id', self.env['res.partner'].create({'name': 'Owner invalidation'}).id),
                             ('result_package_id', self.env['stock.package'].create({'name': 'Package invalidation'}).id),
                             ('uom_id', self.lb.id)]:
            with self.cr.savepoint() as scope:
                l.write({field: value})
                self.assertFalse(l.cw_measured_at)
                self.assertEqual(l.cw_actual_weight_kg, 0)
                scope.rollback()

    def test_p2_parent_identity_and_onchange_invalidation(self):
        p, m, l = self.movement(10, 100)
        target = self.env['stock.location'].create({'name': 'CW new bin', 'usage': 'internal',
                     'company_id': self.company.id, 'location_id': self.location.id})
        m.location_dest_id = target
        self.assertFalse(l.cw_measured_at)
        l.with_user(self.operator).write({'cw_actual_weight': 100})
        p.location_dest_id = target
        self.assertFalse(l.cw_measured_at)
        l.with_user(self.operator).write({'cw_actual_weight': 100})
        l.write({'quantity': 9, 'cw_actual_weight': 0})
        self.assertFalse(l.cw_measured_at)
        self.assertEqual(l.cw_measurement_state, 'missing')
    def test_p2_second_ledger_failure_rolls_back_entire_batch(self):
        p, m, l = self.movement(10, 100)
        extra = self.env['stock.move'].create({'product_id': self.product.id, 'product_uom_qty': 5,
            'uom_id': self.unit.id, 'location_id': self.supplier.id, 'location_dest_id': self.location.id,
            'company_id': self.company.id, 'picking_id': p.id})
        extra._action_confirm(merge=False)
        extra.quantity = 5
        extra.picked = True
        extra.move_line_ids.with_user(self.operator).write({'cw_actual_weight': 50})
        engine_type = type(self.env['gt.cw.engine'])
        real_create = engine_type._create_ledger
        created = []
        def fail_second(engine, values):
            if created:
                raise RuntimeError('test-only second ledger failure')
            ledger = real_create(engine, values)
            created.append(ledger.id)
            return ledger
        with patch.object(engine_type, '_create_ledger', fail_second):
            with self.assertRaises(RuntimeError):
                p.button_validate()
        self.assertEqual(len(created), 1)
        self.assertEqual(self.pieces(), 0)
        self.assertFalse(self.balance())
        self.assertFalse(self.env['gt.cw.ledger'].search([('product_id', '=', self.product.id)]))
        self.assertFalse(p.move_line_ids.cw_ledger_id)
        p.button_validate()
        self.assertEqual(self.pieces(), 15)
        self.assert_weight(self.balance().weight_kg, 150)
    def test_final_review_direct_line_completion_cannot_bypass_move_boundary(self):
        for pieces, demand, weight in [(40, 100, 397.2), (100, 100, 986.5)]:
            p, m, l = self.movement(pieces, weight, demand=demand)
            with self.assertRaises(ValidationError):
                l._action_done()
            self.assertEqual(self.pieces(), 0)
            self.assertFalse(self.balance())
            self.assertFalse(l.cw_ledger_id)

    def test_final_review_standard_computed_quantity_is_server_controlled(self):
        p, m, l = self.movement(100, 986.5)
        with self.assertRaises(AccessError):
            l.with_user(self.operator).write({'quantity_product_uom': 0})
        # Also detect a stale/corrupted persisted computed quantity at posting.
        self.env.flush_all()
        self.cr.execute('UPDATE stock_move_line SET quantity_product_uom=0 WHERE id=%s', [l.id])
        self.env.invalidate_all()
        with self.assertRaises(ValidationError):
            p.button_validate()
        self.assertEqual(self.pieces(), 0)
        self.assertFalse(self.balance())

    def test_final_review_mismatched_move_line_product_rejected(self):
        p, m, l = self.movement(10)
        l.unlink()
        self.env['stock.move.line'].create({'move_id': m.id, 'picking_id': p.id,
            'product_id': self.normal_product.id, 'uom_id': self.unit.id, 'quantity': 10,
            'location_id': self.supplier.id, 'location_dest_id': self.location.id, 'picked': True})
        with self.assertRaises(ValidationError):
            m._action_done()
        self.assertNotEqual(m.state, 'done')
        self.assertEqual(self.pieces(), 0)
        self.assertFalse(self.balance())

    def test_final_review_multistep_warehouse_rejected(self):
        p, m, l = self.movement(10, 100)
        self.env.flush_all()
        self.cr.execute("UPDATE stock_warehouse SET reception_steps='two_steps' WHERE id=%s", [self.warehouse.id])
        self.env.invalidate_all()
        with self.assertRaisesRegex(ValidationError, 'Multi-step'):
            p.button_validate()
        self.assertEqual(self.pieces(), 0)
        self.assertFalse(self.balance())

    def test_final_review_manual_and_transparent_push_rules_rejected(self):
        for auto in ('manual', 'transparent'):
            with self.cr.savepoint() as scope:
                p, m, l = self.movement(10, 100)
                target = self.env['stock.location'].create({'name': 'CW push target', 'usage': 'internal',
                    'company_id': self.company.id, 'location_id': self.location.id})
                route = self.env['stock.route'].create({'name': 'CW unsupported push', 'company_id': self.company.id})
                self.env['stock.rule'].create({'name': 'CW push rule', 'route_id': route.id,
                    'action': 'push', 'auto': auto, 'company_id': self.company.id,
                    'location_src_id': self.location.id, 'location_dest_id': target.id,
                    'picking_type_id': self.warehouse.int_type_id.id})
                m.route_ids = [Command.link(route.id)]
                with self.assertRaisesRegex(ValidationError, 'push rules'):
                    p.button_validate()
                self.assertEqual(self.pieces(), 0)
                self.assertFalse(self.balance())
                self.assertFalse(l.cw_ledger_id)
                scope.rollback()
