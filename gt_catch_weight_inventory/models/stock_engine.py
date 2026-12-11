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
_LOT_ASSIGNMENT = ContextVar('cw_lot_assignment', default=False)
IDENTITY = {'product_id', 'quantity', 'uom_id', 'company_id', 'location_id',
            'location_dest_id', 'lot_id', 'lot_name', 'package_id',
            'result_package_id', 'owner_id', 'move_id', 'picking_id', 'quant_id', 'cw_original_ledger_id'}
AUDIT = {'cw_actual_weight_kg', 'cw_measured_by_id', 'cw_measured_at', 'cw_ledger_id'}
INPUT = {'cw_actual_weight', 'cw_weight_uom_id', 'cw_measurement_note'}
DERIVED = {'cw_enabled', 'cw_measurement_state', 'cw_expected_weight_kg', 'cw_weight_variance_kg',
           'cw_weight_variance_percent', 'cw_average_weight_per_piece', 'cw_original_move_id',
           'cw_eligible_return_pieces', 'cw_eligible_return_weight_kg', 'cw_available_weight_kg'}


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
        actor_line = line if self.env.uid == 1 else line.sudo(False)
        if line.company_id not in actor_line.env.companies:
            raise AccessError(_('Catch-weight movement company is not authorized.'))
        actor_line.check_access('write')
        if self.env.uid != 1 and not self.env.user.has_group('gt_catch_weight_inventory.group_cw_operator'):
            raise AccessError(_('Catch-Weight Operator access is required.'))
        if not _MOVE_SCOPE.get():
            raise ValidationError(_('Complete catch-weight lines through their stock move or picking; direct line execution is unsupported.'))
        move = line.move_id
        if any(name in line.picking_id._fields and line.picking_id[name]
               for name in ('pos_order_id', 'pos_session_id')):
            raise ValidationError(_('POS catch-weight integration is unsupported.'))
        if any(name in move._fields and move[name]
               for name in ('production_id', 'raw_material_production_id')):
            raise ValidationError(_('Manufacturing catch-weight integration is unsupported.'))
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
        routes = move.route_ids | line.result_package_id.package_type_id.route_ids
        push = self.env['stock.rule'].sudo()._get_push_rule(move, dest, routes, rule_warehouse)
        supported_push = (push.location_src_id.usage == 'internal'
            and push.location_src_id.company_id == line.company_id
            and ((push.location_dest_id.usage == 'internal' and push.location_dest_id.company_id == line.company_id
                  and push.picking_type_id.code == 'internal')
                 or (push.location_dest_id.usage == 'customer'
                     and (not push.location_dest_id.company_id or push.location_dest_id.company_id == line.company_id)
                     and push.picking_type_id.code == 'outgoing')))
        if push and (push.auto == 'transparent' or not supported_push
                     or (push.company_id and push.company_id != line.company_id)):
            raise ValidationError(_('Unsupported catch-weight push rules: every generated internal or delivery leg requires a fresh measurement.'))
        internal = dest if kind in ('receipt', 'customer_return') else source
        if any(loc.company_id != line.company_id for loc in (source, dest) if loc.usage == 'internal') or any(
                loc.company_id and loc.company_id != line.company_id for loc in (source, dest)):
            raise ValidationError(_('Catch-weight locations must belong to the movement company.'))
        for record in (source | dest):
            (record if self.env.uid == 1 else record.sudo(False)).check_access('read')
        lot = line.lot_id
        if line.product_id.tracking and not lot:
            raise ValidationError(_('A final lot or serial identity is required for every measured line.'))
        if lot:
            (lot if self.env.uid == 1 else lot.sudo(False)).check_access('read')
            if lot.product_id != line.product_id or (lot.company_id and lot.company_id != line.company_id):
                raise ValidationError(_('Invalid lot or serial product/company relationship.'))
        for package, location in ((line.package_id, source), (line.result_package_id, dest)):
            if not package:
                continue
            (package if self.env.uid == 1 else package.sudo(False)).check_access('read')
            if (package.owner_id or (package.company_id and package.company_id != line.company_id)
                    or package.parent_package_id or package.child_package_ids or package.package_dest_id
                    or any(q.owner_id or q.company_id != line.company_id for q in package.contained_quant_ids if q.quantity)):
                raise ValidationError(_('Package owner, company or nesting is unsupported.'))
            if package.location_id and package.location_id != location:
                # A whole package remains at its source until standard quant completion.
                if not (package == line.package_id == line.result_package_id and package.location_id == source):
                    raise ValidationError(_('Package location does not match the executed stock identity.'))
        if line.uom_id != line.product_id.uom_id:
            raise ValidationError(_('Catch-weight execution requires the product inventory Units UoM.'))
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
            kind_exception = 'below_minimum' if canonical(kg) < canonical(pieces * config.minimum_weight_per_piece) else 'above_maximum'
            self.env['gt.cw.exception']._require(line, config, kind_exception)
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
                    reason=line.cw_measurement_note or (', '.join(move.scrap_reason_tag_ids.mapped('name')) if kind == 'scrap' else False),
                    original_measurement=line.cw_actual_weight, original_uom_id=line.cw_weight_uom_id.id,
                    measured_by_id=line.cw_measured_by_id.id, measured_at=line.cw_measured_at,
                    nominal_weight_kg=float(nominal), expected_weight_kg=float(expected),
                    variance_weight_kg=float(canonical(kg) - expected),
                    user_id=self.env.uid, source_reference=line.picking_id.name or move.reference,
                    event_key='stock.move.line:%s:completion:1' % line.id,
                    event_fingerprint=line._cw_fingerprint()), internal

    def _return_allocation(self, line, values, returned):
        original_move = line.move_id.origin_returned_move_id
        if not original_move:
            if line.cw_original_ledger_id:
                raise ValidationError(_('Original ledger allocation is only valid for returns.'))
            return
        original_move.check_access('read')
        if (original_move.state != 'done' or original_move.origin_returned_move_id
                or original_move.company_id != line.company_id or original_move.product_id != line.product_id):
            raise ValidationError(_('Invalid original movement or unsupported return-of-return.'))
        expected = 'delivery' if values['transaction_type'] == 'customer_return' else 'receipt'
        eligible = original_move.move_line_ids.cw_ledger_id.filtered(
            lambda e: e.transaction_type == expected and e.lot_id == line.lot_id
            and e.company_id == line.company_id and e.product_id == line.product_id)
        if line.cw_original_ledger_id:
            eligible &= line.cw_original_ledger_id
        if len(eligible) != 1:
            raise ValidationError(_('Return allocation is ambiguous or invalid; select one eligible original ledger event per line.'))
        eligible.check_access('read')
        if line.picking_id.partner_id != original_move.picking_id.partner_id:
            raise ValidationError(_('Return customer/vendor must match the original completed transaction.'))
        external = eligible.location_dest_id if expected == 'delivery' else eligible.location_id
        if external != (line.location_id if expected == 'delivery' else line.location_dest_id):
            raise ValidationError(_('Return external location must match the original transaction.'))
        old_pieces, old_kg = returned.get(eligible.id, (Decimal(0), Decimal(0)))
        pieces = old_pieces + Decimal(values['piece_quantity'])
        kg = canonical(old_kg + canonical(values['weight_kg']))
        if pieces > Decimal(str(eligible.piece_quantity)):
            raise ValidationError(_('Return quantity exceeds the original eligible pieces.'))
        if (kg > canonical(eligible.weight_kg) or
                (pieces == Decimal(str(eligible.piece_quantity))) != (kg == canonical(eligible.weight_kg))):
            config = self._configs(line.product_id, line.company_id)
            self.env['gt.cw.exception']._require(line, config, values['transaction_type'])
        returned[eligible.id] = (pieces, kg)
        values.update(original_ledger_id=eligible.id, cumulative_returned_pieces=float(pieces),
                      cumulative_returned_weight_kg=float(kg))

    def _post(self, lines, configs):
        by_key = {(c.company_id.id, c.product_id.id): c for c in configs}
        prepared = []
        for line in lines.exists():
            config = by_key.get((line.company_id.id, line.product_id.id))
            if config and line.quantity:
                values, unused = self._prepare(line, config)
                prepared.append((line, values))
        if not prepared:
            return
        balance_model = self.env['gt.cw.balance'].sudo()
        domain = [('company_id', 'in', lines.company_id.ids), ('product_id', 'in', lines.product_id.ids)]
        # Product/company anchors protect both absent identities and return eligibility.
        balances = balance_model.search(domain)
        def key(record):
            return (record.company_id.id, record.product_id.id, record.location_id.id,
                    record.lot_id.id or False, record.package_id.id or False)
        balances_by_key = {key(b): b for b in balances}
        quants = self.env['stock.quant'].search(domain + [('owner_id', '=', False), ('location_id.usage', '=', 'internal')])
        quants.invalidate_recordset(['quantity', 'reserved_quantity'])
        quantities, reserved, own = {}, {}, {}
        for quant in quants:
            k = key(quant)
            quantities[k] = quantities.get(k, Decimal(0)) + Decimal(str(quant.quantity))
            reserved[k] = reserved.get(k, Decimal(0)) + Decimal(str(quant.reserved_quantity))
        for line in lines:
            if line.state in ('assigned', 'partially_available'):
                k = key(line)
                own[k] = own.get(k, Decimal(0)) + Decimal(str(line.quantity_product_uom))
        originals = lines.move_id.origin_returned_move_id.move_line_ids.cw_ledger_id
        returned = {e.id: (Decimal(0), Decimal(0)) for e in originals}
        if originals:
            groups = self.env['gt.cw.ledger'].sudo()._read_group(
                [('original_ledger_id', 'in', originals.ids)], ['original_ledger_id'],
                ['piece_quantity:sum', 'weight_kg:sum'])
            returned.update({e.id: (Decimal(str(p)), canonical(w)) for e, p, w in groups})
        affected = set()
        for line, values in sorted(prepared, key=lambda p: (p[1]['company_id'], p[1]['product_id'], p[0].id)):
            self._return_allocation(line, values, returned)
            actual, pieces = canonical(values['weight_kg']), Decimal(values['piece_quantity'])
            changes = []
            if line.location_id.usage == 'internal':
                changes.append(('source', key(line), -1))
            if line.location_dest_id.usage == 'internal':
                changes.append(('destination', (line.company_id.id, line.product_id.id, line.location_dest_id.id,
                                               line.lot_id.id or False, line.result_package_id.id or False), 1))
            updates = []
            for side, k, direction in changes:
                balance = balances_by_key.get(k)
                available = quantities.get(k, Decimal(0))
                if not balance:
                    if direction < 0:
                        raise ValidationError(_('Outbound catch-weight balance is missing; reconcile stock first.'))
                    if available:
                        raise ValidationError(_('Existing pieces require a measured opening balance before receipts.'))
                    balance = super(ProtectedWeightRecord, balance_model).create(dict(zip(
                        ('company_id', 'product_id', 'location_id', 'lot_id', 'package_id'), k), weight_kg=0))
                    balances_by_key[k] = balance
                self.env.cr.execute('SELECT id FROM gt_cw_balance WHERE id=%s FOR UPDATE', [balance.id])
                balance.invalidate_recordset()
                before = canonical(balance.weight_kg)
                if direction < 0:
                    if pieces > available or actual > before:
                        raise ValidationError(_('Insufficient pieces or actual weight for this exact stock identity.'))
                    other = max(Decimal(0), reserved.get(k, 0) - own.get(k, 0))
                    if available - pieces < other:
                        raise ValidationError(_('Pieces are reserved for another transfer.'))
                    if line.product_id.tracking == 'serial' and actual != before:
                        raise ValidationError(_('Serial weight discrepancy: transfer the complete serial actual weight.'))
                after = canonical(before + direction * actual)
                quantities[k] = available + direction * pieces
                if after < 0 or quantities[k] < 0:
                    raise ValidationError(_('Negative catch-weight stock is forbidden.'))
                values.update({side + '_balance_id': balance.id, side + '_weight_before_kg': float(before),
                               side + '_weight_after_kg': float(after)})
                updates.append((balance, after))
                affected.add(k)
            if line.product_id.tracking == 'serial':
                total = sum((q for k, q in quantities.items() if k[:2] == key(line)[:2] and k[3] == line.lot_id.id), Decimal(0))
                if total > 1:
                    raise ValidationError(_('Duplicate active internal serial stock is forbidden.'))
            # Preserve the original single-sided snapshot fields for existing consumers.
            side = 'source' if line.location_id.usage == 'internal' else 'destination'
            values.update(balance_id=values[side + '_balance_id'],
                          balance_before_kg=values[side + '_weight_before_kg'],
                          balance_after_kg=values[side + '_weight_after_kg'])
            approvals = self.env['gt.cw.exception'].search([('move_line_id', '=', line.id), ('state', '=', 'approved')])
            valid = approvals.filtered(lambda e: e.snapshot_identifier == e._current_snapshot())
            if len(valid) > 1:
                raise ValidationError(_('Multiple approved exceptions for the same movement must be resolved.'))
            values['exception_id'] = valid.id
            ledger = self._create_ledger(values)
            self.env['gt.cw.exception']._consume_for(line, ledger)
            for balance, after in updates:
                super(ProtectedWeightRecord, balance).write({'weight_kg': float(after),
                    'last_movement_date': ledger.transaction_date, 'last_ledger_id': ledger.id,
                    'reconciliation_status': 'matched'})
            super(StockMoveLine, line).write({'cw_ledger_id': ledger.id})
        # Check the atomic final batch, not transient zero/nonzero intermediate states.
        for k in affected:
            if bool(quantities[k]) != bool(canonical(balances_by_key[k].weight_kg)):
                raise ValidationError(_('Remaining pieces and measured weight are inconsistent; weight discrepancy requires correction.'))
        return {k: quantities[k] for k in affected}

    def _verify_quantities(self, expected):
        if not expected:
            return
        groups = self.env['stock.quant']._read_group([
            ('company_id', 'in', list({k[0] for k in expected})),
            ('product_id', 'in', list({k[1] for k in expected})),
            ('location_id', 'in', list({k[2] for k in expected})), ('owner_id', '=', False)],
            ['company_id', 'product_id', 'location_id', 'lot_id', 'package_id'], ['quantity:sum'])
        actual = {tuple(r.id or False for r in row[:5]): Decimal(str(row[5])) for row in groups}
        if any(actual.get(k, Decimal(0)) != qty for k, qty in expected.items()):
            raise ValidationError(_('Standard stock completion differs from the measured stock identities; the transaction was rolled back.'))

    def _create_ledger(self, values):
        ledger = self.env['gt.cw.ledger'].sudo().with_context({
            key: value for key, value in self.env.context.items() if not key.startswith('default_')})
        return super(ProtectedWeightRecord, ledger).create(dict(values, transaction_date=fields.Datetime.now()))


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
    cw_original_ledger_id = fields.Many2one('gt.cw.ledger', string='Original Return Event',
        check_company=True, copy=False, ondelete='restrict',
        domain="[('move_id', '=', cw_original_move_id), ('lot_id', '=', lot_id)]")
    cw_original_move_id = fields.Many2one(related='move_id.origin_returned_move_id')
    cw_eligible_return_pieces = fields.Float(compute='_compute_cw_return', digits=(24, 9))
    cw_eligible_return_weight_kg = fields.Float(compute='_compute_cw_return', digits=(24, 9))
    cw_available_weight_kg = fields.Float(compute='_compute_cw_available', digits=(24, 9))

    @api.depends('cw_original_ledger_id', 'move_id.origin_returned_move_id', 'lot_id')
    def _compute_cw_return(self):
        for line in self:
            original = line.cw_original_ledger_id
            if not original:
                candidates = line.move_id.origin_returned_move_id.move_line_ids.cw_ledger_id.filtered(
                    lambda e: e.lot_id == line.lot_id and e.transaction_type in ('receipt', 'delivery'))
                original = candidates if len(candidates) == 1 else self.env['gt.cw.ledger']
            line.cw_eligible_return_pieces = line.cw_eligible_return_weight_kg = 0
            if original:
                returned = self.env['gt.cw.ledger'].search([('original_ledger_id', '=', original.id)])
                line.cw_eligible_return_pieces = original.piece_quantity - sum(returned.mapped('piece_quantity'))
                line.cw_eligible_return_weight_kg = max(0, original.weight_kg - sum(returned.mapped('weight_kg')))

    @api.depends('company_id', 'product_id', 'location_id', 'lot_id', 'package_id')
    def _compute_cw_available(self):
        for line in self:
            balance = self.env['gt.cw.balance'].search([
                ('company_id', '=', line.company_id.id), ('product_id', '=', line.product_id.id),
                ('location_id', '=', line.location_id.id), ('lot_id', '=', line.lot_id.id),
                ('package_id', '=', line.package_id.id)], limit=1)
            line.cw_available_weight_kg = balance.weight_kg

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
                for key in sorted(IDENTITY - {'quant_id', 'cw_original_ledger_id'})}
        # Preserve Phase 2 event fingerprints for unchanged receipt/delivery
        # history. Explicit return allocation extends the fingerprint only when
        # present; no historical event is rewritten during upgrade.
        if self.cw_original_ledger_id:
            data['cw_original_ledger_id'] = self.cw_original_ledger_id.id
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
        self.env['gt.cw.exception']._invalidate_lines(self)

    def _cw_authorize_measurement(self):
        actor = self if self.env.uid == 1 else self.sudo(False)
        actor.check_access('write')
        if self.env.uid != 1 and not self.env.user.has_group('gt_catch_weight_inventory.group_cw_operator'):
            raise AccessError(_('Only Catch-Weight Operators may enter measurements.'))
        if any(line.company_id not in actor.env.companies for line in self):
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
                batch = _POST_BATCH.get()
                lot_resolution = (batch and not batch['posted'] and line in batch['lines']
                    and set(vals) == {'lot_id'} and not line.lot_id and line.lot_name
                    and self.env['stock.lot'].browse(vals['lot_id']).name == line.lot_name
                    and self.env['stock.lot'].browse(vals['lot_id']).product_id == line.product_id
                    and self.env['stock.lot'].browse(vals['lot_id']).company_id in (line.company_id, self.env['res.company']))
                if changed and line.cw_measured_at and not lot_resolution:
                    line._cw_clear_measurements()
                if 'cw_weight_uom_id' in vals and 'cw_actual_weight' not in vals and line.cw_measured_at:
                    raise ValidationError(_('Re-enter the independent measurement when changing its original unit.'))
            if _POST_BATCH.get() and set(vals) == {'lot_id'}:
                # Standard lot assignment updates reservations before storing the
                # final lot. These are not physical completion synchronizations.
                with completion_scope(_LOT_ASSIGNMENT):
                    result = super().write(vals)
            else:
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
            # Standard Odoo resolves/creates lots before its first quant sync.
            # Post there, with final identities, before reservations or pieces change.
            batch = {'lines': pending, 'configs': configs, 'posted': False}
            token = _POST_BATCH.set(batch)
            try:
                with completion_scope(_QUANT_SCOPE):
                    result = super(StockMoveLine, pending)._action_done()
                active = pending.exists().filtered(lambda l: l.cw_enabled and l.quantity > 0)
                if any(not l.cw_ledger_id for l in active):
                    raise ValidationError(_('Catch-weight completion did not pass the verified quant synchronization boundary.'))
                engine._verify_quantities(batch.get('expected'))
                active._cw_verify_posting()
                return result
            finally:
                _POST_BATCH.reset(token)

    def _synchronize_quant(self, quantity, location, action='available', in_date=False, **quants_value):
        batch = _POST_BATCH.get()
        if batch and not batch['posted'] and not _LOT_ASSIGNMENT.get():
            batch['expected'] = self.env['gt.cw.engine']._post(batch['lines'], batch['configs'])
            batch['posted'] = True
        # Supplier/customer locations can be company-neutral. Their quant fences
        # must use the actual movement company, not whichever company happens to
        # be first in a multi-company user's current session. Otherwise ordinary
        # stock in B can invalidate an independently approved request in A.
        line = self.with_company(self.company_id)
        return super(StockMoveLine, line)._synchronize_quant(
            quantity, location, action=action, in_date=in_date, **quants_value)

    def unlink(self):
        if self.filtered('cw_ledger_id'):
            raise ValidationError(_('Posted catch-weight lines cannot be deleted.'))
        return super().unlink()

    def _action_reset_to_progress(self):
        if self.filtered(lambda l: l.cw_enabled or l.cw_ledger_id):
            raise ValidationError(_('Reversing completed catch-weight lines is unsupported. Use an eligible measured return or a new independently approved inventory adjustment.'))
        return super()._action_reset_to_progress()


