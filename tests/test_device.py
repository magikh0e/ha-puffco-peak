import math
import struct

import pytest

from puffco_peak.device import decode

FLOAT = {"type": "float32"}


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_a_non_finite_float_decodes_as_no_value(value):
    assert decode(FLOAT, struct.pack("<f", value)) is None


def test_a_finite_float_decodes_as_itself():
    assert decode(FLOAT, struct.pack("<f", 212.5)) == 212.5
