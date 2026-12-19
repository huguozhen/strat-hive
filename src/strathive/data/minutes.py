"""Shared Shanghai-time minute grid, including the two extra Galaxy fund prints."""
from datetime import datetime, timedelta
from decimal import Decimal

from strathive.data.indices import is_index

WIDTHS = ('1m', '5m', '15m', '30m', '60m')
BOUNDARIES = ('11:30', '15:00')


def unit(security):
    if is_index(security):
        return 'source_native'
    return 'units' if security.startswith(('SH.5', 'SZ.15')) else 'shares'


def combine(row, extra):
    """Attach to the preceding minute exactly once, always starting from the raw observations."""
    if not extra or extra['source'] != 'galaxy' or row['source'] != extra['source']:
        return row
    if (unit(row['symbol']) != 'units' or row['symbol'] != extra['symbol']
            or row['interval_end'][11:16] not in BOUNDARIES or row['interval_end'] != extra['interval_start']):
        return row
    active = [r for r in (row, extra) if r['volume']] or [row]
    stamp = max((row['received_at'], extra['received_at']), key=datetime.fromisoformat)
    return dict(row, open=active[0]['open'], close=extra['close'],
                high=str(max([Decimal(r['high']) for r in active] + [Decimal(extra['close'])])),
                low=str(min([Decimal(r['low']) for r in active] + [Decimal(extra['close'])])),
                volume=row['volume'] + extra['volume'],
                amount=str(Decimal(row['amount']) + Decimal(extra['amount'])),
                received_at=stamp, revision=max(row.get('revision', 0), extra.get('revision', 0)),
                boundary=extra['interval_start'])


def regular(closed):
    extras = {r['interval_start']: r for r in closed.values() if not r['in_session']}
    return {end: combine(r, extras.get(end)) for end, r in closed.items() if r['in_session']}


def missing_intervals(ends):
    ranges = []
    for end in sorted(ends):
        begin = (datetime.fromisoformat(end) - timedelta(minutes=1)).isoformat()
        if ranges and ranges[-1]['end'] == begin:
            ranges[-1]['end'] = end
        else:
            ranges.append(dict(start=begin, end=end))
    return ranges
