"""Inventory control requests. Standard quants remain the only piece inventory.

Private ORM calls below are execution capabilities, never context privileges.
"""
import hashlib
import json
from contextvars import ContextVar
from functools import wraps

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .foundation import ProtectedWeightRecord
from .stock_engine import canonical
from .weight import number

_POSTING_REQUEST = ContextVar('cw_posting_request', default=None)


def posting(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        self.ensure_one()
        token = _POSTING_REQUEST.set((self._name, self.id))
        try:
            return method(self, *args, **kwargs)
        finally:
            _POSTING_REQUEST.reset(token)
    return wrapped


def atomic(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self.env.cr.savepoint():
            return method(self, *args, **kwargs)
    return wrapped


def no_client_defaults(records):
    return records.with_context({k: v for k, v in records.env.context.items() if not k.startswith('default_')})


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


class StockRevision(models.Model):
    _name = 'gt.cw.stock.revision'
    _description = 'Private Stock Serialization Fence'

    company_id = fields.Many2one('res.company', required=True, ondelete='cascade')
    product_id = fields.Many2one('product.product', required=True, ondelete='cascade')
    revision = fields.Integer(default=0)
    _identity_unique = models.Constraint('UNIQUE(company_id, product_id)', 'Duplicate stock fence.')

    def _acquire(self, identities, changed=False):
        # Applies BEFORE config lookup, also to pending/unconfigured products.
        # ON CONFLICT UPDATE writes a row version even when revision is unchanged.
        # An old REPEATABLE READ snapshot must abort/retry the whole transaction.
        for company, product in sorted(set(identities)):
            if company and product:
                self.env.cr.execute('''INSERT INTO gt_cw_stock_revision
                    (company_id, product_id, revision) VALUES (%s,%s,%s)
                    ON CONFLICT (company_id, product_id) DO UPDATE
                    SET revision=gt_cw_stock_revision.revision + %s''',
                    [company, product, int(changed), int(changed)])
        self.env.invalidate_all()
        if changed:
            self.env['gt.cw.inventory']._invalidate_products(identities)

    def _version(self, company, product):
        self.env.cr.execute('SELECT revision FROM gt_cw_stock_revision WHERE company_id=%s AND product_id=%s',
                            [company.id, product.id])
        row = self.env.cr.fetchone()
        return row[0] if row else 0


class InventoryService(models.AbstractModel):
    _name = 'gt.cw.inventory'
    _description = 'Private Inventory Control Service'

    def _invalidate_products(self, identities):
        for company, product in sorted(set(identities)):
            if not company or not product:
                continue
            for model in ('gt.cw.opening', 'gt.cw.adjustment', 'gt.cw.exception'):
                # Restricted technical invalidation only. No approval/posting
                # privilege is elevated, and no foreign record data is returned.
                requests = self.env[model].sudo().search([('company_id', '=', company),
                    ('product_id', '=', product), ('state', 'in', ['submitted', 'under_review', 'approved'])])
                for request in requests:
                    if _POSTING_REQUEST.get() != (request._name, request.id):
                        request._invalidate()

    def _lock(self, config, controls=None, lines=None):
        self.env['gt.cw.stock.revision']._acquire([(config.company_id.id, config.product_id.id)])
        self.env['gt.cw.metadata']._stock(config, lines=lines, controls=controls)
        self.env['gt.cw.engine']._lock(config)

    def _discover(self, config):
        config.check_access('read')
        if config.company_id not in self.env.companies:
            raise AccessError(_('Inventory company is not authorized.'))
        config._validate_configuration()
        quants = self.env['stock.quant'].search([
            ('company_id', 'in', [config.company_id.id, False]), ('product_id', '=', config.product_id.id),
            ('location_id.usage', 'in', ['internal', 'transit'])])
        result, reserved = {}, {}
        serials = set()
        for q in quants:
            if config.state == 'pending' and q.inventory_quantity_set:
                raise ValidationError(_('Resolve or discard pending standard inventory counts before preparing opening measurements.'))
            if q.reserved_quantity < 0:
                raise ValidationError(_('Negative standard reservation requires investigation.'))
            key = (q.location_id.id, q.lot_id.id or False, q.package_id.id or False)
            reserved[key] = reserved.get(key, 0) + q.reserved_quantity
            if not q.quantity:
                continue
            if q.quantity < 0 or q.owner_id or q.location_id.usage != 'internal':
                raise ValidationError(_('Negative, owned or transit stock requires investigation before opening.'))
            self._identity(config, q.location_id, q.lot_id, q.package_id)
            result[key] = result.get(key, 0) + q.quantity
        if any(quantity > result.get(key, 0) for key, quantity in reserved.items()):
            raise ValidationError(_('Standard reservations exceed physical pieces. Resolve reservations before activation or correction.'))
        for key, pieces in result.items():
            self.env['gt.cw.weight']._check_pieces(pieces)
            if config.product_id.tracking == 'serial':
                if pieces != 1 or key[1] in serials:
                    raise ValidationError(_('Each serial must have exactly one piece in exactly one stock identity.'))
                serials.add(key[1])
        return result

    def _identity(self, config, location, lot, package):
        for record in (location, lot, package):
            record.check_access('read')
        if location.usage != 'internal' or location.company_id != config.company_id:
            raise ValidationError(_('Select an internal location of the configuration company.'))
        if config.product_id.tracking and not lot:
            raise ValidationError(_('Tracked stock requires its lot or serial.'))
        if lot and (lot.product_id != config.product_id or lot.company_id not in (config.company_id, self.env['res.company'])):
            raise ValidationError(_('Lot product/company does not match.'))
        if package and (package.owner_id or package.parent_package_id or package.child_package_ids
                        or package.package_dest_id or package.company_id not in (config.company_id, self.env['res.company'])
                        or (package.location_id and package.location_id != location)
                        or any(q.owner_id or q.company_id != config.company_id
                               for q in package.contained_quant_ids if q.quantity)):
            raise ValidationError(_('Unsupported package stock identity.'))

    def _snapshot(self, config):
        stock = self._discover(config)
        data = {'stock': sorted((str(k), v) for k, v in stock.items()),
                'revision': self.env['gt.cw.stock.revision']._version(config.company_id, config.product_id),
                'config': [config.id, str(config.write_date), config.nominal_weight_per_piece,
                           config.minimum_weight_per_piece, config.maximum_weight_per_piece,
                           config.tolerance_enabled, config.tolerance_policy]}
        return stock, digest(data)

    def _history(self, config):
        """Replay signed endpoint evidence. Never use this as editable stock."""
        result = {}
        events = self.env['gt.cw.ledger'].search([
            ('company_id', '=', config.company_id.id), ('product_id', '=', config.product_id.id)], order='id')
        for e in events:
            if e.control_line_id:
                line = e.control_line_id
                key = (line.location_id.id, line.lot_id.id or False, line.package_id.id or False)
                p, w = result.get(key, (0, canonical(0)))
                result[key] = (p + e.signed_piece_delta, w + canonical(e.signed_weight_delta_kg))
                continue
            for location, package, sign in ((e.location_id, e.package_id, -1),
                                            (e.location_dest_id, e.result_package_id, 1)):
                if location.usage == 'internal':
                    key = (location.id, e.lot_id.id or False, package.id or False)
                    p, w = result.get(key, (0, canonical(0)))
                    result[key] = (p + sign * e.piece_quantity, w + sign * canonical(e.weight_kg))
        return result


class ControlRequest(models.AbstractModel):
    _name = 'gt.cw.request'
    _description = 'Controlled Inventory Request'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _check_company_auto = True

    name = fields.Char(default=lambda self: _('New'), readonly=True, copy=False)
    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company, index=True)
    config_id = fields.Many2one('gt.cw.config', required=True, check_company=True, ondelete='restrict',
                               domain="[('company_id', '=', company_id)]")
    product_id = fields.Many2one(related='config_id.product_id', store=True)
    state = fields.Selection([(s, s.title()) for s in
        ('draft', 'submitted', 'approved', 'posted', 'rejected', 'cancelled', 'stale')], default='draft', required=True, copy=False)
    requested_by_id = fields.Many2one('res.users', readonly=True, required=True, copy=False)
    reviewed_by_id = fields.Many2one('res.users', readonly=True, copy=False)
    approved_by_id = fields.Many2one('res.users', readonly=True, copy=False)
    approved_at = fields.Datetime(readonly=True, copy=False)
    posted_by_id = fields.Many2one('res.users', readonly=True, copy=False)
    posted_at = fields.Datetime(readonly=True, copy=False)
    assigned_user_id = fields.Many2one('res.users', string='Independent Reviewer', required=True,
        domain="[('company_ids', 'in', [company_id]), ('active', '=', True)]")
    reason = fields.Text()
    rejection_reason = fields.Text()
    notes = fields.Text()
    snapshot_identifier = fields.Char(readonly=True, copy=False)
    measurement_date = fields.Datetime(default=fields.Datetime.now)
    # Evidence uses standard chatter attachments bound to this secured record.

    def _authorize(self, manager=False):
        self.check_access('write')
        group = 'group_cw_manager' if manager else 'group_cw_operator'
        if not self.env.user.has_group('gt_catch_weight_inventory.' + group):
            raise AccessError(_('The required Catch-Weight role is missing.'))
        if any(r.company_id not in self.env.companies for r in self):
            raise AccessError(_('Request company is not authorized.'))

    def _reviewer(self):
        self.ensure_one()
        user = self.assigned_user_id
        if (not user.active or user == self.requested_by_id or self.company_id not in user.company_ids
                or not user.has_group('gt_catch_weight_inventory.group_cw_manager')):
            raise ValidationError(_('Select an independent active Catch-Weight Manager authorized for this company.'))

    def _set(self, values):
        return super(ControlRequest, self).write(values)

    def _initial_state(self):
        return 'draft'

    def _editable_states(self):
        return ('draft',)

    def _review_states(self):
        return ('submitted',)

    def _invalidate(self):
        self.ensure_one()
        if self.state not in ('submitted', 'under_review', 'approved'):
            return
        self._set({'state': 'invalidated' if self._name == 'gt.cw.exception' else 'stale',
                   'approved_by_id': False, 'approved_at': False})
        self.with_context(mail_activity_automation_skip=False).activity_feedback(['mail.mail_activity_data_todo'], feedback=_('Snapshot invalidated. Fresh measurements and independent review are required.'))
        reviewer = self.assigned_user_id
        if (reviewer.active and self.company_id in reviewer.company_ids
                and reviewer.has_group('gt_catch_weight_inventory.group_cw_manager')):
            self.with_context(mail_activity_automation_skip=False).activity_schedule('mail.mail_activity_data_todo', user_id=reviewer.id,
                                   summary=_('Inventory snapshot invalidated'))

    @api.model_create_multi
    @atomic
    def create(self, vals_list):
        allowed = {'company_id', 'config_id', 'assigned_user_id', 'reason', 'notes', 'measurement_date',
                   'adjustment_type', 'reversal_of_id', 'move_line_id'}
        allowed |= {'reconciliation_id'}
        for original in vals_list:
            if set(original) - allowed:
                raise AccessError(_('Request audit, snapshot and state fields are server controlled.'))
        values = [dict(v, state=self._initial_state(), requested_by_id=self.env.uid, approved_by_id=False,
                       approved_at=False, posted_by_id=False, posted_at=False, reviewed_by_id=False,
                       snapshot_identifier=False) for v in vals_list]
        records = super(ControlRequest, no_client_defaults(self)).create(values)
        records._authorize()
        for record in records:
            record._set({'name': '%s/%s' % (record._name.rsplit('.', 1)[-1].upper(), record.id)})
            if record.config_id.company_id != record.company_id:
                raise ValidationError(_('Request and configuration company must match.'))
        return records

    @atomic
    def write(self, values):
        self._authorize()
        if set(values) - {'assigned_user_id', 'reason', 'notes', 'measurement_date', 'rejection_reason'}:
            raise AccessError(_('Request identity, audit and state fields are server controlled.'))
        if set(values) == {'rejection_reason'} and all(r.state in r._review_states() for r in self):
            self._authorize(manager=True)
            if any(self.env.user != r.assigned_user_id or self.env.user == r.requested_by_id for r in self):
                raise AccessError(_('Only the assigned independent reviewer may enter the rejection decision.'))
            return super().write(values)
        if any(r.state not in r._editable_states() for r in self):
            raise ValidationError(_('Submitted and completed requests are immutable; cancel and prepare a fresh request.'))
        return super().write(values)

    def unlink(self):
        raise AccessError(_('Inventory requests are retained as audit history.'))

    def copy(self, default=None):
        raise ValidationError(_('Prepare a fresh stock snapshot instead of copying a request.'))

    def _lock(self):
        self.ensure_one()
        self.env['gt.cw.inventory']._lock(self.config_id,
            controls=self.line_ids if 'line_ids' in self._fields else None,
            lines=self.move_line_id if 'move_line_id' in self._fields else None)
        self.env.cr.execute('SELECT id FROM %s WHERE id=%%s FOR UPDATE' % self._table, [self.id])
        self.invalidate_recordset()

    def _current_snapshot(self):
        stock, signature = self.env['gt.cw.inventory']._snapshot(self.config_id)
        return digest([signature, self.line_ids._proposal(), self.reason, self.requested_by_id.id,
                       self.assigned_user_id.id, str(self.measurement_date), self._name,
                       self.adjustment_type if self._name == 'gt.cw.adjustment' else 'opening',
                       self._evidence_signature(),
                       self.reversal_of_id.id if 'reversal_of_id' in self._fields else False,
                       self.reconciliation_id.id if 'reconciliation_id' in self._fields else False])

    def _evidence_signature(self):
        attachments = self.env['ir.attachment'].search([('res_model', '=', self._name), ('res_id', '=', self.id)], order='id')
        return [(a.id, a.checksum, a.name) for a in attachments]

    def _validate_snapshot(self):
        if self.snapshot_identifier != self._current_snapshot():
            raise ValidationError(_('Stock or configuration changed. Cancel this stale request and prepare fresh measurements.'))

    @atomic
    def action_check_snapshot(self):
        self._authorize()
        self._lock()
        if self.state in ('stale', 'invalidated'):
            return True
        if self.state not in ('submitted', 'under_review', 'approved'):
            raise ValidationError(_('Only a pending snapshot can be checked.'))
        try:
            current = self.snapshot_identifier == self._current_snapshot()
        except ValidationError:
            current = False
        if not current:
            self._invalidate()
        return True

    @atomic
    def action_submit(self):
        self._authorize()
        self._lock()
        if self.state not in self._editable_states():
            raise ValidationError(_('Only draft requests can be submitted.'))
        self._reviewer()
        if not self.reason or len(self.reason.strip()) < 10:
            raise ValidationError(_('Provide a meaningful business reason (at least 10 characters).'))
        self._validate_lines()
        self._set({'snapshot_identifier': self._current_snapshot(), 'state': 'submitted'})
        self.with_context(mail_activity_automation_skip=False).activity_schedule('mail.mail_activity_data_todo', user_id=self.assigned_user_id.id,
                               summary=_('Review inventory request'))

    @atomic
    def action_approve(self):
        self._authorize(manager=True)
        self._lock()
        self._reviewer()
        if self.state not in self._review_states() or self.env.user != self.assigned_user_id or self.env.user == self.requested_by_id:
            raise AccessError(_('Only the assigned independent manager may approve a submitted request.'))
        self._validate_snapshot()
        self._validate_lines()
        self._set({'state': 'approved', 'reviewed_by_id': self.env.uid,
                   'approved_by_id': self.env.uid, 'approved_at': fields.Datetime.now()})
        self.with_context(mail_activity_automation_skip=False).activity_feedback(['mail.mail_activity_data_todo'], feedback=_('Approved; posting is a separate operation.'))

    @atomic
    def action_reject(self):
        self._authorize(manager=True)
        self._lock()
        self._reviewer()
        if self.state not in self._review_states() or self.env.user != self.assigned_user_id or not self.rejection_reason:
            raise ValidationError(_('A submitted request, assigned reviewer and rejection reason are required.'))
        self._set({'state': 'rejected', 'reviewed_by_id': self.env.uid})
        self.with_context(mail_activity_automation_skip=False).activity_feedback(['mail.mail_activity_data_todo'], feedback=self.rejection_reason)

    @atomic
    def action_cancel(self):
        self._authorize()
        self._lock()
        if self.state not in ('draft', 'detected', 'submitted', 'under_review', 'approved', 'stale', 'invalidated', 'rejected'):
            raise ValidationError(_('Posted requests cannot be cancelled.'))
        if self.env.user != self.requested_by_id:
            self._authorize(manager=True)
        self._set({'state': 'cancelled'})
        self.with_context(mail_activity_automation_skip=False).activity_feedback(['mail.mail_activity_data_todo'], feedback=_('Cancelled.'))


class Opening(models.Model):
    _name = 'gt.cw.opening'
    _description = 'Measured Opening Stock Request'
    _inherit = 'gt.cw.request'

    line_ids = fields.One2many('gt.cw.control.line', 'opening_id', readonly=True)
    stock_snapshot = fields.Char(readonly=True)
    missing_measurement_count = fields.Integer(compute='_readiness', compute_sudo=False)
    snapshot_status = fields.Selection([('unprepared', 'Not Prepared'), ('current', 'Current Snapshot'),
        ('stale', 'Stale Snapshot'), ('posted', 'Posted Historical Opening')], compute='_readiness', compute_sudo=False)
    activation_ready = fields.Boolean(compute='_readiness', compute_sudo=False)

    @api.depends('state', 'stock_snapshot', 'line_ids.measured_at', 'line_ids.measured_weight_kg',
                 'line_ids.system_piece_quantity', 'config_id.write_date')
    def _readiness(self):
        for request in self:
            request.missing_measurement_count = len(request.line_ids.filtered(
                lambda l: l.system_piece_quantity > 0 and (not l.measured_at or l.measured_weight_kg <= 0)))
            status = 'unprepared'
            if request.state == 'posted':
                status = 'posted'
            elif request.stock_snapshot:
                try:
                    unused, current = self.env['gt.cw.inventory']._snapshot(request.config_id)
                    status = 'current' if current == request.stock_snapshot else 'stale'
                except ValidationError:
                    status = 'stale'
            request.snapshot_status = status
            request.activation_ready = (request.state == 'approved' and status == 'current'
                                        and not request.missing_measurement_count)
    @atomic
    def action_prepare(self):
        self._authorize()
        self._lock()
        if self.state != 'draft' or self.line_ids or self.config_id.state != 'pending':
            raise ValidationError(_('Prepare one fresh draft opening for a pending configuration.'))
        stock, snapshot = self.env['gt.cw.inventory']._snapshot(self.config_id)
        for (location, lot, package), pieces in stock.items():
            self.env['gt.cw.control.line']._prepare(dict(opening_id=self.id, config_id=self.config_id.id,
                company_id=self.company_id.id, product_id=self.product_id.id, location_id=location,
                lot_id=lot, package_id=package, system_piece_quantity=pieces, counted_piece_quantity=pieces))
        self._set({'stock_snapshot': snapshot})

    def _validate_lines(self):
        stock, signature = self.env['gt.cw.inventory']._snapshot(self.config_id)
        if not self.stock_snapshot or signature != self.stock_snapshot:
            raise ValidationError(_('Opening stock changed or has not been prepared. Prepare a new opening snapshot.'))
        if self.config_id.state != 'pending':
            raise ValidationError(_('Opening requires pending activation.'))
        found = {l._key(): l.system_piece_quantity for l in self.line_ids}
        if found != stock or len(found) != len(self.line_ids):
            raise ValidationError(_('Opening must contain every exact stock identity once.'))
        self.line_ids._validate_measurements()

    def action_post(self):
        return self._post_verified()


class ControlLine(models.Model):
    _name = 'gt.cw.control.line'
    _description = 'Measured Inventory Control Identity'
    _check_company_auto = True

    opening_id = fields.Many2one('gt.cw.opening', check_company=True, ondelete='restrict')
    adjustment_id = fields.Many2one('gt.cw.adjustment', check_company=True, ondelete='restrict')
    company_id = fields.Many2one('res.company', required=True, index=True)
    config_id = fields.Many2one('gt.cw.config', required=True, check_company=True, ondelete='restrict')
    product_id = fields.Many2one('product.product', required=True, check_company=True, ondelete='restrict')
    location_id = fields.Many2one('stock.location', required=True, check_company=True, ondelete='restrict')
    lot_id = fields.Many2one('stock.lot', check_company=True, ondelete='restrict')
    package_id = fields.Many2one('stock.package', check_company=True, ondelete='restrict')
    system_piece_quantity = fields.Float('Standard Odoo Pieces', readonly=True, digits=(24, 9))
    system_weight_kg = fields.Float('Current Actual KG', readonly=True, digits=(24, 9))
    counted_piece_quantity = fields.Float('Physical Counted Pieces', digits=(24, 9))
    measured_actual_weight = fields.Float('Measured Total Weight', digits=(24, 9))
    weight_uom_id = fields.Many2one('uom.uom', required=True, default=lambda self: self.env.ref('uom.product_uom_kgm'),
        domain=lambda self: [('id', 'in', [self.env.ref('uom.product_uom_kgm').id, self.env.ref('uom.product_uom_lb').id])])
    measured_weight_kg = fields.Float(readonly=True, digits=(24, 9))
    measured_by_id = fields.Many2one('res.users', readonly=True)
    measured_at = fields.Datetime(readonly=True)
    measurement_note = fields.Text()
    piece_difference = fields.Float(compute='_differences', digits=(24, 9))
    weight_difference_kg = fields.Float(compute='_differences', digits=(24, 9))
    source_balance_id = fields.Many2one('gt.cw.balance', check_company=True, readonly=True, ondelete='restrict')
    ledger_id = fields.Many2one('gt.cw.ledger', check_company=True, readonly=True, ondelete='restrict')
    stock_move_id = fields.Many2one('stock.move', check_company=True, readonly=True, ondelete='restrict')

    _one_parent = models.Constraint('CHECK((opening_id IS NOT NULL)::int + (adjustment_id IS NOT NULL)::int = 1)', 'Exactly one inventory request is required.')
    _opening_identity = models.Constraint('UNIQUE NULLS NOT DISTINCT(opening_id, location_id, lot_id, package_id, adjustment_id)', 'Duplicate inventory control identity.')

    @api.depends('counted_piece_quantity', 'system_piece_quantity', 'measured_weight_kg', 'system_weight_kg')
    def _differences(self):
        for line in self:
            line.piece_difference = line.counted_piece_quantity - line.system_piece_quantity
            line.weight_difference_kg = float(canonical(line.measured_weight_kg) - canonical(line.system_weight_kg))

    def _parent(self):
        self.ensure_one()
        return self.opening_id or self.adjustment_id

    def _key(self):
        self.ensure_one()
        return (self.location_id.id, self.lot_id.id or False, self.package_id.id or False)

    def _proposal(self):
        return [[l.id, l._key(), l.system_piece_quantity, l.system_weight_kg, l.counted_piece_quantity,
                 l.measured_actual_weight, l.weight_uom_id.id, l.measured_weight_kg,
                 l.measured_by_id.id, str(l.measured_at), l.measurement_note] for l in self.sorted('id')]

    @api.model
    def _prepare(self, values):
        return super(ControlLine, no_client_defaults(self)).create(values)

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Use stock discovery to prepare authoritative inventory lines.'))

    @atomic
    def write(self, values):
        if set(values) - {'counted_piece_quantity', 'measured_actual_weight', 'weight_uom_id', 'measurement_note'}:
            raise AccessError(_('Stock identity, system quantities and measurement audit fields are server controlled.'))
        for line in self:
            parent = line._parent()
            parent._authorize()
            if parent.state != 'draft':
                raise ValidationError(_('Only draft physical measurements may be edited.'))
            if line.opening_id and 'counted_piece_quantity' in values:
                raise AccessError(_('Opening pieces come exclusively from standard Odoo stock.'))
            if 'counted_piece_quantity' in values:
                self.env['gt.cw.weight']._check_pieces(values['counted_piece_quantity'])
            if 'measured_actual_weight' in values:
                number(values['measured_actual_weight'], zero=True)
            if 'weight_uom_id' in values and 'measured_actual_weight' not in values:
                raise ValidationError(_('Re-enter actual weight when changing its original unit.'))
        result = super().write(values)
        if {'measured_actual_weight', 'weight_uom_id'} & values.keys():
            for line in self:
                kg = self.env['gt.cw.weight']._to_kg(line.measured_actual_weight, line.weight_uom_id, zero=True)
                super(ControlLine, line).write({'measured_weight_kg': kg, 'measured_by_id': self.env.uid,
                                               'measured_at': fields.Datetime.now()})
        return result

    def unlink(self):
        raise AccessError(_('Inventory snapshot lines are retained as evidence.'))

    def _validate_measurements(self):
        for line in self:
            self.env['gt.cw.inventory']._identity(line.config_id, line.location_id, line.lot_id, line.package_id)
            pieces = self.env['gt.cw.weight']._check_pieces(line.counted_piece_quantity)
            kg = self.env['gt.cw.weight']._to_kg(line.measured_actual_weight, line.weight_uom_id, zero=True)
            if not line.measured_at or not line.measured_by_id or bool(pieces) != bool(kg):
                raise ValidationError(_('Independently measure each identity: positive pieces need positive weight; zero pieces need zero weight.'))
            if line.product_id.tracking == 'serial' and pieces not in (0, 1):
                raise ValidationError(_('A serial count must be zero or one.'))
            if canonical(kg) != canonical(line.measured_weight_kg):
                raise ValidationError(_('Canonical measured weight does not match the original measurement.'))


class Adjustment(models.Model):
    _name = 'gt.cw.adjustment'
    _description = 'Physical Inventory Adjustment Request'
    _inherit = 'gt.cw.request'

    adjustment_type = fields.Selection([('dual', 'Dual Quantity Adjustment'), ('weight', 'Weight-Only Correction'),
                                       ('compensating', 'Compensating Correction')], default='weight', required=True)
    line_ids = fields.One2many('gt.cw.control.line', 'adjustment_id', readonly=True)
    reversal_of_id = fields.Many2one('gt.cw.adjustment', check_company=True, ondelete='restrict')
    reconciliation_id = fields.Many2one('gt.cw.reconciliation', check_company=True, ondelete='restrict')
    new_location_id = fields.Many2one('stock.location', check_company=True,
        domain="[('company_id', '=', company_id), ('usage', '=', 'internal')]")
    new_lot_id = fields.Many2one('stock.lot', check_company=True, domain="[('product_id', '=', product_id)]")
    new_package_id = fields.Many2one('stock.package', check_company=True)
    _posted_compensation_unique = models.UniqueIndex("(reversal_of_id) WHERE state='posted' AND reversal_of_id IS NOT NULL")

    def write(self, values):
        helpers = {'new_location_id', 'new_lot_id', 'new_package_id'}
        if set(values) <= helpers:
            self._authorize()
            if any(r.state != 'draft' for r in self):
                raise ValidationError(_('New count identities can only be selected in draft.'))
            return self._set(values)
        return super().write(values)

    def action_add_selected_identity(self):
        self.ensure_one()
        self.action_add_identity(self.new_location_id.id, self.new_lot_id.id, self.new_package_id.id)
        self._set({'new_location_id': False, 'new_lot_id': False, 'new_package_id': False})

    @atomic
    def action_compensate(self):
        self.ensure_one()
        self._authorize()
        self._lock()
        if self.state != 'posted' or self.adjustment_type != 'weight':
            raise ValidationError(_('Only a posted weight-only correction can be compensated.'))
        if self.search_count([('reversal_of_id', '=', self.id), ('state', '=', 'posted')]):
            raise ValidationError(_('This correction already has a posted compensation.'))
        reviewer = self.env['res.users'].search([('active', '=', True),
            ('company_ids', 'in', self.company_id.ids), ('id', '!=', self.env.uid)]).filtered(
                lambda u: u.has_group('gt_catch_weight_inventory.group_cw_manager'))[:1]
        if not reviewer:
            raise ValidationError(_('Configure an independent company manager before requesting compensation.'))
        request = self.create({'company_id': self.company_id.id, 'config_id': self.config_id.id,
            'adjustment_type': 'compensating', 'reversal_of_id': self.id, 'assigned_user_id': reviewer.id,
            'reason': _('Independently verify physical stock to compensate correction %s', self.name)})
        request.action_prepare()
        return {'type': 'ir.actions.act_window', 'name': _('Compensating Correction'),
                'res_model': self._name, 'res_id': request.id, 'view_mode': 'form'}

    @atomic
    def action_add_identity(self, location_id, lot_id=False, package_id=False):
        self._authorize()
        self._lock()
        if self.state != 'draft' or self.config_id.state != 'active' or self.adjustment_type != 'dual':
            raise ValidationError(_('New physical identities require a draft dual quantity adjustment.'))
        location = self.env['stock.location'].browse(location_id).exists()
        lot = self.env['stock.lot'].browse(lot_id).exists()
        package = self.env['stock.package'].browse(package_id).exists()
        self.env['gt.cw.inventory']._identity(self.config_id, location, lot, package)
        key = (location.id, lot.id or False, package.id or False)
        if key in {l._key() for l in self.line_ids}:
            raise ValidationError(_('This stock identity is already in the physical count.'))
        stock = self.env['gt.cw.inventory']._discover(self.config_id)
        if stock.get(key):
            raise ValidationError(_('Discover existing standard stock before adding a new zero-stock identity.'))
        balance = self.env['gt.cw.balance'].search([('company_id', '=', self.company_id.id),
            ('product_id', '=', self.product_id.id), ('location_id', '=', location.id),
            ('lot_id', '=', lot.id), ('package_id', '=', package.id)])
        if balance.weight_kg:
            raise ValidationError(_('Orphan weight requires integrity investigation.'))
        self.env['gt.cw.control.line']._prepare(dict(adjustment_id=self.id, config_id=self.config_id.id,
            company_id=self.company_id.id, product_id=self.product_id.id, location_id=location.id,
            lot_id=lot.id, package_id=package.id, system_piece_quantity=0, system_weight_kg=0,
            source_balance_id=balance.id))

    @atomic
    def action_prepare(self):
        self._authorize()
        self._lock()
        if self.state != 'draft' or self.line_ids or self.config_id.state != 'active':
            raise ValidationError(_('Prepare a fresh draft correction for an active configuration.'))
        service = self.env['gt.cw.inventory']
        stock = service._discover(self.config_id)
        history = service._history(self.config_id)
        balances = self.env['gt.cw.balance'].search([
            ('company_id', '=', self.company_id.id), ('product_id', '=', self.product_id.id)])
        by_key = {(b.location_id.id, b.lot_id.id or False, b.package_id.id or False): b for b in balances}
        for key in set(stock) | set(by_key) | set(history):
            pieces, weight = stock.get(key, 0), by_key.get(key, self.env['gt.cw.balance']).weight_kg
            hp, hw = history.get(key, (0, canonical(0)))
            if hp != pieces or hw != canonical(weight) or bool(pieces) != bool(weight):
                raise ValidationError(_('System integrity discrepancy: investigate stock, balance and ledger before a physical correction.'))
        for key in sorted(stock):
            balance = by_key[key]
            self.env['gt.cw.control.line']._prepare(dict(adjustment_id=self.id, config_id=self.config_id.id,
                company_id=self.company_id.id, product_id=self.product_id.id, location_id=key[0], lot_id=key[1],
                package_id=key[2], system_piece_quantity=stock[key], counted_piece_quantity=stock[key],
                system_weight_kg=balance.weight_kg, source_balance_id=balance.id))

    def _validate_lines(self):
        if not self.line_ids or self.config_id.state != 'active':
            raise ValidationError(_('An active configuration and prepared measured identities are required.'))
        self.line_ids._validate_measurements()
        stock = self.env['gt.cw.inventory']._discover(self.config_id)
        history = self.env['gt.cw.inventory']._history(self.config_id)
        for line in self.line_ids:
            if (stock.get(line._key(), 0) != line.system_piece_quantity
                    or canonical(line.source_balance_id.weight_kg or 0) != canonical(line.system_weight_kg)
                    or history.get(line._key(), (0, canonical(0))) != (line.system_piece_quantity, canonical(line.system_weight_kg))):
                raise ValidationError(_('Inventory snapshot changed or system history is inconsistent.'))
            if self.adjustment_type != 'dual' and line.piece_difference:
                raise ValidationError(_('Weight-only corrections preserve standard pieces.'))

    def action_post(self):
        return self._post_verified()


class ControlLedger(models.Model):
    _inherit = 'gt.cw.ledger'

    control_line_id = fields.Many2one('gt.cw.control.line', check_company=True, ondelete='restrict', index=True)
    signed_piece_delta = fields.Float(digits=(24, 9))
    signed_weight_delta_kg = fields.Float(digits=(24, 9))


class Reconciliation(models.Model):
    _name = 'gt.cw.reconciliation'
    _description = 'Stock Integrity Investigation'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _check_company_auto = True

    name = fields.Char(default='Stock Reconciliation', required=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company)
    config_id = fields.Many2one('gt.cw.config', required=True, check_company=True,
                               domain="[('company_id', '=', company_id)]")
    product_id = fields.Many2one(related='config_id.product_id')
    warehouse_id = fields.Many2one('stock.warehouse', check_company=True,
                                  domain="[('company_id', '=', company_id)]")
    location_id = fields.Many2one('stock.location', check_company=True,
        domain="[('company_id', '=', company_id), ('usage', '=', 'internal')]")
    lot_id = fields.Many2one('stock.lot', check_company=True, domain="[('product_id', '=', product_id)]")
    package_id = fields.Many2one('stock.package', check_company=True)
    assigned_user_id = fields.Many2one('res.users', string='Investigation Reviewer')
    line_ids = fields.One2many('gt.cw.reconciliation.line', 'reconciliation_id', readonly=True)
    checked_at = fields.Datetime(readonly=True)
    checked_by_id = fields.Many2one('res.users', readonly=True)
    snapshot_identifier = fields.Char(readonly=True)
    stock_revision = fields.Integer(readonly=True)
    notes = fields.Text()
    state = fields.Selection([('draft', 'Draft'), ('investigated', 'Investigated'),
        ('correction_pending', 'Pending Correction'), ('resolved', 'Resolved')], default='draft', readonly=True, required=True)
    adjustment_ids = fields.One2many('gt.cw.adjustment', 'reconciliation_id', readonly=True)
    exception_ids = fields.One2many('gt.cw.exception', 'reconciliation_id', readonly=True)
    resolved_by_id = fields.Many2one('res.users', readonly=True)
    resolved_at = fields.Datetime(readonly=True)

    def _authorize(self):
        self.ensure_one()
        self.check_access('write')
        if (not self.env.user.has_group('gt_catch_weight_inventory.group_cw_supervisor')
                or self.company_id not in self.env.companies):
            raise AccessError(_('A company-authorized supervisor must investigate reconciliation.'))

    @atomic
    def action_create_adjustment(self):
        self._authorize()
        self.env['gt.cw.inventory']._lock(self.config_id)
        if (self.state != 'investigated' or not self.line_ids
                or any(l.system_status != 'balanced' for l in self.line_ids)):
            raise ValidationError(_('Resolve system integrity failures before a physical adjustment.'))
        if (self.stock_revision != self.env['gt.cw.stock.revision']._version(self.company_id, self.product_id)
                or any(not l.counted_at or l.physical_status == 'stale' for l in self.line_ids)):
            raise ValidationError(_('A complete current physical count is required. Refresh stale observations.'))
        reviewer = self.assigned_user_id
        if not reviewer or reviewer == self.env.user:
            reviewer = self.env['res.users'].search([('active', '=', True),
                ('company_ids', 'in', self.company_id.ids), ('id', '!=', self.env.uid)]).filtered(
                lambda u: u.has_group('gt_catch_weight_inventory.group_cw_manager'))[:1]
        if not reviewer:
            raise ValidationError(_('Configure an independent company manager to review physical corrections.'))
        request = self.env['gt.cw.adjustment'].create({'company_id': self.company_id.id,
            'config_id': self.config_id.id, 'reconciliation_id': self.id, 'assigned_user_id': reviewer.id,
            'adjustment_type': 'dual', 'reason': _('Physical inventory reconciliation %s', self.name)})
        request.action_prepare()
        observations = {(l.location_id.id, l.lot_id.id or False, l.package_id.id or False): l for l in self.line_ids}
        for line in request.line_ids:
            observed = observations.get(line._key())
            if observed:
                line.write({'counted_piece_quantity': observed.counted_piece_quantity,
                    'measured_actual_weight': observed.measured_actual_weight, 'weight_uom_id': observed.weight_uom_id.id,
                    'measurement_note': _('Physical count recorded by %s on %s', observed.counted_by_id.display_name, observed.counted_at)})
        super(Reconciliation, self).write({'state': 'correction_pending'})
        self.with_context(mail_activity_automation_skip=False).activity_feedback(['mail.mail_activity_data_todo'], feedback=_('Physical correction prepared; independent approval and posting are still required.'))
        return {'type': 'ir.actions.act_window', 'name': _('Inventory Adjustment'),
                'res_model': 'gt.cw.adjustment', 'res_id': request.id, 'view_mode': 'form'}

    @atomic
    def action_resolve(self):
        self._authorize()
        self.env['gt.cw.inventory']._lock(self.config_id)
        if (self.state != 'investigated' or any(l.system_status != 'balanced' or l.physical_status != 'matched'
                for l in self.line_ids) or self.stock_revision != self.env['gt.cw.stock.revision']._version(self.company_id, self.product_id)):
            raise ValidationError(_('Only a current balanced system with matching independent physical counts can be resolved without correction.'))
        super(Reconciliation, self).write({'state': 'resolved', 'resolved_by_id': self.env.uid,
                                         'resolved_at': fields.Datetime.now()})
        self.with_context(mail_activity_automation_skip=False).activity_feedback(['mail.mail_activity_data_todo'], feedback=_('System and independent physical observations match.'))
        return True

    @atomic
    def action_check(self):
        self.ensure_one()
        self.check_access('write')
        if (not self.env.user.has_group('gt_catch_weight_inventory.group_cw_supervisor')
                or self.company_id not in self.env.companies or self.config_id.company_id != self.company_id):
            raise AccessError(_('Reconciliation requires a supervisor authorized for the selected company.'))
        service = self.env['gt.cw.inventory']
        service._lock(self.config_id)
        # Preserve each investigation snapshot; do not overwrite old observations.
        if self.checked_at:
            raise ValidationError(_('Create a fresh investigation to repeat reconciliation.'))
        domain = [('company_id', '=', self.company_id.id), ('product_id', '=', self.product_id.id)]
        quants = self.env['stock.quant'].search(domain + [('location_id.usage', 'in', ['internal', 'transit'])])
        balances = self.env['gt.cw.balance'].search(domain)
        stock, by_key, unsupported, negative = {}, {}, set(), set()
        for q in quants:
            key = (q.location_id.id, q.lot_id.id or False, q.package_id.id or False)
            stock[key] = stock.get(key, 0) + q.quantity
            if q.quantity < 0:
                negative.add(key)
            try:
                service._identity(self.config_id, q.location_id, q.lot_id, q.package_id)
                self.env['gt.cw.weight']._check_pieces(max(0, q.quantity))
            except ValidationError:
                unsupported.add(key)
            if q.owner_id and q.quantity:
                unsupported.add(key)
        duplicates = set()
        if self.product_id.tracking == 'serial':
            serial_keys = {}
            for key, pieces in stock.items():
                if pieces:
                    serial_keys.setdefault(key[1], []).append(key)
                    if pieces != 1:
                        unsupported.add(key)
            for keys in serial_keys.values():
                if len(keys) > 1:
                    unsupported.update(keys)
        for b in balances:
            key = (b.location_id.id, b.lot_id.id or False, b.package_id.id or False)
            if key in by_key:
                duplicates.add(key)
            by_key[key] = by_key.get(key, 0) + b.weight_kg
        history = service._history(self.config_id)
        events = self.env['gt.cw.ledger'].search(domain)
        for key in sorted(set(stock) | set(by_key) | set(history)):
            location = self.env['stock.location'].browse(key[0])
            if ((self.location_id and key[0] != self.location_id.id)
                    or (self.warehouse_id and location.warehouse_id != self.warehouse_id)
                    or (self.lot_id and key[1] != self.lot_id.id)
                    or (self.package_id and key[2] != self.package_id.id)):
                continue
            pieces, weight = stock.get(key, 0), by_key.get(key, 0)
            hp, hw = history.get(key, (0, canonical(0)))
            relevant = events.filtered(lambda e: e.lot_id.id == (key[1] or False) and (
                (e.location_id.id == key[0] and e.package_id.id == (key[2] or False))
                or (e.location_dest_id.id == key[0] and e.result_package_id.id == (key[2] or False))))
            previous = self.env['gt.cw.reconciliation.line'].search(domain + [
                ('location_id', '=', key[0]), ('lot_id', '=', key[1]), ('package_id', '=', key[2]),
                ('reconciliation_id.checked_at', '!=', False)], order='id desc', limit=1)
            status = ('unsupported' if key in unsupported or key in duplicates else
                      'negative' if key in negative else
                      'missing_weight' if pieces > 0 and not weight else
                      'missing_stock' if weight > 0 and not pieces else
                      'piece_mismatch' if pieces != hp else
                      'weight_mismatch' if canonical(weight) != hw else 'balanced')
            self.env['gt.cw.reconciliation.line']._prepare({'reconciliation_id': self.id,
                'company_id': self.company_id.id, 'product_id': self.product_id.id, 'location_id': key[0],
                'lot_id': key[1], 'package_id': key[2], 'standard_piece_quantity': pieces,
                'balance_weight_kg': weight, 'ledger_piece_quantity': hp, 'ledger_weight_kg': float(hw),
                'last_movement_date': max(relevant.mapped('transaction_date')) if relevant else False,
                'last_reconciliation_date': previous.reconciliation_id.checked_at,
                'system_status': status})
        if any(l.system_status != 'balanced' for l in self.line_ids):
            reviewer = self.assigned_user_id
            if not reviewer:
                reviewer = self.env['res.users'].search([('active', '=', True),
                    ('company_ids', 'in', self.company_id.ids)]).filtered(
                    lambda u: u.has_group('gt_catch_weight_inventory.group_cw_manager'))[:1]
            if (not reviewer or not reviewer.active or self.company_id not in reviewer.company_ids
                    or not reviewer.has_group('gt_catch_weight_inventory.group_cw_manager')):
                raise ValidationError(_('Select an active company Catch-Weight Manager for discrepancy investigation.'))
            self.with_context(mail_activity_automation_skip=False).activity_schedule('mail.mail_activity_data_todo', user_id=reviewer.id,
                                   summary=_('Investigate stock integrity discrepancy'))
            exception = self.env['gt.cw.exception'].create({'company_id': self.company_id.id,
                'config_id': self.config_id.id, 'assigned_user_id': reviewer.id,
                'reason': _('Non-overridable system integrity discrepancy in %s', self.name)})
            exception._set({'classification': 'integrity', 'severity': 'critical',
                'exception_types': 'stock_integrity', 'reconciliation_id': self.id,
                'snapshot_payload': json.dumps([(l.id, l.system_status) for l in self.line_ids])})
        super(Reconciliation, self).write({'checked_at': fields.Datetime.now(), 'checked_by_id': self.env.uid,
            'state': 'investigated',
            'stock_revision': self.env['gt.cw.stock.revision']._version(self.company_id, self.product_id),
            'snapshot_identifier': digest([str(stock), str(by_key), str(history)])})
        return True

    @api.model_create_multi
    @atomic
    def create(self, vals_list):
        if any(set(v) - {'name', 'company_id', 'config_id', 'notes', 'warehouse_id', 'location_id',
                         'lot_id', 'package_id', 'assigned_user_id'} for v in vals_list):
            raise AccessError(_('Reconciliation evidence is server controlled.'))
        records = super(Reconciliation, no_client_defaults(self)).create(vals_list)
        if (not self.env.user.has_group('gt_catch_weight_inventory.group_cw_supervisor')
                or any(r.company_id not in self.env.companies or r.company_id != r.config_id.company_id for r in records)):
            raise AccessError(_('An authorized company supervisor is required.'))
        return records

    def write(self, vals):
        if set(vals) - {'notes'}:
            raise AccessError(_('Reconciliation identity and observed evidence are immutable.'))
        return super().write(vals)

    def unlink(self):
        raise AccessError(_('Reconciliation evidence is retained.'))


class ReconciliationLine(models.Model):
    _name = 'gt.cw.reconciliation.line'
    _description = 'Immutable System Reconciliation Evidence'
    _check_company_auto = True

    reconciliation_id = fields.Many2one('gt.cw.reconciliation', required=True, check_company=True, ondelete='restrict')
    company_id = fields.Many2one('res.company', required=True)
    product_id = fields.Many2one('product.product', required=True, check_company=True)
    location_id = fields.Many2one('stock.location', required=True, check_company=True)
    lot_id = fields.Many2one('stock.lot', check_company=True)
    package_id = fields.Many2one('stock.package', check_company=True)
    standard_piece_quantity = fields.Float(digits=(24, 9))
    balance_weight_kg = fields.Float(digits=(24, 9))
    ledger_piece_quantity = fields.Float(digits=(24, 9))
    ledger_weight_kg = fields.Float(digits=(24, 9))
    last_movement_date = fields.Datetime(readonly=True)
    last_reconciliation_date = fields.Datetime(readonly=True)
    system_status = fields.Selection([('balanced', 'System Balanced'), ('missing_weight', 'Missing Weight Balance'),
        ('missing_stock', 'Missing Standard Stock'), ('piece_mismatch', 'Piece History Mismatch'),
        ('weight_mismatch', 'Weight Ledger Mismatch'), ('negative', 'Negative Stock Detected'),
        ('unsupported', 'Unsupported or Duplicate Stock Identity')], required=True)
    physical_status = fields.Selection([('pending', 'Physical Count Pending'), ('matched', 'Physical Count Matches Snapshot'),
        ('piece_difference', 'Physical Piece Difference'), ('weight_difference', 'Physical Weight Difference'),
        ('stale', 'Stale Snapshot')], default='pending', required=True)
    counted_piece_quantity = fields.Float(digits=(24, 9))
    measured_actual_weight = fields.Float(digits=(24, 9))
    weight_uom_id = fields.Many2one('uom.uom', default=lambda self: self.env.ref('uom.product_uom_kgm'), required=True)
    physical_weight_kg = fields.Float(readonly=True, digits=(24, 9))
    physical_piece_difference = fields.Float(compute='_physical_differences', digits=(24, 9))
    physical_weight_difference = fields.Float(compute='_physical_differences', digits=(24, 9))
    counted_by_id = fields.Many2one('res.users', readonly=True)
    counted_at = fields.Datetime(readonly=True)

    @api.depends('counted_piece_quantity', 'standard_piece_quantity', 'physical_weight_kg', 'balance_weight_kg')
    def _physical_differences(self):
        for line in self:
            line.physical_piece_difference = line.counted_piece_quantity - line.standard_piece_quantity
            line.physical_weight_difference = float(canonical(line.physical_weight_kg) - canonical(line.balance_weight_kg))

    @api.model
    def _prepare(self, values):
        return super(ReconciliationLine, no_client_defaults(self)).create(values)

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Use the reconciliation action to capture system evidence.'))

    @atomic
    def write(self, vals):
        self.check_access('write')
        if set(vals) - {'counted_piece_quantity', 'measured_actual_weight', 'weight_uom_id'}:
            raise AccessError(_('Observed system reconciliation evidence is immutable.'))
        if not self.env.user.has_group('gt_catch_weight_inventory.group_cw_supervisor'):
            raise AccessError(_('A supervisor must record physical investigation counts.'))
        for line in self:
            if line.company_id not in self.env.companies or line.counted_at:
                raise AccessError(_('Physical observations are company restricted and immutable once recorded.'))
        return super().write(vals)

    @atomic
    def action_record_physical(self):
        self.ensure_one()
        self.check_access('write')
        if (not self.env.user.has_group('gt_catch_weight_inventory.group_cw_supervisor')
                or self.company_id not in self.env.companies or self.counted_at):
            raise AccessError(_('An authorized supervisor must record each physical count once.'))
        parent = self.reconciliation_id
        self.env['gt.cw.inventory']._lock(parent.config_id)
        if parent.stock_revision != self.env['gt.cw.stock.revision']._version(self.company_id, self.product_id):
            super(ReconciliationLine, self).write({'physical_status': 'stale'})
            return False
        pieces = self.env['gt.cw.weight']._check_pieces(self.counted_piece_quantity)
        kg = self.env['gt.cw.weight']._to_kg(self.measured_actual_weight, self.weight_uom_id, zero=True)
        if bool(pieces) != bool(kg):
            raise ValidationError(_('Positive counted pieces require positive measured weight; zero pieces require zero weight.'))
        status = ('piece_difference' if pieces != self.standard_piece_quantity else
                  'weight_difference' if canonical(kg) != canonical(self.balance_weight_kg) else 'matched')
        super(ReconciliationLine, self).write({'physical_weight_kg': kg, 'physical_status': status,
                                             'counted_by_id': self.env.uid, 'counted_at': fields.Datetime.now()})
        return True

    def unlink(self):
        raise AccessError(_('Observed reconciliation evidence is immutable.'))
