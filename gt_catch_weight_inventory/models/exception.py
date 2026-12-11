"""Independent, single-use approval of exact movement business exceptions."""
from contextvars import ContextVar
from decimal import Decimal

from odoo import _, fields, models
from odoo.exceptions import ValidationError

from .inventory_control import atomic, digest
from .stock_engine import _MOVE_SCOPE, canonical, completion_scope

_REVIEW = ContextVar('cw_exception_review', default=None)


class WeightException(models.Model):
    _name = 'gt.cw.exception'
    _description = 'Measured Weight Exception Request'
    _inherit = 'gt.cw.request'

    state = fields.Selection([(s, s.title()) for s in ('draft', 'submitted', 'approved', 'rejected',
        'cancelled', 'stale', 'consumed')], default='draft', required=True, copy=False)
    move_line_id = fields.Many2one('stock.move.line', required=True, check_company=True, ondelete='restrict')
    picking_id = fields.Many2one(related='move_line_id.picking_id')
    move_id = fields.Many2one(related='move_line_id.move_id')
    actual_weight_kg = fields.Float(related='move_line_id.cw_actual_weight_kg', digits=(24, 9))
    expected_weight_kg = fields.Float(compute='_metrics', digits=(24, 9))
    minimum_weight_kg = fields.Float(compute='_metrics', digits=(24, 9))
    maximum_weight_kg = fields.Float(compute='_metrics', digits=(24, 9))
    variance_kg = fields.Float(compute='_metrics', digits=(24, 9))
    exception_types = fields.Char(readonly=True)
    approval_reason = fields.Text(related='reason')
    snapshot_payload = fields.Text(readonly=True)
    consumed_at = fields.Datetime(readonly=True, copy=False)
    consumed_ledger_id = fields.Many2one('gt.cw.ledger', readonly=True, check_company=True, ondelete='restrict')

    def _metrics(self):
        for request in self:
            qty, cfg = request.move_line_id.quantity_product_uom, request.config_id
            request.expected_weight_kg = float(canonical(qty * cfg.nominal_weight_per_piece))
            request.minimum_weight_kg = float(canonical(qty * cfg.minimum_weight_per_piece))
            request.maximum_weight_kg = float(canonical(qty * cfg.maximum_weight_per_piece))
            request.variance_kg = request.actual_weight_kg - request.expected_weight_kg

    def _current_snapshot(self):
        line = self.move_line_id
        if not line or line.company_id != self.company_id or line.product_id != self.product_id:
            raise ValidationError(_('Exception line must match the selected company and product.'))
        line.check_access('read')
        cfg = self.config_id
        return digest([line._cw_fingerprint(), cfg.id, str(cfg.write_date), cfg.nominal_weight_per_piece,
            cfg.minimum_weight_per_piece, cfg.maximum_weight_per_piece, cfg.tolerance_enabled, cfg.tolerance_policy,
            self.env['gt.cw.stock.revision']._version(self.company_id, self.product_id),
            self.reason, self.assigned_user_id.id, self.requested_by_id.id])

    def _validate_lines(self):
        line = self.move_line_id
        self._current_snapshot()
        if self.config_id.state != 'active' or line.state in ('done', 'cancel') or line.cw_ledger_id:
            raise ValidationError(_('Exception requires an uncompleted active catch-weight operation.'))
        detected = set()
        token = _REVIEW.set(detected)
        try:
            engine = self.env['gt.cw.engine']
            with completion_scope(_MOVE_SCOPE):
                values, unused = engine._prepare(line, self.config_id)
                original = line.move_id.origin_returned_move_id.move_line_ids.cw_ledger_id
                returned = {}
                if original:
                    for e, qty, kg in self.env['gt.cw.ledger']._read_group(
                            [('original_ledger_id', 'in', original.ids)], ['original_ledger_id'],
                            ['piece_quantity:sum', 'weight_kg:sum']):
                        returned[e.id] = (Decimal(str(qty)), canonical(kg))
                engine._return_allocation(line, values, returned)
        finally:
            _REVIEW.reset(token)
        if not detected:
            raise ValidationError(_('No reviewable weight discrepancy was detected for this exact measurement.'))
        self._set({'exception_types': ', '.join(sorted(detected))})

    def _require(self, line, config, kind):
        review = _REVIEW.get()
        if kind in ('below_minimum', 'above_maximum') and config.tolerance_policy != 'approval':
            raise ValidationError(_('This configuration blocks out-of-tolerance measurements.'))
        if review is not None:
            review.add(kind)
            return
        candidates = self.search([('move_line_id', '=', line.id), ('state', '=', 'approved')])
        for request in candidates:
            if (kind in (request.exception_types or '').split(', ')
                    and request.snapshot_identifier == request._current_snapshot()):
                request._reviewer()
                return request
        raise ValidationError(_('Measured weight requires independent manager approval. Create and submit a Weight Exception for this exact movement line.'))

    def _consume_for(self, line, ledger):
        for request in self.search([('move_line_id', '=', line.id), ('state', '=', 'approved')]):
            if request.snapshot_identifier == request._current_snapshot():
                self.env.cr.execute('SELECT id FROM gt_cw_exception WHERE id=%s FOR UPDATE', [request.id])
                request.invalidate_recordset()
                if request.state != 'approved':
                    raise ValidationError(_('Exception approval was already consumed.'))
                request._set({'state': 'consumed', 'consumed_at': fields.Datetime.now(),
                              'consumed_ledger_id': ledger.id})
                from .foundation import ProtectedWeightRecord
                # Store on ledger at initial creation instead: immutable ledgers
                # are never amended after they have been posted.


class ExceptionLedger(models.Model):
    _inherit = 'gt.cw.ledger'

    exception_id = fields.Many2one('gt.cw.exception', check_company=True, ondelete='restrict', index=True)
