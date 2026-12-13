"""The running service: one business writer per ledger, a record admin commands can find, and its activity."""
from collections import deque
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import secrets
import threading

from strathive import settings
from strathive.core.rules import LedgerError, require


def record_path():
    return settings.data_dir() / "remote" / "service.json"


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def current():
    """The live service's record, or None. A record left by a crashed process does not count."""
    try:
        record = json.loads(record_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    return record if isinstance(record.get("pid"), int) and _alive(record["pid"]) else None


def refuse_maintenance(ledger_path, action):
    """Maintenance that rewrites a ledger waits until the service using it is stopped."""
    record = current()
    if record and record["ledger"] and Path(record["ledger"]) == Path(ledger_path).resolve():
        raise LedgerError("service_running", f"StratHive MCP 服务（进程 {record['pid']}，"
                                             f"{', '.join(record['listen'])}）正在使用该账本；先停止服务再{action}。")


@contextmanager
def exclusive(path, what="StratHive MCP service is running"):
    """An exclusive lock held until the process exits, released by the kernel even after a crash. Checking the
    record's PID alone would let two starting processes both pass."""
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            other = current()
            raise LedgerError("service_running", f"another {what}"
                              + (f" (process {other['pid']})" if other else "")) from None
        yield
    finally:
        os.close(descriptor)


def ledger_lock(store):
    """One business service per ledger, whatever data directory each service runs from: the lock sits beside
    the ledger's resolved path. Admin commands keep their shared ledger lock and still run."""
    if store is None:
        return nullcontext()
    ledger = store.path.resolve()
    return exclusive(ledger.with_name(ledger.name + ".service.lock"), "StratHive MCP service is using this ledger")


@contextmanager
def running(store, listen):
    """Hold the ledger's shared lock for the service lifetime, so migration cannot start under it.

    store is None on a market-only deployment: no ledger is opened or locked."""
    require(store is None or store.path.is_file(), "initialize the ledger with db init", "not_initialized")
    path = record_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with exclusive(path.with_name("service.lock")), ledger_lock(store), \
            store.lock() if store is not None else nullcontext():
        record = {"pid": os.getpid(), "ledger": str(store.path.resolve()) if store is not None else None,
                  "listen": list(listen),
                  "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "admin_secret": secrets.token_urlsafe(32)}
        temporary = path.with_suffix(f".{os.getpid()}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(record, stream)
        os.replace(temporary, path)
        try:
            yield record
        finally:
            if (current() or {}).get("pid") == os.getpid():
                path.unlink(missing_ok=True)


class Activity:
    """Per-agent call counts and the latest errors, for the operator's status view; no arguments are kept."""
    def __init__(self, keep=20):
        self.lock = threading.Lock()
        self.agents = {}
        self.errors = deque(maxlen=keep)

    def note(self, agent, tool, outcome):
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.lock:
            entry = self.agents.setdefault(agent, {"calls": 0, "errors": 0})
            entry.update(calls=entry["calls"] + 1, last_tool=tool, last_call_at=at)
            if outcome != "ok":
                entry["errors"] += 1
                self.errors.append({"at": at, "agent": agent, "tool": tool, "code": outcome})

    def view(self):
        with self.lock:
            return {"agents": {k: dict(v) for k, v in self.agents.items()}, "recent_errors": list(self.errors)}


def parse_listen(value):
    """HOST:PORT for an IPv4 address or [IPv6]:PORT; names are refused so the bound address is explicit."""
    host, separator, port = value.rpartition(":")
    require(bool(separator) and port.isdigit() and 0 < int(port) < 65536, f"listen address needs HOST:PORT: {value}")
    host = host.strip("[]")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise LedgerError("invalid_input", f"listen on an IP address, not a name: {value}") from None
    require(not address.is_unspecified, "listen on specific addresses, not 0.0.0.0 or ::")
    return str(address), int(port)


def networks(values):
    try:
        return [ipaddress.ip_network(value, strict=False) for value in values]
    except ValueError as exc:
        raise LedgerError("invalid_input", f"invalid network: {exc}") from None
