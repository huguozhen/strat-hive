"""Only pre-period snapshots have no format tag. Unknown revisions must never use legacy disclosure rules."""

from .rules import require

PERIOD_VERSION = 2


def is_period(snapshot):
    if "format_version" not in snapshot:
        return False
    require(snapshot["format_version"] == PERIOD_VERSION, "unsupported review format", "incompatible")
    return True
