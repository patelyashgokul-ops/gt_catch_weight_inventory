"""Read-only reporting over authoritative ORM records; no posting shortcuts."""
import csv
import io
from collections.abc import Mapping
from datetime import datetime, time, timedelta

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Domain


COMPARABLE = ['receipt', 'delivery', 'internal', 'customer_return', 'vendor_return', 'scrap']
IDENTITY = ['company_id', 'product_id', 'location_id', 'lot_id', 'package_id']
MAX_ROWS = 10000


class Dashboard(models.AbstractModel):
    _name = 'gt.cw.dashboard'
    _description = 'Authorized Catch-Weight Reporting'

    def _authorize(self):
        if not any(self.env.user.has_group('gt_catch_weight_inventory.' + group) for group in
                   ('group_cw_operator', 'group_cw_supervisor', 'group_cw_manager', 'group_cw_auditor')):
            raise AccessError(_('Catch-weight reporting access is required.'))
        self.env['gt.cw.config'].check_access('read')

    def _filters(self, filters=None):
        self._authorize()
        if filters is not None and not isinstance(filters, Mapping):
            raise ValidationError(_('Report filters must be an object.'))
        filters = dict(filters or {})
        allowed = {'company_id', 'warehouse_id', 'location_id', 'product_id', 'category_id',
                   'lot_id', 'package_id', 'movement_type', 'date_from', 'date_to', 'unit', 'identity_kind', 'sort',
                   'discrepancies_only'}
        if set(filters) - allowed:
            raise ValidationError(_('Unknown report filter.'))
        filters['company_id'] = filters.get('company_id') or self.env.company.id
        if type(filters['company_id']) is not int or filters['company_id'] not in self.env.companies.ids:
            raise AccessError(_('Select an authorized active company.'))
        for key, model in [('warehouse_id', 'stock.warehouse'), ('location_id', 'stock.location'),
                           ('product_id', 'product.product'), ('category_id', 'product.category'),
                           ('lot_id', 'stock.lot'), ('package_id', 'stock.package')]:
            if not filters.get(key):
                continue
            if type(filters[key]) is not int or filters[key] <= 0:
                raise ValidationError(_('Report references must be positive record identifiers.'))
            record = self.env[model].browse(filters[key]).exists()
            if not record:
                raise ValidationError(_('Report filter is unavailable.'))
            record.check_access('read')
            if 'company_id' in record._fields and record.company_id and record.company_id.id != filters['company_id']:
                raise AccessError(_('Report filter company does not match.'))
        if filters.get('lot_id') and filters.get('product_id') and self.env['stock.lot'].browse(
                filters['lot_id']).product_id.id != filters['product_id']:
            raise ValidationError(_('Lot or serial must belong to the selected product.'))
        if filters.get('unit', 'kg') not in ('kg', 'lb'):
            raise ValidationError(_('Select KG or LB.'))
        if filters.get('identity_kind', 'all') not in ('all', 'lot', 'package'):
            raise ValidationError(_('Unknown stock register.'))
        if filters.get('sort', 'product') not in ('product', 'location', 'weight', 'pieces'):
            raise ValidationError(_('Unknown stock sort.'))
        if 'discrepancies_only' in filters and type(filters['discrepancies_only']) is not bool:
            raise ValidationError(_('Discrepancy filter must be true or false.'))
        if filters.get('movement_type') and filters['movement_type'] not in dict(
                self.env['gt.cw.ledger']._fields['transaction_type'].selection):
            raise ValidationError(_('Unknown movement type.'))
        for key in ('date_from', 'date_to'):
            if filters.get(key):
                try:
                    filters[key] = fields.Date.to_string(fields.Date.to_date(filters[key]))
                except (ValueError, TypeError):
                    raise ValidationError(_('Use a valid calendar date.')) from None
        if filters.get('date_from') and filters.get('date_to') and filters['date_from'] > filters['date_to']:
            raise ValidationError(_('The start date must precede the end date.'))
        return filters

    def _base(self, f):
        domain = [('company_id', '=', f['company_id'])]
        for name in ('product_id', 'lot_id', 'package_id'):
            if f.get(name):
                domain.append((name, '=', f[name]))
        if f.get('category_id'):
            domain.append(('product_id.categ_id', 'child_of', f['category_id']))
        if f.get('identity_kind') == 'lot':
            domain.append(('lot_id', '!=', False))
        elif f.get('identity_kind') == 'package':
            domain.append(('package_id', '!=', False))
        return domain

    def _locations(self, f):
        # In this Odoo 20 source scrap destinations use usage='inventory'; there
        # is no legacy stock.location.scrap_location Boolean.
        domain = [('company_id', '=', f['company_id']), ('usage', '=', 'internal')]
        if f.get('warehouse_id'):
            warehouse = self.env['stock.warehouse'].browse(f['warehouse_id'])
            domain.append(('id', 'child_of', warehouse.view_location_id.id))
        if f.get('location_id'):
            domain.append(('id', 'child_of', f['location_id']))
        return self.env['stock.location'].search(domain)

    def _ledger_domain(self, f):
        domain = [('company_id', '=', f['company_id'])]
        for name in ('product_id', 'lot_id'):
            if f.get(name):
                domain.append((name, '=', f[name]))
        if f.get('category_id'):
            domain.append(('product_id.categ_id', 'child_of', f['category_id']))
        if f.get('package_id'):
            domain += ['|', ('package_id', '=', f['package_id']), ('result_package_id', '=', f['package_id'])]
        if f.get('warehouse_id') or f.get('location_id'):
            locations = self._locations(f)
            domain += ['|', ('location_id', 'in', locations.ids), ('location_dest_id', 'in', locations.ids)]
        if f.get('movement_type'):
            domain.append(('transaction_type', '=', f['movement_type']))
        zone = pytz.timezone(self.env.context.get('tz') or self.env.user.tz or 'UTC')
        for key, operator, offset in [('date_from', '>=', 0), ('date_to', '<', 1)]:
            if f.get(key):
                day = fields.Date.to_date(f[key]) + timedelta(days=offset)
                boundary = zone.localize(datetime.combine(day, time.min)).astimezone(pytz.UTC).replace(tzinfo=None)
                domain.append(('transaction_date', operator, fields.Datetime.to_string(boundary)))
        return domain

    def _relation_access(self, records, names):
        # Related-model rules are independent of the source model's company rule.
        for name in names:
            if records:
                records.mapped(name).check_access('read')

    @api.model
    def get_filter_options(self, company_id=None):
        f = self._filters({'company_id': company_id or self.env.company.id})
        result = {'company_id': [{'id': c.id, 'name': c.name} for c in self.env.companies]}
        for key, model, domain in [
            ('warehouse_id', 'stock.warehouse', [('company_id', '=', f['company_id'])]),
            ('location_id', 'stock.location', [('company_id', '=', f['company_id']), ('usage', 'in', ['internal', 'view'])]),
            ('product_id', 'product.product', [('id', 'in', self.env['gt.cw.config'].search([
                ('company_id', '=', f['company_id'])]).product_id.ids)]),
            ('category_id', 'product.category', []),
            ('lot_id', 'stock.lot', [('company_id', 'in', [False, f['company_id']])]),
            ('package_id', 'stock.package', [('company_id', 'in', [False, f['company_id']])])]:
            records = self.env[model].search(domain, limit=500)
            result[key] = [{'id': r.id, 'name': r.display_name} for r in records]
        result['movements'] = [{'id': key, 'name': label} for key, label in
                               self.env['gt.cw.ledger']._fields['transaction_type'].selection]
        result['labels'] = dict(company_id=_('Company'), warehouse_id=_('Warehouse'), location_id=_('Internal location'),
                                product_id=_('Product'), category_id=_('Product category'), lot_id=_('Lot / serial'),
                                package_id=_('Package'))
        return result

    def _stock(self, f):
        configs = self.env['gt.cw.config'].search([
            ('company_id', '=', f['company_id']), ('state', '=', 'active'), ('active', '=', True)])
        products = configs.product_id
        products.check_access('read')
        products.categ_id.check_access('read')
        domain = self._base(f) + [('product_id', 'in', products.ids), ('location_id', 'in', self._locations(f).ids)]
        # Standard quant access does not implicitly enforce lot/package rules.
        for field in ('lot_id', 'package_id'):
            domain += ['|', (field, '=', False), (field, 'access', 'read')]
        groups = self.env['stock.quant']._read_group(domain + [('owner_id', '=', False)], IDENTITY,
                                                     ['quantity:sum', 'reserved_quantity:sum'])
        balances = self.env['gt.cw.balance'].search(domain, limit=MAX_ROWS + 1)
        if len(groups) > MAX_ROWS or len(balances) > MAX_ROWS:
            raise ValidationError(_('Report exceeds 10,000 identities. Narrow the filters.'))
        for position, model in enumerate(['res.company', 'product.product', 'stock.location', 'stock.lot', 'stock.package']):
            self.env[model].browse(list({row[position].id for row in groups if row[position]})).check_access('read')
        self._relation_access(balances, IDENTITY)
        stock = {tuple(d.id for d in row[:5]): (row[5], row[6]) for row in groups}
        weights = {tuple(b[name].id for name in IDENTITY): b for b in balances}
        evidence = self.env['gt.cw.reconciliation.line'].search(
            domain + [('reconciliation_id', 'access', 'read')], order='id desc', limit=MAX_ROWS + 1)
        if len(evidence) > MAX_ROWS:
            # No silent truncation of audit evidence that could hide discrepancies.
            raise ValidationError(_('Reconciliation evidence exceeds 10,000 rows. Narrow the filters.'))
        self._relation_access(evidence, IDENTITY)
        latest, latest_physical = {}, {}
        for line in evidence:
            key = tuple(line[name].id for name in IDENTITY)
            latest.setdefault(key, line)
            if line.counted_at and (key not in latest_physical or line.counted_at > latest_physical[key].counted_at):
                latest_physical[key] = line
        def physical_issue(key):
            line = latest_physical.get(key)
            return bool(line and line.reconciliation_id.state != 'resolved'
                        and (line.physical_piece_difference or line.physical_weight_difference))
        investigation_keys = {key for key, line in latest.items()
            if (line.reconciliation_id.state != 'resolved' and line.system_status != 'balanced') or physical_issue(key)}
        config_by_product = {c.product_id.id: c for c in configs}
        rows = []
        for key in sorted(stock.keys() | weights.keys() | investigation_keys):
            qty, reserved = stock.get(key, (0, 0))
            balance = weights.get(key)
            if not qty and not reserved and (not balance or not balance.weight_kg) and key not in investigation_keys:
                continue
            product = self.env['product.product'].browse(key[1])
            location = self.env['stock.location'].browse(key[2])
            warehouse = location.warehouse_id
            warehouse.check_access('read')
            expected = qty * config_by_product[product.id].nominal_weight_per_piece
            kg = balance.weight_kg if balance else None
            status = 'current_balance'
            if kg is None:
                status = 'missing_weight'
            elif qty < 0 or reserved < 0 or reserved > qty:
                status = 'invalid_pieces'
            elif (not qty and kg) or (qty and not kg):
                status = 'inconsistent_balance'
            observation = latest.get(key)
            physical = latest_physical.get(key)
            if observation and observation.reconciliation_id.state != 'resolved' and observation.system_status != 'balanced':
                status = observation.system_status
            rows.append(dict(company_id=key[0], product_id=key[1], location_id=key[2], lot_id=key[3],
                package_id=key[4], warehouse_id=warehouse.id, product=product.display_name,
                category=product.categ_id.display_name, location=location.display_name,
                warehouse=warehouse.display_name or _('Outside configured warehouse'),
                lot=self.env['stock.lot'].browse(key[3]).display_name if key[3] else '',
                package=self.env['stock.package'].browse(key[4]).display_name if key[4] else '',
                pieces=qty, reserved=reserved, unreserved=qty-reserved, weight_kg=kg,
                average_kg=kg / qty if qty and kg is not None else None, expected_kg=expected,
                difference_kg=kg-expected if kg is not None else None, status=status,
                balance_id=balance.id if balance else False,
                unresolved_discrepancy=bool(status != 'current_balance' or physical_issue(key)),
                last_physical_count=fields.Datetime.to_string(physical.counted_at) if physical else False,
                reconciliation_status=physical.physical_status if physical else 'not_physically_verified',
                last_movement=fields.Datetime.to_string(balance.last_movement_date) if balance else False))
        category_products = products
        if f.get('category_id'):
            category_products = self.env['product.product'].search([
                ('id', 'in', products.ids), ('categ_id', 'child_of', f['category_id'])])
        sort = f.get('sort', 'product')
        if f.get('discrepancies_only'):
            rows = [r for r in rows if r['unresolved_discrepancy']]
        rows.sort(key=lambda r: (-(r['weight_kg'] or 0) if sort == 'weight' else
                                -r['pieces'] if sort == 'pieces' else r[sort], r['location_id'], r['lot_id'], r['package_id']))
        return rows, configs.filtered(lambda c: (not f.get('product_id') or c.product_id.id == f['product_id'])
                                      and c.product_id in category_products)

    def _action(self, model, domain):
        return {'type': 'ir.actions.act_window', 'name': _('Catch-Weight Report'), 'res_model': model,
                'view_mode': 'list,form', 'views': [[False, 'list'], [False, 'form']],
                'domain': domain, 'context': {'create': False}}

    @api.model
    def get_dashboard(self, filters=None):
        f = self._filters(filters)
        rows, configs = self._stock(f)
        ledger = self.env['gt.cw.ledger']
        domain = self._ledger_domain(f)
        # Model read rules enforce related-record access inside every aggregate.
        # Do not rescan the same ledger once per related dimension here.
        # Aggregate in PostgreSQL under ORM ACLs/rules, never fetch complete history.
        grouped = ledger._read_group(domain,
            ['transaction_type', 'report_variance_direction', 'report_has_exception', 'report_out_of_tolerance'],
            ['report_movement_pieces:sum', 'report_movement_kg:sum', 'signed_weight_delta_kg:sum',
             'report_net_kg:sum', 'report_net_pieces:sum', 'report_expected_kg:sum',
             'report_absolute_variance_kg:sum', '__count'])
        movements = {}
        expected = actual = absolute = 0
        underweight = overweight = approved_exceptions = out_of_tolerance = 0
        # At most 12 aggregate buckets per transaction type; independent of the
        # ledger length. One secured scan supplies movement and variance KPIs.
        for kind, direction, has_exception, outside, pieces, kg, delta, net, net_pieces, exp, abs_kg, count in grouped:
            bucket = movements.setdefault(kind, dict(pieces=0, weight_kg=0, correction_kg=0,
                                                     net_kg=0, net_pieces=0, count=0))
            for key, value in [('pieces', pieces), ('weight_kg', kg), ('correction_kg', delta),
                               ('net_kg', net), ('net_pieces', net_pieces), ('count', count)]:
                bucket[key] += value
            if kind in COMPARABLE:
                expected += exp
                actual += kg
                absolute += abs_kg
                underweight += count if direction == 'negative' else 0
                overweight += count if direction == 'positive' else 0
                approved_exceptions += count if has_exception else 0
                out_of_tolerance += count if outside else 0
        work = [('company_id', '=', f['company_id'])]
        if f.get('product_id'):
            work.append(('product_id', '=', f['product_id']))
        if f.get('category_id'):
            work.append(('product_id.categ_id', 'child_of', f['category_id']))
        # Opening requests include pending configurations; no operational-product restriction.
        opening_domain = [('company_id', '=', f['company_id']), ('state', 'in', ['draft', 'submitted', 'approved'])]
        if f.get('product_id'):
            opening_domain.append(('product_id', '=', f['product_id']))
        exception_domain = work + [('state', 'in', ['detected', 'submitted', 'under_review', 'approved']),
                                    ('classification', '=', 'business')]
        adjustment_domain = work + [('state', 'in', ['submitted', 'approved'])]
        if f.get('category_id'):
            opening_domain.append(('product_id.categ_id', 'child_of', f['category_id']))
        for key in ('lot_id',):
            if f.get(key):
                exception_domain.append((key, '=', f[key]))
        if f.get('package_id'):
            exception_domain += ['|', ('source_package_id', '=', f['package_id']),
                                 ('destination_package_id', '=', f['package_id'])]
        line_filter = []
        for key in ('lot_id', 'package_id'):
            if f.get(key):
                line_filter.append((key, '=', f[key]))
        if f.get('warehouse_id') or f.get('location_id'):
            locations = self._locations(f).ids
            exception_domain += ['|', ('source_location_id', 'in', locations), ('destination_location_id', 'in', locations)]
            line_filter.append(('location_id', 'in', locations))
        if line_filter:
            adjustment_domain.append(('line_ids', 'any', line_filter))
            opening_domain.append(('line_ids', 'any', line_filter))
        stale_date = fields.Datetime.now() - timedelta(days=7)
        stale_approvals = self.env['gt.cw.exception'].search_count(exception_domain + [('create_date', '<', stale_date)])
        stale_approvals += self.env['gt.cw.adjustment'].search_count(adjustment_domain + [('create_date', '<', stale_date)])
        actions = {'products': self._action('gt.cw.config', [('id', 'in', configs.ids)]),
                   'exceptions': self._action('gt.cw.exception', exception_domain),
                   'corrections': self._action('gt.cw.adjustment', adjustment_domain),
                   'openings': self._action('gt.cw.opening', opening_domain),
                   'movements': self._action('gt.cw.ledger', domain)}
        review_domain = [term for term in exception_domain if not isinstance(term, tuple)
                         or term[0] not in ('state', 'classification')]
        review_states = dict(self.env['gt.cw.exception']._read_group(review_domain, ['state'], ['__count']))
        actions['review'] = self._action('gt.cw.exception', review_domain)
        decisions = self.env['gt.cw.exception'].search(review_domain + [
            ('state', 'in', ['approved', 'consumed', 'rejected', 'invalidated'])], order='write_date desc, id desc', limit=5)
        approvals = self.env['gt.cw.adjustment'].search(adjustment_domain + [('state', '=', 'approved')],
                                                      order='approved_at desc, id desc', limit=5)
        def activity(records):
            self._relation_access(records, ['product_id'])
            return [dict(id=r.id, reference=r.name, product=r.product_id.display_name, state=r.state,
                action={'type': 'ir.actions.act_window', 'name': r.name, 'res_model': r._name,
                        'res_id': r.id, 'view_mode': 'form', 'views': [[False, 'form']]}) for r in records]
        recent = ledger.search(domain, limit=8)
        self._relation_access(recent, ['product_id', 'location_id', 'location_dest_id', 'lot_id', 'package_id',
                                       'result_package_id', 'picking_id'])
        distribution = {}
        for row in rows:
            for dimension in ('product', 'warehouse', 'location', 'package'):
                label = row[dimension]
                identifier = row[dimension + '_id']
                bucket = distribution.setdefault(dimension, {}).setdefault(str(identifier),
                    {'id': identifier, 'label': label, 'pieces': 0, 'weight_kg': 0})
                bucket['pieces'] += row['pieces']
                bucket['weight_kg'] += row['weight_kg'] or 0
        factor = self.env['gt.cw.weight']._from_kg(1, self.env.ref(
            'uom.product_uom_lb' if f.get('unit', 'kg') == 'lb' else 'uom.product_uom_kgm'))
        return dict(filters=f, current_label=_('Current stock — not historical inventory'), unit=f.get('unit', 'kg').upper(),
            factor=factor, active_products=len(configs), pieces=sum(r['pieces'] for r in rows),
            known_weight_kg=sum(r['weight_kg'] or 0 for r in rows),
            incomplete=any(r['status'] != 'current_balance' for r in rows),
            discrepancies=sum(r['unresolved_discrepancy'] for r in rows),
            pending_exceptions=self.env['gt.cw.exception'].search_count(exception_domain),
            pending_corrections=self.env['gt.cw.adjustment'].search_count(adjustment_domain),
            pending_openings=self.env['gt.cw.opening'].search_count(opening_domain), stale_approvals=stale_approvals,
            review_states=review_states, recent_decisions=activity(decisions), recent_approvals=activity(approvals),
            movements=movements, variance=dict(expected_kg=expected, actual_kg=actual, net_kg=actual-expected,
                absolute_kg=absolute, percent=(actual-expected)/expected*100 if expected else None,
                underweight=underweight, overweight=overweight, approved_exceptions=approved_exceptions,
                out_of_tolerance=out_of_tolerance), distribution=distribution,
            rows=rows[:100], row_count=len(rows), actions=actions,
            recent=[dict(id=e.id, reference=e.source_reference or e.transaction_uid, product=e.product_id.display_name,
                         kind=e.transaction_type, pieces=e.piece_quantity, weight_kg=e.weight_kg) for e in recent])

    @api.model
    def get_stock_register(self, filters=None, offset=0, limit=100):
        f = self._filters(filters)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 500:
            raise ValidationError(_('Invalid report page.'))
        rows, unused = self._stock(f)
        return {'rows': rows[offset:offset+limit], 'count': len(rows)}

    @api.model
    def export_csv(self, report, filters=None):
        f = self._filters(filters)
        if report == 'stock':
            rows, unused = self._stock(f)
            columns = ['product', 'category', 'warehouse', 'location', 'lot', 'package', 'pieces', 'reserved',
                       'unreserved', 'weight_kg', 'average_kg', 'expected_kg', 'difference_kg', 'status', 'last_movement']
            data = [[row.get(key) for key in columns] for row in rows]
        else:
            specifications = {
                'movements': ('gt.cw.ledger', ['transaction_uid', 'transaction_date', 'product_id', 'transaction_type',
                    'location_id', 'location_dest_id', 'lot_id', 'package_id', 'result_package_id', 'piece_quantity',
                    'weight_kg', 'report_movement_pieces', 'report_movement_kg', 'report_net_pieces',
                    'report_net_kg', 'signed_weight_delta_kg',
                    'signed_piece_delta', 'original_measurement', 'original_uom_id', 'picking_id',
                    'source_reference', 'exception_id', 'user_id']),
                'variance': ('gt.cw.ledger', ['transaction_date', 'product_id', 'transaction_type', 'piece_quantity',
                    'nominal_weight_kg', 'expected_weight_kg', 'weight_kg', 'variance_weight_kg', 'measured_by_id']),
                'corrections': ('gt.cw.control.line', ['adjustment_id', 'product_id', 'location_id', 'lot_id', 'package_id',
                    'system_piece_quantity', 'counted_piece_quantity', 'piece_difference', 'system_weight_kg',
                    'measured_weight_kg', 'weight_difference_kg', 'ledger_id']),
                'returns': ('gt.cw.ledger', ['transaction_date', 'product_id', 'original_ledger_id', 'picking_id',
                    'piece_quantity', 'weight_kg', 'report_original_pieces', 'report_original_kg',
                    'cumulative_returned_pieces', 'cumulative_returned_weight_kg', 'report_remaining_pieces',
                    'report_complete_return', 'report_return_difference_kg']),
                'reconciliation': ('gt.cw.reconciliation.line', ['reconciliation_id', 'product_id', 'location_id',
                    'lot_id', 'package_id', 'standard_piece_quantity', 'ledger_piece_quantity', 'balance_weight_kg',
                    'ledger_weight_kg', 'system_status', 'physical_status', 'counted_at', 'counted_by_id',
                    'counted_piece_quantity', 'physical_weight_kg']),
                'exceptions': ('gt.cw.exception', ['name', 'product_id', 'state', 'classification', 'expected_weight_kg',
                    'actual_weight_kg', 'variance_kg', 'requested_by_id', 'assigned_user_id', 'create_date'])}
            if report not in specifications:
                raise ValidationError(_('Unknown export report.'))
            model, columns = specifications[report]
            domain = self._ledger_domain(f) if model == 'gt.cw.ledger' else self._base(
                {k: v for k, v in f.items() if model != 'gt.cw.exception' or k not in ('package_id', 'identity_kind')})
            if model == 'gt.cw.exception' and f.get('package_id'):
                domain += ['|', ('source_package_id', '=', f['package_id']),
                           ('destination_package_id', '=', f['package_id'])]
            if model != 'gt.cw.ledger':
                if f.get('warehouse_id') or f.get('location_id'):
                    if model == 'gt.cw.exception':
                        domain += ['|', ('source_location_id', 'in', self._locations(f).ids),
                                   ('destination_location_id', 'in', self._locations(f).ids)]
                    else:
                        domain.append(('location_id', 'in', self._locations(f).ids))
            if report == 'variance':
                domain.append(('transaction_type', 'in', COMPARABLE))
            elif report == 'returns':
                domain.append(('transaction_type', 'in', ['customer_return', 'vendor_return']))
            elif report == 'corrections':
                domain.append(('adjustment_id.state', '=', 'posted'))
            records = self.env[model].search(domain, limit=MAX_ROWS + 1)
            if len(records) > MAX_ROWS:
                raise ValidationError(_('Export exceeds 10,000 rows. Narrow the filters.'))
            for name in columns:
                records.check_field_access(records._fields[name], 'read')
            self._relation_access(records, [c for c in columns if records._fields[c].type == 'many2one'])
            data = [[r[c].display_name if records._fields[c].type == 'many2one' else r[c] for c in columns]
                    for r in records]
        output = io.StringIO(newline='')
        writer = csv.writer(output, quoting=csv.QUOTE_ALL)
        writer.writerow([c.replace('_', ' ').title() for c in columns])
        for row in data:
            writer.writerow([("'" + v if isinstance(v, str) and v.lstrip().startswith(('=', '+', '-', '@', '\t', '\r', '\n'))
                              else '' if v is None or v is False else v) for v in row])
        return {'filename': 'catch_weight_%s.csv' % report, 'content': '\ufeff' + output.getvalue()}


