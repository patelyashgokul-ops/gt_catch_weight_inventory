{
    'name': 'Catch-Weight Inventory',
    'version': '20.0.6.0.0',
    'author': 'Golok Technology',
    'maintainer': 'Golok Technology',
    'support': 'patelyash.gokul@gmail.com',
    'category': 'Inventory',
    'license': 'OPL-1',
    'price': 199.0,
    'currency': 'USD',
    'live_test_url': 'mailto:patelyash.gokul@gmail.com?subject=Schedule%20Demo%20-%20Catch-Weight%20Inventory&body=Hello%20Golok%20Technology%2C%0A%0AI%20would%20like%20to%20schedule%20a%20demo%20of%20Catch-Weight%20Inventory.%0A%0APlease%20share%20the%20available%20demo%20arrangements.%0A%0AThank%20you.',
    'summary': 'Measured stock, authorized dashboards, reporting and independent inventory controls',
    'description': '''Catch-weight dashboards, current-stock registers,
historical variance analysis, secure CSV export and delivery-slip details
extend the immutable measured stock engine. Inventory controls extend the measured
stock engine with opening preparation, reconciliation, independent review,
weight exceptions and exact standard inventory adjustment integration.
The transactional engine supports independently measured
receipts, deliveries, internal transfers, lots, serials, packages, strict returns,
backorders and scrap, with immutable history and protected canonical balances.
Production activation requires verified measured opening stock and independent manager approval.
Transparent push routes and transit remain unsupported.
Standard Odoo remains authoritative for pieces, reservations and valuation.''',
    'depends': ['stock', 'mail'],
    'data': ['security/cw_security.xml', 'security/ir.access.csv',
             'views/cw_views.xml', 'views/product_views.xml', 'views/stock_views.xml',
             'views/inventory_control_views.xml', 'views/inventory_ledger_views.xml',
             'views/reporting_views.xml', 'report/delivery_slip.xml'],
    'assets': {'web.assets_backend': [
        'gt_catch_weight_inventory/static/src/reporting/dashboard.js',
        'gt_catch_weight_inventory/static/src/reporting/dashboard.xml',
        'gt_catch_weight_inventory/static/src/reporting/dashboard.scss',
    ]},
    'installable': True,
    'application': True,
    'auto_install': False,
}
