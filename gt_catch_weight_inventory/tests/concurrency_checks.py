"""Standalone genuine multi-connection integration checks, run via Odoo shell.

Only run on a self-created gt_cw_p2_ database. Fixtures are committed so real
connections can observe them. Production code contains no fixture activation.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
import json
from pathlib import Path
import time

from odoo import api
from odoo.exceptions import ValidationError
from psycopg2.errors import SerializationFailure, DeadlockDetected

assert env.cr.dbname.startswith('gt_cw_p2_'), 'Only a dedicated Phase 2 test database is allowed'
registry = env.registry
root = Path.cwd()
assert (root / 'tests/concurrency_checks.py').is_file()
company_id = env.company.id
context = {'allowed_company_ids': [company_id], 'lang': 'en_US'}
results = []


def movement(local, product, pieces, weight, delivery=False):
    warehouse = local['stock.warehouse'].search([('company_id', '=', company_id)], limit=1)
    internal = warehouse.lot_stock_id
    source = internal if delivery else local.ref('stock.stock_location_suppliers')
    dest = local.ref('stock.stock_location_customers') if delivery else internal
    picking = local['stock.picking'].create({'company_id': company_id,
        'picking_type_id': (warehouse.out_type_id if delivery else warehouse.in_type_id).id,
        'location_id': source.id, 'location_dest_id': dest.id})
    move = local['stock.move'].create({'product_id': product.id, 'product_uom_qty': pieces,
        'uom_id': local.ref('uom.product_uom_unit').id, 'company_id': company_id,
        'location_id': source.id, 'location_dest_id': dest.id, 'picking_id': picking.id})
    move._action_confirm(merge=False)
    move.quantity = pieces
    move.picked = True
    if len(move.move_line_ids) > 1:
        move.move_line_ids.unlink()
        local['stock.move.line'].create({'move_id': move.id, 'picking_id': picking.id,
            'product_id': product.id, 'uom_id': move.uom_id.id, 'quantity': pieces,
            'location_id': source.id, 'location_dest_id': dest.id, 'picked': True})
    assert len(move.move_line_ids) == 1
    move.move_line_ids.write({'cw_actual_weight': weight})
    return picking, internal


for case in ('P2-T28', 'P2-T29', 'P2-T30'):
    with registry.cursor() as fixture_cr:
        local = api.Environment(fixture_cr, 1, context)
        product = local['product.product'].create({'name': 'CW concurrency ' + case + ' ' + str(time.time_ns()),
                    'type': 'consu', 'is_storable': True, 'uom_id': local.ref('uom.product_uom_unit').id})
        config = local['gt.cw.config'].create({'company_id': company_id, 'product_id': product.id,
                    'nominal_weight_per_piece': 5, 'display_weight_uom_id': local.ref('uom.product_uom_kgm').id})
        local.flush_all()
        fixture_cr.execute("UPDATE gt_cw_config SET state='active' WHERE id=%s", [config.id])
        local.invalidate_all()
        if case != 'P2-T30':
            opening_receipt, location = movement(local, product, 100, 500)
            opening_receipt.button_validate()
        operations = []
        for unused in range(2):
            picking, location = movement(local, product, 60 if case == 'P2-T28' else 10,
                                          300 if case == 'P2-T28' else 50, delivery=case == 'P2-T28')
            operations.append(picking.id)
        local.flush_all()
        if case == 'P2-T28':
            # Controlled force-execution fixture with no reservations. This
            # isolates physical stock/weight overspending from reservation tests.
            fixture_cr.execute('UPDATE stock_quant SET reserved_quantity=0 WHERE product_id=%s', [product.id])
        product_id, location_id = product.id, location.id
        fixture_cr.commit()

    barrier = Barrier(2)
    engine_type = type(env['gt.cw.engine'])
    original_create = engine_type._create_ledger

    def delayed_create(self, values):
        if values['product_id'] == product_id:
            time.sleep(0.3)  # test-only overlap window, inside the held row lock
        return original_create(self, values)

    def worker(picking_id):
        retries = 0
        first = True
        for attempt in range(5):
            with registry.cursor() as worker_cr:
                local = api.Environment(worker_cr, 1, context)
                worker_cr.execute("SET LOCAL application_name='cw_phase2_concurrency'")
                worker_cr.execute('SELECT pg_backend_pid(), id FROM gt_cw_config WHERE product_id=%s', [product_id])
                pid = worker_cr.fetchone()[0]
                if first:
                    first = False
                    barrier.wait(timeout=15)
                try:
                    local['stock.picking'].browse(picking_id).button_validate()
                    worker_cr.commit()
                    return {'status': 'posted', 'pid': pid, 'retries': retries}
                except (SerializationFailure, DeadlockDetected):
                    worker_cr.rollback()
                    retries += 1
                except ValidationError as exc:
                    worker_cr.rollback()
                    return {'status': 'rejected', 'pid': pid, 'retries': retries, 'reason': str(exc)}
        raise AssertionError('Concurrency retries exhausted')

    blocked = False
    started = time.perf_counter()
    with patch.object(engine_type, '_create_ledger', delayed_create), ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker, picking_id) for picking_id in operations]
        while not all(f.done() for f in futures):
            with registry.cursor() as observer:
                observer.execute("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND application_name='cw_phase2_concurrency' AND cardinality(pg_blocking_pids(pid)) > 0")
                blocked |= observer.fetchone()[0] > 0
            assert time.perf_counter()-started < 40, 'Concurrent workers timed out'
            time.sleep(.02)
        outcomes = [f.result() for f in futures]
    with registry.cursor() as verify_cr:
        local = api.Environment(verify_cr, 1, context)
        balances = local['gt.cw.balance'].search([('product_id', '=', product_id), ('company_id', '=', company_id)])
        pieces = sum(local['stock.quant'].search([('product_id', '=', product_id),
                    ('location_id', '=', location_id), ('owner_id', '=', False)]).mapped('quantity'))
        ledger_count = local['gt.cw.ledger'].search_count([('product_id', '=', product_id)])
        assert len(balances) == 1, 'Duplicate or missing canonical balance'
        expected_pieces, expected_weight = {'P2-T28': (40, 200), 'P2-T29': (120, 600), 'P2-T30': (20, 100)}[case]
        assert pieces == expected_pieces and balances.weight_kg == expected_weight
        assert sum(x['status'] == 'posted' for x in outcomes) == (1 if case == 'P2-T28' else 2)
        assert ledger_count == (2 if case in ('P2-T28', 'P2-T30') else 3)
        assert sum(x['retries'] for x in outcomes) >= 1, 'Actual snapshot retry was not exercised'
        assert blocked, 'No genuine database lock wait observed'
        result = dict(case=case, independent_backend_pids=[x['pid'] for x in outcomes],
                      outcomes=outcomes, lock_wait_observed=blocked, pieces=pieces,
                      weight_kg=balances.weight_kg, balance_rows=len(balances), ledger_rows=ledger_count,
                      elapsed_seconds=round(time.perf_counter()-started, 3))
        results.append(result)
        print('CONCURRENCY', json.dumps(result), flush=True)

(root / '.test/phase_02_concurrency_results.json').write_text(json.dumps(results, indent=2))
print('P2-T28 / P2-T29 / P2-T30: PASS; independent transactions, real lock waits and retries')
