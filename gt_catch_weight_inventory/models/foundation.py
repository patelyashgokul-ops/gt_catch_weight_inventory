import uuid

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .weight import number


class ProtectedWeightRecord(models.AbstractModel):
    _name = 'gt.cw.protected'
    _description = 'Protected Weight Foundation'
    _check_company_auto = True

    company_id = fields.Many2one('res.company', required=True, index=True, ondelete='restrict')
    product_id = fields.Many2one('product.product', required=True, check_company=True, index=True, ondelete='restrict')
    lot_id = fields.Many2one('stock.lot', check_company=True, ondelete='restrict', index=True)
    weight_kg = fields.Float('Actual Weight (KG)', required=True, digits=(24, 9))
    display_weight = fields.Float('Actual Display Weight', compute='_compute_display_weight', compute_sudo=False,
                                  digits=(24, 9), aggregator=None)
    display_weight_uom_id = fields.Many2one('uom.uom', compute='_compute_display_weight', compute_sudo=False)

    @api.depends('company_id', 'product_id', 'weight_kg')
    def _compute_display_weight(self):
        configs = self.env['gt.cw.config'].with_context(active_test=False).search([
            ('company_id', 'in', self.company_id.ids), ('product_id', 'in', self.product_id.ids)])
        by_identity = {(config.company_id.id, config.product_id.id): config for config in configs}
        for record in self:
            config = by_identity.get((record.company_id.id, record.product_id.id), self.env['gt.cw.config'])
            unit = config.display_weight_uom_id or self.env.ref('uom.product_uom_kgm')
            record.display_weight_uom_id = unit
            record.display_weight = self.env['gt.cw.weight']._from_kg(record.weight_kg, unit, config.weight_rounding or None)

    @api.model_create_multi
    def create(self, vals_list):
        # Deliberately unconditional, including sudo; no context or RPC bypass.
        raise AccessError(_("Weight records can only be posted by the private stock engine."))

    def write(self, vals):
        raise AccessError(_("Direct weight record modification is forbidden."))

    def unlink(self):
        raise AccessError(_("Weight records are protected historical inventory data."))

    @api.constrains('company_id', 'product_id', 'lot_id', 'weight_kg')
    def _check_identity(self):
        for record in self:
            number(record.weight_kg, zero=record._name == 'gt.cw.balance' or
                   (record._name == 'gt.cw.ledger' and bool(record.control_line_id)))
            if record.lot_id and record.lot_id.product_id != record.product_id:
                raise ValidationError(_("Lot must belong to the balance or ledger product."))
            if record.product_id.company_id and record.product_id.company_id != record.company_id:
                raise ValidationError(_("Product and weight record company must match."))


class CatchWeightBalance(models.Model):
    _name = 'gt.cw.balance'
    _description = 'Catch-Weight Balance (Read Only)'
    _inherit = 'gt.cw.protected'
    _rec_name = 'product_id'

    location_id = fields.Many2one('stock.location', required=True, check_company=True, ondelete='restrict', index=True)
    package_id = fields.Many2one('stock.package', check_company=True, ondelete='restrict', index=True)
    piece_quantity = fields.Float('Standard Pieces', compute='_compute_piece_quantity', compute_sudo=False,
                                  help='Live sum of standard company-owned quants for this exact identity. Not a second piece inventory.')
    last_movement_date = fields.Datetime()
    last_ledger_id = fields.Many2one('gt.cw.ledger', check_company=True, ondelete='restrict')
    reconciliation_status = fields.Selection([('pending', 'Pending'), ('matched', 'Matched'), ('exception', 'Exception')],
                                              default='pending', required=True)

    _identity_unique = models.Constraint(
        'UNIQUE NULLS NOT DISTINCT(company_id, product_id, location_id, lot_id, package_id)',
        'A weight balance already exists for this exact stock identity.')
    _weight_nonnegative = models.Constraint("CHECK(weight_kg >= 0 AND weight_kg < 'Infinity'::float8)", 'Balance must be finite and nonnegative.')

    @api.depends('company_id', 'product_id', 'location_id', 'lot_id', 'package_id',
                 'product_id.stock_quant_ids.quantity', 'product_id.stock_quant_ids.company_id',
                 'product_id.stock_quant_ids.location_id', 'product_id.stock_quant_ids.lot_id',
                 'product_id.stock_quant_ids.package_id', 'product_id.stock_quant_ids.owner_id')
    def _compute_piece_quantity(self):
        # Exact matching: no descendants, no other owners, no nullable-dimension fallback.
        groups = self.env['stock.quant']._read_group([
            ('company_id', 'in', self.company_id.ids), ('product_id', 'in', self.product_id.ids),
            ('location_id', 'in', self.location_id.ids), ('lot_id', 'in', self.lot_id.ids + [False]),
            ('package_id', 'in', self.package_id.ids + [False]), ('owner_id', '=', False)],
            ['company_id', 'product_id', 'location_id', 'lot_id', 'package_id'], ['quantity:sum'])
        totals = {tuple(dimension.id for dimension in row[:5]): row[5] for row in groups}
        for record in self:
            key = (record.company_id.id, record.product_id.id, record.location_id.id, record.lot_id.id, record.package_id.id)
            record.piece_quantity = totals.get(key, 0)

    @api.constrains('location_id', 'company_id', 'package_id')
    def _check_location(self):
        for record in self:
            if record.location_id.company_id != record.company_id or record.location_id.usage != 'internal':
                raise ValidationError(_("Weight balances require a company-specific internal location."))
            if record.package_id.owner_id:
                raise ValidationError(_("Third-party owned packages are outside catch-weight scope."))


