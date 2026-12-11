"""Exact inventory posting adapters, isolated from ordinary measured movements.

Public posting actions authorize and invoke these private atomic execution adapters.
"""
from contextvars import ContextVar

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .inventory_control import atomic, no_client_defaults, posting
from .foundation import ProtectedWeightRecord
from .stock_engine import StockMoveLine, _QUANT_SCOPE, canonical, completion_scope
from .config import CatchWeightConfig


_INVENTORY_EXECUTION = ContextVar('cw_inventory_execution', default=None)


class ActivationAudit(models.Model):
    _name = 'gt.cw.activation'
    _description = 'Immutable Product Activation Event'
    _check_company_auto = True

    company_id = fields.Many2one('res.company', required=True, ondelete='restrict')
    product_id = fields.Many2one('product.product', required=True, check_company=True, ondelete='restrict')
    config_id = fields.Many2one('gt.cw.config', required=True, check_company=True, ondelete='restrict')
    opening_id = fields.Many2one('gt.cw.opening', required=True, check_company=True, ondelete='restrict')
    user_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    approved_by_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    activated_at = fields.Datetime(required=True, default=fields.Datetime.now)
    snapshot_identifier = fields.Char(required=True)
    _one_activation = models.Constraint('UNIQUE(config_id)', 'Configuration has already been activated.')
    _one_opening = models.Constraint('UNIQUE(opening_id)', 'Opening has already been posted.')

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Activation events can only be created by verified opening posting.'))

    def write(self, vals):
        raise AccessError(_('Activation events are immutable.'))

    def unlink(self):
        raise AccessError(_('Activation events are immutable.'))


class OpeningExecution(models.Model):
    _inherit = 'gt.cw.opening'

    @atomic
    @posting
    def _post_verified(self):
        self._authorize(manager=True)
        self._lock()
        if self.state != 'approved':
            raise ValidationError(_('Only an independently approved opening may be posted.'))
        self._reviewer()
        self._validate_snapshot()
        self._validate_lines()
        if self.config_id._has_history() or self.env['gt.cw.activation'].search_count([('config_id', '=', self.config_id.id)]):
            raise ValidationError(_('Configuration already has stock history or an activation event.'))
        for line in self.line_ids.sorted('id'):
            self.env['gt.cw.inventory.execution']._post_weight(line, 'opening')
        event = super(ActivationAudit, no_client_defaults(self.env['gt.cw.activation'])).create({
            'company_id': self.company_id.id, 'product_id': self.product_id.id,
            'config_id': self.config_id.id, 'opening_id': self.id, 'user_id': self.env.uid,
            'approved_by_id': self.approved_by_id.id, 'snapshot_identifier': self.snapshot_identifier,
            'activated_at': fields.Datetime.now()})
        super(CatchWeightConfig, self.config_id).write({'state': 'active', 'activation_date': event.activated_at})
        self._set({'state': 'posted', 'posted_by_id': self.env.uid, 'posted_at': fields.Datetime.now()})
        self.env['gt.cw.inventory']._invalidate_products([(self.company_id.id, self.product_id.id)])


