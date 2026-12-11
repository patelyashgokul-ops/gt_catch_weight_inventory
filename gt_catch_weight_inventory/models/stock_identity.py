"""Protect dimensions whose mutation could rewrite operational stock identity."""
from odoo import _, api, models
from odoo.exceptions import ValidationError

from .stock_engine import _QUANT_SCOPE


class StockLot(models.Model):
    _inherit = 'stock.lot'

    def write(self, vals):
        identities = []
        if {'product_id', 'company_id', 'name'} & vals.keys():
            identities = self.env['gt.cw.metadata']._before_change(self)
            self.env['gt.cw.metadata']._acquire(self)
            if any(self.env[model].sudo().search_count([('lot_id', 'in', self.ids)], limit=1)
                   for model in ('gt.cw.balance', 'gt.cw.ledger')):
                raise ValidationError(_('Lot/serial identity with catch-weight history is immutable.'))
        result = super().write(vals)
        if identities:
            self.env['gt.cw.metadata']._after_change(identities)
        return result


class StockLocation(models.Model):
    _inherit = 'stock.location'

    def write(self, vals):
        identities = []
        if {'usage', 'company_id', 'scrap_location', 'location_id', 'active'} & vals.keys():
            affected = self.search([('id', 'child_of', self.ids)])
            identities = self.env['gt.cw.metadata']._before_change(affected)
            self.env['gt.cw.metadata']._acquire(affected)
            if (self.env['gt.cw.balance'].sudo().search_count([('location_id', 'in', affected.ids)], limit=1)
                    or self.env['gt.cw.ledger'].sudo().search_count([
                        '|', ('location_id', 'in', affected.ids), ('location_dest_id', 'in', affected.ids)], limit=1)):
                raise ValidationError(_('Locations with catch-weight stock or history cannot change inventory identity.'))
        result = super().write(vals)
        if identities:
            self.env['gt.cw.metadata']._after_change(identities)
        return result


class StockPackage(models.Model):
    _inherit = 'stock.package'

    def _cw_protected_identity(self):
        if self.env['gt.cw.balance'].sudo().search_count([('package_id', 'in', self.ids)], limit=1):
            return True
        quants = self.contained_quant_ids
        configs = self.env['gt.cw.engine']._configs(quants.product_id, quants.company_id)
        operational = {(config.company_id.id, config.product_id.id) for config in configs}
        # A shared product may be ordinary stock in another company. Match exact
        # quant pairs, not a cross-product of all products/companies in a package.
        return any((quant.company_id.id, quant.product_id.id) in operational for quant in quants)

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
        identities = []
        if targets:
            identities = self.env['gt.cw.metadata']._before_change(targets)
            self.env['gt.cw.metadata']._acquire(targets)
        if targets and targets._cw_protected_identity():
            raise ValidationError(_('Nesting packages into a catch-weight container is unsupported.'))
        with self.env.cr.savepoint():
            result = super().create(vals_list)
            if identities:
                self.env['gt.cw.metadata']._after_change(identities)
            return result

    def write(self, vals):
        identities = []
        if {'location_id', 'company_id', 'parent_package_id', 'package_dest_id', 'child_package_ids'} & vals.keys():
            targets = self
            for name in ('parent_package_id', 'package_dest_id'):
                if vals.get(name):
                    targets |= self.browse(vals[name])
            identities = self.env['gt.cw.metadata']._before_change(targets)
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
        result = super().write(vals)
        if identities:
            self.env['gt.cw.metadata']._after_change(identities)
        return result
