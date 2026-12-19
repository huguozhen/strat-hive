"""Background history exports on the service, downloadable over HTTP by the agent that asked for them.

The agent never sees a service path: it polls the status and downloads /exports/<id> with its own token."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import secrets
import threading

from strathive.core.rules import LedgerError, require

KEEP = timedelta(hours=24)


class Exports:
    def __init__(self, directory, *, per_agent=2, max_bytes=2 * 1024**3, clock=None):
        self.directory = directory
        self.per_agent = per_agent
        self.max_bytes = max_bytes
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.lock = threading.Lock()
        self.running = {}

    def _meta(self, export_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", export_id or ""):
            return None  # export IDs never contain '.', so a manifest or path can't be read as a record
        try:
            return json.loads((self.directory / f"{export_id}.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return None

    def _write_meta(self, meta):
        path = self.directory / f"{meta['export_id']}.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(meta), encoding="utf-8")
        temporary.replace(path)

    def _sweep(self):
        """Drop exports past their expiry; runs before each new export."""
        now = self.clock()
        for meta_file in self.directory.glob("*.json"):
            # Task records are <id>.json; the history component's <id>.<format>.manifest.json sits beside them.
            if "." in meta_file.stem:
                continue
            meta = self._meta(meta_file.stem)
            if (isinstance(meta, dict) and meta.get("export_id") == meta_file.stem and meta.get("state") != "running"
                    and datetime.fromisoformat(meta["expires_at"]) <= now):
                for path in self.directory.glob(f"{meta_file.stem}.*"):
                    path.unlink(missing_ok=True)

    def start(self, owner, query, produce):
        """produce(path) writes the export and returns the history result (row count, snapshot, coverage)."""
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.lock:
            self._sweep()
            mine = [m for m in self.running.values() if m["owner"] == owner]
            require(len(mine) < self.per_agent, f"at most {self.per_agent} exports may run at once per agent",
                    "quota_exceeded")
            export_id = secrets.token_urlsafe(12)
            now = self.clock()
            meta = {"export_id": export_id, "owner": owner, "state": "running", "query": query,
                    "format": query["format"], "created_at": now.isoformat(), "expires_at": (now + KEEP).isoformat()}
            self.running[export_id] = meta
            self._write_meta(meta)
        # Keep the admission receipt stable even when the worker finishes before start() returns.
        threading.Thread(target=self._run, args=(meta.copy(), produce), name=f"export-{export_id}", daemon=True).start()
        return self.view(meta)

    def _run(self, meta, produce):
        path = self.directory / f"{meta['export_id']}.{meta['format']}"
        try:
            result = produce(path)
            size = path.stat().st_size
            require(size <= self.max_bytes, "export exceeds the service's size limit; narrow the query",
                    "export_too_large")
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1 << 20), b""):
                    digest.update(block)
            meta.update(state="done", row_count=result["row_count"], snapshot=result["snapshot"],
                        complete=result["complete"], coverage=result["coverage"], bytes=size,
                        sha256=digest.hexdigest())
        except LedgerError as exc:
            meta.update(state="failed", error={"code": exc.code, "message": str(exc)})
        except Exception as exc:  # the export fails alone; the service keeps running
            meta.update(state="failed", error={"code": "export_failed", "message": type(exc).__name__})
        if meta["state"] == "failed":
            for leftover in (path, path.with_name(path.name + ".manifest.json")):
                leftover.unlink(missing_ok=True)
        with self.lock:
            self._write_meta(meta)
            self.running.pop(meta["export_id"], None)

    def find(self, owner, export_id):
        """The export's record; another agent's export is indistinguishable from a missing one."""
        meta = (self.running.get(export_id) or self._meta(export_id)) if isinstance(export_id, str) else None
        require(isinstance(meta, dict) and meta.get("owner") == owner and
                datetime.fromisoformat(meta["expires_at"]) > self.clock(), "unknown export", "not_found")
        return meta

    def view(self, meta):
        shown = {k: v for k, v in meta.items() if k != "owner"}
        if meta["state"] == "done":
            shown["download_path"] = f"/exports/{meta['export_id']}"
        return shown

    def file(self, owner, export_id):
        meta = self.find(owner, export_id)
        require(meta["state"] == "done", "export is not finished", "not_ready")
        return self.directory / f"{export_id}.{meta['format']}", meta
