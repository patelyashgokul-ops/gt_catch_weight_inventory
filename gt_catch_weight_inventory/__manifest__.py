{
    'name': 'Catch-Weight Inventory',
    'version': '20.0.2.0.0',
    'author': 'Golok Technology',
    'maintainer': 'Golok Technology',
    'support': 'patelyash.gokul@gmail.com',
    'category': 'Inventory',
    'license': 'OPL-1',
    'price': 199.0,
    'currency': 'USD',
    'summary': 'Measured receipt and delivery engine; production activation disabled',
    'description': '''Phase 2 transactional engine for independently measured
receipt and delivery weights, immutable history and protected canonical balances.
Production activation remains disabled pending measured opening balances,
reconciliation and exception workflows. Advanced stock routes are unsupported.
Standard Odoo remains authoritative for pieces, reservations and valuation.''',
    'depends': ['stock', 'mail'],
    'data': ['security/cw_security.xml', 'security/ir.access.csv',
             'views/cw_views.xml', 'views/product_views.xml', 'views/stock_views.xml'],
    'installable': True,
    'application': True,
    'auto_install': False,
}
