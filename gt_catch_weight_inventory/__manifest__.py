{
    'name': 'Catch-Weight Inventory',
    'version': '20.0.4.0.0',
    'author': 'Golok Technology',
    'maintainer': 'Golok Technology',
    'support': 'patelyash.gokul@gmail.com',
    'category': 'Inventory',
    'license': 'OPL-1',
    'price': 199.0,
    'currency': 'USD',
    'summary': 'Advanced measured stock operations; production activation disabled',
    'description': '''Phase 3 transactional engine for independently measured
receipts, deliveries, internal transfers, lots, serials, packages, strict returns,
backorders and scrap, with immutable history and protected canonical balances.
Production activation remains disabled pending measured opening balances,
reconciliation and exception workflows. Transparent push routes and transit remain unsupported.
Standard Odoo remains authoritative for pieces, reservations and valuation.''',
    'depends': ['stock', 'mail'],
    'data': ['security/cw_security.xml', 'security/ir.access.csv',
             'views/cw_views.xml', 'views/product_views.xml', 'views/stock_views.xml', 'views/inventory_control_views.xml'],
    'installable': True,
    'application': True,
    'auto_install': False,
}
