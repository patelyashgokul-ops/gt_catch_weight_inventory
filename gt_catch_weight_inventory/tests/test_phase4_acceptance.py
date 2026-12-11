"""Remaining Phase 4 adversarial and public-workflow acceptance checks."""
import hashlib

from psycopg2 import IntegrityError
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged

from .test_inventory_execution import TestInventoryExecution


@tagged('post_install', '-at_install', 'gt_cw_phase4', 'gt_cw_phase4_acceptance')
class TestPhase4Acceptance(TestInventoryExecution):
    def test_p4_context_default_quant_quantity_is_revision_fenced(self):
        revisions = self.env['gt.cw.stock.revision']
        before = revisions._version(self.company, self.product)
        quant = self.env['stock.quant'].with_context(default_product_id=self.product.id,
            default_location_id=self.location.id, default_quantity=10).create({})
        self.assertEqual(quant.quantity, 10)
        self.assertGreater(revisions._version(self.company, self.product), before,
            'Context-default physical quantity must participate in the activation fence and stock revision')
        version = revisions._version(self.company, self.product)
        empty = self.env['stock.quant'].with_context(default_product_id=self.product.id,
            default_location_id=self.location.id, default_quantity=10).create({'quantity': 0})
        self.assertEqual(empty.quantity, 0)
        self.assertEqual(revisions._version(self.company, self.product), version)
        opening = self._opening()
        opening.line_ids.write({'measured_actual_weight': 100})
        opening.action_submit()
        opening.with_user(self.manager).action_approve()
        opening.with_user(self.manager).action_post()
        version = revisions._version(self.company, self.product)
        with self.assertRaises(ValidationError):
            self.env['stock.quant'].with_context(default_product_id=self.product.id,
                default_location_id=self.location.id, default_quantity=10).create({})
        self.assertEqual(revisions._version(self.company, self.product), version)
        self.assert_stock(self.location, 10, 100)

    def _opening(self, config=None, requester=None, reviewer=None):
        request = self.env['gt.cw.opening'].with_user(requester or self.operator).create({
            'company_id': self.company.id, 'config_id': (config or self.config).id,
            'assigned_user_id': (reviewer or self.manager).id, 'reason': 'Independent physical opening acceptance measurement'})
        request.action_prepare()
        return request

    def _tolerance(self):
        self.config.write({'tolerance_enabled': True, 'minimum_weight_per_piece': 9.5,
                           'maximum_weight_per_piece': 10.5, 'tolerance_policy': 'approval'})

    def test_p4_t02_t05_opening_dimensions_and_db_uniqueness(self):
        self.product = self.lot_product
        self.config = self.configs.create(self.config_values())
        self.config.action_request_pending()
        lots = [self.env['stock.lot'].create({'name': 'P4LOT%s' % i, 'product_id': self.product.id,
            'company_id': self.company.id}) for i in range(2)]
        packages = [self.env['stock.package'].create({'name': 'P4PACK%s' % i}) for i in range(2)]
        for qty, location, lot, package in ((4, self.location, lots[0], packages[0]),
                (6, self.location, lots[0], packages[0]), (5, self.target, lots[1], packages[1])):
            self.env['stock.quant'].create({'product_id': self.product.id, 'location_id': location.id,
                'lot_id': lot.id, 'package_id': package.id, 'quantity': qty})
        request = self._opening()
        self.assertEqual(len(request.line_ids), 2)
        self.assertEqual(set(request.line_ids.lot_id.ids), set(l.id for l in lots))
        self.assertEqual(set(request.line_ids.package_id.ids), set(p.id for p in packages))
        original = request.line_ids[0]
        with self.assertRaises((IntegrityError, ValidationError)), self.cr.savepoint():
            self.env['gt.cw.control.line']._prepare({'opening_id': request.id, 'company_id': self.company.id,
                'config_id': self.config.id, 'product_id': self.product.id, 'location_id': original.location_id.id,
                'lot_id': original.lot_id.id, 'package_id': original.package_id.id})
        for line in request.line_ids:
            line.write({'measured_actual_weight': 99 if line.system_piece_quantity == 10 else 49})
        request.action_submit()
        request.with_user(self.manager).action_approve()
        request.with_user(self.manager).action_post()
        self.assertEqual(sum(request.line_ids.mapped('system_piece_quantity')), 15)
        self.assertEqual(sum(request.line_ids.mapped('measured_weight_kg')), 148)
        self.assertFalse(self.env['stock.move'].search([('product_id', '=', self.product.id)]))

    def test_p4_opening_invalid_serials_and_lot_company(self):
        cfg = self.configs.create(self.config_values(product_id=self.serial_product.id))
        cfg.action_request_pending()
        serial = self.env['stock.lot'].create({'name': 'P4SERIAL', 'product_id': self.serial_product.id,
            'company_id': self.company.id})
        for rows in (((self.location, 2),), ((self.location, 1), (self.target, 1))):
            with self.assertRaises(ValidationError), self.cr.savepoint():
                for location, qty in rows:
                    self.env['stock.quant'].create({'product_id': self.serial_product.id,
                        'location_id': location.id, 'lot_id': serial.id, 'quantity': qty})
                self._opening(config=cfg)

    def test_p4_t11_t16_t36_public_roles_and_old_reserved_document(self):
        self.env['stock.quant'].create({'product_id': self.product.id, 'location_id': self.location.id, 'quantity': 100})
        p, move, line = self.operation(10, None, source=self.location, dest=self.customer)
        reserved = sum(self.env['stock.quant'].search([('product_id', '=', self.product.id),
            ('location_id', '=', self.location.id)]).mapped('reserved_quantity'))
        opening = self._opening()
        opening.line_ids.write({'measured_actual_weight': 1000})
        opening.action_submit()
        for user in (self.operator, self.supervisor, self.auditor):
            with self.assertRaises(AccessError):
                opening.with_user(user).action_post()
        with self.assertRaises(ValidationError):
            opening.with_user(self.manager).action_post()
        opening.with_user(self.manager).action_approve()
        opening.with_user(self.manager).action_post()
        self.assertEqual(reserved, sum(self.env['stock.quant'].search([('product_id', '=', self.product.id),
            ('location_id', '=', self.location.id)]).mapped('reserved_quantity')))
        with self.assertRaises(ValidationError):
            move._action_done()
        line.with_user(self.operator).write({'cw_actual_weight': 99})
        move._action_done()
        self.assert_stock(self.location, 90, 901)
        draft = self.env['gt.cw.adjustment'].with_user(self.operator).create({'company_id': self.company.id,
            'config_id': self.config.id, 'assigned_user_id': self.manager.id, 'reason': 'Unapproved correction must never post'})
        for user in (self.operator, self.supervisor, self.auditor):
            with self.assertRaises(AccessError):
                draft.with_user(user).action_post()
        with self.assertRaises(ValidationError):
            draft.with_user(self.manager).action_post()

    def test_p4_t31_t39_weight_increase_duplicate_and_compensation_ui(self):
        self.activate(10, 100)
        request = self.adjustment(10, 101)
        request.with_user(self.manager).action_post()
        self.assert_stock(self.location, 10, 101)
        with self.assertRaises(ValidationError):
            request.with_user(self.manager).action_post()
        action = request.action_compensate()
        compensation = self.env['gt.cw.adjustment'].with_user(self.operator).browse(action['res_id'])
        self.assertFalse(compensation.line_ids.measured_at)
        compensation.line_ids.write({'counted_piece_quantity': 10, 'measured_actual_weight': 100})
        compensation.action_submit()
        compensation.with_user(self.manager).action_approve()
        compensation.with_user(self.manager).action_post()
        self.assert_stock(self.location, 10, 100)
        with self.assertRaises(ValidationError):
            request.action_compensate()

    def test_p4_compensation_rejects_conflicting_real_movement(self):
        self.activate(10, 100)
        original = self.adjustment(10, 95)
        original.with_user(self.manager).action_post()
        self.complete(1, 10)
        compensation = self.adjustment(11, 100, 'compensating', original)
        with self.assertRaises(ValidationError):
            compensation.with_user(self.manager).action_post()
        self.assert_stock(self.location, 11, 105)

    def test_p4_t44_t46_t48_t49_exception_boundaries_and_invalidation(self):
        self._tolerance()
        self.activate(0, 0)
        self.complete(20, 190)
        self.complete(20, 210)
        self.assert_stock(self.location, 40, 400)
        p, move, line = self.operation(20, 215)
        request = self.env['gt.cw.exception'].with_user(self.operator).create({'company_id': self.company.id,
            'config_id': self.config.id, 'move_line_id': line.id, 'assigned_user_id': self.manager.id,
            'reason': 'Review actual measured weight above configured maximum'})
        self.assertEqual(request.state, 'detected')
        request.action_submit()
        request.with_user(self.manager).action_review()
        self.assertEqual(request.state, 'under_review')
        request.with_user(self.manager).write({'rejection_reason': 'Independent remeasurement is required'})
        request.with_user(self.manager).action_reject()
        with self.assertRaises(ValidationError):
            move._action_done()
        approved = self.exception(line)
        self.config.write({'notes': 'New reviewed configuration reference version'})
        self.assertEqual(approved.state, 'invalidated')
        self.assertEqual(len(approved.activity_ids), 1)
        with self.assertRaises(ValidationError):
            move._action_done()
        approved2 = self.exception(line)
        line.with_user(self.operator).write({'location_dest_id': self.target.id})
        self.assertEqual(approved2.state, 'invalidated')
        self.assertFalse(line.cw_measured_at)
        with self.assertRaises(ValidationError):
            move._action_done()

    def test_p4_t50_t51_business_approval_cannot_override_hard_stock(self):
        self._tolerance()
        self.activate(10, 100)
        p, move, line = self.operation(20, 215, source=self.location, dest=self.customer)
        approved = self.exception(line)
        with self.assertRaises(ValidationError):
            move._action_done()
        self.assertEqual(approved.state, 'approved')
        self.assertFalse(approved.consumed_at)
        self.assert_stock(self.location, 10, 100)
        line.with_user(self.operator).write({'quantity': 10})
        self.assertEqual(approved.state, 'invalidated')
        self.assertFalse(line.cw_measured_at)
        with self.assertRaises(ValidationError):
            move._action_done()

    def test_p4_t55_approved_partial_does_not_approve_backorder(self):
        self._tolerance()
        self.activate(0, 0)
        picking, move, line = self.operation(5, 55, demand=10)
        approval = self.exception(line)
        action = picking.button_validate()
        self.env[action['res_model']].with_context(action['context']).create({}).process()
        self.assertEqual(approval.state, 'consumed')
        backorder = picking.backorder_ids
        self.assertFalse(backorder.move_line_ids.cw_measured_at)
        self.assertFalse(self.env['gt.cw.exception'].search([('move_line_id', 'in', backorder.move_line_ids.ids)]))
        backorder.move_ids.quantity = 5
        backorder.move_ids.picked = True
        backorder.move_line_ids.with_user(self.operator).write({'cw_actual_weight': 55})
        with self.assertRaises(ValidationError):
            backorder.button_validate()
        fresh = self.exception(backorder.move_line_ids)
        backorder.button_validate()
        self.assertEqual(fresh.state, 'consumed')
        self.assert_stock(self.location, 10, 110)

    def test_p4_t59_vendor_return_cannot_overspend_or_leave_residual(self):
        self.activate(0, 0)
        unused, receipt, original = self.complete(10, 100)
        correction = self.adjustment(10, 97)
        correction.with_user(self.manager).action_post()
        p, move, line = self.operation(10, 99, source=self.location, dest=self.supplier, original=receipt)
        self.exception(line)
        with self.assertRaises(ValidationError):
            move._action_done()
        self.assert_stock(self.location, 10, 97)
        line.with_user(self.operator).write({'cw_actual_weight': 96})
        self.exception(line)
        with self.assertRaises(ValidationError):
            move._action_done()
        self.assert_stock(self.location, 10, 97)
        line.with_user(self.operator).write({'cw_actual_weight': 97})
        self.exception(line)
        move._action_done()
        self.assert_stock(self.location, 0, 0)
        self.assertEqual(original.cw_ledger_id.weight_kg, 100)

    def test_p4_reconciliation_resolution_and_integrity_not_overridable(self):
        self.activate()
        rec = self.env['gt.cw.reconciliation'].with_user(self.supervisor).create({
            'company_id': self.company.id, 'config_id': self.config.id, 'assigned_user_id': self.manager.id})
        rec.action_check()
        self.assertEqual(rec.line_ids.system_status, 'balanced')
        self.assertTrue(rec.line_ids.last_movement_date)
        rec.line_ids.write({'counted_piece_quantity': 98, 'measured_actual_weight': 965.8})
        rec.line_ids.action_record_physical()
        action = rec.action_create_adjustment()
        adjustment = self.env['gt.cw.adjustment'].with_user(self.supervisor).browse(action['res_id'])
        adjustment.action_submit()
        adjustment.with_user(self.manager).action_approve()
        adjustment.with_user(self.manager).action_post()
        self.assertEqual(rec.state, 'resolved')
        self.assertEqual(rec.line_ids.standard_piece_quantity, 100)
        self.assert_stock(self.location, 98, 965.8)
        self.env.flush_all()
        self.cr.execute('UPDATE gt_cw_balance SET weight_kg=960 WHERE product_id=%s', [self.product.id])
        self.env.invalidate_all()
        bad = self.env['gt.cw.reconciliation'].with_user(self.supervisor).create({
            'company_id': self.company.id, 'config_id': self.config.id, 'assigned_user_id': self.manager.id})
        bad.action_check()
        self.assertEqual(bad.line_ids.system_status, 'weight_mismatch')
        self.assertTrue(bad.line_ids.last_reconciliation_date)
        hard = bad.exception_ids
        self.assertEqual(hard.classification, 'integrity')
        self.assertEqual(hard.severity, 'critical')
        with self.assertRaises(ValidationError):
            bad.action_create_adjustment()
        with self.assertRaises(ValidationError):
            bad.action_resolve()
        hard.with_user(self.manager).action_review()
        with self.assertRaises(ValidationError):
            hard.with_user(self.manager).action_approve()

    def test_p4_evidence_private_immutable_and_hashed(self):
        request = self._opening()
        evidence = self.env['ir.attachment'].with_user(self.operator).create({'name': 'Physical count.txt',
            'res_model': request._name, 'res_id': request.id, 'raw': b'Independent scale record'})
        self.assertEqual(evidence.company_id, self.company)
        self.assertEqual(evidence.file_size, len(b'Independent scale record'))
        self.assertEqual(evidence.checksum, hashlib.sha1(b'Independent scale record').hexdigest())
        with self.assertRaises(AccessError):
            evidence.write({'public': True})
        with self.assertRaises(AccessError):
            evidence.generate_access_token()
        request.action_submit()
        self.assertIn(evidence.id, [a[0] for a in request._evidence_signature()])
        for values in ({'raw': b'forged'}, {'name': 'Replacement.txt'},
                       {'res_id': 0}, {'public': True}, {'access_token': 'forged'}):
            with self.assertRaises(AccessError):
                evidence.write(values)
        with self.assertRaises(AccessError):
            evidence.unlink()

    def test_p4_reference_units_and_notification_context_cannot_be_forged(self):
        for unit in (self.unit, self.kg, self.lb, self.env.ref('uom.product_uom_gram'), self.env.ref('uom.product_uom_oz')):
            with self.assertRaises(ValidationError):
                unit.write({'factor': 2})
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.env.flush_all()
            self.cr.execute('UPDATE uom_uom SET factor=2 WHERE id=%s', [self.kg.id])
            self.env.invalidate_all()
            self.config._validate_configuration()
        request = self._opening()
        request.with_context(mail_activity_automation_skip=True).action_submit()
        self.assertEqual(len(request.activity_ids), 1)
        request.with_user(self.manager).with_context(mail_activity_automation_skip=True).action_approve()
        self.assertFalse(request.activity_ids)

    def test_p4_t52_t66_t67_all_controlled_requests_preserve_maker_checker(self):
        self._tolerance()
        self.activate(10, 100)
        adjustment = self.env['gt.cw.adjustment'].with_user(self.manager).create({
            'company_id': self.company.id, 'config_id': self.config.id, 'assigned_user_id': self.manager.id,
            'reason': 'A manager must not approve their own correction'})
        adjustment.action_prepare()
        adjustment.line_ids.write({'counted_piece_quantity': 10, 'measured_actual_weight': 99})
        with self.assertRaises(ValidationError):
            adjustment.action_submit()
        unused, move, line = self.operation(20, 215)
        exception = self.env['gt.cw.exception'].with_user(self.manager).create({
            'company_id': self.company.id, 'config_id': self.config.id, 'assigned_user_id': self.manager.id,
            'move_line_id': line.id, 'reason': 'A manager must not approve their own weight exception'})
        with self.assertRaises(ValidationError):
            exception.action_submit()
        for request in (adjustment, exception):
            for values in ({'state': 'approved'}, {'requested_by_id': self.operator.id},
                           {'approved_by_id': self.manager.id}, {'approved_at': '2026-01-01'},
                           {'snapshot_identifier': 'forged'}):
                with self.assertRaises(AccessError):
                    request.write(values)
            with self.assertRaises(AccessError):
                request.with_user(self.auditor).action_approve()

    def test_p4_t68_production_history_and_role_views(self):
        from lxml import etree
        opening = self.activate()
        event = opening.line_ids.ledger_id
        for user in (self.operator, self.supervisor, self.manager, self.auditor):
            with self.assertRaises(AccessError):
                event.with_user(user).write({'weight_kg': 1})
            with self.assertRaises(AccessError):
                event.with_user(user).unlink()
            for model in ('gt.cw.opening', 'gt.cw.adjustment', 'gt.cw.exception', 'gt.cw.reconciliation'):
                for kind in ('list', 'form', 'search'):
                    arch = etree.fromstring(self.env[model].with_user(user).get_view(view_type=kind)['arch'])
                    self.assertEqual(arch.tag, kind)
                    if user == self.auditor:
                        self.assertFalse(arch.xpath(".//button[@name='action_post']"))
        view = self.env['gt.cw.exception'].with_user(self.manager).get_view(view_type='form')
        arch = etree.fromstring(view['arch'])
        self.assertIn("classification != 'business'", arch.xpath(".//button[@name='action_approve']")[0].get('invisible'))

    def test_p4_pending_standard_count_must_be_reconciled_before_opening(self):
        quant = self.env['stock.quant'].create({'product_id': self.product.id,
            'location_id': self.location.id, 'quantity': 10})
        quant.with_context(inventory_mode=True).write({'inventory_quantity': 9})
        with self.assertRaises(ValidationError):
            self._opening()
        quant.action_apply_inventory()
        self.assertEqual(quant.quantity, 9)
        opening = self._opening()
        opening.line_ids.write({'measured_actual_weight': 90})
        opening.action_submit()
        opening.with_user(self.manager).action_approve()
        opening.with_user(self.manager).action_post()
        self.assert_stock(self.location, 9, 90)
        with self.assertRaises(ValidationError):
            quant.action_apply_inventory()

    def test_p4_t64_t65_foreign_adjustment_exception_and_attachment(self):
        foreign_manager = self.make_user('p4_foreign_manager', 'group_cw_manager', [self.other_company])
        foreign_operator = self.make_user('p4_foreign_operator', 'group_cw_operator', [self.other_company])
        context = {'allowed_company_ids': self.other_company.ids}
        cfg = self.env['gt.cw.config'].with_user(foreign_manager).with_context(**context).create(
            self.config_values(company_id=self.other_company.id, tolerance_enabled=True,
                minimum_weight_per_piece=9.5, maximum_weight_per_piece=10.5, tolerance_policy='approval'))
        cfg.action_request_pending()
        opening = self.env['gt.cw.opening'].with_user(foreign_operator).with_context(**context).create({
            'company_id': self.other_company.id, 'config_id': cfg.id, 'assigned_user_id': foreign_manager.id,
            'reason': 'Foreign company independent opening measurement'})
        opening.action_prepare()
        attachment = self.env['ir.attachment'].with_user(foreign_operator).with_context(**context).create({
            'name': 'Foreign Evidence', 'res_model': opening._name, 'res_id': opening.id,
            'raw': b'Company isolated measurement'})
        for user in (self.operator, self.manager, self.auditor):
            with self.assertRaises(AccessError):
                attachment.with_user(user).with_context(allowed_company_ids=self.company.ids).read(['raw'])
            with self.assertRaises(AccessError):
                attachment.with_user(user).with_context(allowed_company_ids=self.company.ids).sudo()._can_return_content(access_token='forged')
        opening.action_submit()
        opening.with_user(foreign_manager).action_approve()
        opening.with_user(foreign_manager).action_post()
        adjustment = self.env['gt.cw.adjustment'].with_user(foreign_operator).with_context(**context).create({
            'company_id': self.other_company.id, 'config_id': cfg.id, 'assigned_user_id': foreign_manager.id,
            'adjustment_type': 'dual', 'reason': 'Foreign company independently counted adjustment'})
        adjustment.action_add_identity(self.other_location.id)
        adjustment.line_ids.write({'counted_piece_quantity': 1, 'measured_actual_weight': 10})
        adjustment.action_submit()
        for user in (self.operator, self.manager, self.auditor):
            with self.assertRaises(AccessError):
                adjustment.with_user(user).read(['line_ids'])
            with self.assertRaises(AccessError):
                adjustment.with_user(user).action_approve()
        foreign_env = self.env['stock.picking'].with_user(foreign_operator).with_context(**context).env
        picking = foreign_env['stock.picking'].create({'company_id': self.other_company.id,
            'picking_type_id': self.other_warehouse.in_type_id.id, 'location_id': self.supplier.id,
            'location_dest_id': self.other_location.id})
        move = foreign_env['stock.move'].create({'company_id': self.other_company.id, 'product_id': self.product.id,
            'uom_id': self.unit.id, 'product_uom_qty': 1, 'picking_id': picking.id,
            'location_id': self.supplier.id, 'location_dest_id': self.other_location.id})
        move._action_confirm()
        move.quantity = 1
        move.picked = True
        line = move.move_line_ids
        line.write({'cw_actual_weight': 11})
        exception = foreign_env['gt.cw.exception'].create({'company_id': self.other_company.id,
            'config_id': cfg.id, 'move_line_id': line.id, 'assigned_user_id': foreign_manager.id,
            'reason': 'Foreign company overweight measurement review'})
        exception.action_submit()
        for user in (self.operator, self.manager, self.auditor):
            with self.assertRaises(AccessError):
                exception.with_user(user).with_context(allowed_company_ids=self.company.ids).action_approve()
        exception.with_user(foreign_manager).action_approve()
        self.assertEqual(exception.state, 'approved')
