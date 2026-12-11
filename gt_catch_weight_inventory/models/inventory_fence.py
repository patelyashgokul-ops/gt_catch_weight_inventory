"""Fence stock changes before checking whether configuration is operational."""
from odoo import _, api, models
from odoo.exceptions import ValidationError
from .stock_engine import IDENTITY, INPUT
from .inventory_control import atomic


class FencedMove(models.Model):
    _inherit = 'stock.move'

    def _action_done(self, cancel_backorder=False):
        self.env['gt.cw.stock.revision']._acquire([(m.company_id.id, m.product_id.id) for m in self])
        configs = self.env['gt.cw.engine']._configs(self.product_id, self.company_id)
        self.env['gt.cw.metadata']._stock(configs, lines=self.move_line_ids)
        return super()._action_done(cancel_backorder=cancel_backorder)


class FencedMoveLine(models.Model):
    _inherit = 'stock.move.line'

    def write(self, values):
        result = super().write(values)
        if (IDENTITY | INPUT) & values.keys():
            self.env['gt.cw.exception']._invalidate_lines(self)
        return result

    def _action_done(self):
        self.env['gt.cw.stock.revision']._acquire([(l.company_id.id, l.product_id.id) for l in self])
        configs = self.env['gt.cw.engine']._configs(self.product_id, self.company_id)
        self.env['gt.cw.metadata']._stock(configs, lines=self)
        return super()._action_done()


class FencedQuant(models.Model):
    _inherit = 'stock.quant'

    def action_apply_inventory(self, date=None):
        from .inventory_execution import _INVENTORY_EXECUTION
        if _INVENTORY_EXECUTION.get() is None and self.env['gt.cw.engine']._configs(self.product_id, self.company_id):
            raise ValidationError(_('Use Catch-Weight Inventory Adjustments for active products. A standard count requires independently measured weight and manager approval.'))
        return super().action_apply_inventory(date=date)

    @api.model_create_multi
    @atomic
    def create(self, vals_list):
        # Read the same effective defaults that the base ORM will apply later.
        # Do not materialize quantity/count fields into vals: doing so would
        # change the standard inventory-mode creation contract.
        missing = set().union(*({'product_id', 'location_id', 'quantity'} - set(v) for v in vals_list)) if vals_list else set()
        defaults = self.default_get(sorted(missing)) if missing else {}
        identities, guarded = [], []
        for values in vals_list:
            effective = dict(defaults, **values)
            product = self.env['product.product'].browse(effective.get('product_id'))
            location = self.env['stock.location'].browse(effective.get('location_id'))
            count_input = any(name in values or 'default_' + name in self.env.context
                              for name in ('inventory_quantity', 'inventory_quantity_auto_apply'))
            if product and location and (effective.get('quantity') or count_input):
                company = location.company_id or self.env.company
                identities.append((company.id, product.id))
                guarded.append((product, company))
        self.env['gt.cw.stock.revision']._acquire(identities, changed=True)
        for product, company in guarded:
            self._cw_guard(product, company)
        return super().create(vals_list)

    def write(self, values):
        if {'quantity', 'product_id', 'company_id', 'location_id', 'lot_id', 'package_id', 'owner_id'} & values.keys():
            identities = [(q.company_id.id or self.env.company.id, q.product_id.id) for q in self]
            for q in self:
                location = self.env['stock.location'].browse(values.get('location_id')) or q.location_id
                identities.append(((location.company_id or self.env.company).id, values.get('product_id', q.product_id.id)))
            self.env['gt.cw.stock.revision']._acquire(identities, changed=True)
        return super().write(values)

    def unlink(self):
        self.env['gt.cw.stock.revision']._acquire([
            (q.company_id.id or self.env.company.id, q.product_id.id) for q in self if q.quantity], changed=True)
        return super().unlink()

    def _update_available_quantity(self, product_id, location_id, quantity=False, reserved_quantity=False,
                                   lot_id=None, package_id=None, owner_id=None, in_date=None):
        if quantity:
            self.env['gt.cw.stock.revision']._acquire([
                ((location_id.company_id or self.env.company).id, product_id.id)], changed=True)
        return super()._update_available_quantity(product_id, location_id, quantity, reserved_quantity,
                                                  lot_id, package_id, owner_id, in_date)
