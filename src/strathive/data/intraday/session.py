"""Shanghai/Shenzhen session clock: phases, closed minutes and the last moment trading happened."""
from datetime import date, datetime, time, timedelta

from strathive.core.rules import SHANGHAI
from strathive.data.history.bars import minute_ends

TRADING = {"opening_auction", "continuous", "closing_auction"}


def local(now):
    return now.astimezone(SHANGHAI)


def at(session, hour, minute):
    return datetime.combine(date.fromisoformat(session), time(hour, minute), SHANGHAI)


def phase(now, trading_day):
    if not trading_day:
        return "closed"
    moment = local(now).time()
    for limit, name in ((time(9, 15), "pre_open"), (time(9, 25), "opening_auction"), (time(9, 30), "pre_open"),
                        (time(11, 30), "continuous"), (time(13), "lunch_break"), (time(14, 57), "continuous"),
                        (time(15), "closing_auction")):
        if moment < limit:
            return name
    return "closed"


def last_trading_moment(now, sessions):
    """When prices last could have changed; frames observed after it remain the current state."""
    today = local(now).date().isoformat()
    current = phase(now, today in sessions)
    if current in TRADING:
        return now
    if current == "lunch_break":
        return at(today, 11, 30)
    previous = [s for s in sessions if s < today or (s == today and local(now).time() >= time(15))]
    return at(previous[-1], 15, 0) if previous else None


def closed_minutes(session, now):
    """1m interval ends of the session that have already passed."""
    return [end for end in minute_ends(session) if datetime.fromisoformat(end) <= now]


def five_minute_ends(session):
    ends = list(minute_ends(session))
    return [ends[i] for i in range(4, len(ends), 5)]


def minute_start(end):
    return (datetime.fromisoformat(end) - timedelta(minutes=1)).isoformat()
