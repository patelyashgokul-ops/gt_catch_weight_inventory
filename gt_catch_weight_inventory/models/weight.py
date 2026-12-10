"""Central conversion boundary: exact international pound; no nominal fallback."""
from decimal import Decimal, DecimalException, InvalidOperation, ROUND_HALF_UP
from math import isfinite

from odoo import _, models
from odoo.exceptions import ValidationError


KG_QUANTUM = Decimal('0.000000001')
MAX_WEIGHT_KG = Decimal('1000000000000')


def number(value, *, zero=False):
    if value is None or isinstance(value, bool):
        raise ValidationError(_("A measured numeric weight is required."))
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError(_("Weight must be a finite number.")) from None
    if not result.is_finite() or result < 0 or (not zero and result == 0):
        raise ValidationError(_("Weight must be finite and positive (zero is allowed only for balances)."))
    return result


class WeightService(models.AbstractModel):
    _name = 'gt.cw.weight'
    _description = 'Catch-Weight Conversion Service'

    def _unit_factor(self, uom):
        uom.ensure_one()
        if uom == self.env.ref('uom.product_uom_kgm'):
            return Decimal('1')
        if uom == self.env.ref('uom.product_uom_lb'):
            return Decimal('0.45359237')
        raise ValidationError(_("Catch weight supports kilograms and pounds only."))

    def _to_kg(self, value, uom, *, zero=False):
        # Canonical boundary: 9 decimal KG places, once on measurement entry.
        try:
            result = number(value, zero=zero) * self._unit_factor(uom)
            result = result.quantize(KG_QUANTUM, rounding=ROUND_HALF_UP)
        except DecimalException:
            raise ValidationError(_("Weight exceeds supported precision.")) from None
        if result > MAX_WEIGHT_KG or (not zero and result == 0):
            raise ValidationError(_("Weight is outside the supported measurement range."))
        return float(result)

    def _from_kg(self, value, uom, rounding=None):
        canonical = number(value, zero=True)
        if canonical > MAX_WEIGHT_KG:
            raise ValidationError(_("Weight is outside the supported measurement range."))
        try:
            result = canonical / self._unit_factor(uom)
            if rounding is not None:
                step = number(rounding)
                if step < KG_QUANTUM:
                    raise ValidationError(_("Display rounding cannot be finer than nine decimal places."))
                result = (result / step).quantize(Decimal('1'), rounding=ROUND_HALF_UP) * step
            output = float(result)
        except (DecimalException, OverflowError):
            raise ValidationError(_("Weight exceeds supported precision.")) from None
        if not isfinite(output):
            raise ValidationError(_("Converted weight must remain finite."))
        return output

    def _check_pieces(self, quantity):
        pieces = number(quantity, zero=True)
        if pieces != pieces.to_integral_value():
            raise ValidationError(_("Catch-weight quantities must be whole pieces."))
        return int(pieces)

    def _measurement(self, quantity, value, uom):
        pieces = self._check_pieces(quantity)
        return self._to_kg(value, uom, zero=not pieces)

    def _within_tolerance(self, actual_kg, pieces, minimum_kg, maximum_kg):
        pieces = self._check_pieces(pieces)
        if not pieces:
            raise ValidationError(_("Tolerance comparison requires positive piece quantity."))
        actual = number(actual_kg)
        lower, upper = number(minimum_kg), number(maximum_kg)
        if lower > upper:
            raise ValidationError(_("Minimum weight cannot exceed maximum weight."))
        try:
            return ((lower * pieces).quantize(KG_QUANTUM, rounding=ROUND_HALF_UP)
                    <= actual.quantize(KG_QUANTUM, rounding=ROUND_HALF_UP)
                    <= (upper * pieces).quantize(KG_QUANTUM, rounding=ROUND_HALF_UP))
        except DecimalException:
            raise ValidationError(_("Tolerance calculation exceeds supported precision.")) from None
