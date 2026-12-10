"""Run via Odoo shell on a dedicated gt_cw_p3_ database only.

Fixtures commit solely to let independent PostgreSQL transactions observe them.
Every serialization retry starts a new transaction and ORM environment.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch
from pathlib import Path
import json
import time

from odoo import api
from odoo.exceptions import ValidationError
from psycopg2.errors import SerializationFailure, DeadlockDetected

assert env.cr.dbname.startswith('gt_cw_p3_')
registry = env.registry
company_id = env.company.id
context = {'allowed_company_ids': [company_id], 'lang': 'en_US'}
results = []


def operation(local, product, qty, kg, source, dest, lot=None, package=None, result_package=None, original=None):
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
    l = local['stock.move.line'].create({'move_id': m.id, 'picking_id': p.id,
        'product_id': product.id, 'uom_id': product.uom_id.id, 'quantity': qty, 'picked': True,
        'location_id': source.id, 'location_dest_id': dest.id, 'lot_id': lot.id if lot else False,
        'package_id': package.id if package else False, 'result_package_id': result_package.id if result_package else False})
    m.picked = True
    l.write({'cw_actual_weight': kg})
    return m


for case in ('lot_deliveries', 'package_transfers', 'receipt_delivery', 'destination_creation',
             'customer_returns', 'vendor_return_delivery', 'opposite_transfers'):
    with registry.cursor() as cr:
        local = api.Environment(cr, 1, context)
        wh = local['stock.warehouse'].search([('company_id', '=', company_id)], limit=1)
        a = wh.lot_stock_id
        b = local['stock.location'].create({'name': 'CW concurrency destination ' + case,
            'usage': 'internal', 'company_id': company_id, 'location_id': wh.view_location_id.id})
        supplier, customer = local.ref('stock.stock_location_suppliers'), local.ref('stock.stock_location_customers')
        product = local['product.product'].create({'name': 'CW P3 race ' + case + str(time.time_ns()),
            'type': 'consu', 'is_storable': True, 'tracking': 'lot' if case == 'lot_deliveries' else False,
            'uom_id': local.ref('uom.product_uom_unit').id})
        config = local['gt.cw.config'].create({'product_id': product.id, 'company_id': company_id,
            'nominal_weight_per_piece': 5, 'display_weight_uom_id': local.ref('uom.product_uom_kgm').id})
        local.flush_all()
        cr.execute("UPDATE gt_cw_config SET state='active' WHERE id=%s", [config.id])
        local.invalidate_all()
        lot = local['stock.lot'].create({'name': 'RACE-LOT', 'company_id': company_id, 'product_id': product.id}) if case == 'lot_deliveries' else None
        package = local['stock.package'].create({'name': 'RACE-PALLET'}) if case == 'package_transfers' else None
        opening = None
        if case != 'destination_creation':
            qty = 10 if case == 'receipt_delivery' else 100
            opening = operation(local, product, qty, qty * 5, supplier, a, lot=lot, result_package=package)
            opening._action_done()
        if case == 'customer_returns':
            delivery = operation(local, product, 100, 500, a, customer)
            delivery._action_done()
            ops = [operation(local, product, 60, 300, customer, a, original=delivery) for i in range(2)]
        elif case == 'vendor_return_delivery':
            ops = [operation(local, product, 60, 300, a, supplier, original=opening),
                   operation(local, product, 60, 300, a, customer)]
        elif case == 'opposite_transfers':
            operation(local, product, 100, 500, supplier, b)._action_done()
            ops = [operation(local, product, 10, 50, a, b), operation(local, product, 10, 50, b, a)]
        elif case == 'receipt_delivery':
            ops = [operation(local, product, 10, 50, supplier, a), operation(local, product, 10, 50, a, customer)]
        elif case == 'destination_creation':
            ops = [operation(local, product, 10, 50, supplier, b) for i in range(2)]
        elif case == 'package_transfers':
            # Unpack into the destination as part of the measured movement.
            ops = [operation(local, product, 60, 300, a, b, package=package) for i in range(2)]
        else:
            ops = [operation(local, product, 60, 300, a, customer, lot=lot) for i in range(2)]
        product_id, a_id, b_id = product.id, a.id, b.id
        operation_ids = [m.id for m in ops]
        local.flush_all()
        # Both forced outgoing attempts may exceed standard reservations. This
        # controlled fixture isolates physical overspending under the CW lock.
        cr.execute('UPDATE stock_quant SET reserved_quantity=0 WHERE product_id=%s', [product_id])
        cr.commit()
    barrier = Barrier(2)
    release_posting = Event()
    engine_type = type(env['gt.cw.engine'])
    create = engine_type._create_ledger

    def delayed_create(self, values):
        if values['product_id'] == product_id:
            # Hold the actual engine lock until the observer has seen the other
            # PostgreSQL backend waiting. This avoids scheduler-sensitive sleeps.
            assert release_posting.wait(timeout=45), 'Observer did not release the posting lock'
        return create(self, values)

    def worker(move_id):
        first, retries = True, 0
        for attempt in range(6):
            with registry.cursor() as cr:
                local = api.Environment(cr, 1, context)
                cr.execute("SET LOCAL application_name='cw_phase3_concurrency'")
                cr.execute('SELECT pg_backend_pid(), id FROM gt_cw_config WHERE product_id=%s', [product_id])
                pid = cr.fetchone()[0]
                if first:
                    first = False
                    barrier.wait(timeout=20)
                try:
                    local['stock.move'].browse(move_id)._action_done()
                    cr.commit()
                    return dict(status='posted', pid=pid, retries=retries)
                except (SerializationFailure, DeadlockDetected):
                    cr.rollback()
                    retries += 1
                except ValidationError as exc:
                    cr.rollback()
                    return dict(status='rejected', pid=pid, retries=retries, reason=str(exc))
        raise AssertionError('Retry budget exhausted')

    blocked, started = False, time.perf_counter()
    with patch.object(engine_type, '_create_ledger', delayed_create), ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker, m) for m in operation_ids]
        while not all(f.done() for f in futures):
            with registry.cursor() as observer:
                observer.execute("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND application_name='cw_phase3_concurrency' AND cardinality(pg_blocking_pids(pid)) > 0")
                blocked |= observer.fetchone()[0] > 0
                if blocked:
                    release_posting.set()
            assert time.perf_counter() - started < 60
            time.sleep(.02)
        outcomes = [f.result() for f in futures]
    with registry.cursor() as cr:
        local = api.Environment(cr, 1, context)
        balances = local['gt.cw.balance'].search([('product_id', '=', product_id)])
        events = local['gt.cw.ledger'].search([('product_id', '=', product_id)])
        total_qty = sum(local['stock.quant'].search([('product_id', '=', product_id), ('location_id.usage', '=', 'internal')]).mapped('quantity'))
        expected_qty = {'lot_deliveries': 40, 'package_transfers': 100, 'receipt_delivery': 10,
            'destination_creation': 20, 'customer_returns': 60, 'vendor_return_delivery': 40, 'opposite_transfers': 200}[case]
        assert total_qty == expected_qty, (case, total_qty)
        assert abs(sum(balances.mapped('weight_kg')) - expected_qty * 5) < 1e-9
        assert all(b.weight_kg >= 0 for b in balances)
        assert len(set(events.mapped('event_key'))) == len(events)
        identities = [(b.company_id.id, b.product_id.id, b.location_id.id, b.lot_id.id, b.package_id.id) for b in balances]
        assert len(identities) == len(set(identities))
        assert sum(o['status'] == 'posted' for o in outcomes) == (1 if case in ('lot_deliveries', 'package_transfers', 'customer_returns', 'vendor_return_delivery') else 2)
        if case == 'opposite_transfers':
            assert all(b.weight_kg == 500 for b in balances)
        if case == 'customer_returns':
            returned = events.filtered('original_ledger_id')
            assert sum(returned.mapped('piece_quantity')) == 60
            assert sum(returned.mapped('weight_kg')) == 300
        assert blocked and sum(o['retries'] for o in outcomes) >= 1
        result = dict(case=case, outcomes=outcomes, lock_wait_observed=blocked, pieces=total_qty,
            weight_kg=sum(balances.mapped('weight_kg')), balance_rows=len(balances),
            ledger_rows=len(events), elapsed_seconds=round(time.perf_counter() - started, 3))
        results.append(result)
        print('P3 CONCURRENCY', json.dumps(result), flush=True)
        (Path.cwd() / '.test/phase_03_concurrency_results.json').write_text(json.dumps(results, indent=2))
