"""Bounded in-process cache of latest frames and session minutes, shared by queries and watches."""
from collections import OrderedDict
from datetime import datetime
import threading


def same_observation(old, new):
    ignored = ("seq", "received_at")
    return ({k: v for k, v in old.items() if k not in ignored} == {k: v for k, v in new.items() if k not in ignored})


class IntradayCache:
    def __init__(self, max_symbols=3000, sessions_kept=3):
        self.lock = threading.Lock()
        self.frames = {}    # symbol -> {source: frame}
        self.minutes = {}   # (symbol, session) -> {interval_end: bar}
        self.recent = OrderedDict()
        self.pinned = frozenset()
        self.max_symbols = max_symbols
        self.sessions_kept = sessions_kept
        # Service-wide frame counter: each frame that changes what a reader would see gets the next number.
        self.seq = 0

    def _touch(self, symbol):
        self.recent[symbol] = None
        self.recent.move_to_end(symbol)
        while len(self.recent) > self.max_symbols:
            # Queried-only symbols go first; watched ones stay while their watch lives.
            victim = next((s for s in self.recent if s not in self.pinned), None)
            if victim is None:
                break
            del self.recent[victim]
            self.frames.pop(victim, None)
            for key in [k for k in self.minutes if k[0] == victim]:
                del self.minutes[key]

    def pin(self, symbols):
        with self.lock:
            self.pinned = frozenset(symbols)

    def put_frame(self, frame):
        """An older frame (e.g. a slow cold read) never replaces a newer pushed one."""
        with self.lock:
            sources = self.frames.setdefault(frame["symbol"], {})
            previous = sources.get(frame["source"])
            if previous and datetime.fromisoformat(previous["as_of"]) > datetime.fromisoformat(frame["as_of"]):
                return False
            if previous and same_observation(previous, frame):
                return False  # a re-read of the frame already held is not a change
            self.seq += 1
            sources[frame["source"]] = {**frame, "seq": self.seq}
            self._touch(frame["symbol"])
            return True

    def frames_for(self, symbol):
        with self.lock:
            return list(self.frames.get(symbol, {}).values())

    def put_bars(self, rows):
        stored = 0
        with self.lock:
            for row in rows:
                minutes = self.minutes.setdefault((row["symbol"], row["session_date"]), {})
                previous = minutes.get(row["interval_end"])
                # One bar keeps one source; the same source may revise it.
                if previous and (previous["source"] != row["source"] or previous["received_at"] > row["received_at"]):
                    continue
                minutes[row["interval_end"]] = row
                self._touch(row["symbol"])
                stored += 1
            sessions = sorted({session for _, session in self.minutes}, reverse=True)[:self.sessions_kept]
            for key in [k for k in self.minutes if k[1] not in sessions]:
                del self.minutes[key]
        return stored

    def bars_for(self, symbol, session):
        with self.lock:
            return dict(self.minutes.get((symbol, session), {}))

    def closed_bars(self, symbol, session):
        """Bars known final: received at or after their interval ended. A push taken mid-minute is provisional."""
        return {end: row for end, row in self.bars_for(symbol, session).items()
                if datetime.fromisoformat(row["received_at"]) >= datetime.fromisoformat(end)}

    def size(self):
        with self.lock:
            return {"symbols": len(self.recent), "frames": sum(len(v) for v in self.frames.values()),
                    "minute_bars": sum(len(v) for v in self.minutes.values())}
