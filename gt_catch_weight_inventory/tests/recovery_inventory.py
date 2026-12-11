"""Read-only ORM integrity verification on a restored isolated backup."""
from pathlib import Path
import json
from decimal import Decimal

assert env.cr.dbname.startswith('gt_cw_p4_recovery_')
configs = env['gt.cw.config'].search([('state', '=', 'active')])
assert configs, 'Restore verification requires actual activated stock history'
verified = []
for config in configs:
    local = env['gt.cw.inventory'].with_company(config.company_id)
    stock = local._discover(config)
    history = local._history(config)
    balances = env['gt.cw.balance'].search([('company_id', '=', config.company_id.id),
        ('product_id', '=', config.product_id.id)])
    by_key = {(b.location_id.id, b.lot_id.id or False, b.package_id.id or False): Decimal(str(b.weight_kg)) for b in balances}
    for key in set(stock) | set(history) | set(by_key):
        pieces, weight = history.get(key, (0, Decimal(0)))
        assert pieces == stock.get(key, 0), (config.id, key, 'piece history')
        assert abs(weight - by_key.get(key, Decimal(0))) <= Decimal('0.000000001'), (config.id, key, 'weight history')
    verified.append(config.id)
files = Path(env['ir.attachment']._filestore())
stored = env['ir.attachment'].search([('store_fname', '!=', False)])
missing = [a.id for a in stored if not (files / a.store_fname).is_file()]
assert not missing, ('Missing restored attachment files', missing)
path = Path.cwd() / '.test/phase_04_recovery_results.json'
result = json.loads(path.read_text())
result.update(orm_integrity_verified=True, verified_active_configurations=verified,
              restored_attachment_files_checked=len(stored), missing_attachment_files=missing)
path.write_text(json.dumps(result, indent=2))
print('P4 RECOVERY ORM VERIFIED', len(verified), 'configurations;', len(stored), 'attachment files')
