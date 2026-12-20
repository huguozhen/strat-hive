"""Negative checks for replay of a frozen daily review."""
import importlib.util
import json
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location('settle_daily', Path(__file__).parents[1] / 'scripts/history/settle_daily.py')
settle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(settle)


def test_silent_date_requires_two_sided_unadjusted_trades(tmp_path):
    (tmp_path / 'em').mkdir()
    path = tmp_path / 'em/SZ.159653-window.json'
    q = dict(beg='20240701', end='20240719', klt='101', fqt='0', secid='0.159653')
    data = dict(code='159653', market=0, klines=[])

    def read():
        path.write_text(json.dumps(dict(params=q, data=data)))
        return settle.eastmoney(tmp_path, 'SZ.159653', '2024-07-10')

    assert read() == ([], None)
    data['klines'].append('2024-07-09,1,1,1,1,2,200')
    assert read() == ([], None)
    data['klines'].append('2024-07-11,1,1,1,1,2,200')
    assert read()[0] and read()[1] is None
    data['klines'].append('2024-07-10,1,1,1,1,2,200')
    assert read()[1]
    q['fqt'] = '1'
    with pytest.raises(ValueError):
        read()
    q['fqt'] = '0'
    data['market'] = 1
    with pytest.raises(ValueError):
        read()
