from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .weight import number


class CatchWeightConfig(models.Model):
    _name = 'gt.cw.config'
    _description = 'Company Catch-Weight Configuration'
    _inherit = ['mail.thread']
    _check_company_auto = True
    _rec_name = 'product_id'

    active = fields.Boolean(default=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company, index=True)
    product_id = fields.Many2one('product.product', required=True, check_company=True, ondelete='restrict', index=True,
                                 domain="[('is_storable', '=', True), '|', ('company_id', '=', False), ('company_id', '=', company_id)]")
    state = fields.Selection([('draft', 'Draft'), ('pending', 'Pending Activation'), ('active', 'Active'),
                              ('archived', 'Archived')], required=True, default='draft', tracking=True)
    display_weight_uom_id = fields.Many2one('uom.uom', required=True, default=lambda self: self.env.ref('uom.product_uom_kgm'),
                                           help='Input and display unit. Internal balances always use KG.')
    nominal_weight_per_piece = fields.Float('Nominal KG per Piece', required=True, digits=(24, 9),
                                            help='Estimate and tolerance reference only; never an actual measurement.')
    minimum_weight_per_piece = fields.Float('Minimum KG per Piece', digits=(24, 9))
    maximum_weight_per_piece = fields.Float('Maximum KG per Piece', digits=(24, 9))
    weight_rounding = fields.Float('Display Rounding', required=True, default=0.01, digits=(24, 9),
                                   help='Positive rounding step in the selected display unit; does not round canonical KG.')
    tolerance_enabled = fields.Boolean()
    tolerance_policy = fields.Selection([('block', 'Block'), ('approval', 'Require Independent Manager Approval')],
                                         required=True, default='block', help='Eligible measured business discrepancies require independent manager review; integrity failures cannot be overridden.')
    activation_date = fields.Datetime(readonly=True)
    configured_by_id = fields.Many2one('res.users', default=lambda self: self.env.user, readonly=True, required=True)
    notes = fields.Text()

    _company_product_unique = models.Constraint('UNIQUE(company_id, product_id)', 'A configuration already exists for this company and product, including archived records.')

    def _authorize(self, companies):
        if self.env.uid != 1 and not self.env.user.has_group('gt_catch_weight_inventory.group_cw_manager'):
            raise AccessError(_("Only Catch-Weight Managers may manage configuration."))
        actor = self if self.env.uid == 1 else self.sudo(False)
        if set(companies) - set(actor.env.companies.ids):
            raise AccessError(_("Configuration company is not authorized in this session."))

    def _has_history(self):
        self.ensure_one()
        domain = [('company_id', '=', self.company_id.id), ('product_id', '=', self.product_id.id)]
        return any(self.env[name].search_count(domain, limit=1)
                   for name in ('gt.cw.balance', 'gt.cw.ledger', 'gt.cw.activation'))

    def _validate_numeric_values(self, values):
        # Validate before Odoo Float conversion/rounding, including import strings.
        for name in ('nominal_weight_per_piece', 'minimum_weight_per_piece',
                     'maximum_weight_per_piece', 'weight_rounding'):
            if name in values:
                number(values[name], zero=name in ('minimum_weight_per_piece', 'maximum_weight_per_piece'))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._authorize([vals.get('company_id', self.env.company.id)])
            self._validate_numeric_values(vals)
            if vals.get('activation_date') or vals.get('state') == 'active':
                raise ValidationError(_("Operational activation requires the verified stock engine and measured opening balances in later phases."))
            vals['configured_by_id'] = self.env.uid
            if not vals.get('active', True) or vals.get('state') == 'archived':
                vals.update(active=False, state='archived')
        self.env['gt.cw.metadata']._configuration(self.env['product.product'].browse([
            v['product_id'] for v in vals_list if v.get('product_id')]))
        self.env['gt.cw.stock.revision']._acquire([
            (v.get('company_id', self.env.company.id), v.get('product_id')) for v in vals_list])
        clean = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_')})
        records = super(CatchWeightConfig, clean).create(vals_list)
        records._validate_configuration()
        return records

    def write(self, vals):
        self._authorize(self.company_id.ids + ([vals['company_id']] if vals.get('company_id') else []))
        self.env['gt.cw.stock.revision']._acquire([(c.company_id.id, c.product_id.id) for c in self])
        self._validate_numeric_values(vals)
        if {'activation_date', 'configured_by_id'} & vals.keys() or vals.get('state') == 'active':
            raise ValidationError(_("Operational activation and activation metadata are unavailable until measured openings and reconciliation are implemented."))
        if set(vals) - {'notes'}:
            for record in self:
                if record._has_history():
                    raise ValidationError(_("Established weight history prevents changing or archiving this configuration."))
        vals = dict(vals)
        if vals.get('active') is False or vals.get('state') == 'archived':
            vals.update(active=False, state='archived')
        elif vals.get('active') is True and 'state' not in vals:
            vals['state'] = 'draft'
        elif vals.get('state') in ('draft', 'pending'):
            vals['active'] = True
        result = super().write(vals)
        self._validate_configuration()
        self.env['gt.cw.inventory']._invalidate_products([(c.company_id.id, c.product_id.id) for c in self])
        return result

    def unlink(self):
        self._authorize(self.company_id.ids)
        self.env['gt.cw.stock.revision']._acquire([(c.company_id.id, c.product_id.id) for c in self])
        if any(record._has_history() or self.env['gt.cw.activation'].search_count([('config_id', '=', record.id)])
               or self.env['stock.quant'].sudo().search_count([
                   ('product_id', '=', record.product_id.id), ('company_id', '=', record.company_id.id),
                   ('quantity', '!=', 0), ('location_id.usage', 'in', ['internal', 'transit'])]) for record in self):
            raise ValidationError(_("Configurations with weight history cannot be deleted."))
        return super().unlink()

    def action_request_pending(self):
        return self.write({'state': 'pending'})

    def action_prepare_opening(self):
        self.ensure_one()
        self._authorize(self.company_id.ids)
        if self.state != 'pending':
            raise ValidationError(_('Request pending activation before preparing opening stock.'))
        return {'type': 'ir.actions.act_window', 'name': _('Opening Balance'),
                'res_model': 'gt.cw.opening', 'view_mode': 'form',
                'context': {'default_config_id': self.id, 'default_company_id': self.company_id.id}}

    def action_reset_draft(self):
        return self.write({'state': 'draft'})

    @api.constrains('company_id', 'product_id', 'display_weight_uom_id', 'nominal_weight_per_piece',
                    'minimum_weight_per_piece', 'maximum_weight_per_piece', 'weight_rounding', 'tolerance_enabled', 'state', 'active')
    def _validate_configuration(self):
        unit = self.env.ref('uom.product_uom_unit')
        service = self.env['gt.cw.weight']
        for record in self:
            if (record.state == 'archived') == record.active:
                raise ValidationError(_("Archived configurations must be inactive; draft and pending configurations must remain enabled."))
            # Public create/write still deny operational activation. Private
            # inventory validation must also validate an already-active config.
            product = record.product_id
            if not product.is_storable or product.type != 'consu':
                raise ValidationError(_("Catch-weight products must be inventory-tracked goods."))
            # Odoo 20 has no per-UoM rounding; only the exact Units reference is supported.
            if product.uom_id != unit or unit.factor != 1 or unit.relative_uom_id:
                raise ValidationError(_("Primary inventory UoM must be Units (whole discrete pieces)."))
            if product.company_id and product.company_id != record.company_id:
                raise ValidationError(_("Product belongs to a different company."))
            service._unit_factor(record.display_weight_uom_id)
            nominal = number(record.nominal_weight_per_piece)
            number(record.weight_rounding)
            low = number(record.minimum_weight_per_piece, zero=not record.tolerance_enabled)
            high = number(record.maximum_weight_per_piece, zero=not record.tolerance_enabled)
            if (low and low > nominal) or (high and high < nominal) or (high and low > high):
                raise ValidationError(_("Tolerance minimum must not exceed nominal; maximum must not be below nominal."))
