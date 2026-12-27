"""Deliver queued notifications to a single configured webhook."""

import os

import httpx


def send(message: str) -> None:
    authorization = os.getenv("WEBHOOK_AUTHORIZATION", "")
    tag = os.getenv("WEBHOOK_TAG", "")
    if authorization and not (
        authorization.isascii()
        and authorization.isprintable()
        and authorization == authorization.strip()
    ):
        raise ValueError("通知鉴权格式无效")
    headers = {"Authorization": authorization} if authorization else {}
    payload = {"title": "订阅服务", "body": message}
    if tag:
        # Apprise uses tags for routing. Never drop a malformed tag and
        # accidentally broadcast an event to all configured recipients.
        if not tag.isprintable() or not tag.strip():
            raise ValueError("通知分组无效")
        payload.update(tag=tag, type="info")
    else:
        payload["text"] = message
    httpx.post(
        os.environ["WEBHOOK"],
        json=payload,
        headers=headers,
        follow_redirects=False,
        timeout=8,
    ).raise_for_status()
