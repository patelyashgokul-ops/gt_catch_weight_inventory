"""Saved-document editability must agree with the server's public write contract."""
from lxml import etree
from odoo.tests import tagged
from .common import CatchWeightCase


@tagged('post_install', '-at_install', 'gt_cw_release_ui')
class TestReleaseUI(CatchWeightCase):
    def test_saved_request_identity_fields_match_server_contract(self):
        for xmlid, names in [
            ('view_cw_opening_form', ['company_id', 'config_id']),
            ('view_cw_adjustment_form', ['company_id', 'config_id', 'adjustment_type', 'reversal_of_id']),
            ('view_cw_exception_form', ['company_id', 'config_id', 'move_line_id']),
            ('view_cw_reconciliation_form', ['name', 'company_id', 'config_id', 'warehouse_id',
                'location_id', 'lot_id', 'package_id', 'assigned_user_id'])]:
            view = self.env.ref('gt_catch_weight_inventory.' + xmlid)
            for user in (self.operator, self.supervisor, self.manager, self.auditor):
                arch = etree.fromstring(self.env[view.model].with_user(user).get_view(view.id, 'form')['arch'])
                for name in names:
                    elements = arch.xpath('//sheet/group/field[@name="%s"]' % name)
                    self.assertEqual(len(elements), 1, (xmlid, name))
                    expression = elements[0].get('readonly', 'False')
                    self.assertTrue(eval(expression, {'__builtins__': {}}, {'id': 123}), (xmlid, name))
                    self.assertFalse(eval(expression, {'__builtins__': {}}, {'id': False}), (xmlid, name))