class DeliverySlip(models.Model):
    _inherit = 'stock.picking'

    def _cw_delivery_details(self):
        self.ensure_one()
        self.check_access('read')
        if self.state != 'done':
            return []
        # The inherited template also runs for ordinary stock users who have no
        # catch-weight ACL. Their standard delivery slip must remain printable.
        if not self.env.su and not any(self.env.user.has_group('gt_catch_weight_inventory.' + group) for group in
                ('group_cw_operator', 'group_cw_supervisor', 'group_cw_manager', 'group_cw_auditor')):
            return []
        events = self.env['gt.cw.ledger'].search([('picking_id', '=', self.id), ('transaction_type', '=', 'delivery')])
        self.env['gt.cw.dashboard']._relation_access(events, ['product_id', 'lot_id', 'package_id', 'result_package_id'])
        return [dict(product=e.product_id.display_name, pieces=e.piece_quantity, weight_kg=e.weight_kg,
                     lot=e.lot_name_snapshot or '', package=e.source_package_snapshot or '') for e in events]


class ExceptionReviewReporting(models.Model):
    _inherit = 'gt.cw.exception'

    report_age_days = fields.Float('Request Age (Days)', compute='_review_guidance', aggregator=False)
    report_next_action = fields.Char('Next Action', compute='_review_guidance')

    @api.depends('state', 'create_date', 'classification')
    def _review_guidance(self):
        for request in self:
            request.report_age_days = max(0, (fields.Datetime.now() - request.create_date).total_seconds() / 86400) if request.create_date else 0
            if request.classification == 'integrity':
                request.report_next_action = _('Investigate integrity; approval cannot override this failure.')
            else:
                request.report_next_action = {
                    'detected': _('Measure and submit for independent review.'),
                    'submitted': _('Assigned manager reviews the exact snapshot.'),
                    'under_review': _('Assigned manager approves or rejects.'),
                    'approved': _('Validate the matching stock operation; approval is single use.'),
                    'invalidated': _('Capture a fresh measurement and request independent review.'),
                    'consumed': _('Posted evidence; open the linked immutable ledger.'),
                    'rejected': _('Decision retained for audit; remeasure before a new request.'),
                    'cancelled': _('Cancelled; no stock was posted by this approval.'),
                }.get(request.state, _('Open the original request for its secured workflow.'))