class CatchWeightLedger(models.Model):
    _name = 'gt.cw.ledger'
    _description = 'Catch-Weight Transaction Ledger (Append Only)'
    _inherit = 'gt.cw.protected'
    _rec_name = 'transaction_uid'
    _order = 'transaction_date desc, id desc'

    transaction_uid = fields.Char(required=True, default=lambda self: str(uuid.uuid4()), copy=False, index=True)
    event_key = fields.Char(required=True, copy=False, index=True, help='Future engine-generated idempotency key, unique per posting event.')
    location_id = fields.Many2one('stock.location', required=True, check_company=True, ondelete='restrict', index=True)
    location_dest_id = fields.Many2one('stock.location', required=True, check_company=True, ondelete='restrict', index=True)
    package_id = fields.Many2one('stock.package', check_company=True, ondelete='restrict', index=True)
    result_package_id = fields.Many2one('stock.package', check_company=True, ondelete='restrict', index=True)
    move_id = fields.Many2one('stock.move', check_company=True, ondelete='restrict', index=True)
    move_line_id = fields.Many2one('stock.move.line', check_company=True, ondelete='restrict', index=True)
    picking_id = fields.Many2one('stock.picking', check_company=True, ondelete='restrict', index=True)
    transaction_type = fields.Selection([(key, label) for key, label in [
        ('opening', 'Opening Balance'), ('receipt', 'Receipt'), ('delivery', 'Delivery'),
        ('internal', 'Internal Transfer'), ('customer_return', 'Customer Return'), ('vendor_return', 'Vendor Return'),
        ('scrap', 'Scrap'), ('inventory', 'Inventory Adjustment'), ('correction', 'Weight Correction')]], required=True)
    piece_quantity = fields.Float('Executed Pieces Snapshot', required=True, digits=(24, 9))
    original_measurement = fields.Float(required=True, digits=(24, 9))
    original_uom_id = fields.Many2one('uom.uom', required=True, ondelete='restrict')
    user_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    transaction_date = fields.Datetime(required=True, default=fields.Datetime.now, index=True)
    source_reference = fields.Char()
    reversal_of_id = fields.Many2one('gt.cw.ledger', check_company=True, ondelete='restrict')
    reason = fields.Text()

    measured_by_id = fields.Many2one('res.users', ondelete='restrict')
    measured_at = fields.Datetime()
    nominal_weight_kg = fields.Float(digits=(24, 9))
    expected_weight_kg = fields.Float(digits=(24, 9))
    variance_weight_kg = fields.Float(digits=(24, 9))
    balance_id = fields.Many2one('gt.cw.balance', check_company=True, ondelete='restrict')
    balance_before_kg = fields.Float(digits=(24, 9))
    balance_after_kg = fields.Float(digits=(24, 9))
    event_fingerprint = fields.Char(index=True)
    original_ledger_id = fields.Many2one('gt.cw.ledger', check_company=True, ondelete='restrict', index=True)
    cumulative_returned_pieces = fields.Float(digits=(24, 9))
    cumulative_returned_weight_kg = fields.Float(digits=(24, 9))
    source_balance_id = fields.Many2one('gt.cw.balance', check_company=True, ondelete='restrict')
    destination_balance_id = fields.Many2one('gt.cw.balance', check_company=True, ondelete='restrict')
    source_weight_before_kg = fields.Float(digits=(24, 9))
    source_weight_after_kg = fields.Float(digits=(24, 9))
    destination_weight_before_kg = fields.Float(digits=(24, 9))
    destination_weight_after_kg = fields.Float(digits=(24, 9))
    scrap_move_id = fields.Many2one('stock.move', check_company=True, ondelete='restrict', index=True)
    lot_name_snapshot = fields.Char()
    source_package_snapshot = fields.Char()
    destination_package_snapshot = fields.Char()

    _transaction_unique = models.Constraint('UNIQUE(transaction_uid)', 'Transaction identifier must be unique.')
    _event_unique = models.Constraint('UNIQUE(event_key)', 'This weight event has already been posted.')
    _weight_positive = models.Constraint("CHECK(weight_kg >= 0 AND (weight_kg > 0 OR control_line_id IS NOT NULL) AND weight_kg < 'Infinity'::float8)", 'Ledger weight must be finite; only exact inventory reconciliations may record zero final weight.')

    @api.constrains('piece_quantity', 'original_measurement', 'original_uom_id')
    def _check_measurement(self):
        for record in self:
            self.env['gt.cw.weight']._check_pieces(record.piece_quantity)
            number(record.original_measurement, zero=bool(record.control_line_id))
            canonical = self.env['gt.cw.weight']._to_kg(record.original_measurement, record.original_uom_id,
                                                      zero=bool(record.control_line_id))
            if abs(canonical - record.weight_kg) > 0.0000000005:
                raise ValidationError(_("Canonical KG must match the original measured weight and unit."))
