"""Independent, single-use approval of exact movement business exceptions."""
from contextvars import ContextVar
from decimal import Decimal
import json

from odoo import _, fields, models
from odoo.exceptions import AccessError, ValidationError

from .inventory_control import atomic, digest
from .stock_engine import _MOVE_SCOPE, canonical, completion_scope

_REVIEW = ContextVar('cw_exception_review', default=None)


class WeightException(models.Model):
    _name = 'gt.cw.exception'
    _description = 'Measured Weight Exception Request'
    _inherit = 'gt.cw.request'

    state = fields.Selection(selection_add=[('detected', 'Detected'), ('under_review', 'Under Review'),
        ('invalidated', 'Invalidated'), ('consumed', 'Consumed')], default='detected',
        ondelete={'detected': 'set draft', 'under_review': 'set submitted', 'invalidated': 'set stale',
                  'consumed': lambda records: records._deny_consumed_removal()})
    move_line_id = fields.Many2one('stock.move.line', check_company=True, ondelete='restrict')
    classification = fields.Selection([('business', 'Reviewable Business Exception'),
        ('integrity', 'Non-overridable Integrity Failure')], default='business', required=True, readonly=True)
    severity = fields.Selection([('warning', 'Review Required'), ('critical', 'Integrity Failure')],
                                default='warning', required=True, readonly=True)
    reconciliation_id = fields.Many2one('gt.cw.reconciliation', check_company=True, readonly=True, ondelete='restrict')
    picking_id = fields.Many2one(related='move_line_id.picking_id')
    move_id = fields.Many2one(related='move_line_id.move_id')
    actual_weight_kg = fields.Float(readonly=True, digits=(24, 9))
    expected_weight_kg = fields.Float(readonly=True, digits=(24, 9))
    minimum_weight_kg = fields.Float(readonly=True, digits=(24, 9))
    maximum_weight_kg = fields.Float(readonly=True, digits=(24, 9))
    variance_kg = fields.Float(readonly=True, digits=(24, 9))
    variance_percent = fields.Float('Variance (%)', readonly=True, digits=(24, 9))
    executed_piece_quantity = fields.Float(readonly=True, digits=(24, 9))
    actual_average_weight_kg = fields.Float('Line Average KG per Piece', readonly=True, digits=(24, 9))
    source_location_id = fields.Many2one('stock.location', readonly=True, check_company=True)
    destination_location_id = fields.Many2one('stock.location', readonly=True, check_company=True)
    lot_id = fields.Many2one('stock.lot', readonly=True, check_company=True)
    source_package_id = fields.Many2one('stock.package', readonly=True, check_company=True)
    destination_package_id = fields.Many2one('stock.package', readonly=True, check_company=True)
    original_ledger_id = fields.Many2one('gt.cw.ledger', readonly=True, check_company=True, ondelete='restrict')
    original_weight_kg = fields.Float('Original Allocated Event KG', readonly=True, digits=(24, 9))
    proposed_cumulative_returned_pieces = fields.Float(readonly=True, digits=(24, 9))
    proposed_cumulative_returned_weight_kg = fields.Float(readonly=True, digits=(24, 9))
    remaining_returnable_pieces = fields.Float(readonly=True, digits=(24, 9))
    return_weight_difference_kg = fields.Float('Cumulative Actual Returned minus Original KG', readonly=True, digits=(24, 9))
    exception_types = fields.Char(readonly=True)
    approval_reason = fields.Text('Exception Business Reason', related='reason')
    snapshot_payload = fields.Text(readonly=True)
    consumed_at = fields.Datetime(readonly=True, copy=False)
    consumed_ledger_id = fields.Many2one('gt.cw.ledger', readonly=True, check_company=True, ondelete='restrict')

    def _deny_consumed_removal(self):
        raise ValidationError(_('Consumed exception history cannot be reset or removed.'))

    def _initial_state(self):
        return 'detected'

    def _editable_states(self):
        return ('detected',)

    def _review_states(self):
        return ('submitted', 'under_review')

    @atomic
    def action_detect(self):
        self._authorize()
        self._lock()
        if self.state != 'detected':
            raise ValidationError(_('Only an unsubmitted detected request may refresh its discrepancy preview.'))
        self._validate_lines()
        return True

    def _invalidate_lines(self, lines):
        for request in self.sudo().search([('move_line_id', 'in', lines.ids),
                ('state', 'in', ['submitted', 'under_review', 'approved'])]):
            request._invalidate()

    @atomic
    def action_review(self):
        self._authorize(manager=True)
        self._lock()
        if self.env.user != self.assigned_user_id or self.state not in ('detected', 'submitted'):
            raise AccessError(_('Only the assigned manager may start review.'))
        if self.classification == 'business':
            self._reviewer()
            self._validate_snapshot()
        self._set({'state': 'under_review', 'reviewed_by_id': self.env.uid})

    def _current_snapshot(self):
        if self.classification == 'integrity':
            return digest([self.reconciliation_id.id, self.reconciliation_id.snapshot_identifier])
        line = self.move_line_id
        if not line or line.company_id != self.company_id or line.product_id != self.product_id:
            raise ValidationError(_('Exception line must match the selected company and product.'))
        line.check_access('read')
        cfg = self.config_id
        return digest([line._cw_fingerprint(), cfg.id, str(cfg.write_date), cfg.nominal_weight_per_piece,
            cfg.minimum_weight_per_piece, cfg.maximum_weight_per_piece, cfg.tolerance_enabled, cfg.tolerance_policy,
            self.env['gt.cw.stock.revision']._version(self.company_id, self.product_id),
            self.reason, self.assigned_user_id.id, self.requested_by_id.id, self._evidence_signature(),
            line.move_id.origin_returned_move_id.id,
            sorted(line.move_id.origin_returned_move_id.move_line_ids.cw_ledger_id.ids)])

    def _validate_lines(self):
        if self.classification != 'business':
            raise ValidationError(_('Integrity failures cannot be approved or used to override stock validation. Investigate and restore verified system integrity.'))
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
        qty, cfg = line.quantity_product_uom, self.config_id
        original = self.env['gt.cw.ledger'].browse(values.get('original_ledger_id'))
        cumulative_pieces = values.get('cumulative_returned_pieces', 0)
        cumulative_weight = values.get('cumulative_returned_weight_kg', 0)
        self._set({'exception_types': ', '.join(sorted(detected)), 'actual_weight_kg': line.cw_actual_weight_kg,
            'executed_piece_quantity': qty, 'actual_average_weight_kg': line.cw_actual_weight_kg / qty,
            'source_location_id': line.location_id.id, 'destination_location_id': line.location_dest_id.id,
            'lot_id': line.lot_id.id, 'source_package_id': line.package_id.id,
            'destination_package_id': line.result_package_id.id,
            'original_ledger_id': original.id, 'original_weight_kg': original.weight_kg if original else 0,
            'proposed_cumulative_returned_pieces': cumulative_pieces,
            'proposed_cumulative_returned_weight_kg': cumulative_weight,
            'remaining_returnable_pieces': max(0, original.piece_quantity - cumulative_pieces) if original else 0,
            'return_weight_difference_kg': float(canonical(cumulative_weight - original.weight_kg)) if original else 0,
            'expected_weight_kg': float(canonical(qty * cfg.nominal_weight_per_piece)),
            'minimum_weight_kg': float(canonical(qty * cfg.minimum_weight_per_piece)),
            'maximum_weight_kg': float(canonical(qty * cfg.maximum_weight_per_piece)),
            'variance_kg': float(canonical(line.cw_actual_weight_kg - qty * cfg.nominal_weight_per_piece)),
            'variance_percent': (line.cw_actual_weight_kg - qty * cfg.nominal_weight_per_piece) / (qty * cfg.nominal_weight_per_piece) * 100,
            'snapshot_payload': json.dumps({'fingerprint': line._cw_fingerprint(), 'company': self.company_id.id,
                'product': self.product_id.id, 'pieces': qty, 'actual_kg': line.cw_actual_weight_kg,
                'original_measurement': line.cw_actual_weight, 'unit': line.cw_weight_uom_id.id,
                'source': line.location_id.id, 'destination': line.location_dest_id.id,
                'lot': line.lot_id.id, 'package': line.package_id.id, 'result_package': line.result_package_id.id,
                'original_event': original.id, 'original_weight_kg': original.weight_kg if original else 0,
                'proposed_cumulative_returned_pieces': cumulative_pieces,
                'proposed_cumulative_returned_weight_kg': cumulative_weight, 'reason': self.reason,
                'requester': self.requested_by_id.id, 'reviewer': self.assigned_user_id.id}, sort_keys=True)})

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


class ExceptionLedger(models.Model):
    _inherit = 'gt.cw.ledger'

    exception_id = fields.Many2one('gt.cw.exception', check_company=True, ondelete='restrict', index=True)
