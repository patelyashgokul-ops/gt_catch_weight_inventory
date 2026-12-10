{
    'name': 'Catch-Weight Inventory',
    'version': '20.0.1.0.0',
    'author': 'Golok Technology',
    'maintainer': 'Golok Technology',
    'support': 'patelyash.gokul@gmail.com',
    'category': 'Inventory/Inventory',
    'license': 'OPL-1',
    'price': 199.0,
    'currency': 'USD',
    'summary': 'Company-specific catch-weight configuration and protected weight foundations',
    'description': '''Phase 1 foundation for independently measured catch weights.
Configure piece-based stock products and kilogram/pound display preferences.
Operational activation, weight posting, reservations by weight, invoicing by
weight, valuation changes and opening balances are not available in this phase.''',
    'depends': ['stock', 'mail'],
    'data': ['security/cw_security.xml', 'security/ir.model.access.csv',
             'views/cw_views.xml', 'views/product_views.xml'],
    'installable': True,
    'application': True,
    'auto_install': False,
}
