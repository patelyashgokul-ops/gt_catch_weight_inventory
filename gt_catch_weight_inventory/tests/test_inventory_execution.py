"""Development integration checks. Public activation/posting gates stay closed.

These call private server adapters; they do not certify production activation.
"""
import logging
from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged

from .common import CatchWeightCase
from .test_advanced_stock import TestAdvancedStock

_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install', 'gt_cw_phase4')
class TestInventoryExecution(CatchWeightCase):
    operation = TestAdvancedStock.operation
    complete = TestAdvancedStock.complete
    stock = TestAdvancedStock.stock
    assert_stock = TestAdvancedStock.assert_stock

    def setUp(self):
        super().setUp()
        self.supplier = self.env.ref('stock.stock_location_suppliers')
        self.customer = self.env.ref('stock.stock_location_customers')
        self.target = self.env['stock.location'].create({'name': 'Phase4 B', 'usage': 'internal',
            'company_id': self.company.id, 'location_id': self.warehouse.view_location_id.id})
        self.config = self.configs.create(self.config_values())
        self.config.action_request_pending()

    def activate(self, qty=100, weight=986.5):
        if qty:
            self.env['stock.quant'].create({'product_id': self.product.id, 'location_id': self.location.id, 'quantity': qty})
        opening = self.env['gt.cw.opening'].with_user(self.operator).create({
            'company_id': self.company.id, 'config_id': self.config.id,
            'assigned_user_id': self.manager.id, 'reason': 'Opening independently measured inventory'})
        opening.action_prepare()
        if qty:
            opening.line_ids.write({'measured_actual_weight': weight})
        opening.action_submit()
        opening.with_user(self.manager).action_approve()
        opening.with_user(self.manager)._post_verified()
        self.assertEqual(self.config.state, 'active')
        return opening

    def adjustment(self, qty, kg, kind='weight', reversal=None):
        request = self.env['gt.cw.adjustment'].with_user(self.operator).create({
            'company_id': self.company.id, 'config_id': self.config.id,
            'assigned_user_id': self.manager.id, 'reason': 'Physical recount and independently measured total weight',
            'adjustment_type': kind, 'reversal_of_id': reversal.id if reversal else False})
        request.action_prepare()
        self.assertEqual(len(request.line_ids), 1)
        request.line_ids.write({'counted_piece_quantity': qty, 'measured_actual_weight': kg})
        request.action_submit()
        request.with_user(self.manager).action_approve()
        return request

    def exception(self, line):
        request = self.env['gt.cw.exception'].with_user(self.operator).create({
            'company_id': self.company.id, 'config_id': self.config.id,
            'assigned_user_id': self.manager.id, 'reason': 'Independent review of measured business discrepancy',
            'move_line_id': line.id})
        request.action_submit()
        request.with_user(self.manager).action_approve()
        return request

    def test_private_opening_exact_stock_and_audit(self):
        opening = self.activate()
        self.assert_stock(self.location, 100, 986.5)
        self.assertEqual(opening.state, 'posted')
        event = self.env['gt.cw.activation'].search([('config_id', '=', self.config.id)])
        self.assertEqual(event.opening_id, opening)
        self.assertEqual(event.approved_by_id, self.manager)
        self.assertFalse(self.env['stock.move'].search([('product_id', '=', self.product.id)]))
        self.assertEqual(opening.line_ids.ledger_id.transaction_type, 'opening')
        self.assertEqual(opening.line_ids.ledger_id.signed_piece_delta, 100)
        with self.assertRaises(ValidationError):
            opening.with_user(self.manager)._post_verified()
        with self.assertRaises(AccessError):
            event.with_user(self.manager).write({'user_id': self.operator.id})
        with self.assertRaises(ValidationError):
            self.config.write({'active': False})

    def test_private_zero_activation(self):
        opening = self.activate(0, 0)
        self.assertEqual(opening.state, 'posted')
        self.assertFalse(opening.line_ids)
        self.assert_stock(self.location, 0, 0)
        self.complete(10, 99)
        self.assert_stock(self.location, 10, 99)

    def test_private_lifecycle_exact_totals(self):
        self.activate()
        self.complete(20, 198.5)
        self.complete(30, 294.7, source=self.location, dest=self.customer)
        a = self.adjustment(90, 887)
        a.with_user(self.manager)._post_verified()
        self.assert_stock(self.location, 90, 887)
        a2 = self.adjustment(88, 867.2, 'dual')
        a2.with_user(self.manager)._post_verified()
        self.assert_stock(self.location, 88, 867.2)
        self.complete(20, 197.1, source=self.location, dest=self.target)
        delivery = self.env['stock.move'].search([('product_id', '=', self.product.id), ('location_dest_id', '=', self.customer.id)])
        self.complete(5, 49.2, source=self.customer, dest=self.target, original=delivery)
        self.assert_stock(self.location, 68, 670.1)
        self.assert_stock(self.target, 25, 246.3)
        history = self.env['gt.cw.inventory']._history(self.config)
        self.assert_weight(float(sum(w for p, w in history.values())), 916.4)
        self.assertEqual(sum(p for p, w in history.values()), 93)
        self.assertEqual(a.line_ids.ledger_id.signed_weight_delta_kg, -3.3)
        self.assertEqual(a2.line_ids.ledger_id.signed_piece_delta, -2)
        self.assertTrue(a2.line_ids.stock_move_id.is_inventory)
        _logger.info('P4 PRIVATE INTEGRATION ACTUAL: A 68 PCS / 670.10 KG; B 25 PCS / 246.30 KG; company 93 PCS / 916.40 KG. Public activation remains disabled.')

    def test_private_adjustments_signed_deltas_and_zero(self):
        self.activate(10, 100)
        for qty, kg in ((9, 101), (11, 99), (10, 99), (12, 120), (0, 0)):
            request = self.adjustment(qty, kg, 'dual')
            request.with_user(self.manager)._post_verified()
            self.assert_stock(self.location, qty, kg)
            ledger = request.line_ids.ledger_id
            self.assertEqual(ledger.original_measurement, kg)
            self.assertEqual(ledger.weight_kg, kg)
            request.line_ids.stock_move_id._action_done()
            self.assert_stock(self.location, qty, kg)

    def test_private_weight_only_compensation_and_no_moves(self):
        self.activate(10, 100)
        correction = self.adjustment(10, 95)
        correction.with_user(self.manager)._post_verified()
        self.assertFalse(correction.line_ids.stock_move_id)
        compensation = self.adjustment(10, 100, 'compensating', correction)
        compensation.with_user(self.manager)._post_verified()
        self.assert_stock(self.location, 10, 100)
        self.assertEqual(compensation.line_ids.ledger_id.reversal_of_id, correction.line_ids.ledger_id)
        with self.assertRaises(ValidationError):
            self.adjustment(10, 100, 'compensating', correction).with_user(self.manager)._post_verified()
        self.assertFalse(self.env['stock.move'].search([('product_id', '=', self.product.id)]))

    def test_private_atomic_adjustment_and_opening_rollback(self):
        opening = self.activate()
        request = self.adjustment(98, 965.8, 'dual')
        engine = type(self.env['gt.cw.engine'])
        with patch.object(engine, '_create_ledger', side_effect=ValidationError('Injected late failure')):
            with self.assertRaises(ValidationError):
                request.with_user(self.manager)._post_verified()
        self.assert_stock(self.location, 100, 986.5)
        self.assertEqual(request.state, 'approved')
        self.assertFalse(request.line_ids.stock_move_id)
        self.assertFalse(self.env['stock.move'].search([('product_id', '=', self.product.id)]))
        request.with_user(self.manager)._post_verified()
        self.assert_stock(self.location, 98, 965.8)

    def test_tolerance_exception_single_use_and_changed_measurement(self):
        # Configure before immutable inventory history exists.
        self.config.write({'tolerance_enabled': True, 'minimum_weight_per_piece': 9.5,
            'maximum_weight_per_piece': 10.5, 'tolerance_policy': 'approval'})
        self.activate(0, 0)
        p, m, line = self.operation(20, 215)
        with self.assertRaises(ValidationError):
            m._action_done()
        exception = self.exception(line)
        self.assertEqual(exception.exception_types, 'above_maximum')
        self.assertEqual(exception.minimum_weight_kg, 190)
        self.assertEqual(exception.maximum_weight_kg, 210)
        m._action_done()
        self.assertEqual(exception.state, 'consumed')
        self.assertEqual(line.cw_ledger_id.exception_id, exception)
        self.assertEqual(exception.consumed_ledger_id, line.cw_ledger_id)
        m._action_done()
        self.assert_stock(self.location, 20, 215)
        p2, m2, l2 = self.operation(20, 189)
        exception2 = self.exception(l2)
        l2.with_user(self.operator).write({'cw_actual_weight': 188})
        with self.assertRaises(ValidationError):
            m2._action_done()
        exception2.action_check_snapshot()
        self.assertEqual(exception2.state, 'stale')

    def test_changed_weight_returns_preserve_original_history(self):
        self.activate(10, 100)
        unused, delivery, original = self.complete(10, 100, source=self.location, dest=self.customer)
        p, m, returned = self.operation(10, 97, source=self.customer, dest=self.target, original=delivery)
        approval = self.exception(returned)
        m._action_done()
        self.assert_stock(self.target, 10, 97)
        self.assertEqual(original.cw_ledger_id.weight_kg, 100)
        self.assertEqual(returned.cw_ledger_id.weight_kg, 97)
        self.assertEqual(approval.state, 'consumed')
        p, extra, line = self.operation(1, 10, source=self.customer, original=delivery)
        with self.assertRaises(ValidationError):
            self.exception(line)

    def test_vendor_return_after_weight_correction(self):
        self.activate(0, 0)
        unused, receipt, original = self.complete(10, 100)
        correction = self.adjustment(10, 97)
        correction.with_user(self.manager)._post_verified()
        unused, vendor, returned = self.operation(10, 97, source=self.location, dest=self.supplier, original=receipt)
        approval = self.exception(returned)
        vendor._action_done()
        self.assert_stock(self.location, 0, 0)
        self.assertEqual(original.cw_ledger_id.weight_kg, 100)
        self.assertEqual(returned.cw_ledger_id.weight_kg, 97)
        self.assertEqual(approval.state, 'consumed')

    def test_exception_failure_does_not_consume(self):
        self.config.write({'tolerance_enabled': True, 'minimum_weight_per_piece': 9.5,
            'maximum_weight_per_piece': 10.5, 'tolerance_policy': 'approval'})
        self.activate(0, 0)
        p, m, line = self.operation(20, 215)
        approval = self.exception(line)
        engine = type(self.env['gt.cw.engine'])
        with patch.object(engine, '_verify_quantities', side_effect=ValidationError('Injected after posting')):
            with self.assertRaises(ValidationError):
                m._action_done()
        self.assertEqual(approval.state, 'approved')
        self.assertFalse(approval.consumed_ledger_id)
        self.assert_stock(self.location, 0, 0)
        m._action_done()
        self.assertEqual(approval.state, 'consumed')
