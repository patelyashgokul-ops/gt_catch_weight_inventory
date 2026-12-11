"""Actual ordinary/full/partial/backorder delivery PDF matrix."""
import io
import logging
import secrets
from pathlib import Path
from time import perf_counter

from odoo.tests import tagged
from odoo.tests.common import HttpCase
from odoo.tools.pdf import PdfReader
from odoo.addons.http_routing.tests.common import MockRequest
from .common import CatchWeightCase
from .test_inventory_execution import TestInventoryExecution

_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install', 'gt_cw_release')
class TestReleasePDF(CatchWeightCase, HttpCase):
    activate = TestInventoryExecution.activate
    operation = TestInventoryExecution.operation
    complete = TestInventoryExecution.complete
    stock = TestInventoryExecution.stock
    assert_stock = TestInventoryExecution.assert_stock

    def setUp(self):
        super().setUp()
        self.supplier = self.env.ref('stock.stock_location_suppliers')
        self.customer = self.env.ref('stock.stock_location_customers')
        self.config = self.configs.create(self.config_values())
        self.config.action_request_pending()
        self.customer_partner = self.env['res.partner'].create({'name': 'Release Customer Ltd',
            'street': '24 Measurement Road', 'city': 'Demo City'})

    def delivery_picking(self):
        return self.env['stock.picking'].create({'company_id': self.company.id,
            'picking_type_id': self.warehouse.out_type_id.id, 'partner_id': self.customer_partner.id,
            'location_id': self.location.id, 'location_dest_id': self.customer.id})

    def test_release_actual_delivery_pdf_matrix(self):
        self.activate(0, 0)
        self.complete(100, 986.5)
        full, move, line = self.complete(30, 294.7, source=self.location, dest=self.customer, picking=self.delivery_picking())
        partial, move, line = self.operation(2, 19.8, source=self.location, dest=self.customer, demand=5, picking=self.delivery_picking())
        action = partial.button_validate()
        self.env[action['res_model']].with_context(action['context']).create({}).process()
        backorder = partial.backorder_ids
        self.assertEqual(len(backorder), 1)
        self.assertFalse(backorder.move_line_ids.cw_measured_at)
        backorder.move_ids.quantity = 3
        backorder.move_ids.picked = True
        backorder.move_line_ids.with_user(self.operator).write({'cw_actual_weight': 29.7})
        backorder.button_validate()
        unused, move, line = self.operation(5, None, product=self.normal_product)
        move._action_done()
        ordinary, move, line = self.operation(5, None, product=self.normal_product,
                                             source=self.location, dest=self.customer, picking=self.delivery_picking())
        move._action_done()
        self.assertFalse(line.cw_ledger_id)
        password = secrets.token_urlsafe(24)
        self.operator.write({'password': password})
        reports = self.env['ir.actions.report'].with_user(self.operator)
        self.env['ir.config_parameter'].set_str('report.url', self.base_url())
        folder = Path(__file__).resolve().parents[1] / '.test/release/pdfs'
        folder.mkdir(parents=True, exist_ok=True)
        session = self.authenticate(self.operator.login, password)
        for name, picking, expected in [('full', full, '294.70'), ('partial', partial, '19.80'),
                                         ('backorder', backorder, '29.70'), ('ordinary', ordinary, None)]:
            start = perf_counter()
            with MockRequest(reports.env) as request:
                request.session = session
                pdf, kind = reports.with_context(force_report_rendering=True)._render_qweb_pdf(
                    'stock.action_report_delivery', picking.ids)
            self.assertTrue(pdf.startswith(b'%PDF'))
            reader = PdfReader(io.BytesIO(pdf))
            text = '\n'.join(p.extract_text() for p in reader.pages)
            self.assertIn('Release Customer Ltd', text)
            self.assertIn('24 Measurement Road', text)
            self.assertIn(self.company.name, text)
            if expected:
                self.assertIn('Catch-weight delivery details', text)
                self.assertIn(expected, text)
            else:
                self.assertIn('Normal Product', text)
                self.assertNotIn('Catch-weight delivery details', text)
            self.assertNotIn('Opening independently measured inventory', text)
            (folder / ('delivery_' + name + '.pdf')).write_bytes(pdf)
            _logger.info('RELEASE PDF actual: %s bytes=%s pages=%s seconds=%.3f expected_KG=%s',
                         name, len(pdf), len(reader.pages), perf_counter()-start, expected)
