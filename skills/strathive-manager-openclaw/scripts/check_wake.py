"""Check one OpenClaw CLI result and its fresh manager-written receipt, offline."""
import json
import sys
from pathlib import Path


def read_object(path):
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError
    return value


def check(log, receipt):
    try:
        run = read_object(log)
        meta = run["result"]["meta"]
        completion = meta["completion"]
        if (run["status"] != "ok" or completion["stopReason"] != "completed"
                or completion["refusal"] is not False):
            return "INCOMPLETE runner"
        tools = meta["toolSummary"]["tools"]
        if not isinstance(tools, list) or not {"strathive_call", "mcp__openclaw__strathive_call"}.intersection(tools):
            return "INCOMPLETE no_business_call"
    except (OSError, ValueError, KeyError, TypeError):
        return "INCOMPLETE invalid_log"

    try:
        data = read_object(receipt)
    except (OSError, ValueError):
        return "INCOMPLETE missing_or_invalid_receipt"
    if data.get("attempt") != receipt.name:
        return "INCOMPLETE wrong_attempt"
    if set(data) == {"attempt", "activity_id"}:
        activity = data["activity_id"]
        if type(activity) is int and activity > 0:
            return f"OK activity_id={activity}"
    if set(data) == {"attempt", "skip"} and data["skip"] in ("market_closed", "paused", "ended"):
        return f"SKIP {data['skip']}"
    return "INCOMPLETE invalid_receipt"


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: check_wake.py OPENCLAW_JSON RECEIPT")
    result = check(Path(sys.argv[1]), Path(sys.argv[2]))
    print(result)
    sys.exit(1 if result.startswith("INCOMPLETE") else 0)
