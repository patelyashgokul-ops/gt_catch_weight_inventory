"""Non-interfering Odoo headless browser checks; never Computer Use.

The core harness creates a separate temporary Chrome profile with --headless.
It does not attach to any existing browser or use the interactive desktop.
"""
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tests.common import ChromeBrowser, HttpCase

from .common import CatchWeightCase
from .test_inventory_execution import TestInventoryExecution


@tagged('post_install', '-at_install', 'gt_cw_phase5_browser', '-standard')
class TestReportingBrowser(CatchWeightCase, HttpCase):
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

    def _headless(self, action, code, user=None):
        user = user or self.auditor
        user.write({'password': user.login})
        original = ChromeBrowser._wait_code_ok

        def capture(browser, *args, **kwargs):
            result = original(browser, *args, **kwargs)
            future = browser.take_screenshot(prefix='phase5_')
            if future:
                future.result(timeout=20)
            return result

        # Core success screenshots are optional; explicitly retain actual evidence.
        with patch.object(ChromeBrowser, '_wait_code_ok', capture):
            self.browser_js('/odoo/action-%s' % self.env.ref(action).id, code,
                            login=user.login, timeout=120, watch=False, debug=False)

    def test_p5_headless_dashboard_filters_and_empty_history(self):
        self.activate(0, 0)
        self.complete(10, 99)
        self._headless('gt_catch_weight_inventory.action_cw_dashboard', """
            (async () => {
                const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
                const wait = async predicate => {
                    for (let i = 0; i < 300; i++) { if (predicate()) return; await pause(200); }
                    throw new Error('Dashboard condition timed out: ' + document.body.innerText);
                };
                const values = () => [...document.querySelectorAll('.cw-kpis strong')].map(e => e.textContent.trim());
                await wait(() => document.querySelectorAll('.cw-kpis strong').length === 6);
                if (values()[0] !== '1' || values()[1] !== '10' || !values()[2].startsWith('99')) {
                    throw new Error('Incorrect actual dashboard values: ' + values());
                }
                const change = (name, value) => {
                    const input = document.querySelector('[name="' + name + '"]');
                    input.value = value; input.dispatchEvent(new Event('change', {bubbles: true}));
                };
                change('date_from', '2000-01-01'); change('date_to', '2000-01-31');
                document.querySelector('.o_gt_cw_dashboard form').requestSubmit();
                await wait(() => document.body.innerText.includes('No posted movements for this period.'));
                if (values()[1] !== '10' || !values()[2].startsWith('99')) throw new Error('Date changed current stock');
                document.querySelector('.o_gt_cw_dashboard header button').click();
                await wait(() => document.querySelectorAll('.cw-kpis strong').length === 6 &&
                    !document.querySelector('[name=date_from]').value && document.body.innerText.toLowerCase().includes('receipt'));
                change('unit', 'lb'); document.querySelector('.o_gt_cw_dashboard form').requestSubmit();
                await wait(() => values()[2]?.includes('LB'));
                if (!values()[2].startsWith('218.26')) throw new Error('LB display does not match canonical total: ' + values()[2]);
                document.querySelector('.o_gt_cw_dashboard header button').click();
                await wait(() => values()[2]?.includes('KG'));
                console.log('test successful');
            })();
        """)

    def test_p5_headless_authorized_drilldown(self):
        self.activate(0, 0)
        self.complete(10, 99)
        self._headless('gt_catch_weight_inventory.action_cw_dashboard', """
            (async () => {
                const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
                const wait = async predicate => {
                    for (let i = 0; i < 300; i++) { if (predicate()) return; await pause(200); }
                    throw new Error('Drill-down condition timed out: ' + document.body.innerText);
                };
                await wait(() => document.querySelector('.cw-kpis button'));
                document.querySelector('.cw-kpis button').click();
                await wait(() => document.querySelector('.o_data_row'));
                if (!document.querySelector('.o_list_view').textContent.includes('CW Product')) throw new Error('Wrong product domain');
                document.querySelector('.o_data_row .o_data_cell').click();
                await wait(() => document.querySelector('.o_form_view [name=nominal_weight_per_piece]'));
                if (document.querySelector('.o_form_view [name=nominal_weight_per_piece] input:not([readonly]):not([disabled])')) {
                    throw new Error('Auditor gained editable configuration');
                }
                console.log('test successful');
            })();
        """)

    def test_p5_headless_empty_dashboard(self):
        self._headless('gt_catch_weight_inventory.action_cw_dashboard', """
            (async () => {
                for (let i = 0; i < 300; i++) {
                    if (document.querySelectorAll('.cw-kpis strong').length === 6) break;
                    await new Promise(resolve => setTimeout(resolve, 200));
                }
                if (!document.body.innerText.includes('No authorized current stock for these filters.')) {
                    throw new Error('Missing valid empty dashboard state: ' + document.body.innerText);
                }
                if (document.body.innerText.includes('Report unavailable.')) throw new Error('Empty data was treated as failure');
                console.log('test successful');
            })();
        """)
