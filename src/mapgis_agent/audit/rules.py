"""Bundled cartographic rules and attribute aliases."""
from functools import cache
import json
from pathlib import Path


RULES_FILE = Path(__file__).resolve().parents[1] / 'data' / 'standards' / 'cartography-rules-v1.json'
CODE_FIELDS = ('CODE', 'STRATA', 'LITH')
COLOR_FIELDS = ('COLOR_NO', 'COLOR_ID', 'COLOR')
LVS_FIELDS = frozenset((*CODE_FIELDS, *COLOR_FIELDS, 'RGB', 'COLOR_CODE'))


@cache
def _stock_rules():
    return json.loads(RULES_FILE.read_text(encoding='utf-8'))
