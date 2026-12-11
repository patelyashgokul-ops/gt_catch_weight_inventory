"""MVCC fences for metadata capable of rewriting measured stock identity.

Only affected CW dimensions are fenced during stock execution. Ordinary products
retain the standard dimension path; configuration creation fences its references
before publishing a configuration, including when none previously existed.
"""
from odoo import models


class MetadataFence(models.AbstractModel):
    _name = 'gt.cw.metadata'
    _description = 'Private Stock Identity Metadata Fence'

    def _before_change(self, records):
        field = {'stock.location': 'location_id', 'stock.lot': 'lot_id',
                 'stock.package': 'package_id'}.get(records._name)
        if not field:
            return []
        quants = self.env['stock.quant'].sudo().search([(field, 'in', records.ids)])
        balances = self.env['gt.cw.balance'].sudo().search([(field, 'in', records.ids)])
        line_domain = [(field, 'in', records.ids)]
        if field == 'location_id':
            line_domain = ['|', ('location_id', 'in', records.ids), ('location_dest_id', 'in', records.ids)]
        elif field == 'package_id':
            line_domain = ['|', ('package_id', 'in', records.ids), ('result_package_id', 'in', records.ids)]
        lines = self.env['stock.move.line'].sudo().search([('state', 'not in', ['done', 'cancel'])] + line_domain)
        identities = sorted({(r.company_id.id, r.product_id.id) for r in quants
                             if r.company_id} | {(r.company_id.id, r.product_id.id) for r in balances}
                            | {(r.company_id.id, r.product_id.id) for r in lines})
        self.env['gt.cw.stock.revision']._acquire(identities)
        return identities

    def _after_change(self, identities):
        self.env['gt.cw.stock.revision']._acquire(identities, changed=True)

    def _acquire(self, *recordsets):
        allowed = {'product_template', 'uom_uom', 'stock_location', 'stock_lot', 'stock_package'}
        keys = set()
        for records in recordsets:
            if records._table not in allowed:
                raise ValueError('Unsupported metadata fence')
            keys.update((records._table, identifier) for identifier in records.ids)
        self.env.flush_all()
        for table, identifier in sorted(keys):
            # Identifiers come exclusively from the fixed internal allowlist.
            # A row-version write forces an old RR snapshot to retry after waiting.
            self.env.cr.execute('UPDATE %s SET id=id WHERE id=%%s' % table, [identifier])
        self.env.invalidate_all()

    def _configuration(self, products):
        units = self.env['uom.uom'].browse([self.env.ref(key).id for key in
            ('uom.product_uom_unit', 'uom.product_uom_gram', 'uom.product_uom_oz',
             'uom.product_uom_kgm', 'uom.product_uom_lb')])
        self._acquire(products.product_tmpl_id, units)

    def _stock(self, configs, lines=None, controls=None):
        if not configs:
            return
        domain = [('product_id', 'in', configs.product_id.ids),
                  ('company_id', 'in', configs.company_id.ids + [False])]
        # Narrow technical existence query, never returned to a caller.
        quants = self.env['stock.quant'].sudo().search(domain)
        balances = self.env['gt.cw.balance'].sudo().search(domain[:-1] + [
            ('company_id', 'in', configs.company_id.ids)])
        locations = quants.location_id | balances.location_id
        lots = quants.lot_id | balances.lot_id
        packages = quants.package_id | balances.package_id
        if lines:
            locations |= lines.location_id | lines.location_dest_id
            lots |= lines.lot_id
            packages |= lines.package_id | lines.result_package_id
        if controls:
            locations |= controls.location_id
            lots |= controls.lot_id
            packages |= controls.package_id
        self._acquire(locations, lots, packages)
