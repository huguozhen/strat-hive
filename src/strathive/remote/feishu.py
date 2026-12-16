"""Feishu transport for the instruction inbox. No account or model configuration."""
import json
from typing import Callable

import httpx

from strathive.core.rules import require
from .instruction_inbox import InstructionInbox, NotSent, Reference

OFFICIAL = "https://open.feishu.cn/open-apis/"


def api_base():
    """Drills may point at a loopback simulator; anything else must be the official endpoint."""
    import os
    from urllib.parse import urlsplit
    base = os.environ.get("STRATHIVE_FEISHU_API") or OFFICIAL
    url = urlsplit(base)
    require(base == OFFICIAL or (url.scheme == "http" and url.hostname == "127.0.0.1" and base.endswith("/")),
            "STRATHIVE_FEISHU_API must be a loopback simulator", "invalid_config")
    return base


class FeishuSender:
    """Use the host's current tenant access token, never a URL from a webhook."""
    def __init__(self, token: Callable[[], str]):
        self.token = token

    def __call__(self, chat: str, text: str | dict, token: str) -> str:
        try:
            credential = self.token()
        except (OSError, httpx.HTTPError) as exc:
            raise NotSent("token unavailable") from exc
        if not credential:
            raise NotSent("token unavailable")
        try:
            response = httpx.post(
                api_base() + "im/v1/messages",
                params={"receive_id_type": "chat_id"},
                headers={"Authorization": f"Bearer {credential}"},
                json={"receive_id": chat, "msg_type": "interactive" if isinstance(text, dict) else "text", "uuid": token,
                      "content": json.dumps(text if isinstance(text, dict) else {"text": text}, ensure_ascii=False)},
                timeout=4, follow_redirects=False, trust_env=False)
            if response.status_code in {401, 403, 429}:
                raise NotSent("Feishu rejected the request")
            response.raise_for_status()
            result = response.json()
            if result["code"] != 0:
                raise NotSent("Feishu rejected the message")
            data = result["data"]
            if data.get("chat_id", chat) != chat:
                raise OSError("unexpected recipient")
            return data["message_id"]
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise NotSent("connection failed") from exc
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise OSError("unconfirmed Feishu delivery") from exc


def resolve_reply(inbox: InstructionInbox, event: dict, *, instruction_id: int | None = None) -> Reference | None:
    """Accept only the inner event of an authenticated im.message.receive_v1 callback."""
    try:
        message = event["message"]
        sender = event["sender"]
        if message["chat_type"] != "group" or sender["sender_type"] != "user":
            return None
        parent = message["parent_id"]
        if not isinstance(parent, str):
            return None
        return inbox.resolve(chat=message["chat_id"], sender=sender["sender_id"]["open_id"],
                             parent_id=parent, instruction_id=instruction_id)
    except (KeyError, TypeError):
        return None
