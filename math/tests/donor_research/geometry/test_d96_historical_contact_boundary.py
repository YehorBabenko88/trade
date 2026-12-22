"""D96 compatibility witness, NOT adapter acceptance or an authority grant.

The legacy hex values are pinned from Strattester 072d2221, protein_geometry.py
blob 7cf2b4064c487f98343308d47bb7f797ea2fe29c (CPython 3.13.5).
C returns correctly rounded Euclidean distance; old binary64 intermediates
can change a contact bit in either direction at an exact threshold.
"""
import math

import pytest
from history_metric_core import checked_distance


@pytest.mark.parametrize('point,old_hex,new_hex', [
    ((0.1, 0.1, 0.1), '0x1.62b9586ad0a23p-3', '0x1.62b9586ad0a22p-3'),
    ((0.1, 0.4, 1.0), '0x1.14e805c3a692bp+0', '0x1.14e805c3a692cp+0'),
], ids=['legacy-false-canonical-true', 'legacy-true-canonical-false'])
def test_historical_contact_boundary(point, old_hex, new_hex):
    origin = (0., 0., 0.)
    historical = float.fromhex(old_hex)
    expected = float.fromhex(new_hex)
    threshold = min(historical, expected)
    canonical = checked_distance(origin, point)
    assert canonical.hex() == new_hex
    assert abs(historical - canonical) == math.ulp(canonical)
    assert (historical <= threshold) != (canonical <= threshold)
    assert checked_distance(point, origin) == canonical


def test_historical_extreme_distance_controls():
    origin = (0., 0., 0.)
    assert checked_distance(origin, (1e200, 0., 0.)) == 1e200
    assert checked_distance(origin, (1e-200, 0., 0.)) == 1e-200
    assert not checked_distance(origin, (1e-200, 0., 0.)) <= 5e-201
