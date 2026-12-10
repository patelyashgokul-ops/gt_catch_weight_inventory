from odoo import Command
from odoo.tests.common import TransactionCase

from ..models.foundation import ProtectedWeightRecord


class CatchWeightCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.other_company = cls.env['res.company'].create({'name': 'CW Isolated Company'})
        cls.unit = cls.env.ref('uom.product_uom_unit')
        cls.kg = cls.env.ref('uom.product_uom_kgm')
        cls.lb = cls.env.ref('uom.product_uom_lb')
        cls.manager = cls.make_user('manager', 'group_cw_manager', [cls.company])
        cls.operator = cls.make_user('operator', 'group_cw_operator', [cls.company])
        cls.supervisor = cls.make_user('supervisor', 'group_cw_supervisor', [cls.company])
        cls.auditor = cls.make_user('auditor', 'group_cw_auditor', [cls.company])
        cls.outsider = cls.make_user('outsider', 'base.group_user', [cls.company])
        cls.multi_manager = cls.make_user('multi', 'group_cw_manager', [cls.company, cls.other_company])
        cls.product = cls.make_product('CW Product')
        cls.normal_product = cls.make_product('Normal Product')
        cls.lot_product = cls.make_product('CW Lot', tracking='lot')
        cls.serial_product = cls.make_product('CW Serial', tracking='serial')
        cls.warehouse = cls.make_warehouse(cls.company, 'CWA')
        cls.other_warehouse = cls.make_warehouse(cls.other_company, 'CWB')
        cls.location = cls.warehouse.lot_stock_id
        cls.other_location = cls.other_warehouse.lot_stock_id
        cls.configs = cls.env['gt.cw.config'].with_user(cls.manager).with_context(allowed_company_ids=cls.company.ids)
        cls.weights = cls.env['gt.cw.weight']

    @classmethod
    def make_user(cls, name, group, companies):
        xmlid = group if '.' in group else 'gt_catch_weight_inventory.' + group
        return cls.env['res.users'].with_context(no_reset_password=True).create({
            'name': 'CW ' + name, 'login': 'cw_test_' + name, 'company_id': companies[0].id,
            'company_ids': [Command.set([c.id for c in companies])],
            'group_ids': [Command.set([cls.env.ref(xmlid).id])],
        })

    @classmethod
    def make_product(cls, name, **values):
        return cls.env['product.product'].create(dict({'name': name, 'type': 'consu', 'is_storable': True,
                                                      'uom_id': cls.unit.id}, **values))

    @classmethod
    def make_warehouse(cls, company, code):
        warehouse = cls.env['stock.warehouse'].search([('company_id', '=', company.id)], limit=1)
        return warehouse or cls.env['stock.warehouse'].create({'name': 'CW ' + code, 'code': code, 'company_id': company.id})

    def config_values(self, **values):
        return dict({'product_id': self.product.id, 'company_id': self.company.id,
                     'nominal_weight_per_piece': 10, 'display_weight_uom_id': self.kg.id}, **values)

    def seed_balance(self, **values):
        """Trusted test-only fixture: explicitly skip the deliberate no-posting override."""
        record = self.env['gt.cw.balance']
        return super(ProtectedWeightRecord, record).create(dict({
            'company_id': self.company.id, 'product_id': self.product.id,
            'location_id': self.location.id, 'weight_kg': 10}, **values))

    def seed_ledger(self, **values):
        record = self.env['gt.cw.ledger']
        return super(ProtectedWeightRecord, record).create(dict({
            'company_id': self.company.id, 'product_id': self.product.id,
            'location_id': self.env.ref('stock.stock_location_suppliers').id,
            'location_dest_id': self.location.id, 'weight_kg': 10,
            'event_key': 'cw-test-event', 'transaction_type': 'receipt', 'piece_quantity': 1,
            'original_measurement': 10, 'original_uom_id': self.kg.id, 'user_id': self.env.uid}, **values))

    def assert_weight(self, actual, expected):
        self.assertAlmostEqual(actual, expected, places=9)