class LedgerReporting(models.Model):
    _inherit = 'gt.cw.ledger'

    # Raw snapshots can be final counted totals on control events. They are
    # evidence, not additive movement measures. Explicit ORM :sum remains
    # available to the service's verified comparable-event domains.
    piece_quantity = fields.Float(aggregator=False)
    weight_kg = fields.Float(aggregator=False)
    nominal_weight_kg = fields.Float(aggregator=False)
    expected_weight_kg = fields.Float(aggregator=False)
    variance_weight_kg = fields.Float(aggregator=False)
    original_measurement = fields.Float(aggregator=False)
    report_movement_pieces = fields.Float('Movement Pieces', compute='_report_metrics', store=True, digits=(24, 9))
    report_net_pieces = fields.Float('Net Company Pieces', compute='_report_metrics', store=True, digits=(24, 9))
    report_expected_kg = fields.Float('Comparable Expected Weight (KG)', compute='_report_metrics', store=True, digits=(24, 9))
    report_variance_kg = fields.Float('Comparable Variance (KG)', compute='_report_metrics', store=True, digits=(24, 9))
    report_net_kg = fields.Float('Net Company Change (KG)', compute='_report_metrics', store=True, digits=(24, 9))
    report_absolute_variance_kg = fields.Float('Absolute Variance (KG)', compute='_report_metrics', store=True, digits=(24, 9))
    report_movement_kg = fields.Float('Movement Volume (KG)', compute='_report_metrics', store=True, digits=(24, 9),
        help='One measured stock movement, once. Opening and inventory correction totals are excluded.')
    report_variance_direction = fields.Selection([('negative', 'Underweight'), ('zero', 'No Difference'),
        ('positive', 'Overweight')], compute='_report_flags', store=True)
    report_has_exception = fields.Boolean(compute='_report_flags', store=True)
    report_out_of_tolerance = fields.Boolean(compute='_report_flags', store=True)
    report_variance_percent = fields.Float('Variance (%)', compute='_report_percent', aggregator=False)
    report_category_id = fields.Many2one(related='product_id.categ_id', store=True, string='Product Category')
    report_warehouse_id = fields.Many2one(related='location_id.warehouse_id', store=True, string='Source Warehouse')
    report_destination_warehouse_id = fields.Many2one(related='location_dest_id.warehouse_id', store=True,
                                                     string='Destination Warehouse')
    report_original_pieces = fields.Float('Original Eligible Pieces', compute='_return_report', compute_sudo=False)
    report_original_kg = fields.Float('Original Actual Weight (KG)', compute='_return_report', compute_sudo=False)
    report_remaining_pieces = fields.Float('Remaining Eligible Pieces at Posting', compute='_return_report', compute_sudo=False)
    report_complete_return = fields.Boolean('Complete Original Event Returned', compute='_return_report', compute_sudo=False)
    report_return_difference_kg = fields.Float('Complete Return Difference (KG)', compute='_return_report',
        compute_sudo=False, aggregator=False, help='Applicable only when Complete Original Event Returned is checked. Partial item weights are unknown.')

    @api.depends('variance_weight_kg', 'exception_id', 'exception_id.exception_types')
    def _report_flags(self):
        for event in self:
            event.report_variance_direction = ('negative' if event.variance_weight_kg < 0 else
                                                'positive' if event.variance_weight_kg > 0 else 'zero')
            event.report_has_exception = bool(event.exception_id)
            types = (event.exception_id.exception_types or '').lower()
            event.report_out_of_tolerance = 'below_minimum' in types or 'above_maximum' in types

    @api.depends('original_ledger_id', 'cumulative_returned_pieces', 'cumulative_returned_weight_kg')
    def _return_report(self):
        self.mapped('original_ledger_id').check_access('read')
        for event in self:
            original = event.original_ledger_id
            event.report_original_pieces = original.piece_quantity
            event.report_original_kg = original.weight_kg
            event.report_remaining_pieces = original.piece_quantity - event.cumulative_returned_pieces if original else 0
            complete = bool(original and event.cumulative_returned_pieces == original.piece_quantity)
            event.report_complete_return = complete
            event.report_return_difference_kg = event.cumulative_returned_weight_kg - original.weight_kg if complete else 0

    @api.depends('transaction_type', 'weight_kg', 'piece_quantity', 'signed_weight_delta_kg', 'signed_piece_delta',
                 'location_id.usage', 'location_dest_id.usage', 'expected_weight_kg', 'variance_weight_kg')
    def _report_metrics(self):
        for event in self:
            comparable = event.transaction_type in COMPARABLE
            if event.transaction_type in ('opening', 'inventory', 'correction'):
                net = event.signed_weight_delta_kg
                net_pieces = event.signed_piece_delta
            else:
                direction = int(event.location_dest_id.usage == 'internal') - int(event.location_id.usage == 'internal')
                net = event.weight_kg * direction
                net_pieces = event.piece_quantity * direction
            event.report_net_kg = net
            event.report_net_pieces = net_pieces
            event.report_movement_pieces = event.piece_quantity if comparable else 0
            event.report_expected_kg = event.expected_weight_kg if comparable else 0
            event.report_variance_kg = event.variance_weight_kg if comparable else 0
            event.report_movement_kg = event.weight_kg if comparable else 0
            event.report_absolute_variance_kg = abs(event.variance_weight_kg) if comparable else 0

    @api.depends('transaction_type', 'expected_weight_kg', 'variance_weight_kg')
    def _report_percent(self):
        for event in self:
            event.report_variance_percent = (event.variance_weight_kg / event.expected_weight_kg * 100
                if event.transaction_type in COMPARABLE and event.expected_weight_kg else 0)


