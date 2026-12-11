{
    'name': 'Catch-Weight Inventory',
    'version': '20.0.4.1.1',
    'author': 'Golok Technology',
    'maintainer': 'Golok Technology',
    'support': 'patelyash.gokul@gmail.com',
    'category': 'Inventory',
    'license': 'OPL-1',
    'price': 199.0,
    'currency': 'USD',
    'summary': 'Measured openings, reconciliation and independently approved inventory corrections',
    'description': '''Phase 4 inventory controls extend the measured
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
             'views/inventory_control_views.xml', 'views/inventory_ledger_views.xml'],
    'installable': True,
    'application': True,
    'auto_install': False,
}
