"""A person can have separate film, acting and directing credits."""

import re
from hashlib import sha256
from uuid import uuid4

ROLES = {"movie": ("director", "actor"), "series": ("actor",), "av": ("actress",)}
REFS = {
    "movie": r"(?:tmdb:|wikidata:Q)[1-9][0-9]{0,11}",
    "series": r"(?:tmdb:|tvmaze:)[1-9][0-9]{0,11}",
    "av": r"(?:(?:javdb|javbus):[a-zA-Z0-9_-]{1,64}|javdatabase:(?=[a-z0-9-]{1,64}$)[a-z0-9]+(?:-[a-z0-9]+)*)",
}
FIELDS = ("kind", "role", "ref", "name", "enabled", "at", "added", "error")


def scope(body, private_enabled):
    kind, role = body.get("kind"), body.get("role")
    if not isinstance(kind, str) or role not in ROLES.get(kind, ()):
        raise ValueError("请选择对应的媒体类型和人物身份")
    if kind == "av" and not private_enabled:
        raise ValueError("请先配置私密媒体库")
    return kind, role


def identity(body, private_enabled):
    kind, role = scope(body, private_enabled)
    ref = body.get("ref")
    if not isinstance(ref, str) or not re.fullmatch(REFS[kind], ref):
        raise ValueError("无效的人物编号，请重新搜索")
    return kind, role, ref


def person_name(value):
    if (
        not isinstance(value, str)
        or not value.strip()
        or not value.isprintable()
        or len(value) > 120
    ):
        raise ValueError("请输入不超过 120 个字符的人物姓名")
    return " ".join(value.split())


def visible(rules, private_enabled):
    return [
        dict(
            key=key,
            **{
                field: rule[field]
                for field in (*FIELDS, "creditFilter", "includeFC2")
                if field in rule
            },
        )
        for key, rule in rules.items()
        if rule["kind"] != "av" or private_enabled
    ]


def marker(work):
    # The rule already fixes the media type. Series seasons remain independent.
    if work["ref"].startswith("av:"):
        # A preview or removal need not keep a plaintext list of private codes.
        return sha256(work["ref"].encode()).hexdigest()
    return f"{work['ref']}:{work['season']}"


def follow(
    rules, who, name, baseline, now, *, profile=None, mode=None, include_fc2=False
):
    kind, role, ref = who
    for rule in rules.values():
        if (rule["kind"], rule["role"], rule["ref"]) == who:
            raise ValueError("已订阅该人物的这类作品")
    rules[uuid4().hex] = dict(
        kind=kind,
        role=role,
        ref=ref,
        name=name,
        enabled=True,
        at=now,
        added=0,
        error="",
        seen=sorted(baseline),
        **({"_fullCredits": True, "includeFC2": include_fc2} if kind == "av" else {}),
        **({"creditFilter": mode} if mode else {}),
        **({"_profile": profile} if profile else {}),
    )


def remember_removal(rules, work):
    # Another rule might match the same title later, even after manual removal.
    if not rules or work["kind"] not in ROLES:
        return
    removed = marker(work)
    for rule in rules.values():
        if work["kind"] == rule["kind"] and removed not in rule["seen"]:
            rule["seen"].append(removed)
