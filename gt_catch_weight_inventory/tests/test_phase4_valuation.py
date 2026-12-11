"""Optional stock_account integration, executed in the dedicated valuation run."""
from odoo.exceptions import AccessError
from odoo.tests import tagged

from .test_inventory_execution import TestInventoryExecution


@tagged('post_install', '-at_install', 'gt_cw_valuation')
class TestPhase4Valuation(TestInventoryExecution):
    def setUp(self):
        if 'value' not in self.env['stock.move']._fields:
            self.skipTest('Executed separately with standard Community stock_account installed')
        super().setUp()
        if not self.company.account_stock_valuation_id:
            self.env['account.chart.template']._load('generic_coa', self.company, install_demo=False)
        category = self.env['product.category'].create({'name': 'P4 Real-Time Standard Cost',
            'property_cost_method': 'standard', 'property_valuation': 'real_time'})
        self.product.write({'categ_id': category.id, 'standard_price': 10})
        self.normal_product.write({'categ_id': category.id, 'standard_price': 10})
        self.loss = self.product.with_company(self.company).property_stock_inventory
        self.loss.valuation_account_id = self.company.account_stock_valuation_id.account_stock_variation_id
        self.assertTrue(self.loss.valuation_account_id)
        self.assertTrue(self.company.account_stock_journal_id)

    def _ordinary_count(self, product, quantity):
        quant = self.env['stock.quant'].with_context(inventory_mode=True).create({
            'product_id': product.id, 'location_id': self.location.id, 'inventory_quantity': quantity})
        quant.action_apply_inventory()
        return self.env['stock.move'].search([('product_id', '=', product.id), ('is_inventory', '=', True)], order='id desc', limit=1)

    def test_p4_opening_weight_correction_and_standard_financial_delta(self):
        opening_move = self._ordinary_count(self.product, 100)
        self.assertEqual(opening_move.value, 1000)
        self.assertEqual(opening_move.account_move_id.state, 'posted')
        financial_before = self.env['account.move'].search_count([('company_id', '=', self.company.id)])
        standard_moves_before = self.env['stock.move'].search_count([('product_id', '=', self.product.id)])
        self.activate(0, 986.5)
        self.assertEqual(self.env['stock.move'].search_count([('product_id', '=', self.product.id)]), standard_moves_before)
        self.assertEqual(self.env['account.move'].search_count([('company_id', '=', self.company.id)]), financial_before)
        self.assertEqual(self.product.total_value, 1000)
        weight = self.adjustment(100, 983.2)
        weight.with_user(self.manager).action_post()
        self.assertFalse(weight.line_ids.stock_move_id)
        self.assertEqual(self.product.total_value, 1000)
        self.assertEqual(self.env['account.move'].search_count([('company_id', '=', self.company.id)]), financial_before)
        dual = self.adjustment(98, 965.8, 'dual')
        dual.with_user(self.manager).action_post()
        # Posting keeps the warehouse actor's standard accounting permissions.
        # Inspect journal entries as the separately authorized test administrator.
        move = dual.line_ids.stock_move_id.with_env(self.env)
        self.assertEqual(move.value, -20)
        self.assertEqual(move.account_move_id.state, 'posted')
        lines = move.account_move_id.line_ids
        self.assertEqual(sum(lines.mapped('debit')), 20)
        self.assertEqual(sum(lines.mapped('credit')), 20)
        self.assertEqual(move.company_currency_id, self.company.currency_id)
        self.assertEqual(move._fields['value'].currency_field, 'company_currency_id')
        self.assertEqual(self.product.total_value, 980)
        normal_in = self._ordinary_count(self.normal_product, 100)
        quant = self.env['stock.quant'].search([('product_id', '=', self.normal_product.id), ('location_id', '=', self.location.id)])
        quant.with_context(inventory_mode=True).write({'inventory_quantity': 98})
        quant.action_apply_inventory()
        normal_out = self.env['stock.move'].search([('product_id', '=', self.normal_product.id)], order='id desc', limit=1)
        self.assertEqual(normal_out.value, move.value)
        self.assertEqual(sum(normal_out.account_move_id.line_ids.mapped('debit')), sum(lines.mapped('debit')))
        self.assertEqual(self.normal_product.total_value, self.product.total_value)

    def test_p4_core_accounting_sudo_does_not_grant_catch_weight_role(self):
        self.activate(0, 0)
        stock_only = self.make_user('valuation_stock_only', 'stock.group_stock_user', [self.company])
        unused, move, line = self.operation(10, 99)
        with self.assertRaises(AccessError):
            move.with_user(stock_only)._action_done()
        self.assert_stock(self.location, 0, 0)
        self.assertFalse(line.cw_ledger_id)
        move.with_user(self.manager)._action_done()
        self.assert_stock(self.location, 10, 99)
