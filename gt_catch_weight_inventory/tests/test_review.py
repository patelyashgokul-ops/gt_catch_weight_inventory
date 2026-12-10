from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tools.safe_eval import safe_eval

from .common import CatchWeightCase


@tagged('post_install', '-at_install', 'gt_cw_review')
class TestReview(CatchWeightCase):
    def test_piece_cache_follows_standard_quant_changes(self):
        quant = self.env['stock.quant']
        quant._update_available_quantity(self.product, self.location, 3)
        balance = self.seed_balance().with_user(self.auditor)
        self.assertEqual(balance.piece_quantity, 3)
        quant._update_available_quantity(self.product, self.location, 2)
        self.assertEqual(balance.piece_quantity, 5)

    def test_conversion_rejects_unrepresentable_numbers(self):
        for method, args in ((self.weights._to_kg, ('1e1000000', self.kg)),
                             (self.weights._from_kg, ('1e9999', self.kg)),
                             (self.weights._from_kg, (1, self.kg, '1e-100'))):
            with self.subTest(method=method.__name__, args=args), self.assertRaises(ValidationError):
                method(*args)
        self.assertFalse(self.weights._within_tolerance('1.0000000005', 1, 1, 1))

    def test_search_filter_without_company_context(self):
        from lxml import etree

        for model in ('config', 'balance', 'ledger'):
            view = self.env.ref('gt_catch_weight_inventory.view_cw_' + model + '_search')
            arch = etree.fromstring(self.env['gt.cw.' + model].get_view(view.id, 'search')['arch'])
            expression = arch.xpath("//filter[@name='current_company']")[0].get('domain')
            for context in ({}, {'allowed_company_ids': []}, {'allowed_company_ids': (self.company | self.other_company).ids}):
                domain = safe_eval(expression, {'context': context})
                self.env['gt.cw.' + model].search(domain)
                expected = self.company.id if context.get('allowed_company_ids') else False
                self.assertEqual(domain, [('company_id', '=', expected)])
