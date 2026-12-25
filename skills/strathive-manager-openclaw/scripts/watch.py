"""Client for strategy-owned scripts launched with manager_data --watch. Standard library only."""
import argparse
import json
import os
import re
import urllib.error
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def call(action, **fields):
    url = os.environ["STRATHIVE_WATCH_URL"]
    if not re.fullmatch(r"http://127\.0\.0\.1:\d+/watch", url):
        raise ValueError("invalid local watch endpoint")
    body = dict(fields, action=action, strategy_id=int(os.environ["STRATHIVE_STRATEGY_ID"]))
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + os.environ["STRATHIVE_WATCH_TOKEN"]})
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with client.open(request, timeout=35) as response:
            return json.load(response)["result"]
    except urllib.error.HTTPError as exc:
        try:
            code = json.load(exc).get("error")
        except ValueError:
            code = exc.code
        raise RuntimeError(f"watch request rejected: {code}") from None


def read(name, **args):
    return call("read", name=name, args=args)


def product(name, **args):
    return call("product", name=name, args=args)


def event(event_id, observed_at, expires_at, fact, *, purpose="opportunity", notify=None, wake=None):
    fields = dict(event_id=event_id, observed_at=observed_at, expires_at=expires_at, fact=fact, purpose=purpose)
    if notify is not None:
        fields["notify"] = notify
    if wake is not None:
        fields["wake"] = wake
    return call("event", **fields)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    query = actions.add_parser("status").add_mutually_exclusive_group()
    query.add_argument("--event-id")
    query.add_argument("--message-id")
    for action in ("mute", "retry"):
        sub = actions.add_parser(action)
        sub.add_argument("kind", choices=["notify", "wake"])
        if action == "mute":
            sub.add_argument("until", help="ISO 8601 timestamp with time zone, or off to resume")
        else:
            sub.add_argument("event_id")
    args = {k: v for k, v in vars(parser.parse_args()).items() if v is not None}
    if args.get("until") == "off":
        args["until"] = None
    print(json.dumps(call(**args), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
