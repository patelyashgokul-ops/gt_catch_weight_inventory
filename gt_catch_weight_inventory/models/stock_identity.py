"""Protect dimensions whose mutation could rewrite operational stock identity."""
from odoo import _, api, models
from odoo.exceptions import ValidationError

from .stock_engine import _QUANT_SCOPE


class StockLot(models.Model):
    _inherit = 'stock.lot'

    def write(self, vals):
        if {'product_id', 'company_id', 'name'} & vals.keys():
            self.env['gt.cw.metadata']._acquire(self)
            if any(self.env[model].sudo().search_count([('lot_id', 'in', self.ids)], limit=1)
                   for model in ('gt.cw.balance', 'gt.cw.ledger')):
                raise ValidationError(_('Lot/serial identity with catch-weight history is immutable.'))
        return super().write(vals)


class StockLocation(models.Model):
    _inherit = 'stock.location'

    def write(self, vals):
        if {'usage', 'company_id', 'scrap_location', 'location_id', 'active'} & vals.keys():
            affected = self.search([('id', 'child_of', self.ids)])
            self.env['gt.cw.metadata']._acquire(affected)
            if (self.env['gt.cw.balance'].sudo().search_count([('location_id', 'in', affected.ids)], limit=1)
                    or self.env['gt.cw.ledger'].sudo().search_count([
                        '|', ('location_id', 'in', affected.ids), ('location_dest_id', 'in', affected.ids)], limit=1)):
                raise ValidationError(_('Locations with catch-weight stock or history cannot change inventory identity.'))
        return super().write(vals)


class StockPackage(models.Model):
    _inherit = 'stock.package'

    def _cw_protected_identity(self):
        return (self.env['gt.cw.balance'].sudo().search_count([('package_id', 'in', self.ids)], limit=1)
                or bool(self.env['gt.cw.engine']._configs(self.contained_quant_ids.product_id)))

    @api.model_create_multi
    def create(self, vals_list):
        # The destination container is affected even when the new child is empty
        # or contains only ordinary stock. Context defaults follow the same guard.
        targets = self.browse()
        for vals in vals_list:
            for name in ('parent_package_id', 'package_dest_id'):
                target_id = vals.get(name, self.env.context.get('default_' + name))
                if target_id:
                    targets |= self.browse(target_id)
        if targets:
            self.env['gt.cw.metadata']._acquire(targets)
        if targets and targets._cw_protected_identity():
            raise ValidationError(_('Nesting packages into a catch-weight container is unsupported.'))
        with self.env.cr.savepoint():
            return super().create(vals_list)

    def write(self, vals):
        if {'location_id', 'company_id', 'parent_package_id', 'package_dest_id', 'child_package_ids'} & vals.keys():
            targets = self
            for name in ('parent_package_id', 'package_dest_id'):
                if vals.get(name):
                    targets |= self.browse(vals[name])
            self.env['gt.cw.metadata']._acquire(targets)
        dimensions = {'location_id', 'company_id', 'parent_package_id', 'package_dest_id', 'child_package_ids'} & vals.keys()
        changed = any(name == 'child_package_ids' or package[name].id != vals[name]
                      for package in self for name in dimensions)
        if changed:
            affected = self
            for name in ('parent_package_id', 'package_dest_id'):
                if vals.get(name):
                    affected |= self.browse(vals[name])
            if affected._cw_protected_identity():
                nesting = any(name == 'child_package_ids' or package[name].id != vals[name]
                    for package in self for name in dimensions & {'parent_package_id', 'package_dest_id', 'child_package_ids'})
                if not _QUANT_SCOPE.get() or nesting:
                    raise ValidationError(_('Standalone catch-weight package relocation, reassignment and nesting are unsupported.'))
        return super().write(vals)
