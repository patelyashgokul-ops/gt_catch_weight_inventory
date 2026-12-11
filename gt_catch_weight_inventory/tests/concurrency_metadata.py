"""Independent-transaction metadata/activation races on an empty Phase 4 DB.

Run this harness first after final installation. Only fixture transactions commit.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch
from pathlib import Path
import json
import time

from odoo import api, Command
from odoo.exceptions import ValidationError, UserError, AccessError
from psycopg2.errors import SerializationFailure, DeadlockDetected

assert env.cr.dbname.startswith(('gt_cw_p4_', 'gt_cw_p6_'))
registry, company_id = env.registry, env.company.id
context = {'allowed_company_ids': [company_id], 'lang': 'en_US'}
results = []

for case in ('unit_before_first_config', 'product_before_config', 'opening_location',
             'opening_lot', 'opening_package', 'first_receipt_location'):
    with registry.cursor() as cr:
        local = api.Environment(cr, 1, context)
        if case == 'unit_before_first_config':
            assert not local['gt.cw.config'].search_count([]), 'Run metadata harness before committed stock fixtures'
        suffix = case + str(time.time_ns())
        actors = []
        for role in ('manager', 'operator'):
            actors.append(local['res.users'].with_context(no_reset_password=True).create({
                'name': role + suffix, 'login': role + suffix, 'company_id': company_id,
                'company_ids': [Command.set([company_id])], 'group_ids': [Command.set([
                    local.ref('gt_catch_weight_inventory.group_cw_' + role).id])]}))
        manager, operator = actors
        product = local['product.product'].create({'name': suffix, 'is_storable': True,
            'type': 'consu', 'uom_id': local.ref('uom.product_uom_unit').id,
            'tracking': 'lot' if case == 'opening_lot' else False})
        warehouse = local['stock.warehouse'].search([('company_id', '=', company_id)], limit=1)
        location = local['stock.location'].create({'name': suffix, 'company_id': company_id,
            'usage': 'internal', 'location_id': warehouse.view_location_id.id})
        lot = local['stock.lot'].create({'name': suffix, 'product_id': product.id,
            'company_id': company_id}) if case == 'opening_lot' else local['stock.lot']
        package = local['stock.package'].create({'name': suffix}) if case == 'opening_package' else local['stock.package']
        parent = local['stock.package'].create({'name': 'Outer ' + suffix}) if package else local['stock.package']
        config, opening = local['gt.cw.config'], local['gt.cw.opening']
        if case.startswith('opening_') or case == 'first_receipt_location':
            if case != 'first_receipt_location':
                local['stock.quant'].create({'product_id': product.id, 'location_id': location.id,
                    'lot_id': lot.id, 'package_id': package.id, 'quantity': 10})
            config = local['gt.cw.config'].with_user(manager).create({'company_id': company_id,
                'product_id': product.id, 'nominal_weight_per_piece': 10})
            config.action_request_pending()
            opening = local['gt.cw.opening'].with_user(operator).create({'company_id': company_id,
                'config_id': config.id, 'assigned_user_id': manager.id,
                'reason': 'Independent opening measurement for metadata concurrency'})
            opening.action_prepare()
            if opening.line_ids:
                opening.line_ids.write({'measured_actual_weight': 100})
            opening.action_submit()
            opening.with_user(manager).action_approve()
            if case == 'first_receipt_location':
                opening.with_user(manager).action_post()
        identifiers = dict(product=product.id, location=location.id, lot=lot.id, package=package.id,
            parent=parent.id, manager=manager.id, operator=operator.id, opening=opening.id,
            unit=local.ref('uom.product_uom_unit').id, warehouse=warehouse.id)
        watch = ('uom_uom', identifiers['unit']) if case == 'unit_before_first_config' else (
            ('product_template', product.product_tmpl_id.id) if case == 'product_before_config' else
            ('stock_lot', lot.id) if case == 'opening_lot' else
            ('stock_package', package.id) if case == 'opening_package' else ('stock_location', location.id))
        local.flush_all()
        cr.commit()
    barrier, release = Barrier(2), Event()
    fence = type(env['gt.cw.metadata'])
    original_acquire = fence._acquire

    def held_metadata(self, *records):
        result = original_acquire(self, *records)
        if any(record._table == watch[0] and watch[1] in record.ids for record in records):
            assert release.wait(45), 'Metadata fence observer timed out'
        return result

    def worker(kind):
        retries = 0
        for attempt in range(6):
            with registry.cursor() as cr:
                local = api.Environment(cr, 1, context)
                cr.execute("SET LOCAL application_name='cw_phase4_metadata'")
                cr.execute('SELECT pg_backend_pid(),id FROM product_product WHERE id=%s', [identifiers['product']])
                pid = cr.fetchone()[0]
                if attempt == 0:
                    barrier.wait(25)
                try:
                    product = local['product.product'].browse(identifiers['product'])
                    if kind == 'mutate':
                        if case == 'unit_before_first_config':
                            local['uom.uom'].browse(identifiers['unit']).write({'factor': 2})
                        elif case == 'product_before_config':
                            product.write({'is_storable': False})
                        elif case == 'opening_lot':
                            local['stock.lot'].browse(identifiers['lot']).write({'name': 'Changed ' + suffix})
                        elif case == 'opening_package':
                            local['stock.package'].browse(identifiers['package']).write({'parent_package_id': identifiers['parent']})
                        else:
                            local['stock.location'].browse(identifiers['location']).write({'usage': 'customer'})
                    elif case in ('unit_before_first_config', 'product_before_config'):
                        cfg = local['gt.cw.config'].with_user(identifiers['manager']).create({
                            'company_id': company_id, 'product_id': product.id, 'nominal_weight_per_piece': 10})
                        cfg.action_request_pending()
                        request = local['gt.cw.opening'].with_user(identifiers['operator']).create({
                            'company_id': company_id, 'config_id': cfg.id, 'assigned_user_id': identifiers['manager'],
                            'reason': 'Independent authorized zero opening during metadata change'})
                        request.action_prepare()
                        request.action_submit()
                        request.with_user(identifiers['manager']).action_approve()
                        request.with_user(identifiers['manager']).action_post()
                    elif case == 'first_receipt_location':
                        # Created inside this transaction: the concurrent metadata
                        # snapshot cannot rely on discovering this operation first.
                        warehouse = local['stock.warehouse'].browse(identifiers['warehouse'])
                        supplier = local.ref('stock.stock_location_suppliers')
                        picking = local['stock.picking'].create({'company_id': company_id,
                            'picking_type_id': warehouse.in_type_id.id, 'location_id': supplier.id,
                            'location_dest_id': identifiers['location']})
                        move = local['stock.move'].create({'company_id': company_id, 'product_id': product.id,
                            'picking_id': picking.id, 'uom_id': product.uom_id.id, 'product_uom_qty': 10,
                            'location_id': supplier.id, 'location_dest_id': identifiers['location']})
                        move._action_confirm()
                        move.quantity = 10
                        move.picked = True
                        move.move_line_ids.with_user(identifiers['operator']).write({'cw_actual_weight': 100})
                        move._action_done()
                    else:
                        local['gt.cw.opening'].browse(identifiers['opening']).with_user(identifiers['manager']).action_post()
                    cr.commit()
                    return {'status': 'committed', 'pid': pid, 'retries': retries, 'worker': kind}
                except (SerializationFailure, DeadlockDetected):
                    cr.rollback()
                    retries += 1
                except (ValidationError, AccessError, UserError) as exc:
                    cr.rollback()
                    return {'status': 'rejected', 'pid': pid, 'retries': retries, 'worker': kind, 'reason': str(exc)}
        raise AssertionError('Metadata full-transaction retry budget exhausted')

    observed, started = False, time.perf_counter()
    with patch.object(fence, '_acquire', held_metadata), ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker, kind) for kind in ('mutate', 'activate')]
        while not all(f.done() for f in futures):
            with registry.cursor() as observer:
                observer.execute("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND application_name='cw_phase4_metadata' AND cardinality(pg_blocking_pids(pid)) > 0")
                observed |= observer.fetchone()[0] > 0
            if observed:
                release.set()
            assert time.perf_counter() - started < 60, case
            time.sleep(.02)
        outcomes = [f.result() for f in futures]
    with registry.cursor() as cr:
        local = api.Environment(cr, 1, context)
        cfg = local['gt.cw.config'].search([('product_id', '=', identifiers['product'])])
        balances = local['gt.cw.balance'].search([('product_id', '=', identifiers['product'])])
        pieces = sum(local['stock.quant'].search([('product_id', '=', identifiers['product']),
            ('location_id.usage', '=', 'internal')]).mapped('quantity'))
        weight = sum(balances.mapped('weight_kg'))
        assert observed, (case, outcomes)
        # A business guard can reject the lock holder and roll its MVCC write
        # back. The waiter then needs no retry because no committed version
        # changed. Competing committed writes still force full-tx retries.
        if not any(o['retries'] for o in outcomes):
            assert any(o['status'] == 'rejected' for o in outcomes), (case, outcomes)
        assert any(o['status'] == 'committed' for o in outcomes), (case, outcomes)
        if cfg.state == 'active':
            cfg._validate_configuration()
            local['gt.cw.inventory']._discover(cfg)
            history = local['gt.cw.inventory']._history(cfg)
            assert pieces == sum(p for p, w in history.values())
            assert abs(weight - float(sum(w for p, w in history.values()))) < 1e-9
        else:
            assert not balances
        if case == 'unit_before_first_config' and local.ref('uom.product_uom_unit').factor != 1:
            assert not cfg, 'Invalid piece unit must never become operational'
            local.ref('uom.product_uom_unit').write({'factor': 1})
            cr.commit()
        result = {'case': case, 'outcomes': outcomes, 'lock_wait_observed': observed,
            'configuration_state': cfg.state, 'pieces': pieces, 'weight_kg': weight,
            'elapsed_seconds': round(time.perf_counter() - started, 3), 'public_production_path_verified': True}
        results.append(result)
        destination = '.test/release/metadata_concurrency_results.json' if env.cr.dbname.startswith('gt_cw_p6_') else '.test/phase_04_metadata_concurrency_results.json'
        (Path.cwd() / destination).write_text(json.dumps(results, indent=2))
        print('P4 METADATA CONCURRENCY', json.dumps(result), flush=True)
