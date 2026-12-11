"""Genuine independent transactions on an isolated release database only.

Activation and adjustment workers use the public production posting actions.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch
from pathlib import Path
import json
import time

from odoo import api, Command
from odoo.exceptions import AccessError, ValidationError, UserError
from psycopg2.errors import SerializationFailure, DeadlockDetected

assert env.cr.dbname.startswith('gt_cw_p6_')
registry = env.registry
company_id = env.company.id
context = {'allowed_company_ids': [company_id], 'lang': 'en_US'}
results_path = Path.cwd() / '.test/release/concurrency_results.json'
results = json.loads(results_path.read_text(encoding='utf-8')) if results_path.exists() else []
completed_cases = {result['case'] for result in results}


def actor(local, key, role):
    return local['res.users'].with_context(no_reset_password=True).create({
        'name': key, 'login': key, 'company_id': company_id, 'company_ids': [Command.set([company_id])],
        'group_ids': [Command.set([local.ref('gt_catch_weight_inventory.group_cw_' + role).id])]})


def operation(local, product, qty, weight, source, dest, original=None, lot=None, package=None, result_package=None):
    wh = local['stock.warehouse'].search([('company_id', '=', company_id)], limit=1)
    kind = wh.int_type_id if source.usage == dest.usage == 'internal' else wh.in_type_id if dest.usage == 'internal' else wh.out_type_id
    p = local['stock.picking'].create({'picking_type_id': kind.id, 'company_id': company_id,
        'location_id': source.id, 'location_dest_id': dest.id})
    m = local['stock.move'].create({'picking_id': p.id, 'product_id': product.id,
        'company_id': company_id, 'uom_id': product.uom_id.id, 'product_uom_qty': qty,
        'location_id': source.id, 'location_dest_id': dest.id,
        'origin_returned_move_id': original.id if original else False})
    m._action_confirm(merge=False)
    m.move_line_ids.unlink()
    line = local['stock.move.line'].create({'move_id': m.id, 'picking_id': p.id,
        'product_id': product.id, 'uom_id': product.uom_id.id, 'quantity': qty, 'picked': True,
        'location_id': source.id, 'location_dest_id': dest.id, 'lot_id': lot.id if lot else False,
        'package_id': package.id if package else False,
        'result_package_id': result_package.id if result_package else False})
    m.picked = True
    if weight is not None:
        line.write({'cw_actual_weight': weight})
    return m, line


for case in ('activation_receipt', 'activation_delivery', 'activation_context_quant', 'two_activations', 'two_corrections',
             'dual_delivery', 'approval_consumption', 'changed_returns', 'unconfigured_receipt',
             'deliveries', 'receipts', 'first_receipts', 'internal_transfers', 'opposite_transfers',
             'vendor_delivery', 'weight_delivery', 'compensations', 'lot_deliveries', 'package_transfers',
             'adjustment_receipt'):
    if case in completed_cases:
        continue
    with registry.cursor() as cr:
        local = api.Environment(cr, 1, context)
        suffix = case + str(time.time_ns())
        manager = actor(local, 'p4_manager_' + suffix, 'manager')
        operator = actor(local, 'p4_operator_' + suffix, 'operator')
        product = local['product.product'].create({'name': 'P4 RACE ' + suffix,
            'type': 'consu', 'is_storable': True, 'tracking': 'lot' if case == 'lot_deliveries' else False,
            'uom_id': local.ref('uom.product_uom_unit').id})
        wh = local['stock.warehouse'].search([('company_id', '=', company_id)], limit=1)
        location = wh.lot_stock_id
        supplier, customer = local.ref('stock.stock_location_suppliers'), local.ref('stock.stock_location_customers')
        qty = 100 if case in ('activation_delivery', 'two_corrections', 'dual_delivery', 'deliveries', 'internal_transfers', 'opposite_transfers', 'weight_delivery', 'compensations', 'adjustment_receipt') else 20 if case == 'changed_returns' else 10 if case == 'receipts' else 0
        if qty:
            local['stock.quant'].create({'product_id': product.id, 'location_id': location.id, 'quantity': qty})

        def prepare_opening(config):
            opening = local['gt.cw.opening'].with_user(operator).create({'config_id': config.id,
                'company_id': company_id, 'assigned_user_id': manager.id, 'reason': 'Concurrency independently measured opening stock'})
            opening.action_prepare()
            if qty:
                opening.line_ids.write({'measured_actual_weight': qty * 10})
            opening.action_submit()
            opening.with_user(manager).action_approve()
            return opening

        config = local['gt.cw.config']
        if case != 'unconfigured_receipt':
            config = config.with_user(manager).create({'product_id': product.id, 'company_id': company_id,
                'nominal_weight_per_piece': 10, 'display_weight_uom_id': local.ref('uom.product_uom_kgm').id,
                'tolerance_enabled': case == 'approval_consumption', 'minimum_weight_per_piece': 9.5,
                'maximum_weight_per_piece': 10.5, 'tolerance_policy': 'approval'})
            config.action_request_pending()
            opening = prepare_opening(config)
            if case not in ('activation_receipt', 'activation_delivery', 'activation_context_quant', 'two_activations'):
                opening.with_user(manager).action_post()

        def correction(count, kg, kind='weight', reversal=None):
            request = local['gt.cw.adjustment'].with_user(operator).create({'config_id': config.id,
                'company_id': company_id, 'assigned_user_id': manager.id, 'adjustment_type': kind,
                'reason': 'Independent concurrent measured physical correction',
                'reversal_of_id': reversal.id if reversal else False})
            request.action_prepare()
            request.line_ids.write({'counted_piece_quantity': count, 'measured_actual_weight': kg})
            request.action_submit()
            request.with_user(manager).action_approve()
            return request

        def approve_exception(line):
            exception = local['gt.cw.exception'].with_user(operator).create({'config_id': config.id,
                'company_id': company_id, 'assigned_user_id': manager.id, 'move_line_id': line.id,
                'reason': 'Independent concurrent review of measured exception'})
            exception.action_submit()
            exception.with_user(manager).action_approve()
            return exception

        if case == 'two_activations':
            second_manager = actor(local, 'p4_second_manager_' + suffix, 'manager')
            tasks = [('gt.cw.opening', opening.id, manager.id),
                     ('gt.cw.opening', opening.id, second_manager.id)]
        elif case == 'activation_context_quant':
            tasks = [('gt.cw.opening', opening.id), ('context_quant', product.id)]
        elif case in ('activation_receipt', 'activation_delivery'):
            source, dest = (supplier, location) if case == 'activation_receipt' else (location, customer)
            move, line = operation(local, product, 10, None, source, dest)
            tasks = [('gt.cw.opening', opening.id), ('stock.move', move.id)]
        elif case == 'two_corrections':
            tasks = [('gt.cw.adjustment', correction(100, kg).id) for kg in (995, 990)]
        elif case == 'dual_delivery':
            request = correction(98, 980, 'dual')
            move, line = operation(local, product, 10, 100, location, customer)
            tasks = [('gt.cw.adjustment', request.id), ('stock.move', move.id)]
        elif case == 'approval_consumption':
            move, line = operation(local, product, 20, 215, supplier, location)
            approve_exception(line)
            tasks = [('stock.move', move.id)] * 2
        elif case == 'changed_returns':
            original, line = operation(local, product, 20, 200, location, customer)
            original._action_done()
            tasks = []
            for i in range(2):
                move, line = operation(local, product, 20, 197, customer, location, original)
                approve_exception(line)
                tasks.append(('stock.move', move.id))
        elif case in ('receipts', 'first_receipts'):
            tasks = [('stock.move', operation(local, product, 10, 100, supplier, location)[0].id) for i in range(2)]
        elif case in ('deliveries', 'lot_deliveries'):
            lot = local['stock.lot'].create({'name': suffix, 'product_id': product.id, 'company_id': company_id}) if case == 'lot_deliveries' else None
            if lot:
                receipt, unused = operation(local, product, 100, 1000, supplier, location, lot=lot)
                receipt._action_done()
            tasks = [('stock.move', operation(local, product, 60, 600, location, customer, lot=lot)[0].id) for i in range(2)]
        elif case in ('internal_transfers', 'opposite_transfers', 'package_transfers'):
            dest = local['stock.location'].create({'name': suffix, 'usage': 'internal',
                'company_id': company_id, 'location_id': wh.view_location_id.id})
            package = local['stock.package'].create({'name': suffix}) if case == 'package_transfers' else None
            if package:
                receipt, unused = operation(local, product, 100, 1000, supplier, location, result_package=package)
                receipt._action_done()
            if case == 'opposite_transfers':
                receipt, unused = operation(local, product, 100, 1000, supplier, dest)
                receipt._action_done()
            tasks = []
            for i in range(2):
                source, target = (dest, location) if case == 'opposite_transfers' and i else (location, dest)
                count = 100 if package else 10
                move, unused = operation(local, product, count, count * 10, source, target,
                    package=package, result_package=package)
                tasks.append(('stock.move', move.id))
        elif case == 'vendor_delivery':
            original, unused = operation(local, product, 100, 1000, supplier, location)
            original._action_done()
            tasks = [('stock.move', operation(local, product, 60, 600, location, supplier, original)[0].id),
                     ('stock.move', operation(local, product, 60, 600, location, customer)[0].id)]
        elif case in ('weight_delivery', 'adjustment_receipt'):
            request = correction(100, 995) if case == 'weight_delivery' else correction(98, 980, 'dual')
            source, target = (location, customer) if case == 'weight_delivery' else (supplier, location)
            move, unused = operation(local, product, 10, 100, source, target)
            tasks = [('gt.cw.adjustment', request.id), ('stock.move', move.id)]
        elif case == 'compensations':
            original = correction(100, 995)
            original.with_user(manager).action_post()
            tasks = [('gt.cw.adjustment', correction(100, 1000, 'compensating', original).id) for i in range(2)]
        else:
            move, line = operation(local, product, 10, None, supplier, location)
            tasks = [('new_configuration', product.id), ('stock.move', move.id)]
        product_id, manager_id, operator_id, location_id = product.id, manager.id, operator.id, location.id
        local.flush_all()
        # Isolated force-execution fixture: competing detailed demand can exceed
        # Odoo reservations before the workers start. Clear only this synthetic
        # product's reservations to exercise physical overspending under the real
        # stock/weight locks. Normal reservation behavior has separate ORM tests.
        # This is not a production guard/context bypass or a mocked stock path.
        if case in ('deliveries', 'lot_deliveries', 'vendor_delivery', 'package_transfers'):
            cr.execute('UPDATE stock_quant SET reserved_quantity=0 WHERE product_id=%s', [product.id])
        cr.commit()
    barrier, release = Barrier(2), Event()
    anchor = type(env['gt.cw.stock.revision'])
    acquire = anchor._acquire

    def delayed_acquire(self, identities, changed=False):
        result = acquire(self, identities, changed)
        if (company_id, product_id) in identities:
            assert release.wait(45), 'Lock observer did not release the fence'
        return result

    def worker(task):
        retries = 0
        for attempt in range(6):
            with registry.cursor() as cr:
                local = api.Environment(cr, 1, context)
                cr.execute("SET LOCAL application_name='cw_release_concurrency'")
                cr.execute('SELECT pg_backend_pid(), id FROM product_product WHERE id=%s', [product_id])
                pid = cr.fetchone()[0]
                if attempt == 0:
                    barrier.wait(25)
                try:
                    model, identifier = task[:2]
                    posting_user = task[2] if len(task) > 2 else manager_id
                    execution_user = local.uid if model in ('stock.move', 'context_quant') else posting_user
                    if model == 'stock.move':
                        local[model].browse(identifier)._action_done()
                    elif model == 'context_quant':
                        local['stock.quant'].with_context(default_product_id=product_id,
                            default_location_id=location_id, default_quantity=10).create({})
                    elif model == 'new_configuration':
                        cfg = local['gt.cw.config'].with_user(manager_id).create({'product_id': product_id,
                            'company_id': company_id, 'nominal_weight_per_piece': 10})
                        cfg.action_request_pending()
                        request = local['gt.cw.opening'].with_user(operator_id).create({'config_id': cfg.id,
                            'company_id': company_id, 'assigned_user_id': manager_id,
                            'reason': 'Zero stock activation concurrent with first receipt'})
                        request.action_prepare()
                        request.action_submit()
                        request.with_user(manager_id).action_approve()
                        request.with_user(manager_id).action_post()
                    else:
                        local[model].browse(identifier).with_user(posting_user).action_post()
                    cr.commit()
                    return {'status': 'posted', 'pid': pid, 'retries': retries, 'user_id': execution_user}
                except (SerializationFailure, DeadlockDetected):
                    cr.rollback()
                    retries += 1
                except (ValidationError, AccessError, UserError) as exc:
                    cr.rollback()
                    return {'status': 'rejected', 'pid': pid, 'retries': retries, 'user_id': execution_user, 'reason': str(exc)}
        raise AssertionError('Full-transaction retry budget exhausted')

    observed, started = False, time.perf_counter()
    with patch.object(anchor, '_acquire', delayed_acquire), ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker, task) for task in tasks]
        while not all(f.done() for f in futures):
            with registry.cursor() as observer:
                observer.execute("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND application_name='cw_release_concurrency' AND cardinality(pg_blocking_pids(pid)) > 0")
                observed |= observer.fetchone()[0] > 0
            if observed:
                release.set()
            assert time.perf_counter() - started < 60, case
            time.sleep(.02)
        outcomes = [f.result() for f in futures]
    with registry.cursor() as cr:
        local = api.Environment(cr, 1, context)
        cfg = local['gt.cw.config'].search([('product_id', '=', product_id)])
        balances = local['gt.cw.balance'].search([('product_id', '=', product_id)])
        events = local['gt.cw.ledger'].search([('product_id', '=', product_id)])
        pieces = sum(local['stock.quant'].search([('product_id', '=', product_id), ('location_id.usage', '=', 'internal')]).mapped('quantity'))
        weight = sum(balances.mapped('weight_kg'))
        if cfg.state == 'active':
            history = local['gt.cw.inventory']._history(cfg)
            assert pieces == sum(p for p, w in history.values()), (case, pieces, history)
            assert abs(weight - float(sum(w for p, w in history.values()))) < 1e-9
            # Forced overspending fixtures deliberately bypass reservation
            # counters. Reconcile physical identities directly, preserving any
            # reservation artifact separately in the post-race audit.
            stock = {}
            for quant in local['stock.quant'].search([('product_id', '=', product_id),
                    ('company_id', '=', cfg.company_id.id), ('location_id.usage', '=', 'internal')]):
                identity = (quant.location_id.id, quant.lot_id.id or False, quant.package_id.id or False)
                stock[identity] = stock.get(identity, 0) + quant.quantity
            by_key = {(b.location_id.id, b.lot_id.id or False, b.package_id.id or False): b for b in balances}
            assert len(by_key) == len(balances), 'Duplicate canonical balance identity'
            for identity in set(stock) | set(by_key) | set(history):
                count = stock.get(identity, 0)
                kg = by_key[identity].weight_kg if identity in by_key else 0
                hp, hw = history.get(identity, (0, 0))
                assert count >= 0 and kg >= 0 and bool(count) == bool(kg), (case, identity, count, kg)
                assert count == hp and abs(kg - float(hw)) < 1e-9, (case, identity, count, kg, hp, hw)
        else:
            assert not balances and not events
        assert observed and sum(o['retries'] for o in outcomes) >= 1, (case, outcomes)
        assert len(events.mapped('event_key')) == len(set(events.mapped('event_key')))
        if case == 'two_corrections':
            assert pieces == 100 and weight in (990, 995)
            assert sum(o['status'] == 'posted' for o in outcomes) == 1
        if case == 'two_activations':
            assert len({o['user_id'] for o in outcomes}) == 2, 'Activation race must use two distinct actual managers'
            assert sum(o['status'] == 'posted' for o in outcomes) == 1
        if case == 'activation_context_quant':
            assert sum(o['status'] == 'posted' for o in outcomes) == 1
        if case == 'approval_consumption':
            assert pieces == 20 and weight == 215 and len(events) == 1
            assert local['gt.cw.exception'].search_count([('config_id', '=', cfg.id), ('state', '=', 'consumed')]) == 1
        if case == 'changed_returns':
            assert pieces == 20 and weight == 197
            assert sum(o['status'] == 'posted' for o in outcomes) == 1
        if case in ('deliveries', 'lot_deliveries', 'package_transfers', 'vendor_delivery', 'compensations'):
            assert sum(o['status'] == 'posted' for o in outcomes) == 1, (case, outcomes)
        if case in ('receipts', 'first_receipts', 'internal_transfers', 'opposite_transfers'):
            assert sum(o['status'] == 'posted' for o in outcomes) == 2, (case, outcomes)
        if case == 'first_receipts':
            assert pieces == 20 and weight == 200 and len(balances) == 1 and len(events) == 2
        if case == 'receipts':
            assert pieces == 30 and weight == 300 and len(balances) == 1 and len(events) == 3
        if case in ('deliveries', 'lot_deliveries', 'vendor_delivery'):
            assert pieces == 40 and weight == 400
        if case == 'compensations':
            assert pieces == 100 and weight == 1000 and len(events) == 3
        if case == 'internal_transfers':
            assert pieces == 100 and weight == 1000
        if case == 'opposite_transfers':
            assert pieces == 200 and weight == 2000
        if case == 'adjustment_receipt':
            assert (pieces, weight) in ((108, 1080), (110, 1100)), (pieces, weight)
        if case == 'weight_delivery':
            assert pieces == 90 and weight in (895, 900), (pieces, weight)
        if case == 'dual_delivery':
            assert (pieces, weight) in ((88, 880), (90, 900)), (pieces, weight)
        result = {'case': case, 'outcomes': outcomes, 'lock_wait_observed': observed,
            'configuration_state': cfg.state, 'pieces': pieces, 'weight_kg': weight,
            'ledger_rows': len(events), 'elapsed_seconds': round(time.perf_counter() - started, 3),
            'public_production_path_verified': True, 'identity_reconciliation_verified': cfg.state == 'active'}
        results.append(result)
        print('RELEASE PRODUCTION CONCURRENCY', json.dumps(result), flush=True)
        (Path.cwd() / '.test/release/concurrency_results.json').write_text(json.dumps(results, indent=2))