class StockMove(models.Model):
    _inherit = 'stock.move'

    def check_available_qty(self):
        self.ensure_one()
        if self.env['gt.cw.engine']._configs(self.product_id, self.company_id):
            # Core scrap preflight derives package from destination packages.
            # For CW scrap, use the actual source identity of each detailed line.
            # This is informational; the locked engine rechecks the entire batch.
            for line in self.move_line_ids.filtered(lambda l: l.quantity > 0):
                quants = self.env['stock.quant'].search([
                    ('company_id', '=', line.company_id.id), ('product_id', '=', line.product_id.id),
                    ('location_id', '=', line.location_id.id), ('lot_id', '=', line.lot_id.id),
                    ('package_id', '=', line.package_id.id), ('owner_id', '=', False)])
                if sum(quants.mapped('quantity')) < line.quantity_product_uom:
                    return False
            return bool(self.move_line_ids)
        return super().check_available_qty()

    def _action_scrap(self):
        with self.env.cr.savepoint():
            if self and all(move.state == 'done' for move in self) and self.move_line_ids.cw_ledger_id:
                self.move_line_ids._cw_verify_posting()
                return self
            return super()._action_scrap()

    def _action_cancel(self):
        if self.move_line_ids.cw_ledger_id:
            raise ValidationError(_('Posted catch-weight movements cannot be cancelled. Use an eligible measured return or a new independently approved inventory adjustment.'))
        return super()._action_cancel()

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
                    if move.quantity > move.product_uom_qty:
                        raise ValidationError(_('Excess catch-weight execution requires a separate measured movement.'))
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
                     'quantity', 'product_uom_qty', 'move_line_ids', 'picking_id', 'is_scrap', 'is_inventory',
                     'origin_returned_move_id'}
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
                relevant.add('origin_returned_move_id')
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

    def _check_move_lines_map_quant_package(self, package):
        # The core heuristic runs again AFTER quant synchronization while move
        # state is still assigned. Its comparison now sees remaining stock and
        # must not reinterpret an already executed CW line as a whole package.
        if self.move_line_ids.filtered(lambda l: l.package_id == package and l.cw_ledger_id):
            return False
        return super()._check_move_lines_map_quant_package(package)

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
        relevant = {'company_id', 'location_id', 'location_dest_id', 'owner_id', 'partner_id', 'picking_type_id',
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
