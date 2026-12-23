"""Store floats as the shortest decimal that reads back as the same float.

asyncpg encodes a Python float into numeric as its exact binary expansion, so
1.473 became 1.4730000000000000870414851306122727692127227783203125: 55 digits,
about twice the row and index size and over twice the insert time. repr() gives
the shortest string that round-trips to the identical float (at most 17
significant digits), so nothing the float held is lost.
"""
from decimal import Decimal


def exact(value):
    return Decimal(repr(value)) if type(value) is float else value


def exact_row(values):
    return tuple(exact(v) for v in values)
