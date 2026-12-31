"""Standard numeric fields whose values come from the current map geometry."""

AREA_FIELDS = frozenset(('AREA', 'MPAREA', 'SHAPE_AREA', '面积'))
LENGTH_FIELDS = frozenset(('PERIMETER', 'MPPERIMETER', 'SHAPE_LEN', 'LENGTH', 'MPLENGTH', '周长', '长度'))