class InventoryExecution(models.AbstractModel):
    _name = 'gt.cw.inventory.execution'
    _description = 'Private Exact Inventory Posting Contract'

    def _post_weight(self, line, kind, stock_move=None):
        """Immutable signed reconciliation; never a positive movement surrogate."""
        line._validate_measurements()
        balance = line.source_balance_id
        before = canonical(balance.weight_kg) if balance else canonical(0)
        if before != canonical(line.system_weight_kg):
            raise ValidationError(_('Weight snapshot changed.'))
        if not balance:
            balance = super(ProtectedWeightRecord, self.env['gt.cw.balance'].sudo()).create({
                'company_id': line.company_id.id, 'product_id': line.product_id.id,
                'location_id': line.location_id.id, 'lot_id': line.lot_id.id, 'package_id': line.package_id.id,
                'weight_kg': 0})
        inventory = line.product_id.with_company(line.company_id).property_stock_inventory
        if inventory.usage != 'inventory':
            raise ValidationError(_('A valid standard inventory loss location is required.'))
        parent = line._parent()
        values = dict(company_id=line.company_id.id, product_id=line.product_id.id,
            location_id=inventory.id, location_dest_id=line.location_id.id, lot_id=line.lot_id.id,
            result_package_id=line.package_id.id, transaction_type=kind,
            piece_quantity=line.counted_piece_quantity, weight_kg=line.measured_weight_kg,
            original_measurement=line.measured_actual_weight, original_uom_id=line.weight_uom_id.id,
            measured_by_id=line.measured_by_id.id, measured_at=line.measured_at,
            user_id=self.env.uid, reason=parent.reason, source_reference=parent.name,
            control_line_id=line.id, signed_piece_delta=line.counted_piece_quantity if kind == 'opening' else line.piece_difference,
            signed_weight_delta_kg=line.weight_difference_kg,
            event_key='control.line:%s:posting:1' % line.id,
            event_fingerprint=parent.snapshot_identifier, balance_id=balance.id,
            balance_before_kg=float(before), balance_after_kg=line.measured_weight_kg,
            nominal_weight_kg=line.config_id.nominal_weight_per_piece,
            move_id=stock_move.id if stock_move else False)
        if line.adjustment_id.reversal_of_id:
            old = line.adjustment_id.reversal_of_id.line_ids.filtered(lambda l: l._key() == line._key())
            values['reversal_of_id'] = old.ledger_id.id
        ledger = self.env['gt.cw.engine']._create_ledger(values)
        super(ProtectedWeightRecord, balance.sudo()).write({'weight_kg': line.measured_weight_kg,
            'last_ledger_id': ledger.id, 'last_movement_date': ledger.transaction_date,
            'reconciliation_status': 'matched'})
        from .inventory_control import ControlLine
        super(ControlLine, line).write({'ledger_id': ledger.id, 'source_balance_id': balance.id,
                                       'stock_move_id': stock_move.id if stock_move else False})
        if stock_move:
            super(StockMoveLine, stock_move.move_line_ids).write({'cw_ledger_id': ledger.id})
        return ledger


class AdjustmentQuant(models.Model):
    _inherit = 'stock.quant'

    def _get_inventory_move_values(self, qty, location_id, location_dest_id, package_id=False, package_dest_id=False):
        values = super()._get_inventory_move_values(qty, location_id, location_dest_id, package_id, package_dest_id)
        contract = _INVENTORY_EXECUTION.get()
        if contract is not None:
            line = contract['line']
            if self.ids != contract['quants'] or len(self) != 1 or qty != abs(line.piece_difference):
                raise ValidationError(_('Standard inventory move does not match the approved count.'))
            expected_source = line.location_id if line.piece_difference < 0 else line.product_id.with_company(line.company_id).property_stock_inventory
            expected_dest = line.location_id if line.piece_difference > 0 else line.product_id.with_company(line.company_id).property_stock_inventory
            if location_id != expected_source or location_dest_id != expected_dest:
                raise ValidationError(_('Inventory adjustment endpoints changed.'))
            contract['move_values'] = values
        return values


class AdjustmentMoveLine(models.Model):
    _inherit = 'stock.move.line'

    def _cw_verify_posting(self):
        controlled = self.filtered(lambda l: l.cw_ledger_id.control_line_id)
        for line in controlled:
            event = line.cw_ledger_id
            control = event.control_line_id
            if (control.stock_move_id != line.move_id or event.move_id != line.move_id
                    or line.product_id != control.product_id or line.company_id != control.company_id
                    or line.lot_id != control.lot_id or line.quantity_product_uom != abs(control.piece_difference)
                    or event.event_key != 'control.line:%s:posting:1' % control.id
                    or event.event_fingerprint != control._parent().snapshot_identifier):
                raise ValidationError(_('Completed inventory adjustment differs from its immutable control evidence.'))
        return super(AdjustmentMoveLine, self - controlled)._cw_verify_posting()

    def _action_done(self):
        contract = _INVENTORY_EXECUTION.get()
        if contract is None:
            return super()._action_done()
        line = contract['line']
        if (len(self) != 1 or not self.move_id.is_inventory or self.product_id != line.product_id
                or self.company_id != line.company_id or self.lot_id != line.lot_id
                or self.quantity_product_uom != abs(line.piece_difference)
                or not contract.get('move_values')):
            raise ValidationError(_('Only the exact generated standard inventory line may use this contract.'))
        for name in ('location_id', 'location_dest_id', 'package_id', 'result_package_id'):
            expected = contract['move_values']['move_line_ids'][0][2][name]
            if self[name].id != expected:
                raise ValidationError(_('Generated inventory line identity differs from the approved adjustment.'))
        if contract.get('executed'):
            raise ValidationError(_('Inventory adjustment contract has already been executed.'))
        contract['executed'] = self.move_id
        # Intentionally skip ONLY the measured-movement adapter for this exact
        # server-generated standard inventory line. Core completion remains used.
        return super(StockMoveLine, self)._action_done()


