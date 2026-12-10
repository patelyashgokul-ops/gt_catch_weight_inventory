"""Transactional adapters for measured company-owned stock movements.

Capabilities live in Python execution context, never in client-supplied env.context.
Only the completion adapter opens a quant mutation scope. No public posting API.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .foundation import ProtectedWeightRecord
from .weight import KG_QUANTUM, number

_QUANT_SCOPE = ContextVar('cw_quant_scope', default=False)
_MOVE_SCOPE = ContextVar('cw_move_scope', default=False)
_POST_BATCH = ContextVar('cw_post_batch', default=None)
IDENTITY = {'product_id', 'quantity', 'uom_id', 'company_id', 'location_id',
            'location_dest_id', 'lot_id', 'lot_name', 'package_id',
            'result_package_id', 'owner_id', 'move_id', 'picking_id', 'quant_id', 'cw_original_ledger_id'}
AUDIT = {'cw_actual_weight_kg', 'cw_measured_by_id', 'cw_measured_at', 'cw_ledger_id'}
INPUT = {'cw_actual_weight', 'cw_weight_uom_id', 'cw_measurement_note'}
DERIVED = {'cw_enabled', 'cw_measurement_state', 'cw_expected_weight_kg', 'cw_weight_variance_kg',
           'cw_weight_variance_percent', 'cw_average_weight_per_piece'}


@contextmanager
def completion_scope(variable):
    token = variable.set(True)
    try:
        yield
    finally:
        variable.reset(token)


def canonical(value):
    return Decimal(str(value)).quantize(KG_QUANTUM, rounding=ROUND_HALF_UP)


class CatchWeightProduct(models.Model):
    _inherit = 'product.product'

    cw_config_ids = fields.One2many('gt.cw.config', 'product_id')


class StockEngine(models.AbstractModel):
    _name = 'gt.cw.engine'
    _description = 'Private Catch-Weight Stock Engine'

    def _configs(self, products, companies=None):
        # Existence must not depend on the actor's config visibility. Records are
        # used only for guards; authorization is checked before exposing/posting.
        domain = [('product_id', 'in', products.ids), ('state', '=', 'active'), ('active', '=', True)]
        if companies is not None:
            domain.append(('company_id', 'in', companies.ids))
        return self.env['gt.cw.config'].sudo().search(domain, order='company_id, product_id, id')

    def _lock(self, configs):
        # Updating the serialization anchor is intentional: under REPEATABLE READ,
        # a waiter with an old snapshot MUST retry, even for first balance creation.
        for config in configs.sorted(lambda c: (c.company_id.id, c.product_id.id, c.id)):
            self.env.cr.execute('UPDATE gt_cw_config SET id=id WHERE id=%s', [config.id])
        self.env.invalidate_all()

    def _prepare(self, line, config):
        if line.company_id not in self.env.companies:
            raise AccessError(_('Catch-weight movement company is not authorized.'))
        line.check_access('write')
        if not self.env.su and not self.env.user.has_group('gt_catch_weight_inventory.group_cw_operator'):
            raise AccessError(_('Catch-Weight Operator access is required.'))
        if not _MOVE_SCOPE.get():
            raise ValidationError(_('Complete catch-weight lines through their stock move or picking; direct line execution is unsupported.'))
        move = line.move_id
        if move and (move.product_id != line.product_id or move.company_id != line.company_id
                     or move.picking_id != line.picking_id):
            raise ValidationError(_('Catch-weight line product, company and picking must match its stock move.'))
        source, dest = line.location_id, line.location_dest_id
        pair = (source.usage, dest.usage)
        kind = {('supplier', 'internal'): 'receipt', ('internal', 'customer'): 'delivery',
                ('internal', 'internal'): 'internal', ('customer', 'internal'): 'customer_return',
                ('internal', 'supplier'): 'vendor_return'}.get(pair)
        if move.is_scrap and pair == ('internal', 'inventory'):
            kind = 'scrap'
        if (not kind or not move or move.state == 'cancel' or move.is_inventory
                or (not line.picking_id and kind != 'scrap') or line.owner_id or line.picking_id.owner_id):
            raise ValidationError(_('This catch-weight route or owner dimension is unsupported.'))
        if source == dest:
            raise ValidationError(_('Same-location catch-weight moves and standalone repacking are unsupported.'))
        if bool(move.origin_returned_move_id) != (kind in ('customer_return', 'vendor_return')):
            raise ValidationError(_('Returns require an eligible original completed receipt or delivery.'))
        if move.is_scrap and kind != 'scrap':
            raise ValidationError(_('Scrap requires an internal source and inventory scrap destination.'))
        if kind != 'scrap' and line.picking_id.picking_type_id.code != {
                'receipt': 'incoming', 'customer_return': 'incoming', 'delivery': 'outgoing',
                'vendor_return': 'outgoing', 'internal': 'internal'}[kind]:
            raise ValidationError(_('The operation type does not match the executed catch-weight route.'))
        warehouse = line.picking_id.picking_type_id.warehouse_id
        rule_warehouse = move.warehouse_id or warehouse
        if not dest.warehouse_id:
            rule_warehouse = self.env['stock.warehouse']
        if self.env['stock.rule'].sudo()._get_push_rule(move, dest, move.route_ids, rule_warehouse):
            raise ValidationError(_('Automatic catch-weight push rules remain unsupported; measure each explicit internal leg.'))
        internal = dest if kind in ('receipt', 'customer_return') else source
        if any(loc.company_id != line.company_id for loc in (source, dest) if loc.usage == 'internal') or any(
                loc.company_id and loc.company_id != line.company_id for loc in (source, dest)):
            raise ValidationError(_('Catch-weight locations must belong to the movement company.'))
        for record in (source | dest):
            record.check_access('read')
        lot = line.lot_id
        if line.product_id.tracking and not lot:
            raise ValidationError(_('A final lot or serial identity is required for every measured line.'))
        if lot:
            lot.check_access('read')
            if lot.product_id != line.product_id or (lot.company_id and lot.company_id != line.company_id):
                raise ValidationError(_('Invalid lot or serial product/company relationship.'))
        for package, location in ((line.package_id, source), (line.result_package_id, dest)):
            if not package:
                continue
            package.check_access('read')
            if (package.owner_id or (package.company_id and package.company_id != line.company_id)
                    or package.parent_package_id or package.child_package_ids or package.package_dest_id):
                raise ValidationError(_('Package owner, company or nesting is unsupported.'))
            if package.location_id and package.location_id != location:
                # A whole package remains at its source until standard quant completion.
                if not (package == line.package_id == line.result_package_id and package.location_id == source):
                    raise ValidationError(_('Package location does not match the executed stock identity.'))
        if line.uom_id != line.product_id.uom_id:
            raise ValidationError(_('Phase 2 execution requires the product inventory Units UoM.'))
        pieces = line._cw_pieces()
        if line.product_id.tracking == 'serial' and pieces != 1:
            raise ValidationError(_('Each serial requires exactly one piece and its own independent measurement.'))
        if not pieces:
            raise ValidationError(_('A posted catch-weight movement requires positive executed pieces.'))
        if number(line.quantity_product_uom, zero=True) != Decimal(pieces):
            raise ValidationError(_('Stored executed product quantity differs from the verified movement quantity.'))
        if not line.cw_measured_at or not line.cw_measured_by_id:
            raise ValidationError(_('Actual measured weight is missing.'))
        kg = self.env['gt.cw.weight']._measurement(pieces, line.cw_actual_weight, line.cw_weight_uom_id)
        if canonical(kg) != canonical(line.cw_actual_weight_kg):
            raise ValidationError(_('Canonical weight does not match the original measurement.'))
        if config.tolerance_enabled and not self.env['gt.cw.weight']._within_tolerance(
                kg, pieces, config.minimum_weight_per_piece, config.maximum_weight_per_piece):
            raise ValidationError(_('Measured weight is outside tolerance; approvals are unavailable in Phase 2.'))
        nominal = canonical(config.nominal_weight_per_piece)
        expected = canonical(nominal * pieces)
        return dict(company_id=line.company_id.id, product_id=line.product_id.id,
                    location_id=source.id, location_dest_id=dest.id, move_id=move.id,
                    move_line_id=line.id, picking_id=line.picking_id.id,
                    transaction_type=kind, piece_quantity=pieces, weight_kg=kg,
                    lot_id=lot.id, package_id=line.package_id.id, result_package_id=line.result_package_id.id,
                    lot_name_snapshot=lot.name or '', source_package_snapshot=line.package_id.name or '',
                    destination_package_snapshot=line.result_package_id.name or '',
                    scrap_move_id=move.id if kind == 'scrap' else False,
                    original_measurement=line.cw_actual_weight, original_uom_id=line.cw_weight_uom_id.id,
                    measured_by_id=line.cw_measured_by_id.id, measured_at=line.cw_measured_at,
                    nominal_weight_kg=float(nominal), expected_weight_kg=float(expected),
                    variance_weight_kg=float(canonical(kg) - expected),
                    user_id=self.env.uid, source_reference=line.picking_id.name or move.reference,
                    event_key='stock.move.line:%s:completion:1' % line.id,
                    event_fingerprint=line._cw_fingerprint()), internal

    def _post(self, lines, configs):
        by_key = {(c.company_id.id, c.product_id.id): c for c in configs}
        prepared = []
        for line in lines:
            config = by_key.get((line.company_id.id, line.product_id.id))
            if config and line.quantity:
                values, internal = self._prepare(line, config)
                prepared.append((line, values, internal))
        # Fetch exact-dimensional records once for the entire completion batch.
        balance_model = self.env['gt.cw.balance'].sudo()
        common_domain = [('company_id', 'in', lines.company_id.ids), ('product_id', 'in', lines.product_id.ids),
                         ('location_id', 'in', list({p[2].id for p in prepared})),
                         ('lot_id', '=', False), ('package_id', '=', False)]
        balances = balance_model.search(common_domain) if prepared else balance_model
        balances_by_key = {(b.company_id.id, b.product_id.id, b.location_id.id): b for b in balances}
        quants = self.env['stock.quant'].search(common_domain + [('owner_id', '=', False)]) if prepared else self.env['stock.quant']
        quants.invalidate_recordset(['quantity', 'reserved_quantity'])
        pieces_by_key, reserved_by_key, own_by_key, batch_deltas = {}, {}, {}, {}
        for quant in quants:
            key = (quant.company_id.id, quant.product_id.id, quant.location_id.id)
            pieces_by_key[key] = pieces_by_key.get(key, Decimal(0)) + Decimal(str(quant.quantity))
            reserved_by_key[key] = reserved_by_key.get(key, Decimal(0)) + Decimal(str(quant.reserved_quantity))
        for line in lines:
            if line.state in ('assigned', 'partially_available'):
                key = (line.company_id.id, line.product_id.id, line.location_id.id)
                own_by_key[key] = own_by_key.get(key, Decimal(0)) + Decimal(str(line.quantity_product_uom))
        locked = set()
        # No partial writes until every measurement and route has been validated.
        for line, values, internal in sorted(prepared, key=lambda p: (
                p[1]['company_id'], p[1]['product_id'], p[2].id, p[0].id)):
            key = (line.company_id.id, line.product_id.id, internal.id)
            balance = balances_by_key.get(key)
            pieces = pieces_by_key.get(key, Decimal(0))
            if not balance:
                if values['transaction_type'] == 'delivery':
                    raise ValidationError(_('Outbound catch-weight balance is missing; reconcile stock first.'))
                if pieces:
                    raise ValidationError(_('Existing pieces require a measured opening balance before receipts.'))
                balance = super(ProtectedWeightRecord, balance_model).create({
                    'company_id': line.company_id.id, 'product_id': line.product_id.id,
                    'location_id': internal.id, 'weight_kg': 0})
                balances_by_key[key] = balance
            if balance.id not in locked:
                self.env.cr.execute('SELECT id FROM gt_cw_balance WHERE id=%s FOR UPDATE', [balance.id])
                balance.invalidate_recordset()
                locked.add(balance.id)
            before = canonical(balance.weight_kg)
            actual = canonical(values['weight_kg'])
            direction = 1 if values['transaction_type'] == 'receipt' else -1
            # Batch piece deltas are local, never a second persistent inventory.
            key = (line.company_id.id, line.product_id.id, internal.id)
            previous = batch_deltas.get(key, 0)
            pieces += previous
            if pieces < 0 or bool(pieces) != bool(before):
                raise ValidationError(_('Existing pieces and actual weight require reconciliation.'))
            if direction < 0:
                if before <= 0 or pieces <= 0 or values['piece_quantity'] > pieces or actual > before:
                    raise ValidationError(_('Insufficient pieces or actual weight for this exact stock identity.'))
                # Do not spend another transfer's reservations. Own reservations
                # are already part of physical stock and must not be added twice.
                reserved_other = max(Decimal(0), reserved_by_key.get(key, 0) - own_by_key.get(key, 0))
                if pieces - values['piece_quantity'] < reserved_other:
                    raise ValidationError(_('Pieces are reserved for another transfer.'))
            after = canonical(before + direction * actual)
            remaining = pieces + direction * values['piece_quantity']
            if after < 0 or remaining < 0 or bool(remaining) != bool(after):
                raise ValidationError(_('Remaining pieces and measured weight are inconsistent.'))
            values.update(balance_before_kg=float(before), balance_after_kg=float(after), balance_id=balance.id)
            ledger = self._create_ledger(values)
            super(ProtectedWeightRecord, balance).write({
                'weight_kg': float(after), 'last_movement_date': ledger.transaction_date,
                'last_ledger_id': ledger.id, 'reconciliation_status': 'matched'})
            super(StockMoveLine, line).write({'cw_ledger_id': ledger.id})
            batch_deltas[key] = previous + direction * values['piece_quantity']

    def _create_ledger(self, values):
        return super(ProtectedWeightRecord, self.env['gt.cw.ledger'].sudo()).create(values)


class StockMoveLine(models.Model):
    _inherit = 'stock.move.line'

    cw_enabled = fields.Boolean(compute='_compute_cw', compute_sudo=False)
    cw_measurement_state = fields.Selection([
        ('na', 'Not Applicable'), ('missing', 'Missing'), ('measured', 'Measured'), ('posted', 'Posted')],
        compute='_compute_cw', compute_sudo=False)
    cw_actual_weight = fields.Float('Actual Weight', digits=(24, 9), copy=False)
    cw_weight_uom_id = fields.Many2one('uom.uom', string='Weight Unit', copy=False,
                                     default=lambda self: self.env.ref('uom.product_uom_kgm'))
    cw_actual_weight_kg = fields.Float('Actual Weight (KG)', digits=(24, 9), readonly=True, copy=False)
    cw_expected_weight_kg = fields.Float('Expected Weight (KG)', compute='_compute_cw', digits=(24, 9))
    cw_weight_variance_kg = fields.Float('Weight Variance (KG)', compute='_compute_cw', digits=(24, 9))
    cw_weight_variance_percent = fields.Float('Variance (%)', compute='_compute_cw', digits=(24, 9))
    cw_average_weight_per_piece = fields.Float('Average KG per Piece', compute='_compute_cw', digits=(24, 9))
    cw_measured_by_id = fields.Many2one('res.users', readonly=True, copy=False)
    cw_measured_at = fields.Datetime(readonly=True, copy=False)
    cw_measurement_note = fields.Text(copy=False)
    cw_ledger_id = fields.Many2one('gt.cw.ledger', readonly=True, copy=False, ondelete='restrict')

    @api.depends('product_id', 'company_id', 'quantity', 'uom_id', 'cw_actual_weight_kg', 'cw_measured_at',
                 'cw_ledger_id', 'product_id.cw_config_ids.nominal_weight_per_piece',
                 'product_id.cw_config_ids.state')
    def _compute_cw(self):
        configs = self.env['gt.cw.engine']._configs(self.product_id, self.company_id)
        mapping = {(c.company_id.id, c.product_id.id): c for c in configs}
        for line in self:
            config = mapping.get((line.company_id.id, line.product_id.id))
            line.cw_enabled = bool(config or line.cw_ledger_id)
            line.cw_measurement_state = ('posted' if line.cw_ledger_id else 'measured' if line.cw_measured_at
                                         else 'missing') if line.cw_enabled else 'na'
            expected = (line.cw_ledger_id.expected_weight_kg if line.cw_ledger_id else
                        float(canonical(Decimal(str(line.quantity_product_uom)) * canonical(config.nominal_weight_per_piece)))
                        if config else 0)
            line.cw_expected_weight_kg = expected
            variance = float(canonical(line.cw_actual_weight_kg) - canonical(expected)) if line.cw_measured_at else 0
            line.cw_weight_variance_kg = variance
            line.cw_weight_variance_percent = variance / expected * 100 if expected and line.cw_measured_at else 0
            line.cw_average_weight_per_piece = line.cw_actual_weight_kg / line.quantity_product_uom if line.quantity_product_uom else 0

    def _cw_pieces(self):
        self.ensure_one()
        raw = self.uom_id._compute_quantity(self.quantity, self.product_id.uom_id, round=False)
        return self.env['gt.cw.weight']._check_pieces(raw)

    def _cw_fingerprint(self):
        self.ensure_one()
        data = {key: self[key].id if self._fields[key].type == 'many2one' else self[key]
                for key in sorted(IDENTITY - {'quant_id'})}
        data.update(executed_product_quantity=str(self.quantity_product_uom),
                    weight=str(canonical(self.cw_actual_weight_kg)), original=str(self.cw_actual_weight),
                    unit=self.cw_weight_uom_id.id, measured_by=self.cw_measured_by_id.id,
                    measured_at=str(self.cw_measured_at), note=self.cw_measurement_note or '')
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def _cw_verify_posting(self):
        for line in self.filtered('cw_ledger_id'):
            ledger = line.cw_ledger_id
            if (ledger.event_key != 'stock.move.line:%s:completion:1' % line.id
                    or ledger.event_fingerprint != line._cw_fingerprint()):
                raise ValidationError(_('Repeated stock event differs from its immutable ledger.'))

    def _cw_clear_measurements(self):
        for line in self.filtered('cw_measured_at'):
            if line.cw_ledger_id:
                raise ValidationError(_('Posted catch-weight measurements are immutable.'))
            super(StockMoveLine, line).write({'cw_actual_weight': 0, 'cw_actual_weight_kg': 0,
                                            'cw_measured_by_id': False, 'cw_measured_at': False})

    def _cw_authorize_measurement(self):
        self.check_access('write')
        if not self.env.su and not self.env.user.has_group('gt_catch_weight_inventory.group_cw_operator'):
            raise AccessError(_('Only Catch-Weight Operators may enter measurements.'))
        if any(line.company_id not in self.env.companies for line in self):
            raise AccessError(_('Measurement company is not authorized.'))

    def _cw_capture(self, values):
        self._cw_authorize_measurement()
        for line in self:
            if not line.cw_enabled or line.state in ('done', 'cancel'):
                raise ValidationError(_('Measurement requires a draft operational catch-weight line.'))
            unit = self.env['uom.uom'].browse(values.get('cw_weight_uom_id', line.cw_weight_uom_id.id))
            if not unit.exists():
                raise ValidationError(_('Select kilograms or pounds for the original measurement.'))
            kg = self.env['gt.cw.weight']._measurement(line._cw_pieces(), line.cw_actual_weight, unit)
            super(StockMoveLine, line).write({'cw_actual_weight_kg': kg,
                'cw_measured_by_id': self.env.uid, 'cw_measured_at': fields.Datetime.now()})

    @api.model_create_multi
    def create(self, vals_list):
        with self.env.cr.savepoint():
            for vals in vals_list:
                if (AUDIT | DERIVED) & vals.keys():
                    raise AccessError(_('Measurement audit fields are server controlled.'))
                if 'quantity' in vals:
                    move = self.env['stock.move'].browse(vals.get('move_id'))
                    product = self.env['product.product'].browse(vals.get('product_id')) or move.product_id
                    company = move.company_id or self.env['res.company'].browse(vals.get('company_id')) or self.env.company
                    if self.env['gt.cw.engine']._configs(product, company):
                        self.env['gt.cw.weight']._check_pieces(vals['quantity'])
                if 'cw_actual_weight' in vals:
                    number(vals['cw_actual_weight'])
                # Explicit values defeat RPC context default injection.
                vals.update(cw_actual_weight_kg=0, cw_measured_by_id=False, cw_measured_at=False, cw_ledger_id=False)
                if 'cw_actual_weight' not in vals:
                    vals['cw_actual_weight'] = 0
            lines = super().create(vals_list)
            for line, vals in zip(lines, vals_list):
                if line.cw_enabled and 'quantity_product_uom' in vals:
                    raise AccessError(_('Executed product quantity is computed by the server.'))
                if line.cw_enabled and number(line.quantity_product_uom, zero=True) != Decimal(line._cw_pieces()):
                    raise ValidationError(_('Stored executed product quantity differs from the movement quantity.'))
                if line.cw_enabled and 'quantity' in vals:
                    self.env['gt.cw.weight']._check_pieces(vals['quantity'])
                if line.cw_enabled and line.state == 'done':
                    raise ValidationError(_('Direct completed catch-weight line creation is unsupported.'))
                if vals.get('cw_actual_weight'):
                    line._cw_capture(vals)
            return lines

    def write(self, vals):
        vals = dict(vals)
        # The identity onchange clears the editable Float to zero. Treat that
        # paired value as invalidation, never as a new zero-weight measurement.
        if ('cw_actual_weight' in vals and vals['cw_actual_weight'] in (0, False)
                and IDENTITY & vals.keys() and any(
                    (line[key].id if line._fields[key].type == 'many2one' else line[key]) != vals[key]
                    for line in self for key in IDENTITY & vals.keys())):
            vals.pop('cw_actual_weight')
        if (AUDIT | DERIVED) & vals.keys():
            raise AccessError(_('Measurement audit fields are server controlled.'))
        if 'quantity_product_uom' in vals and (self.cw_ledger_id or self.env['gt.cw.engine']._configs(self.product_id, self.company_id)):
            raise AccessError(_('Executed product quantity is computed by the server.'))
        if 'quantity' in vals and self.env['gt.cw.engine']._configs(self.product_id, self.company_id):
            self.env['gt.cw.weight']._check_pieces(vals['quantity'])
        if 'cw_actual_weight' in vals:
            number(vals['cw_actual_weight'])
        with self.env.cr.savepoint():
            for line in self:
                if line.cw_enabled and vals.get('state') == 'done':
                    raise ValidationError(_('Use the stock completion engine rather than writing a done line state.'))
                if (line.cw_ledger_id or (line.cw_enabled and line.state == 'done')) and (IDENTITY | INPUT | {'state'}) & vals.keys():
                    raise ValidationError(_('Completed catch-weight measurements and movement identities are immutable.'))
            if INPUT & vals.keys():
                self._cw_authorize_measurement()
            for line in self:
                changed = any((line[key].id if line._fields[key].type == 'many2one' else line[key]) != vals[key]
                              for key in IDENTITY & vals.keys())
                if changed and line.cw_measured_at:
                    line._cw_clear_measurements()
                if 'cw_weight_uom_id' in vals and 'cw_actual_weight' not in vals and line.cw_measured_at:
                    raise ValidationError(_('Re-enter the independent measurement when changing its original unit.'))
            result = super().write(vals)
            if 'cw_actual_weight' in vals:
                self._cw_capture(vals)
            return result

    @api.onchange(*sorted(IDENTITY - {'move_id', 'picking_id', 'quant_id'}))
    def _onchange_cw_identity(self):
        if not self.cw_ledger_id:
            self.cw_actual_weight = self.cw_actual_weight_kg = 0
            self.cw_measured_by_id = self.cw_measured_at = False

    def _action_done(self):
        with self.env.cr.savepoint():
            engine = self.env['gt.cw.engine']
            configs = engine._configs(self.product_id, self.company_id)
            engine._lock(configs)
            posted = self.filtered('cw_ledger_id')
            posted._cw_verify_posting()
            pending = self - posted
            # Standard zero lines are deleted and must never receive ledger events.
            engine._post(pending, configs)
            with completion_scope(_QUANT_SCOPE):
                return super(StockMoveLine, pending)._action_done()

    def unlink(self):
        if self.filtered('cw_ledger_id'):
            raise ValidationError(_('Posted catch-weight lines cannot be deleted.'))
        return super().unlink()

    def _action_reset_to_progress(self):
        if self.filtered(lambda l: l.cw_enabled or l.cw_ledger_id):
            raise ValidationError(_('Catch-weight stock reversal requires a future compensating workflow.'))
        return super()._action_reset_to_progress()


class StockMove(models.Model):
    _inherit = 'stock.move'

    def _action_done(self, cancel_backorder=False):
        with self.env.cr.savepoint():
            self.move_line_ids._cw_verify_posting()
            engine = self.env['gt.cw.engine']
            configs = engine._configs(self.product_id, self.company_id)
            engine._lock(configs)
            keys = {(c.company_id.id, c.product_id.id) for c in configs}
            for move in self:
                if (move.company_id.id, move.product_id.id) in keys and move.state not in ('done', 'cancel'):
                    if any(line.product_id != move.product_id or line.company_id != move.company_id
                           or line.picking_id != move.picking_id for line in move.move_line_ids):
                        raise ValidationError(_('Catch-weight move lines must match the move product, company and picking.'))
                    if move.quantity != move.product_uom_qty:
                        raise ValidationError(_('Partial and excess catch-weight execution is deferred to Phase 3.'))
            with completion_scope(_MOVE_SCOPE):
                return super()._action_done(cancel_backorder=cancel_backorder)

    @api.model_create_multi
    def create(self, vals_list):
        with self.env.cr.savepoint():
            records = super().create(vals_list)
            if records.filtered(lambda m: m.state == 'done' and self.env['gt.cw.engine']._configs(m.product_id, m.company_id)):
                raise ValidationError(_('Direct completed catch-weight move creation is unsupported.'))
            return records

    def write(self, vals):
        sensitive = {'state', 'product_id', 'company_id', 'location_id', 'location_dest_id', 'uom_id',
                     'quantity', 'product_uom_qty', 'move_line_ids', 'picking_id'}
        if sensitive & vals.keys() and not _MOVE_SCOPE.get():
            for move in self:
                if (move.move_line_ids.cw_ledger_id or self.env['gt.cw.engine']._configs(
                        move.product_id | self.env['product.product'].browse(vals.get('product_id', [])),
                        move.company_id | self.env['res.company'].browse(vals.get('company_id', [])))):
                    if move.state == 'done' or vals.get('state') == 'done':
                        raise ValidationError(_('Completed catch-weight moves require the verified completion engine.'))
        with self.env.cr.savepoint():
            for move in self:
                relevant = {'product_id', 'company_id', 'location_id', 'location_dest_id', 'uom_id', 'picking_id'}
                if any(move[key].id != vals[key] for key in relevant & vals.keys()):
                    move.move_line_ids._cw_clear_measurements()
            return super().write(vals)


class StockQuant(models.Model):
    _inherit = 'stock.quant'

    def _cw_guard(self, products, companies=None):
        if not _QUANT_SCOPE.get() and self.env['gt.cw.engine']._configs(products, companies):
            raise ValidationError(_('Direct catch-weight stock mutation is unsupported; use a measured receipt or delivery.'))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            product = self.env['product.product'].browse(vals.get('product_id') or self.env.context.get('default_product_id'))
            location = self.env['stock.location'].browse(vals.get('location_id') or self.env.context.get('default_location_id'))
            if (vals.get('quantity', self.env.context.get('default_quantity', 0)) or
                    {'inventory_quantity', 'inventory_quantity_auto_apply'} & vals.keys()):
                self._cw_guard(product, location.company_id or self.env.companies)
        return super().create(vals_list)

    def write(self, vals):
        if {'quantity', 'product_id', 'location_id', 'lot_id', 'package_id', 'owner_id',
            'inventory_quantity', 'inventory_quantity_auto_apply', 'company_id'} & vals.keys():
            for quant in self:
                companies = quant.company_id | self.env['stock.location'].browse(vals.get('location_id', [])).company_id
                quant._cw_guard(quant.product_id | self.env['product.product'].browse(vals.get('product_id', [])),
                                companies or self.env.companies)
        return super().write(vals)

    def unlink(self):
        for quant in self.filtered(lambda q: q.quantity):
            quant._cw_guard(quant.product_id, quant.company_id or self.env.companies)
        return super().unlink()

    def _update_available_quantity(self, product_id, location_id, quantity=False, reserved_quantity=False,
                                   lot_id=None, package_id=None, owner_id=None, in_date=None):
        if quantity:
            self._cw_guard(product_id, location_id.company_id or self.env.companies)
        return super()._update_available_quantity(product_id, location_id, quantity, reserved_quantity,
                                                  lot_id, package_id, owner_id, in_date)


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    cw_line_count = fields.Integer(compute='_compute_cw_summary')
    cw_measured_count = fields.Integer(compute='_compute_cw_summary')
    cw_missing_count = fields.Integer(compute='_compute_cw_summary')
    cw_total_expected_kg = fields.Float(compute='_compute_cw_summary', digits=(24, 9))
    cw_total_actual_kg = fields.Float(compute='_compute_cw_summary', digits=(24, 9))
    cw_total_variance_kg = fields.Float(compute='_compute_cw_summary', digits=(24, 9))
    cw_measurements_incomplete = fields.Boolean(compute='_compute_cw_summary')

    @api.depends('move_line_ids.cw_enabled', 'move_line_ids.cw_measurement_state',
                 'move_line_ids.cw_actual_weight_kg', 'move_line_ids.cw_expected_weight_kg', 'move_line_ids.quantity')
    def _compute_cw_summary(self):
        for picking in self:
            lines = picking.move_line_ids.filtered(lambda l: l.cw_enabled and l.quantity > 0)
            measured = lines.filtered(lambda l: l.cw_measurement_state in ('measured', 'posted'))
            picking.cw_line_count = len(lines)
            picking.cw_measured_count = len(measured)
            picking.cw_missing_count = len(lines - measured)
            picking.cw_measurements_incomplete = bool(lines - measured)
            picking.cw_total_expected_kg = float(sum((canonical(l.cw_expected_weight_kg) for l in lines), Decimal(0)))
            picking.cw_total_actual_kg = float(sum((canonical(l.cw_actual_weight_kg) for l in measured), Decimal(0)))
            picking.cw_total_variance_kg = float(sum((canonical(l.cw_weight_variance_kg) for l in measured), Decimal(0)))

    def write(self, vals):
        relevant = {'company_id', 'location_id', 'location_dest_id', 'owner_id', 'picking_type_id',
                    'return_id', 'backorder_id'}
        with self.env.cr.savepoint():
            for picking in self:
                changed = any(picking[key].id != vals[key] for key in relevant & vals.keys())
                if changed or {'move_ids', 'move_line_ids'} & vals.keys():
                    if picking.move_line_ids.cw_ledger_id:
                        raise ValidationError(_('Posted catch-weight picking identity is immutable.'))
                    picking.move_line_ids._cw_clear_measurements()
                if vals.get('state') == 'done' and self.env['gt.cw.engine']._configs(
                        picking.move_ids.product_id, picking.company_id):
                    raise ValidationError(_('Use catch-weight stock completion rather than writing a done state.'))
            return super().write(vals)

    def button_validate(self):
        with self.env.cr.savepoint():
            self.move_line_ids._cw_verify_posting()
            return super().button_validate()

    def _action_done(self):
        with self.env.cr.savepoint():
            return super()._action_done()
