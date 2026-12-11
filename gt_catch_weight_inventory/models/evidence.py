"""Company-private, sealed evidence for controlled inventory requests."""
from odoo import _, api, models
from odoo.exceptions import AccessError

from .inventory_control import atomic

REQUESTS = {'gt.cw.opening', 'gt.cw.adjustment', 'gt.cw.exception', 'gt.cw.reconciliation'}


class InventoryEvidence(models.Model):
    _inherit = 'ir.attachment'

    def _cw_parents(self):
        identifiers = [identifier for identifier in self.ids if isinstance(identifier, int)]
        if not identifiers:
            return []
        self.env.cr.execute('SELECT res_model,res_id FROM ir_attachment WHERE id IN %s', [tuple(identifiers)])
        return [(model, identifier) for model, identifier in self.env.cr.fetchall()
                if model in REQUESTS and identifier]

    def _cw_parent(self, model, identifier, operation='read', editable=False):
        records = self.env[model] if self.env.uid == 1 else self.env[model].sudo(False)
        parent = records.browse(identifier).exists()
        if not parent:
            raise AccessError(_('Inventory evidence requires an existing controlled record.'))
        parent.check_access(operation)
        if parent.company_id not in parent.env.companies:
            raise AccessError(_('Inventory evidence belongs to an unauthorized company.'))
        if editable and ((model == 'gt.cw.reconciliation' and parent.checked_at)
                or (model != 'gt.cw.reconciliation' and parent.state not in parent._editable_states())):
            raise AccessError(_('Submitted inventory evidence is sealed. Prepare a fresh request to change evidence.'))
        return parent

    def check_access(self, operation):
        result = super().check_access(operation)
        for model, identifier in self._cw_parents():
            self._cw_parent(model, identifier, 'read' if operation == 'read' else 'write')
        return result

    @api.model_create_multi
    @atomic
    def create(self, vals_list):
        values = [dict(v) for v in vals_list]
        for value in values:
            model = value.get('res_model', self.env.context.get('default_res_model'))
            identifier = value.get('res_id', self.env.context.get('default_res_id'))
            if model in REQUESTS and identifier:
                parent = self._cw_parent(model, identifier, 'write', editable=True)
                if value.get('public') or value.get('access_token'):
                    raise AccessError(_('Controlled inventory evidence cannot be publicly shared.'))
                if value.get('type') == 'url' or value.get('url'):
                    raise AccessError(_('Attach the actual evidence file; a mutable external URL cannot be sealed as inventory evidence.'))
                value.update(res_model=model, res_id=identifier, company_id=parent.company_id.id,
                             public=False, access_token=False, res_field=False, type='binary', url=False)
        return super().create(values)

    @atomic
    def write(self, vals):
        parents = self._cw_parents()
        for model, identifier in parents:
            parent = self._cw_parent(model, identifier, 'write', editable=True)
            if vals.get('public') or vals.get('access_token'):
                raise AccessError(_('Controlled inventory evidence cannot be publicly shared.'))
            if (('res_model' in vals and vals['res_model'] != model)
                    or ('res_id' in vals and vals['res_id'] != identifier)
                    or ('company_id' in vals and vals['company_id'] != parent.company_id.id)):
                raise AccessError(_('Inventory evidence cannot be rebound to a different record or company.'))
        for attachment in self:
            model = vals.get('res_model', attachment.res_model)
            identifier = vals.get('res_id', attachment.res_id)
            if model in REQUESTS and identifier:
                parent = self._cw_parent(model, identifier, 'write', editable=True)
                if vals.get('type', attachment.type) == 'url' or vals.get('url', attachment.url):
                    raise AccessError(_('Inventory evidence must contain the actual file, not an external URL.'))
                vals = dict(vals, public=False, access_token=False, res_field=False, company_id=parent.company_id.id)
        return super().write(vals)

    def unlink(self):
        for model, identifier in self._cw_parents():
            self._cw_parent(model, identifier, 'write', editable=True)
        return super().unlink()

    def generate_access_token(self):
        if self._cw_parents():
            raise AccessError(_('Controlled inventory evidence cannot have a public access token.'))
        return super().generate_access_token()

    def _can_return_content(self, field_name=None, access_token=None):
        for model, identifier in self._cw_parents():
            self._cw_parent(model, identifier, 'read')
        return super()._can_return_content(field_name=field_name, access_token=access_token)
