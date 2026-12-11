"""Phase 4 preparation and read-only integrity checks, through the real ORM.

Posting is deliberately not represented as implemented or tested here.
"""
from lxml import etree
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged

from .common import CatchWeightCase


@tagged('post_install', '-at_install', 'gt_cw_phase4')
class TestInventoryControl(CatchWeightCase):
    def setUp(self):
        super().setUp()
        self.config = self.configs.create(self.config_values())
        self.config.action_request_pending()
        self.requests = self.env['gt.cw.opening'].with_user(self.operator)

    def opening(self, **values):
        record = self.requests.create(dict(config_id=self.config.id, company_id=self.company.id,
            assigned_user_id=self.manager.id, reason='Independent opening stock measurement', **values))
        record.action_prepare()
        return record

    def stock(self, qty, location=None, **values):
        return self.env['stock.quant'].create(dict(product_id=self.product.id,
            location_id=(location or self.location).id, quantity=qty, **values))

    def test_opening_authoritative_and_missing_measurement(self):
        self.stock(60)
        second = self.env['stock.location'].create({'name': 'Opening second internal', 'usage': 'internal',
            'company_id': self.company.id})
        self.stock(40, second)
        opening = self.opening()
        self.assertEqual(sorted(opening.line_ids.mapped('system_piece_quantity')), [40, 60])
        self.assertEqual(opening.missing_measurement_count, 2)
        self.assertEqual(opening.snapshot_status, 'current')
        self.assertFalse(opening.activation_ready)
        with self.assertRaises(ValidationError):
            opening.action_submit()
        for line in opening.line_ids:
            line.write({'measured_actual_weight': 591.3 if line.location_id == self.location else 395.2})
        opening.action_submit()
        self.assertEqual(opening.state, 'submitted')
        self.assertEqual(sum(opening.line_ids.mapped('measured_weight_kg')), 986.5)
        opening.with_user(self.manager).action_approve()
        self.assertEqual(opening.approved_by_id, self.manager)
        self.assertTrue(opening.activation_ready)
        self.assertEqual(sum(self.env['stock.quant'].search([('product_id', '=', self.product.id)]).mapped('quantity')), 100)
        opening.with_user(self.manager).action_post()
        self.assertEqual(self.config.state, 'active')
        self.assertEqual(opening.snapshot_status, 'posted')
        self.assertEqual(len(self.env['gt.cw.ledger'].search([('product_id', '=', self.product.id)])), 2)

    def test_zero_opening_review_and_posting_gate(self):
        opening = self.opening()
        self.assertFalse(opening.line_ids)
        opening.action_submit()
        opening.with_user(self.manager).action_approve()
        self.assertEqual(opening.state, 'approved')
        opening.with_user(self.manager).action_post()
        self.assertTrue(self.config.activation_date)

    def test_opening_stock_round_trip_invalidates(self):
        q = self.stock(10)
        opening = self.opening()
        opening.line_ids.write({'measured_actual_weight': 98})
        opening.action_submit()
        opening.with_user(self.manager).action_approve()
        q.write({'quantity': 9})
        q.write({'quantity': 10})
        with self.assertRaises(ValidationError):
            opening._validate_snapshot()
        opening.action_check_snapshot()
        self.assertEqual(opening.state, 'stale')
        self.assertFalse(opening.approved_by_id)
        self.assertEqual(len(opening.activity_ids), 1)
        opening.action_check_snapshot()
        self.assertEqual(len(opening.activity_ids), 1)

    def test_negative_owner_and_duplicate_identities(self):
        q = self.stock(-1)
        with self.assertRaises(ValidationError):
            self.opening()
        q.quantity = 10
        owner = self.env['res.partner'].create({'name': 'Opening foreign stock owner'})
        q.owner_id = owner
        with self.assertRaises(ValidationError):
            self.opening()
        q.owner_id = False
        opening = self.opening()
        line = opening.line_ids
        with self.assertRaises(AccessError):
            line.copy()
        with self.assertRaises(AccessError):
            line.write({'system_piece_quantity': 99})
        with self.assertRaises(AccessError):
            line.write({'counted_piece_quantity': 9})

    def test_request_state_audit_and_maker_checker(self):
        opening = self.opening()
        for values in ({'state': 'approved'}, {'requested_by_id': self.manager.id},
                       {'approved_by_id': self.manager.id}, {'snapshot_identifier': 'forged'}):
            with self.assertRaises(AccessError):
                opening.write(values)
        with self.assertRaises(AccessError):
            self.requests.with_context(default_state='approved').create({'state': 'approved'})
        opening.action_submit()
        with self.assertRaises(AccessError):
            opening.action_approve()
        with self.assertRaises(ValidationError):
            opening.write({'reason': 'Changed after submission'})
        other = self.env['gt.cw.opening'].with_user(self.manager).create({
            'config_id': self.config.id, 'company_id': self.company.id,
            'assigned_user_id': self.manager.id, 'reason': 'Manager own opening request'})
        other.action_prepare()
        with self.assertRaises(ValidationError):
            other.action_submit()

    def test_measurement_units_finite_and_audited(self):
        self.stock(1)
        opening = self.opening()
        line = opening.line_ids
        for value in (-1, float('nan'), float('inf')):
            with self.assertRaises(ValidationError):
                line.write({'measured_actual_weight': value})
        line.write({'measured_actual_weight': 20, 'weight_uom_id': self.lb.id})
        self.assert_weight(line.measured_weight_kg, 9.0718474)
        self.assertEqual(line.measured_by_id, self.operator)
        with self.assertRaises(AccessError):
            line.write({'measured_by_id': self.manager.id})
        with self.assertRaises(ValidationError):
            line.write({'weight_uom_id': self.kg.id})
        opening.action_submit()

    def test_activities_idempotent_and_company_permissions(self):
        opening = self.opening()
        opening.action_submit()
        self.assertEqual(len(opening.activity_ids), 1)
        self.assertEqual(opening.activity_ids.user_id, self.manager)
        with self.assertRaises(ValidationError):
            opening.action_submit()
        self.assertEqual(len(opening.activity_ids), 1)
        with self.assertRaises(AccessError):
            opening.with_user(self.auditor).action_approve()
        foreign = self.make_user('foreign_p4', 'group_cw_manager', [self.other_company])
        with self.assertRaises(AccessError):
            opening.with_user(foreign).read(['line_ids'])
        opening.with_user(self.manager).action_approve()
        self.assertFalse(opening.activity_ids)

    def test_reconciliation_evidence_and_read_only_stock(self):
        q = self.stock(10)
        balance = self.seed_balance(weight_kg=98)
        self.seed_ledger(piece_quantity=10, weight_kg=98, original_measurement=98)
        service = self.env['gt.cw.reconciliation'].with_user(self.supervisor)
        rec = service.create({'company_id': self.company.id, 'config_id': self.config.id})
        revision = self.env['gt.cw.stock.revision']._version(self.company, self.product)
        rec.action_check()
        self.assertEqual(rec.line_ids.system_status, 'balanced')
        self.assertEqual(rec.line_ids.physical_status, 'pending')
        self.assertEqual(q.quantity, 10)
        self.assertEqual(balance.weight_kg, 98)
        self.assertEqual(self.env['gt.cw.stock.revision']._version(self.company, self.product), revision)
        with self.assertRaises(AccessError):
            rec.line_ids.write({'balance_weight_kg': 100})
        with self.assertRaises(ValidationError):
            rec.action_check()
        q.quantity = 9
        rec2 = service.create({'company_id': self.company.id, 'config_id': self.config.id})
        rec2.action_check()
        self.assertEqual(rec2.line_ids.system_status, 'piece_mismatch')

    def test_reconciliation_missing_and_orphan_weight(self):
        q = self.stock(10)
        model = self.env['gt.cw.reconciliation'].with_user(self.supervisor)
        def check():
            r = model.create({'company_id': self.company.id, 'config_id': self.config.id})
            r.action_check()
            return r.line_ids.system_status
        self.assertEqual(check(), 'missing_weight')
        self.seed_balance(weight_kg=98)
        q.quantity = 0
        self.assertEqual(check(), 'missing_stock')
        q.quantity = 10
        self.seed_ledger(piece_quantity=10, weight_kg=97, original_measurement=97)
        self.assertEqual(check(), 'weight_mismatch')

    def test_role_views_and_domains_backend_contract(self):
        for model in ('gt.cw.opening', 'gt.cw.adjustment', 'gt.cw.reconciliation'):
            for user in (self.operator, self.supervisor, self.manager, self.auditor):
                for kind in ('list', 'form', 'search'):
                    view = self.env[model].with_user(user).get_view(view_type=kind)
                    arch = etree.fromstring(view['arch'])
                    self.assertEqual(arch.tag, kind)
                    self.assertTrue(arch.xpath(".//field[@name='company_id']"))
            self.assertTrue(self.env[model]._fields['config_id'].check_company)
            self.assertIn('company_id', self.env[model]._fields['config_id'].domain)
        self.assertTrue(self.env['gt.cw.control.line']._fields['weight_uom_id'].required)

    def test_standard_inventory_api_unchanged(self):
        q = self.env['stock.quant'].with_context(inventory_mode=True).create({
            'product_id': self.normal_product.id, 'location_id': self.location.id,
            'inventory_quantity': 10})
        q.action_apply_inventory()
        self.assertEqual(q.quantity, 10)
        q.with_context(inventory_mode=True).write({'inventory_quantity': 8})
        q.action_apply_inventory()
        self.assertEqual(q.quantity, 8)
        moves = self.env['stock.move'].search([('product_id', '=', self.normal_product.id), ('is_inventory', '=', True)])
        self.assertEqual(len(moves), 2)
        self.assertTrue(all(m.state == 'done' for m in moves))

    def test_context_defaults_cannot_activate_or_forge_measurements(self):
        product = self.make_product('No default activation')
        config = self.configs.with_context(default_state='active', default_activation_date='2026-01-01').create(
            self.config_values(product_id=product.id))
        self.assertEqual(config.state, 'draft')
        self.assertFalse(config.activation_date)
        self.stock(1)
        opening = self.requests.with_context(default_measured_actual_weight=99,
            default_measured_weight_kg=99, default_measured_by_id=self.manager.id,
            default_measured_at='2026-01-01').create({'company_id': self.company.id,
                'config_id': self.config.id, 'assigned_user_id': self.manager.id,
                'reason': 'Fresh independent physical stock measurement'})
        opening.action_prepare()
        self.assertFalse(opening.line_ids.measured_at)
        self.assertFalse(opening.line_ids.measured_weight_kg)
        with self.assertRaises(ValidationError):
            opening.action_submit()

    def test_physical_reconciliation_records_differences_without_correction(self):
        self.stock(10)
        self.seed_balance(weight_kg=98)
        self.seed_ledger(piece_quantity=10, weight_kg=98, original_measurement=98)
        record = self.env['gt.cw.reconciliation'].with_user(self.supervisor).create({
            'company_id': self.company.id, 'config_id': self.config.id, 'location_id': self.location.id})
        record.action_check()
        line = record.line_ids
        self.assertEqual(line.physical_status, 'pending')
        line.write({'counted_piece_quantity': 9, 'measured_actual_weight': 89})
        line.action_record_physical()
        self.assertEqual(line.physical_status, 'piece_difference')
        self.assertEqual(line.physical_piece_difference, -1)
        self.assertEqual(line.physical_weight_difference, -9)
        self.assertEqual(line.standard_piece_quantity, 10)
        self.assertEqual(line.balance_weight_kg, 98)
        with self.assertRaises(AccessError):
            line.write({'counted_piece_quantity': 10})

    def test_rejection_closes_review_queue(self):
        opening = self.opening()
        opening.action_submit()
        manager = opening.with_user(self.manager)
        manager.write({'rejection_reason': 'Independent recount required before activation'})
        manager.action_reject()
        self.assertEqual(opening.state, 'rejected')
        self.assertFalse(opening.activity_ids)

    def test_duplicate_standard_quants_are_aggregated(self):
        self.stock(4)
        self.stock(6)
        opening = self.opening()
        self.assertEqual(len(opening.line_ids), 1)
        self.assertEqual(opening.line_ids.system_piece_quantity, 10)