class AdjustmentExecution(models.Model):
    _inherit = 'gt.cw.adjustment'

    @atomic
    @posting
    def _post_verified(self):
        """Execute the independently approved public posting request atomically."""
        self._authorize(manager=True)
        self._lock()
        if self.state != 'approved':
            raise ValidationError(_('A valid independently approved request is required.'))
        self._validate_snapshot()
        self._validate_lines()
        if self.adjustment_type == 'compensating':
            original = self.reversal_of_id
            if (not original or original.state != 'posted' or original.adjustment_type != 'weight'
                    or original.config_id != self.config_id or len(original.line_ids) != len(self.line_ids)):
                raise ValidationError(_('Compensation requires an original posted weight-only correction.'))
            if self.search_count([('reversal_of_id', '=', original.id), ('state', '=', 'posted')]):
                raise ValidationError(_('The original correction has already been compensated.'))
            by_key = {l._key(): l for l in original.line_ids}
            for line in self.line_ids:
                old = by_key.get(line._key())
                if (not old or line.source_balance_id.last_ledger_id != old.ledger_id
                        or canonical(line.measured_weight_kg) != canonical(old.system_weight_kg)):
                    raise ValidationError(_('Conflicting subsequent stock changes prevent this compensation.'))
        for line in self.line_ids.sorted('id'):
            move = self.env['stock.move']
            if line.piece_difference:
                domain = [('company_id', '=', line.company_id.id), ('product_id', '=', line.product_id.id),
                    ('location_id', '=', line.location_id.id), ('lot_id', '=', line.lot_id.id),
                    ('package_id', '=', line.package_id.id), ('owner_id', '=', False)]
                quants = self.env['stock.quant'].search(domain)
                if not quants and not line.system_piece_quantity:
                    with completion_scope(_QUANT_SCOPE):
                        quants = self.env['stock.quant'].create({'product_id': line.product_id.id,
                            'location_id': line.location_id.id, 'lot_id': line.lot_id.id,
                            'package_id': line.package_id.id, 'quantity': 0})
                if len(quants) != 1:
                    raise ValidationError(_('Merge duplicate standard quants through Odoo before adjustment.'))
                if line.counted_piece_quantity < quants.reserved_quantity:
                    raise ValidationError(_('Resolve conflicting reservations before reducing the physical piece count.'))
                contract = {'line': line, 'quants': quants.ids}
                token = _INVENTORY_EXECUTION.set(contract)
                try:
                    with completion_scope(_QUANT_SCOPE):
                        quants.with_context(inventory_mode=True).write({'inventory_quantity': line.counted_piece_quantity})
                        result = quants.with_context(inventory_name=self.name).action_apply_inventory()
                        if isinstance(result, dict):
                            raise ValidationError(_('Resolve the standard inventory conflict before posting.'))
                    move = contract.get('executed')
                    if not move or move.state != 'done':
                        raise ValidationError(_('The standard inventory adjustment did not complete.'))
                finally:
                    _INVENTORY_EXECUTION.reset(token)
                if sum(self.env['stock.quant'].search(domain).mapped('quantity')) != line.counted_piece_quantity:
                    raise ValidationError(_('Standard inventory result differs from the approved count.'))
            self.env['gt.cw.inventory.execution']._post_weight(line, 'inventory' if self.adjustment_type == 'dual' else 'correction', move)
        self.env['gt.cw.inventory']._discover(self.config_id)
        self._set({'state': 'posted', 'posted_by_id': self.env.uid, 'posted_at': fields.Datetime.now()})
        self.env['gt.cw.stock.revision']._acquire([(self.company_id.id, self.product_id.id)], changed=True)
        if self.reconciliation_id:
            from .inventory_control import Reconciliation
            super(Reconciliation, self.reconciliation_id).write({'state': 'resolved',
                'resolved_by_id': self.env.uid, 'resolved_at': fields.Datetime.now()})
