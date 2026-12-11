"""Phase 3 acceptance through real Odoo stock transactions."""
import logging
import time
import hashlib
import json
from unittest.mock import patch

from lxml import etree
from odoo import Command
from odoo.exceptions import AccessError, ValidationError, UserError
from odoo.tests import tagged

from .common import CatchWeightCase

_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install', 'gt_cw_phase3')
class TestAdvancedStock(CatchWeightCase):
    def setUp(self):
        super().setUp()
        self.supplier = self.env.ref('stock.stock_location_suppliers')
        self.customer = self.env.ref('stock.stock_location_customers')
        self.target = self.env['stock.location'].create({'name': 'CW Warehouse B', 'usage': 'internal',
            'company_id': self.company.id, 'location_id': self.warehouse.view_location_id.id})
        for product in self.product | self.lot_product | self.serial_product:
            config = self.configs.create(self.config_values(product_id=product.id, tolerance_enabled=True,
                minimum_weight_per_piece=9, maximum_weight_per_piece=11))
            self.env.flush_all()
            self.cr.execute("UPDATE gt_cw_config SET state='active' WHERE id=%s", [config.id])
        self.env.invalidate_all()

    def operation(self, qty, weight=None, source=None, dest=None, product=None, lot=None,
                  package=None, result_package=None, demand=None, original=None, allocation=None,
                  lot_name=None, scrap=False, picking=None):
        source, dest, product = source or self.supplier, dest or self.location, product or self.product
        kind = (self.warehouse.int_type_id if source.usage == dest.usage == 'internal' else
                self.warehouse.in_type_id if dest.usage == 'internal' else self.warehouse.out_type_id)
        picking = picking or (self.env['stock.picking'] if scrap else self.env['stock.picking'].create({
            'company_id': self.company.id, 'picking_type_id': kind.id,
            'location_id': source.id, 'location_dest_id': dest.id}))
        move = self.env['stock.move'].create({'product_id': product.id, 'company_id': self.company.id,
            'uom_id': self.unit.id, 'product_uom_qty': demand if demand is not None else qty,
            'location_id': source.id, 'location_dest_id': dest.id, 'picking_id': picking.id,
            'origin_returned_move_id': original.id if original else False, 'is_scrap': scrap})
        move._action_confirm(merge=False)
        move.move_line_ids.unlink()
        line = self.env['stock.move.line'].create({'move_id': move.id, 'picking_id': picking.id,
            'product_id': product.id, 'uom_id': self.unit.id, 'quantity': qty, 'picked': True,
            'location_id': source.id, 'location_dest_id': dest.id,
            'lot_id': lot.id if lot else False, 'lot_name': lot_name,
            'package_id': package.id if package else False,
            'result_package_id': result_package.id if result_package else False,
            'cw_original_ledger_id': allocation.id if allocation else False})
        move.picked = True
        if weight is not None:
            line.with_user(self.operator).write({'cw_actual_weight': weight})
        return picking, move, line

    def complete(self, *args, **kwargs):
        p, m, l = self.operation(*args, **kwargs)
        m._action_done()
        self.assertEqual(m.state, 'done')
        self.assertTrue(l.cw_ledger_id)
        return p, m, l

    def stock(self, location, product=None, lot=None, package=None):
        domain = [('company_id', '=', self.company.id), ('product_id', '=', (product or self.product).id),
            ('location_id', '=', location.id), ('lot_id', '=', lot.id if lot else False),
            ('package_id', '=', package.id if package else False)]
        pieces = sum(self.env['stock.quant'].search(domain + [('owner_id', '=', False)]).mapped('quantity'))
        balance = self.env['gt.cw.balance'].search(domain)
        self.assertLessEqual(len(balance), 1)
        return pieces, balance.weight_kg

    def assert_stock(self, location, qty, kg, **kwargs):
        actual_qty, actual_kg = self.stock(location, **kwargs)
        self.assertEqual(actual_qty, qty)
        self.assert_weight(actual_kg, kg)

    def lot(self, name, product=None):
        return self.env['stock.lot'].create({'name': name, 'product_id': (product or self.lot_product).id,
            'company_id': self.company.id})

    def test_p3_integrated_scenario(self):
        receipt, receipt_move, unused = self.complete(100, 986.5)
        self.complete(40, 395.2, source=self.location, dest=self.target)
        delivery, delivery_move, delivery_line = self.complete(20, 197.3, source=self.target, dest=self.customer)
        self.complete(5, 49.2, source=self.customer, dest=self.target, original=delivery_move)
        scrap_dest = self.company.scrap_location_id
        p, m, l = self.operation(3, 29.4, source=self.location, dest=scrap_dest, scrap=True)
        m.action_scrap()
        self.assertEqual(l.cw_ledger_id.scrap_move_id, m)
        self.complete(10, 98.6, source=self.location, dest=self.supplier, original=receipt_move)
        self.assert_stock(self.location, 47, 463.3)
        self.assert_stock(self.target, 25, 247.1)
        events = self.env['gt.cw.ledger'].search([('product_id', '=', self.product.id)])
        self.assertEqual(len(events), 6)
        self.assertEqual(set(events.mapped('transaction_type')),
            {'receipt', 'internal', 'delivery', 'customer_return', 'scrap', 'vendor_return'})
        self.assertEqual(len(set(events.mapped('event_key'))), 6)
        self.assertEqual(events.filtered(lambda e: e.transaction_type == 'customer_return').original_ledger_id,
                         delivery_line.cw_ledger_id)
        self.assert_weight(sum(self.env['gt.cw.balance'].search([('product_id', '=', self.product.id)]).mapped('weight_kg')), 710.4)
        _logger.info('P3 ACTUAL: Warehouse A 47 PCS / 463.30 KG; B 25 PCS / 247.10 KG; total 72 PCS / 710.40 KG')

    def test_p3_t01_t08_internal_routes_atomicity(self):
        self.complete(100, 986.5)
        p, m, l = self.operation(40, 395.2, source=self.location, dest=self.target)
        original = type(self.env['gt.cw.engine'])._create_ledger
        with patch.object(type(self.env['gt.cw.engine']), '_create_ledger', side_effect=ValidationError('rollback')):
            with self.assertRaises(ValidationError):
                m._action_done()
        self.assert_stock(self.location, 100, 986.5)
        self.assert_stock(self.target, 0, 0)
        m._action_done()
        self.assert_stock(self.location, 60, 591.3)
        self.assert_stock(self.target, 40, 395.2)
        event = l.cw_ledger_id
        self.assert_weight(event.source_weight_after_kg, 591.3)
        self.assert_weight(event.destination_weight_after_kg, 395.2)
        m._action_done()
        self.assertEqual(self.env['gt.cw.ledger'].search_count([('move_line_id', '=', l.id)]), 1)
        p2, m2, l2 = self.operation(40, 400, source=self.target, dest=self.location)
        with self.assertRaises(ValidationError):
            m2._action_done()
        m2._action_cancel()
        transit = self.env['stock.location'].create({'name': 'Unsupported transit', 'usage': 'transit', 'company_id': self.company.id})
        p, m, l = self.operation(1, 10, source=self.location, dest=transit)
        with self.assertRaises(ValidationError):
            m._action_done()

    def test_p3_lot_and_package_end_to_end(self):
        for packaged in (False, True):
            with self.cr.savepoint() as scope:
                product = self.product if packaged else self.lot_product
                lot = None if packaged else self.lot('E2E-LOT')
                a = self.env['stock.package'].create({'name': 'E2E-A'}) if packaged else None
                b = self.env['stock.package'].create({'name': 'E2E-B'}) if packaged else None
                identity = {'product': product, 'lot': lot}
                p, receipt, l = self.complete(100, 986.5, result_package=a, **identity)
                self.complete(40, 395.2, source=self.location, dest=self.target, package=a, result_package=b, **identity)
                p, delivery, l = self.complete(20, 197.3, source=self.target, dest=self.customer, package=b, **identity)
                self.complete(5, 49.2, source=self.customer, dest=self.target, original=delivery, result_package=b, **identity)
                p, scrap, l = self.operation(3, 29.4, source=self.location, dest=self.company.scrap_location_id,
                    package=a, scrap=True, **identity)
                scrap.action_scrap()
                self.assertEqual(scrap.state, 'done')
                self.complete(10, 98.6, source=self.location, dest=self.supplier, original=receipt, package=a, **identity)
                self.assert_stock(self.location, 47, 463.3, package=a, **identity)
                self.assert_stock(self.target, 25, 247.1, package=b, **identity)
                _logger.info('P3 %s E2E ACTUAL: A 47 PCS / 463.30 KG; B 25 PCS / 247.10 KG', 'PACKAGE' if packaged else 'LOT')
                scope.rollback()

    def test_p3_t06_t07_chained_warehouse_legs(self):
        warehouse_b = self.env['stock.warehouse'].create({'name': 'CW second warehouse', 'code': 'CWX', 'company_id': self.company.id})
        self.complete(10, 99)
        p1, m1, l1 = self.operation(10, 99, source=self.location, dest=self.target)
        p2, m2, l2 = self.operation(10, source=self.target, dest=warehouse_b.lot_stock_id)
        m1.move_dest_ids = [Command.link(m2.id)]
        m1._action_done()
        self.assertFalse(l2.cw_measured_at)
        self.assertFalse(l2.cw_ledger_id)
        with self.assertRaises(ValidationError):
            m2._action_done()
        l2.write({'cw_actual_weight': 99})
        m2._action_done()
        self.assert_stock(warehouse_b.lot_stock_id, 10, 99)
        self.assert_stock(self.target, 0, 0)

    def test_p3_verified_standard_warehouse_routes(self):
        self.warehouse.write({'reception_steps': 'two_steps', 'delivery_steps': 'pick_pack_ship'})
        p, receipt, line = self.complete(10, 99, dest=self.warehouse.wh_input_stock_loc_id)
        next_move = receipt.move_dest_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        self.assertEqual(len(next_move), 1)
        self.assertEqual(next_move.location_id, self.warehouse.wh_input_stock_loc_id)
        self.assertEqual(next_move.location_dest_id, self.location)
        self.assertFalse(next_move.move_line_ids.cw_measured_at)
        next_move.quantity = 10
        next_move.picked = True
        with self.assertRaises(ValidationError):
            next_move._action_done()
        next_move.move_line_ids.write({'cw_actual_weight': 99})
        next_move._action_done()
        self.assert_stock(self.location, 10, 99)
        p, packing, line = self.complete(10, 99, source=self.location, dest=self.warehouse.wh_pack_stock_loc_id)
        output = packing.move_dest_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        self.assertEqual(len(output), 1)
        self.assertEqual(output.location_dest_id, self.warehouse.wh_output_stock_loc_id)
        self.assertFalse(output.move_line_ids.cw_measured_at)
        output.quantity = 10
        output.picked = True
        output.move_line_ids.write({'cw_actual_weight': 99})
        output._action_done()
        self.assert_stock(self.warehouse.wh_output_stock_loc_id, 10, 99)
        dispatch = output.move_dest_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        self.assertEqual(len(dispatch), 1)
        self.assertFalse(dispatch.move_line_ids.cw_measured_at)
        dispatch.quantity = 10
        dispatch.picked = True
        dispatch.move_line_ids.write({'cw_actual_weight': 99})
        dispatch._action_done()
        self.assert_stock(self.warehouse.wh_output_stock_loc_id, 0, 0)

    def test_p3_t09_t13_lot_identity_and_creation(self):
        a, b = self.lot('LOT-A'), self.lot('LOT-B')
        self.complete(50, 492.3, product=self.lot_product, lot=a)
        self.complete(50, 494.2, product=self.lot_product, lot=b)
        self.complete(20, 196.1, source=self.location, dest=self.customer, product=self.lot_product, lot=a)
        self.assert_stock(self.location, 30, 296.2, product=self.lot_product, lot=a)
        self.assert_stock(self.location, 50, 494.2, product=self.lot_product, lot=b)
        self.complete(10, 98, source=self.location, dest=self.target, product=self.lot_product, lot=a)
        self.assert_stock(self.target, 10, 98, product=self.lot_product, lot=a)
        p, m, l = self.operation(20, 199, source=self.location, dest=self.customer, product=self.lot_product, lot=a)
        with self.assertRaises(ValidationError):
            m._action_done()
        m._action_cancel()
        self.assert_stock(self.location, 50, 494.2, product=self.lot_product, lot=b)
        p, m, l = self.operation(21, 199, source=self.location, dest=self.customer, product=self.lot_product, lot=a)
        with self.assertRaises(ValidationError):
            m._action_done()

        m._action_cancel()
        p, m, l = self.complete(2, 20, product=self.lot_product, lot_name='STANDARD-CREATED')
        self.assertEqual(l.lot_id.name, 'STANDARD-CREATED')
        self.assertEqual(l.cw_measured_by_id, self.operator)
        self.assertEqual(l.cw_ledger_id.lot_id, l.lot_id)
        with self.assertRaises((ValidationError, UserError)):
            p, m, l = self.operation(1, 10, product=self.product, lot=a)
            m._action_done()


    def test_p3_stock_to_output_cancelled_future(self):
        self.warehouse.write({'delivery_steps': 'pick_ship'})
        self.complete(10, 99)
        p, move, line = self.complete(10, 99, source=self.location, dest=self.warehouse.wh_output_stock_loc_id)
        future = move.move_dest_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        self.assertEqual(len(future), 1)
        self.assertFalse(future.move_line_ids.cw_measured_at)
        future._action_cancel()
        self.assert_stock(self.warehouse.wh_output_stock_loc_id, 10, 99)
        self.assertFalse(future.move_line_ids.cw_ledger_id)
        self.assertEqual(self.env['gt.cw.ledger'].search_count([('product_id', '=', self.product.id)]), 2)

    def test_p3_t14_t18_serials(self):
        a = self.lot('SERIAL-1', self.serial_product)
        b = self.lot('SERIAL-2', self.serial_product)
        self.complete(1, 9.8, product=self.serial_product, lot=a)
        p, receipt_b, line_b = self.complete(1, 10.2, product=self.serial_product, lot=b)
        p, m, l = self.operation(1, 9.8, product=self.serial_product, lot=a)
        with self.assertRaises((ValidationError, UserError)):
            m._action_done()
        m._action_cancel()
        p, m, l = self.operation(1, 9.7, source=self.location, dest=self.target, product=self.serial_product, lot=a)
        with self.assertRaises(ValidationError):
            m._action_done()
        l.write({'cw_actual_weight': 9.8})
        m._action_done()
        self.assert_stock(self.target, 1, 9.8, product=self.serial_product, lot=a)
        self.assert_stock(self.location, 1, 10.2, product=self.serial_product, lot=b)
        p, delivery_a, line_a = self.complete(1, 9.8, source=self.target, dest=self.customer, product=self.serial_product, lot=a)
        self.complete(1, 9.8, source=self.customer, original=delivery_a, product=self.serial_product, lot=a)
        self.complete(1, 10.2, source=self.location, dest=self.supplier, original=receipt_b, product=self.serial_product, lot=b)
        self.assert_stock(self.location, 1, 9.8, product=self.serial_product, lot=a)
        self.assert_stock(self.location, 0, 0, product=self.serial_product, lot=b)
        p, m, l = self.operation(2, 20, product=self.serial_product, lot_name='SERIAL-GROUP')
        with self.assertRaises((ValidationError, UserError)):
            m._action_done()

    def test_p3_t19_t24_packages_and_lot_lifecycle(self):
        package = self.env['stock.package'].create({'name': 'PALLET-1'})
        other = self.env['stock.package'].create({'name': 'PALLET-2'})
        lot = self.lot('PACKAGE-LOT')
        second_lot = self.lot('PACKAGE-LOT-2')
        self.complete(40, 395.2, result_package=package)
        self.complete(60, 591.3, result_package=other)
        self.complete(2, 19, product=self.lot_product, lot=lot, result_package=package)
        self.complete(3, 30, product=self.lot_product, lot=second_lot, result_package=package)
        # Include ordinary stock in the same physical pallet.
        p, m, l = self.operation(5, product=self.normal_product, result_package=package)
        m._action_done()
        p, m, l = self.operation(40, 395.2, source=self.location, dest=self.target, package=package, result_package=package)
        for product, qty, kg, identity_lot in ((self.lot_product, 2, 19, lot), (self.lot_product, 3, 30, second_lot), (self.normal_product, 5, None, None)):
            unused, extra, line = self.operation(qty, kg, source=self.location, dest=self.target, product=product,
                lot=identity_lot, package=package, result_package=package)
            extra.picking_id = p
            line.picking_id = p
            if kg:
                line.write({'cw_actual_weight': kg})
        p._action_done()
        self.assert_stock(self.target, 40, 395.2, package=package)
        self.assert_stock(self.target, 2, 19, product=self.lot_product, lot=lot, package=package)
        self.assert_stock(self.target, 3, 30, product=self.lot_product, lot=second_lot, package=package)
        self.assert_stock(self.location, 60, 591.3, package=other)
        self.complete(10, 98, source=self.target, dest=self.customer, package=package)
        self.assert_stock(self.target, 30, 297.2, package=package)
        with self.assertRaises(ValidationError):
            package.write({'location_id': self.location.id})
        with self.assertRaises(ValidationError):
            package.unpack()

    def test_p3_t25_t32_backorders_and_copy(self):
        p, m, l = self.operation(40, 397.2, demand=100)
        action = p.button_validate()
        self.assertEqual(action['res_model'], 'stock.backorder.confirmation')
        wizard = self.env[action['res_model']].with_context(action['context']).create({})
        wizard.process()
        self.assert_stock(self.location, 40, 397.2)
        backorder = p.backorder_ids
        self.assertEqual(len(backorder), 1)
        self.assertFalse(backorder.move_line_ids.cw_measured_at)
        backorder.move_ids.quantity = 60
        backorder.move_ids.picked = True
        backorder.move_line_ids.write({'cw_actual_weight': 589.3})
        backorder.button_validate()
        self.assert_stock(self.location, 100, 986.5)
        clone = p.copy()
        self.assertFalse(clone.move_line_ids.cw_measured_at)
        self.assertFalse(clone.move_line_ids.cw_ledger_id)
        p, m, l = self.operation(30, 294.7, demand=100, source=self.location, dest=self.customer)
        action = p.button_validate()
        self.env[action['res_model']].with_context(action['context']).create({}).process()
        self.assert_stock(self.location, 70, 691.8)
        bo = p.backorder_ids
        self.assertFalse(bo.move_line_ids.cw_measured_at)
        bo.move_ids.quantity = 70
        bo.move_ids.picked = True
        bo.move_line_ids.write({'cw_actual_weight': 691.8})
        bo.button_validate()
        self.assert_stock(self.location, 0, 0)
        p, m, l = self.operation(5, 50, demand=10)
        action = p.button_validate()
        self.env[action['res_model']].with_context(action['context']).create({}).process_cancel_backorder()
        self.assertFalse(p.backorder_ids)
        self.assert_stock(self.location, 5, 50)
        p, m, l = self.operation(2, 20)
        l.quantity = 1
        self.assertFalse(l.cw_measured_at)
        self.assertFalse(l.copy().cw_measured_at)

    def test_p3_t33_t44_strict_returns(self):
        receipt, receipt_move, receipt_line = self.complete(100, 986.5)
        delivery, delivery_move, delivery_line = self.complete(30, 294.7, source=self.location, dest=self.customer)
        # Generate the actual standard return picking; it must remain unmeasured.
        returned = self.env['stock.picking'].browse(delivery.action_return()['res_id'])
        self.assertEqual(returned.return_id, delivery)
        self.assertFalse(returned.move_line_ids.cw_measured_at)
        returned.action_cancel()
        self.complete(10, 98.2, source=self.customer, original=delivery_move)
        self.assert_weight(delivery_line.cw_ledger_id.weight_kg, 294.7)
        for qty, kg in ((21, 190), (20, 200), (20, 196.4)):
            p, m, l = self.operation(qty, kg, source=self.customer, original=delivery_move)
            with self.assertRaises(ValidationError):
                m._action_done()
            m._action_cancel()
        p, m, l = self.complete(20, 196.5, source=self.customer, original=delivery_move)
        self.assert_weight(l.cw_ledger_id.cumulative_returned_weight_kg, 294.7)
        self.assertEqual(l.cw_ledger_id.cumulative_returned_pieces, 30)
        m._action_done()
        p2, m2, l2 = self.operation(1, 10, source=self.location, dest=self.customer, original=m)
        with self.assertRaises(ValidationError):
            m2._action_done()
        m2._action_cancel()
        self.complete(20, 197.3, source=self.location, dest=self.supplier, original=receipt_move)
        self.assert_stock(self.location, 80, 789.2)
        p, m, l = self.operation(1, 10, source=self.customer)
        with self.assertRaises(ValidationError):
            m._action_done()

    def test_p3_t38_t40_return_allocation(self):
        p, m, l = self.complete(10, 100)
        p, delivery, line = self.operation(5, 50, source=self.location, dest=self.customer, demand=10)
        second = self.env['stock.move.line'].create({'move_id': delivery.id, 'picking_id': p.id,
            'product_id': self.product.id, 'uom_id': self.unit.id, 'quantity': 5, 'picked': True,
            'location_id': self.location.id, 'location_dest_id': self.customer.id})
        second.write({'cw_actual_weight': 50})
        delivery._action_done()
        p, m, l = self.operation(2, 20, source=self.customer, original=delivery)
        with self.assertRaisesRegex(ValidationError, 'ambiguous'):
            m._action_done()

        l.write({'cw_original_ledger_id': line.cw_ledger_id.id, 'cw_actual_weight': 20})
        m._action_done()
        self.assertEqual(l.cw_ledger_id.original_ledger_id, line.cw_ledger_id)
        p, m, l = self.operation(1, 10, source=self.customer, original=delivery,
            allocation=self.env['gt.cw.ledger'].search([('transaction_type', '=', 'receipt'), ('product_id', '=', self.product.id)], limit=1))
        with self.assertRaises(ValidationError):
            m._action_done()


    def test_p3_return_cancellation_wrong_lot_and_cross_company(self):
        lot = self.lot('RETURN-LOT')
        wrong = self.lot('WRONG-RETURN-LOT')
        p, receipt, l = self.complete(10, 100, product=self.lot_product, lot=lot)
        p, delivery, l = self.complete(10, 100, source=self.location, dest=self.customer,
            product=self.lot_product, lot=lot)
        p, m, l = self.operation(1, 10, source=self.customer, original=delivery,
            product=self.lot_product, lot=wrong)
        with self.assertRaises(ValidationError):
            m._action_done()
        m._action_cancel()
        count = self.env['gt.cw.ledger'].search_count([('product_id', '=', self.lot_product.id)])
        p, m, l = self.operation(1, 10, source=self.customer, original=delivery,
            product=self.lot_product, lot=lot)
        m._action_cancel()
        self.assertEqual(self.env['gt.cw.ledger'].search_count([('product_id', '=', self.lot_product.id)]), count)
        with self.assertRaises((AccessError, ValidationError, UserError)):
            self.env['stock.move'].with_user(self.operator).with_context(allowed_company_ids=[self.other_company.id]).create({
                'product_id': self.lot_product.id, 'company_id': self.other_company.id,
                'uom_id': self.unit.id, 'product_uom_qty': 1, 'origin_returned_move_id': delivery.id,
                'location_id': self.customer.id, 'location_dest_id': self.other_location.id})

    def test_p3_incomplete_package_fails_atomically(self):
        package = self.env['stock.package'].create({'name': 'COMPLETE-PACKAGE'})
        self.complete(10, 100, result_package=package)
        p, m, l = self.operation(5, 50, source=self.location, dest=self.target,
            package=package, result_package=package)
        with self.assertRaises((ValidationError, UserError)):
            m._action_done()
        self.assert_stock(self.location, 10, 100, package=package)
        m._action_cancel()
        p, m, l = self.operation(10, 100, source=self.location, dest=self.customer, package=package)
        m._action_done()
        self.assert_stock(self.location, 0, 0, package=package)
    def test_p3_t45_t51_scrap_atomicity_and_identity(self):
        package = self.env['stock.package'].create({'name': 'SCRAP-PACKAGE'})
        lot = self.lot('SCRAP-LOT')
        self.complete(10, 99, product=self.lot_product, lot=lot, result_package=package)
        p, m, l = self.operation(3, source=self.location, dest=self.company.scrap_location_id,
            product=self.lot_product, lot=lot, package=package, scrap=True)
        with self.assertRaises(ValidationError):
            m._action_scrap()
        l.write({'cw_actual_weight': 100})
        with self.assertRaises(ValidationError):
            m._action_scrap()
        l.write({'cw_actual_weight': 29.4})
        with patch.object(type(self.env['gt.cw.engine']), '_create_ledger', side_effect=ValidationError('rollback')):
            with self.assertRaises(ValidationError):
                m._action_scrap()
        self.assert_stock(self.location, 10, 99, product=self.lot_product, lot=lot, package=package)
        m.action_scrap()
        self.assertEqual(m.state, 'done')
        m._action_done()
        self.assert_stock(self.location, 7, 69.6, product=self.lot_product, lot=lot, package=package)
        self.assertEqual(self.env['gt.cw.ledger'].search_count([('scrap_move_id', '=', m.id)]), 1)
        with self.assertRaises(ValidationError):
            m._action_cancel()

    def test_p3_t58_t62_security_and_dimensions(self):
        p, m, l = self.complete(10, 100)
        for values in ({'cw_actual_weight': 99}, {'location_dest_id': self.target.id}, {'cw_ledger_id': False}):
            with self.assertRaises((AccessError, ValidationError)):
                l.with_user(self.manager).write(values)
        with self.assertRaises((AccessError, ValidationError)):
            m.write({'origin_returned_move_id': m.id})
        with self.assertRaises((AccessError, ValidationError)):
            p.unlink()
        with self.assertRaises(ValidationError):
            self.location.write({'usage': 'transit'})
        p, m, l = self.operation(1, 10)
        with self.assertRaises(AccessError):
            m.with_user(self.outsider)._action_done()
        other_lot = self.env['stock.lot'].with_company(self.other_company).create({
            'name': 'FOREIGN', 'company_id': self.other_company.id, 'product_id': self.lot_product.id})
        with self.assertRaises((AccessError, ValidationError, UserError)):
            p, m, l = self.operation(1, 10, product=self.lot_product, lot=other_lot)
            m._action_done()

    def test_p3_t63_t69_normal_stock_and_views(self):
        p, m, l = self.operation(10, product=self.normal_product)
        m._action_done()
        p2, m2, l2 = self.operation(2, source=self.location, dest=self.target, product=self.normal_product)
        m2._action_done()
        p3, m3, l3 = self.operation(1, source=self.location, dest=self.supplier, product=self.normal_product, original=m)
        m3._action_done()
        p4, m4, l4 = self.operation(1, source=self.location, dest=self.company.scrap_location_id, product=self.normal_product, scrap=True)
        m4.action_scrap()
        self.assertFalse((l | l2 | l3 | l4).cw_ledger_id)
        for user in (self.operator, self.supervisor, self.manager, self.auditor):
            for xmlid, kind in (('stock.view_move_line_form', 'form'), ('stock.view_stock_move_line_operation_tree', 'list')):
                arch = etree.fromstring(self.env['stock.move.line'].with_user(user).get_view(
                    self.env.ref(xmlid).id, kind)['arch'])
                self.assertTrue(arch.xpath("//field[@name='cw_actual_weight_kg']"))
                self.assertTrue(arch.xpath("//field[@name='cw_original_ledger_id']"))
            scrap = etree.fromstring(self.env['stock.move'].with_user(user).get_view(
                self.env.ref('stock.view_scrap_move_form').id, 'form')['arch'])
            self.assertTrue(scrap.xpath("//field[@name='cw_actual_weight_kg']"))

    def test_p3_foreign_package_and_public_posting_access(self):
        foreign_package = self.env['stock.package'].create({'name': 'FOREIGN-PACKAGE'})
        foreign_picking = self.env['stock.picking'].with_company(self.other_company).create({
            'company_id': self.other_company.id, 'picking_type_id': self.other_warehouse.in_type_id.id,
            'location_id': self.supplier.id, 'location_dest_id': self.other_location.id})
        foreign_move = self.env['stock.move'].with_company(self.other_company).create({
            'picking_id': foreign_picking.id, 'product_id': self.normal_product.id, 'company_id': self.other_company.id,
            'uom_id': self.unit.id, 'product_uom_qty': 1, 'location_id': self.supplier.id,
            'location_dest_id': self.other_location.id})
        foreign_move._action_confirm()
        foreign_move.quantity = 1
        foreign_move.picked = True
        foreign_move.move_line_ids.result_package_id = foreign_package
        foreign_move._action_done()
        with self.assertRaises((AccessError, ValidationError, UserError)):
            p, m, l = self.operation(1, 10, result_package=foreign_package)
            p.with_user(self.operator).button_validate()
        stock_user = self.make_user('stock_only_p3', 'stock.group_stock_user', [self.company])
        p, m, l = self.operation(1, 10)
        with self.assertRaises(AccessError):
            p.with_user(stock_user).button_validate()
        self.assertFalse(l.cw_ledger_id)
        self.assert_stock(self.location, 0, 0)

    def test_p3_phase2_historical_event_compatibility(self):
        p, m, line = self.complete(10, 100)
        # Reconstruct the documented Phase 2 event format independently. SQL
        # represents an existing historical row, never a production bypass.
        dimensions = ('company_id', 'location_dest_id', 'location_id', 'lot_id', 'lot_name',
            'move_id', 'owner_id', 'package_id', 'picking_id', 'product_id', 'quantity',
            'result_package_id', 'uom_id')
        data = {name: line[name].id if line._fields[name].type == 'many2one' else line[name]
                for name in dimensions}
        data.update(executed_product_quantity=str(line.quantity_product_uom),
            weight='100.000000000', original=str(line.cw_actual_weight), unit=line.cw_weight_uom_id.id,
            measured_by=line.cw_measured_by_id.id, measured_at=str(line.cw_measured_at), note='')
        legacy_hash = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        self.env.flush_all()
        self.cr.execute('UPDATE gt_cw_ledger SET event_fingerprint=%s WHERE id=%s', [legacy_hash, line.cw_ledger_id.id])
        self.env.invalidate_all()
        m._action_done()
        self.assertEqual(line.cw_ledger_id.event_fingerprint, legacy_hash)
        self.assert_stock(self.location, 10, 100)
        self.assertEqual(self.env['gt.cw.ledger'].search_count([('move_line_id', '=', line.id)]), 1)

    def test_p3_original_return_partner_is_immutable(self):
        vendor = self.env['res.partner'].create({'name': 'Original CW Vendor'})
        unrelated = self.env['res.partner'].create({'name': 'Unrelated CW Vendor'})
        p, receipt, line = self.operation(10, 100)
        p.partner_id = vendor
        line.write({'cw_actual_weight': 100})
        receipt._action_done()
        with self.assertRaises(ValidationError):
            p.partner_id = unrelated
        returned, move, measured = self.operation(1, 10, source=self.location, dest=self.supplier, original=receipt)
        returned.partner_id = unrelated
        measured.write({'cw_actual_weight': 10})
        with self.assertRaisesRegex(ValidationError, 'customer/vendor'):
            move._action_done()
        returned.partner_id = vendor
        measured.write({'cw_actual_weight': 10})
        move._action_done()
        self.assert_stock(self.location, 9, 90)

    def test_audit_package_nesting_cannot_enter_cw_container(self):
        container = self.env['stock.package'].create({'name': 'AUDIT-CW-CONTAINER'})
        child = self.env['stock.package'].create({'name': 'AUDIT-ORDINARY-CHILD'})
        self.complete(10, 100, result_package=container)
        for field in ('parent_package_id', 'package_dest_id'):
            with self.assertRaises(ValidationError):
                child.write({field: container.id})
            self.assertFalse(child[field])
            with self.assertRaises(ValidationError):
                self.env['stock.package'].create({'name': 'AUDIT-FORBIDDEN-CREATE', field: container.id})
            with self.assertRaises(ValidationError):
                self.env['stock.package'].with_context(**{'default_' + field: container.id}).create({
                    'name': 'AUDIT-FORBIDDEN-DEFAULT'})
        self.assert_stock(self.location, 10, 100, package=container)
        # Nesting unrelated ordinary packages remains standard behavior.
        ordinary = self.env['stock.package'].create({'name': 'AUDIT-ORDINARY-CONTAINER'})
        child.parent_package_id = ordinary
        self.assertEqual(child.parent_package_id, ordinary)

    def test_audit_standard_customer_and_vendor_return_backorders(self):
        for vendor in (False, True):
            with self.cr.savepoint() as scope:
                receipt, receipt_move, receipt_line = self.complete(100, 986.5)
                if vendor:
                    original, original_move, original_line = receipt, receipt_move, receipt_line
                    first_qty, first_kg, remaining_qty, remaining_kg = 20, 197.3, 80, 789.2
                else:
                    original, original_move, original_line = self.complete(30, 294.7,
                        source=self.location, dest=self.customer)
                    first_qty, first_kg, remaining_qty, remaining_kg = 10, 98.2, 20, 196.5
                returned = self.env['stock.picking'].browse(original.action_return()['res_id'])
                returned.action_return_all()
                move = returned.move_ids
                move._action_confirm()
                move.quantity = first_qty
                move.picked = True
                move.move_line_ids.with_user(self.operator).write({'cw_actual_weight': first_kg})
                action = returned.button_validate()
                self.assertEqual(action['res_model'], 'stock.backorder.confirmation')
                self.env[action['res_model']].with_context(action['context']).create({}).process()
                backorder = returned.backorder_ids
                self.assertEqual(len(backorder), 1)
                self.assertEqual(backorder.move_ids.origin_returned_move_id, original_move)
                self.assertFalse(backorder.move_line_ids.cw_measured_at)
                self.assertFalse(backorder.move_line_ids.cw_ledger_id)
                backorder.move_ids.quantity = remaining_qty
                backorder.move_ids.picked = True
                backorder.move_line_ids.with_user(self.operator).write({'cw_actual_weight': remaining_kg})
                backorder.button_validate()
                self.assertEqual(backorder.state, 'done')
                self.assert_stock(self.location, 0 if vendor else 100, 0 if vendor else 986.5)
                events = self.env['gt.cw.ledger'].search([('original_ledger_id', '=', original_line.cw_ledger_id.id)])
                self.assertEqual(len(events), 2)
                self.assertEqual(sum(events.mapped('piece_quantity')), first_qty + remaining_qty)
                self.assert_weight(sum(events.mapped('weight_kg')), first_kg + remaining_kg)
                scope.rollback()

    def test_p3_transfer_performance_multiple_products_lots_packages(self):
        picking = self.env['stock.picking']
        for i in range(4):
            package = self.env['stock.package'].create({'name': 'PERF-PALLET-%s' % i})
            lot = self.lot('PERF-LOT-%s' % i)
            for product, identity_lot in ((self.product, None), (self.lot_product, lot)):
                self.complete(1, 10, product=product, lot=identity_lot, result_package=package)
                p, m, l = self.operation(1, 10, source=self.location, dest=self.target,
                    product=product, lot=identity_lot, package=package, result_package=package)
                if not picking:
                    picking = p
                else:
                    m.picking_id = picking
                    l.picking_id = picking
                    l.write({'cw_actual_weight': 10})
        started = time.perf_counter()
        picking._action_done()
        elapsed = time.perf_counter() - started
        events = picking.move_line_ids.cw_ledger_id
        self.assertEqual(len(events), 8)
        self.assertEqual(len(events.product_id), 2)
        self.assertEqual(len(events.package_id), 4)
        self.assertEqual(len(events.lot_id), 4)
        self.assertTrue(all(e.transaction_type == 'internal' for e in events))
        self.assert_weight(sum(events.mapped('destination_weight_after_kg')), 80)
        _logger.info('P3 PERFORMANCE: 8 transfer lines, 2 CW products, 4 lots, 4 packages: %.6f seconds', elapsed)

