"""Protect dimensions whose mutation could rewrite operational stock identity."""
from odoo import _, models
from odoo.exceptions import ValidationError

from .stock_engine import _QUANT_SCOPE


class StockLot(models.Model):
    _inherit = 'stock.lot'

    def write(self, vals):
        if {'product_id', 'company_id', 'name'} & vals.keys():
            if any(self.env[model].sudo().search_count([('lot_id', 'in', self.ids)], limit=1)
                   for model in ('gt.cw.balance', 'gt.cw.ledger')):
                raise ValidationError(_('Lot/serial identity with catch-weight history is immutable.'))
        return super().write(vals)


class StockLocation(models.Model):
    _inherit = 'stock.location'

    def write(self, vals):
        if {'usage', 'company_id', 'scrap_location'} & vals.keys():
            if (self.env['gt.cw.balance'].sudo().search_count([('location_id', 'in', self.ids)], limit=1)
                    or self.env['gt.cw.ledger'].sudo().search_count([
                        '|', ('location_id', 'in', self.ids), ('location_dest_id', 'in', self.ids)], limit=1)):
                raise ValidationError(_('Locations with catch-weight stock or history cannot change inventory identity.'))
        return super().write(vals)


class StockPackage(models.Model):
    _inherit = 'stock.package'

    def write(self, vals):
        dimensions = {'location_id', 'company_id', 'parent_package_id', 'package_dest_id', 'child_package_ids'} & vals.keys()
        changed = any(name == 'child_package_ids' or package[name].id != vals[name]
                      for package in self for name in dimensions)
        if changed:
            products = self.contained_quant_ids.product_id
            historical = self.env['gt.cw.balance'].sudo().search_count([('package_id', 'in', self.ids)], limit=1)
            if historical or self.env['gt.cw.engine']._configs(products):
                nesting = any(name == 'child_package_ids' or package[name].id != vals[name]
                    for package in self for name in dimensions & {'parent_package_id', 'package_dest_id', 'child_package_ids'})
                if not _QUANT_SCOPE.get() or nesting:
                    raise ValidationError(_('Standalone catch-weight package relocation, reassignment and nesting are unsupported.'))
        return super().write(vals)
