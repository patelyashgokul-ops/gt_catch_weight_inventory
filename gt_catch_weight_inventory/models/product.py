from odoo import _, models
from odoo.exceptions import ValidationError


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    def action_cw_configurations(self):
        self.ensure_one()
        action = self.env['ir.actions.actions']._for_xml_id('gt_catch_weight_inventory.action_cw_config')
        action['domain'] = [('product_id.product_tmpl_id', '=', self.id)]
        action['context'] = {'default_company_id': self.env.company.id}
        if len(self.product_variant_ids) == 1:
            action['context']['default_product_id'] = self.product_variant_id.id
        return action

    def write(self, vals):
        protected = {'uom_id', 'tracking', 'is_storable', 'type', 'company_id'}
        if protected & vals.keys():
            self.env['gt.cw.metadata']._acquire(self)
            # Narrow existence check crosses company rules intentionally: never return foreign data.
            # Protect shared templates even when another company's configuration is invisible.
            configs = self.env['gt.cw.config'].sudo().with_context(active_test=False)
            for template in self:
                changed = any((template[key].id if key in ('uom_id', 'company_id') else template[key]) != vals[key]
                              for key in protected & vals.keys())
                domain = [('product_id.product_tmpl_id', '=', template.id)]
                established = configs.search_count(domain, limit=1)
                if changed and not established:
                    established = any(self.env[name].sudo().search_count(domain, limit=1)
                                      for name in ('gt.cw.balance', 'gt.cw.ledger'))
                if changed and established:
                    raise ValidationError(_("Remove unused catch-weight configuration before changing inventory UoM, tracking, company or product type. History must be preserved."))
        return super().write(vals)


class UnitOfMeasure(models.Model):
    _inherit = 'uom.uom'

    def write(self, vals):
        if {'relative_factor', 'relative_uom_id', 'factor'} & vals.keys():
            self.env['gt.cw.metadata']._acquire(self)
            unit = self.env.ref('uom.product_uom_unit')
            mass_ids = [self.env.ref(key).id for key in ('uom.product_uom_kgm', 'uom.product_uom_lb',
                                                       'uom.product_uom_gram', 'uom.product_uom_oz')]
            configs = self.env['gt.cw.config'].sudo().with_context(active_test=False)
            if unit in self and configs.search_count([], limit=1):
                raise ValidationError(_("The piece reference unit is protected by catch-weight configuration."))
            if set(self.ids) & set(mass_ids) and configs.search_count([], limit=1):
                raise ValidationError(_("Configured weight units cannot change their reference or factor."))
        return super().write(vals)


class ProductIdentity(models.Model):
    _inherit = 'product.product'

    def write(self, vals):
        if 'product_tmpl_id' in vals:
            target = self.env['product.template'].browse(vals['product_tmpl_id'])
            self.env['gt.cw.metadata']._acquire(self.product_tmpl_id | target)
            if self.env['gt.cw.config'].sudo().with_context(active_test=False).search_count([
                    ('product_id', 'in', self.ids)], limit=1):
                raise ValidationError(_('Configured product template identity is immutable.'))
        return super().write(vals)