# Use a Python Domain for the internal anti-join: Odoo intentionally rejects
# internal any! operators supplied as domain-list strings in access CSV files.
# This only excludes headers containing inaccessible evidence; it grants no access.
def _search_report_lines_readable(self, operator, value):
    allowed = Domain('line_ids', 'not any!', ~Domain('id', 'access', 'read'))
    if operator == 'in':
        return allowed if True in value else ~allowed
    if operator == '=':
        return allowed if value else ~allowed
    if operator == '!=':
        return ~allowed if value else allowed
    return NotImplemented


def _compute_report_lines_readable(self):
    readable = self.filtered_domain(_search_report_lines_readable(self, '=', True))
    for record in self:
        record.report_lines_readable = record in readable


class OpeningReporting(models.Model):
    _inherit = 'gt.cw.opening'
    report_lines_readable = fields.Boolean(compute=_compute_report_lines_readable,
                                          search=_search_report_lines_readable)


class AdjustmentReporting(models.Model):
    _inherit = 'gt.cw.adjustment'
    report_lines_readable = fields.Boolean(compute=_compute_report_lines_readable,
                                          search=_search_report_lines_readable)


class ReconciliationReporting(models.Model):
    _inherit = 'gt.cw.reconciliation'
    report_lines_readable = fields.Boolean(compute=_compute_report_lines_readable,
                                          search=_search_report_lines_readable)
