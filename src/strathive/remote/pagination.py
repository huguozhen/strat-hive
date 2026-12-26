"""Version- and principal-bound pagination for immutable read models."""
import hashlib
import hmac

from strathive.core.rules import require
from strathive.core.strategies import method_digest


def page(owner, rows, scope, versions, limit, cursor):
    require(1 <= limit <= 100, "limit must be between 1 and 100")
    subject = owner.principal
    material = method_digest([subject.name, sorted(subject.grants), scope, versions, limit])

    def token(offset):
        tag = hmac.digest(owner.preview_key, f"{material}/{offset}".encode(), hashlib.sha256)
        return f"{offset}.{tag.hex()}"

    skip = 0
    if cursor is not None:
        value = cursor.partition(".")[0]
        require(0 < len(value) <= 10 and value.isascii() and value.isdigit() and cursor.isascii()
                and hmac.compare_digest(cursor, token(int(value))), "archive or scope changed", "revision_conflict")
        skip = int(value)
    return dict(items=rows[skip:skip+limit], total=len(rows),
                next_cursor=token(skip+limit) if skip+limit < len(rows) else None)
