"""Track tool requests inside the existing private QUEUE.md, preserving legacy notes."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from datetime import datetime, timezone


PREFIX = "    strathive-request-v1 "
NEXT = {
    "queued": {"researching", "blocked"},
    "researching": {"waiting_user", "integrating", "verifying", "blocked"},
    "waiting_user": {"researching", "integrating", "blocked"},
    "integrating": {"verifying", "waiting_user", "blocked"},
    "verifying": {"integrating", "waiting_user", "delivery", "blocked"},
    "delivery": {"done", "blocked"},
    "blocked": {"researching", "delivery"},
    "done": set(),
}


def check(ok, message):
    if not ok:
        raise ValueError(message)


def validate(text):
    check(text.strip() and len(text) <= 800 and all(c.isprintable() for c in text), "请提供简短单行摘要")
    check(not re.search(
        r"https?://|bearer\s|(?:token|password|secret|key|code|密码|密钥)\s*[:=：]|sk-[\w-]{12,}",
        text, re.I), "队列中不要保存凭证、授权地址或原始响应")


def entries(raw):
    records = {}
    for line in raw.splitlines():
        if line.startswith(PREFIX):
            event = json.loads(line[len(PREFIX):])
            records[event["id"]] = event
    return records


def approve_receipt(entry, kind, value):
    receipts = entry.setdefault("receipts", {})
    check(kind not in receipts or receipts[kind] == value, "该方已有送达记录，先核实，勿重复发送")
    receipts[kind] = value


def transition(args, old):
    if args.command == "add":
        new = dict(id=args.id, source=args.source, need=args.need, accept=args.accept)
        check(not old or all(old[k] == v for k, v in new.items()), "编号冲突，请核对原需求")
        return old or dict(new, state="queued")
    check(old, "未知需求编号")
    record = {**old, "receipts": dict(old.get("receipts", {}))}
    state = old["state"]
    if args.command == "receipt":
        check(state == "delivery", "仅交付阶段登记送达")
        check(args.party == "user" or old["source"] != "user", "用户直接提需只记 user")
        approve_receipt(record, args.party, args.message)
        return record

    target = args.state
    if args.declined:
        check(state == "waiting_user" and target == "delivery" and args.receipt
              and not args.user_receipt and not args.reason, "拒绝授权需先核对用户回执，再回告未开通")
        record.pop("reason")
        record.update(state="delivery", reply=args.receipt, note=args.note, outcome="declined")
        return record
    if old.get("outcome") == "declined":
        check(target in {"delivery", "done", "blocked"}, "用户已拒绝，请勿重新接入")
    check(target in NEXT[state], f"无法从 {state} 转为 {target}")
    check(bool(args.reason) == (target == "waiting_user"), "仅待用户协助时须指定 --reason")
    check(not args.user_receipt or target == "done", "仅结单时可同时记录用户回执")
    record.update(state=target, note=args.note)
    if target == "waiting_user":
        check(args.receipt, "先向用户送达协助请求，再记录 --receipt")
        record.update(reason=args.reason, request=args.receipt)
    elif state == "waiting_user" or old.get("reason"):
        # Blocking or unblocking an outstanding question never grants approval.
        if target != "blocked":
            check(args.receipt, "缺少用户答复依据 --receipt")
            record.update(reply=args.receipt)
            record.pop("reason")
    elif target == "done":
        if args.receipt:
            approve_receipt(record, "user" if old["source"] == "user" else "source", args.receipt)
        if args.user_receipt:
            approve_receipt(record, "user", args.user_receipt)
        parties = {"user"} if old["source"] == "user" else {"user", "source"}
        check(parties <= record["receipts"].keys(), "仍有待回告方")
    else:
        check(not args.receipt, "该阶段不接收回执")
    if target == "delivery":
        if state == "verifying":
            record["evidence"] = args.note
        check(record.get("evidence") or record.get("outcome") == "declined", "需先完成验证")
    return record


def run(path, args):
    for name, value in vars(args).items():
        if isinstance(value, str):
            validate(value)
            if name in ("receipt", "user_receipt", "message"):
                check(re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", value), "请记录消息编号或核验标识")
    if args.command != "list":
        check(re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", args.id), "请使用稳定的需求编号")
    check(not path.is_symlink(), "请直接使用工作区队列")
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        before = path.read_bytes() if path.exists() else b""
        records = entries(before.decode())
        if args.command == "list":
            return [e for e in records.values() if e["state"] != "done" or args.all]
        old = records.get(args.id)
        if args.command == "show":
            check(old, "未知需求编号")
            return old
        new = transition(args, old)
        if new == old:
            return old
        new["time"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        line = PREFIX + json.dumps(new, ensure_ascii=False) + "\n"
        if not records:
            line = "\n\n## StratHive 工具需求记录\n\n" + line
        elif not before.endswith(b"\n"):
            line = "\n" + line
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            try:
                temp.write(before + line.encode())
                temp.flush()
                os.fsync(temp.fileno())
                check((path.read_bytes() if path.exists() else b"") == before, "队列已变更，请重读")
                os.replace(temp.name, path)
            finally:
                Path(temp.name).unlink(missing_ok=True)
        return new


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list").add_argument("--all", action="store_true")
    for name in ("add", "show", "move", "receipt"):
        cmd = sub.add_parser(name)
        cmd.add_argument("id")
        if name == "add":
            for option in ("source", "need", "accept"):
                cmd.add_argument("--" + option, required=True)
        elif name == "move":
            cmd.add_argument("state", choices=NEXT)
            cmd.add_argument("--note", required=True)
            cmd.add_argument("--reason", choices=["auth", "payment", "risk", "decision"])
            cmd.add_argument("--receipt")
            cmd.add_argument("--declined", action="store_true")
            cmd.add_argument("--user-receipt")
        elif name == "receipt":
            cmd.add_argument("party", choices=["user", "source"])
            cmd.add_argument("message")
    args = parser.parse_args()
    try:
        workspace = Path(__file__).resolve().parents[3]
        if args.file is None:
            check((workspace / "data-service").is_dir() and (workspace / "AGENTS.md").is_file(),
                  "请在已安装的数据中台运行或显式指定 --file")
        print(json.dumps(run(args.file or workspace / "QUEUE.md", args), ensure_ascii=False))
    except (KeyError, OSError, ValueError) as exc:
        sys.exit(str(exc) if type(exc) is ValueError else "请检查工作区、权限和队列格式")


if __name__ == "__main__":
    main()
