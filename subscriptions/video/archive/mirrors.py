"""Supplement a slow, progressing Archive web seed without changing its BT hash."""

import ipaddress
import re
import socket
import time
from urllib.parse import quote, unquote, urlsplit

import httpx

from ... import io, recovery, transfers
from . import transport


def due(job, task):
    if (
        not task
        or not job.get("_file")
        or not job.get("_expected")
        or job.get("_mirrorChecked")
        or not transport.identifier(job.get("url"))
        or job.get("kind") not in ("movie", "series")
        or task["state"] not in transfers.DOWNLOADING
    ):
        return False
    speed = task.get("dlspeed")
    return (
        type(speed) is int
        and 0 < speed < 512 * 1024
        and task.get("completed", 0) > 0
        and task.get("amount_left", 0) > 600 * speed
        and time.time() - job["at"] >= 120
    )


def _base(url, path):
    parts = urlsplit(url)
    match = re.fullmatch(r"/[0-9]{1,4}/items/", parts.path.removesuffix(quote(path)))
    if (
        not match
        or parts.scheme != "https"
        or parts.query
        or parts.fragment
        or not transport.server_name(parts.netloc)
        or unquote(parts.path) != match[0] + path
    ):
        return None
    return f"https://{parts.netloc}{match[0]}"


def discover(job):
    # Only trust an exact same-file redirect from Archive itself. Never
    # forward cookies or follow a URL returned by a third-party index.
    key = transport.identifier(job["url"])
    path = job["_file"]["path"]
    if (
        not path.startswith(key + "/")
        or path.count("/") != 1
        or ".." in path
        or "\\" in path
        or not path.isprintable()
        or not key
    ):
        return None
    url = transport.BASE + "/download/" + quote(path)
    with httpx.Client(
        trust_env=False, follow_redirects=False, timeout=5, headers=io.UA
    ) as client:
        reply = client.head(url)
        if reply.status_code not in (301, 302, 307, 308):
            return None
        base = _base(reply.headers.get("Location", ""), path)
        if not base:
            return None
        if any(
            not ipaddress.ip_address(a[4][0]).is_global
            for a in socket.getaddrinfo(urlsplit(base).hostname, 443)
        ):
            return None
        client.cookies.clear()
        response = client.head(base + quote(path), headers={"Range": "bytes=0-0"})
        expected = f"bytes 0-0/{job['_file']['size']}"
        if (
            response.status_code == 206
            and response.headers.get("Content-Range") == expected
        ):
            return base
    return None


def supplement(engine, qb, job):
    # This optimization must never turn a working download into a failure.
    try:
        base = discover(job)
        if not base:
            return
        with engine.operations:
            with engine.lock:
                if not recovery.enabled(engine.state, job) or "_swap" in job:
                    return
            task = transfers.Tasks(qb.tasks()).get(job, io.REMOTE)
            if (
                not task
                or task["state"] not in transfers.DOWNLOADING
                or task["progress"] >= 1
            ):
                return
            receipt = {"hash": task["hash"]}
            urls = (
                qb.client.get(qb.url + "torrents/webseeds", params=receipt)
                .raise_for_status()
                .json()
            )
            if (
                not isinstance(urls, list)
                or not 1 <= len(urls) < 3
                or any(
                    not isinstance(r, dict)
                    or not isinstance(r.get("url"), str)
                    or r["url"].rstrip("/") == base.rstrip("/")
                    for r in urls
                )
            ):
                return
            qb.client.post(
                qb.url + "torrents/addWebSeeds", data={**receipt, "urls": base}
            ).raise_for_status()
            with engine.lock:
                engine.log(job["key"], f"E{job['n']} 已补充同文件下载节点")
    except (OSError, ValueError, httpx.HTTPError, KeyError, TypeError):
        return
