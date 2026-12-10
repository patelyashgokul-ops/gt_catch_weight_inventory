import ast
from pathlib import Path

from lxml import etree
from psycopg2 import IntegrityError

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tools import mute_logger

from .common import CatchWeightCase


@tagged('post_install', '-at_install', 'gt_cw_phase1')
class TestFoundation(CatchWeightCase):
    def test_p1_t01_install(self):
        module = self.env['ir.module.module'].search([('name', '=', 'gt_catch_weight_inventory')])
        self.assertEqual(module.state, 'installed')

    def test_p1_t02_valid_config(self):
        record = self.configs.create(self.config_values(tolerance_enabled=True, minimum_weight_per_piece=9, maximum_weight_per_piece=11))
        self.assertEqual(record.state, 'draft')
        self.assertEqual(record.configured_by_id, self.manager)
        record.write({'state': 'pending'})
        self.assertEqual(record.state, 'pending')
        record.write({'active': False})
        self.assertEqual(record.state, 'archived')
        record.write({'active': True})
        self.assertEqual(record.state, 'draft')

    @mute_logger('odoo.sql_db')
    def test_p1_t03_duplicate(self):
        record = self.configs.create(self.config_values())
        record.write({'active': False})
        with self.assertRaises(IntegrityError), self.cr.savepoint():
            self.configs.create(self.config_values())

    def test_p1_t04_primary_uom(self):
        product = self.make_product('Mass Product')
        product.uom_id = self.kg
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.configs.create(self.config_values(product_id=product.id))
        for invalid in ({'is_storable': False}, {'type': 'service'}):
            with self.assertRaises(ValidationError), self.cr.savepoint():
                product = self.make_product('Invalid', **invalid)
                self.configs.create(self.config_values(product_id=product.id))
        with self.assertRaises(ValidationError):
            self.weights._check_pieces(1.5)

    def test_p1_t05_weight_uom(self):
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.configs.create(self.config_values(display_weight_uom_id=self.unit.id))

    def test_p1_t06_nominal(self):
        for value in (0, -1):
            with self.assertRaises(ValidationError), self.cr.savepoint():
                self.configs.create(self.config_values(nominal_weight_per_piece=value))

    def test_p1_t07_tolerances(self):
        for low, high in ((0, 11), (9, 0), (-1, 11), (11, 12), (9, 8), (12, 8)):
            with self.subTest(low=low, high=high), self.assertRaises(ValidationError), self.cr.savepoint():
                self.configs.create(self.config_values(tolerance_enabled=True, minimum_weight_per_piece=low, maximum_weight_per_piece=high))
        for step in (0, -0.01):
            with self.assertRaises(ValidationError), self.cr.savepoint():
                self.configs.create(self.config_values(weight_rounding=step))
        self.assertTrue(self.weights._within_tolerance(20, 2, 9, 11))
        self.assertFalse(self.weights._within_tolerance(23, 2, 9, 11))

    def test_p1_t08_conversion(self):
        self.assert_weight(self.weights._to_kg(10, self.kg), 10)
        self.assert_weight(self.weights._to_kg(1, self.lb), .453592370)
        self.assert_weight(self.weights._from_kg(.45359237, self.lb), 1)
        self.assert_weight(self.weights._to_kg(100, self.lb), 45.359237)

    def test_p1_t09_stability(self):
        canonical = self.weights._to_kg('12.3456789', self.lb)
        for _ in range(100):
            canonical = self.weights._to_kg(self.weights._from_kg(canonical, self.lb), self.lb)
        self.assert_weight(canonical, self.weights._to_kg('12.3456789', self.lb))
        self.assert_weight(self.weights._from_kg('1.025', self.kg, '.05'), 1.05)
        self.assert_weight(self.weights._measurement(0, 0, self.kg), 0)
        for value in (None, False, 0):
            with self.assertRaises(ValidationError):
                self.weights._measurement(1, value, self.kg)

    def test_p1_t10_nonfinite(self):
        for value in ('NaN', 'Infinity', '-Infinity', 'not-a-number', None, True):
            with self.assertRaises(ValidationError):
                self.weights._to_kg(value, self.kg)
        for field in ('nominal_weight_per_piece', 'minimum_weight_per_piece', 'maximum_weight_per_piece', 'weight_rounding'):
            for value in (float('nan'), float('inf'), -float('inf')):
                with self.subTest(field=field, value=value), self.assertRaises(ValidationError), self.cr.savepoint():
                    self.configs.create(self.config_values(**{field: value}))

    def test_p1_t11_unauthorized_create(self):
        for user in (self.outsider, self.operator, self.supervisor, self.auditor):
            with self.assertRaises(AccessError), self.cr.savepoint():
                self.configs.with_user(user).create(self.config_values())

    def test_p1_t12_unauthorized_write(self):
        record = self.configs.create(self.config_values())
        for user in (self.outsider, self.operator, self.supervisor, self.auditor):
            with self.assertRaises(AccessError):
                record.with_user(user).write({'notes': 'forbidden'})
            with self.assertRaises(AccessError):
                record.with_user(user).unlink()

    def test_p1_t13_company_configuration(self):
        with self.assertRaises(AccessError), self.cr.savepoint():
            self.configs.create(self.config_values(company_id=self.other_company.id))
        with self.assertRaises(AccessError), self.cr.savepoint():
            self.configs.with_context(allowed_company_ids=self.other_company.ids).create(self.config_values(company_id=self.other_company.id))

    def _assert_foreign_hidden(self, record):
        for user in (self.operator, self.supervisor, self.manager, self.auditor):
            model = self.env[record._name].with_user(user).with_context(allowed_company_ids=self.company.ids)
            self.assertFalse(model.search([('id', '=', record.id)]))
            with self.assertRaises(AccessError):
                model.browse(record.id).read(['weight_kg'])

    def test_p1_t14_company_balance(self):
        self._assert_foreign_hidden(self.seed_balance(company_id=self.other_company.id, location_id=self.other_location.id))

    def test_p1_t15_company_ledger(self):
        self._assert_foreign_hidden(self.seed_ledger(company_id=self.other_company.id, location_dest_id=self.other_location.id))

    def test_p1_t16_balance_creation(self):
        for user in (self.operator, self.manager, self.auditor, self.outsider):
            for context in ({}, {'cw_internal': True, 'tracking_disable': True}):
                with self.assertRaises(AccessError):
                    self.env['gt.cw.balance'].with_user(user).with_context(**context).create({})
        with self.assertRaises(AccessError):
            self.env['gt.cw.balance'].sudo().create({})

    def test_p1_t17_ledger_creation(self):
        for user in (self.operator, self.manager, self.auditor, self.outsider):
            with self.assertRaises(AccessError):
                self.env['gt.cw.ledger'].with_user(user).with_context(cw_internal=True).create({})
        with self.assertRaises(AccessError):
            self.env['gt.cw.ledger'].sudo().create({})

    def test_p1_t18_mutation_history(self):
        config = self.configs.create(self.config_values())
        balance, ledger = self.seed_balance(), self.seed_ledger()
        for record in (balance, ledger):
            with self.assertRaises(AccessError):
                record.sudo().write({'weight_kg': 999})
            with self.assertRaises(AccessError):
                record.sudo().unlink()
            for user in (self.manager, self.operator, self.auditor):
                with self.assertRaises(AccessError):
                    record.with_user(user).write({'weight_kg': 999})
                with self.assertRaises(AccessError):
                    record.with_user(user).unlink()
        for values in ({'active': False}, {'nominal_weight_per_piece': 20}, {'product_id': self.normal_product.id}, {'company_id': self.other_company.id}):
            with self.assertRaises((ValidationError, AccessError)):
                config.write(values)
        with self.assertRaises(ValidationError):
            config.unlink()

    @mute_logger('odoo.sql_db')
    def test_p1_t19_nullable_unique(self):
        lot = self.env['stock.lot'].create({'name': 'CW-Lot', 'product_id': self.product.id, 'company_id': self.company.id})
        package = self.env['stock.package'].create({'name': 'CW-Package'})
        for lot_id, package_id in ((False, False), (lot.id, False), (False, package.id), (lot.id, package.id)):
            self.seed_balance(lot_id=lot_id, package_id=package_id)
            with self.assertRaises(IntegrityError), self.cr.savepoint():
                self.seed_balance(lot_id=lot_id, package_id=package_id)
        self.cr.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'gt_cw_balance_identity_unique'")
        self.assertIn('NULLS NOT DISTINCT', self.cr.fetchone()[0])

    def test_p1_t20_activation(self):
        for values in ({'state': 'active'}, {'activation_date': '2026-12-10 00:00:00'}):
            with self.assertRaises(ValidationError), self.cr.savepoint():
                self.configs.create(self.config_values(**values))
        record = self.configs.create(self.config_values())
        for values in ({'state': 'active'}, {'activation_date': '2026-12-10 00:00:00'}, {'configured_by_id': self.outsider.id}):
            with self.assertRaises(ValidationError):
                record.with_context(cw_allow_activation=True).write(values)

    def test_p1_t21_shared_isolation(self):
        self.configs.create(self.config_values())
        second = self.env['gt.cw.config'].with_user(self.multi_manager).with_context(allowed_company_ids=self.other_company.ids).create(self.config_values(company_id=self.other_company.id))
        self.assertFalse(self.configs.search([('id', '=', second.id)]))
        with self.assertRaises(AccessError):
            second.with_user(self.manager).with_context(allowed_company_ids=self.company.ids).read(['state'])
        for values in ({'uom_id': self.kg.id}, {'tracking': 'lot'}, {'is_storable': False}):
            with self.assertRaises(ValidationError), self.cr.savepoint():
                self.product.write(values)
        action = self.product.product_tmpl_id.with_user(self.manager).action_cw_configurations()
        self.assertEqual(action['context']['default_company_id'], self.company.id)

    def test_p1_t22_standard_stock(self):
        supplier = self.env.ref('stock.stock_location_suppliers')
        customer = self.env.ref('stock.stock_location_customers')
        for source, destination, qty, picking_type in ((supplier, self.location, 100, self.warehouse.in_type_id),
                                                      (self.location, customer, 30, self.warehouse.out_type_id)):
            picking = self.env['stock.picking'].create({'picking_type_id': picking_type.id, 'location_id': source.id,
                                                       'location_dest_id': destination.id, 'company_id': self.company.id})
            move = self.env['stock.move'].create({'product_id': self.normal_product.id, 'product_uom_qty': qty,
                'uom_id': self.unit.id, 'location_id': source.id, 'location_dest_id': destination.id,
                'company_id': self.company.id, 'picking_id': picking.id})
            move._action_confirm()
            move.quantity = qty
            move.picked = True
            picking.button_validate()
            self.assertEqual(picking.state, 'done')
        quantity = self.env['stock.quant']._get_available_quantity(self.normal_product, self.location)
        self.assertEqual(quantity, 70)
        self.assertFalse(self.env['gt.cw.ledger'].search([('product_id', '=', self.normal_product.id)]))

    def test_p1_t23_ui_contract(self):
        for user in (self.operator, self.supervisor, self.manager, self.auditor):
            for model in ('config', 'balance', 'ledger'):
                records = self.env['gt.cw.' + model].with_user(user).with_context(allowed_company_ids=self.company.ids)
                for kind in ('list', 'form', 'search'):
                    view = self.env.ref(f'gt_catch_weight_inventory.view_cw_{model}_{kind}')
                    arch = etree.fromstring(records.get_view(view.id, kind)['arch'])
                    self.assertEqual(arch.tag, kind)
                    if model != 'config' and kind != 'search':
                        self.assertEqual(arch.get('create'), '0')
                        self.assertEqual(arch.get('edit'), '0')
                self.assertTrue(records.has_access('read'))
                self.assertEqual(records.has_access('create'), model == 'config' and user == self.manager)
                metadata = records.fields_get(['company_id', 'product_id', 'weight_kg'])
                self.assertTrue(metadata['company_id']['required'])
                self.assertTrue(metadata['product_id']['required'])
                if model != 'config':
                    self.assertEqual(tuple(metadata['weight_kg']['digits']), (24, 9))
                    self.assertIsNone(records._fields['display_weight'].aggregator)
                else:
                    form = records.get_view(self.env.ref('gt_catch_weight_inventory.view_cw_config_form').id, 'form')
                    unit_field = etree.fromstring(form['arch']).xpath("//field[@name='display_weight_uom_id']")[0]
                    self.assertEqual(ast.literal_eval(unit_field.get('domain')), [('id', 'in', [self.kg.id, self.lb.id])])
            for model, xmlid in [('product.template', 'product.product_template_form_view'), ('product.product', 'product.product_normal_form_view')]:
                arch = self.env[model].with_user(user).get_view(self.env.ref(xmlid).id, 'form')['arch']
                self.assertIn('action_cw_configurations', arch)
        record = self.seed_balance()
        self.assertEqual(record.with_user(self.auditor).piece_quantity, 0)
        self.assert_weight(record.with_user(self.auditor).display_weight, 10)
        config = self.configs.create(self.config_values(display_weight_uom_id=self.lb.id, weight_rounding=.01))
        record.invalidate_recordset(['display_weight', 'display_weight_uom_id'])
        self.assert_weight(record.with_user(self.auditor).display_weight, 22.05)
        self.assertEqual(record.with_user(self.auditor).display_weight_uom_id, self.lb)
        for user in (self.operator, self.manager, self.supervisor, self.auditor):
            visible = self.env['ir.ui.menu'].with_user(user)._visible_menu_ids()
            for suffix in ('root', 'config', 'balance', 'ledger'):
                self.assertIn(self.env.ref('gt_catch_weight_inventory.menu_cw_' + suffix).id, visible)
        self.assertTrue(self.env.ref('gt_catch_weight_inventory.menu_cw_root').parent_id == self.env.ref('stock.menu_stock_root'))

    def test_piece_balance_exact_identity(self):
        owner = self.env['res.partner'].create({'name': 'CW Third Party'})
        quant = self.env['stock.quant']
        quant._update_available_quantity(self.product, self.location, 3)
        quant._update_available_quantity(self.product, self.location, 5, owner_id=owner)
        balance = self.seed_balance()
        self.assertEqual(balance.with_user(self.auditor).piece_quantity, 3)
        with self.assertRaises(AccessError):
            balance.with_user(self.manager).write({'piece_quantity': 999})
        quant._update_available_quantity(self.product, self.location, 2)
        balance.invalidate_recordset(['piece_quantity'])
        self.assertEqual(balance.with_user(self.auditor).piece_quantity, 5)

    def test_relation_company_contract(self):
        foreign_product = self.make_product('CW Foreign Product', company_id=self.other_company.id)
        configs = self.env['gt.cw.config'].with_user(self.multi_manager).with_context(
            allowed_company_ids=(self.company | self.other_company).ids)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            configs.create(self.config_values(product_id=foreign_product.id))
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.seed_balance(location_id=self.other_location.id)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.seed_balance(location_id=self.env.ref('stock.stock_location_suppliers').id)
        lot = self.env['stock.lot'].create({'name': 'CW Wrong Product Lot', 'product_id': self.lot_product.id,
                                           'company_id': self.company.id})
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.seed_balance(lot_id=lot.id)

    def test_p1_t24_update_contract(self):
        # Actual -u execution is recorded separately in .test/update.log.
        for model in ('config', 'balance', 'ledger'):
            self.assertTrue(self.env.ref('gt_catch_weight_inventory.action_cw_' + model).exists())

    def test_p1_t25_dependencies(self):
        manifest = ast.literal_eval((Path(__file__).parents[1] / '__manifest__.py').read_text())
        self.assertEqual(manifest['depends'], ['stock', 'mail'])
        modules = self.env['ir.module.module'].search([('state', '=', 'installed')])
        self.assertFalse(modules.filtered(lambda module: module.license in ('OEEL-1', 'OPL-1') and module.name != 'gt_catch_weight_inventory'))
