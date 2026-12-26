"""Use source translations first. Preserve source text for title lookup."""

import os
from threading import Lock

import httpx
import regex as re
from opencc import OpenCC

converter = OpenCC("t2s")
translations = {}
lock = Lock()
# Local translations for calendar entries without a Chinese title.
fallback = {
    611884: "超凡魅力领袖 CHARISMA",
    548133: "梦想协奏曲！MyGO!!!!! // Ave Mujica",
    708167: "死神与我的异常恋情",
    720033: "厌倦异世界的悠闲生活之后",
    611890: "每日男公关 第二季",
    699329: "对身体好的男人",
    640766: "卡片战斗先导者 Veilrift",
    620916: "定格动画 毛茸茸大游行",
    583729: "梦想协奏曲！YUME∞MITA",
    659686: "多美卡与汤姆 第二季",
    633711: "拼装恐龙 古生物社",
    661278: "悠闲图鉴",
    637206: "小海豹白糖",
    694622: "小鼠弟的小背心 第二季",
    701565: "加油小伙伴",
    704737: "森林家族 芙蕾雅的缤纷日常",
    701779: "混合人",
    675448: "幽灵遇上辣妹！",
    632678: "日葵与夜空",
    646586: "噗尼露恩斯 第四季",
    679732: "海豹日记 第二季",
}


def chinese(text):
    return bool(re.search(r"\p{Han}", text)) and not re.search(
        r"[\p{Hiragana}\p{Katakana}]", text
    )


def translate(pending):
    url = os.getenv("MYMEDIA_TRANSLATION_URL")
    token = os.getenv("MYMEDIA_TRANSLATION_TOKEN")
    if not url or not token:
        return
    with lock:
        titles = list(
            dict.fromkeys(
                t for t in pending if t not in translations and 0 < len(t) < 500
            )
        )
        for start in range(0, len(titles), 24):
            batch = titles[start : start + 24]
            try:
                reply = (
                    httpx.post(
                        url.rstrip("/") + "/translate",
                        headers={"Authorization": "Bearer " + token},
                        json={
                            "target_language": "zh-CN",
                            "texts": batch,
                            "fields": ["title"] * len(batch),
                        },
                        timeout=10,
                    )
                    .raise_for_status()
                    .json()["translations"]
                )
                if not isinstance(reply, list) or len(reply) != len(batch):
                    return
                for source, value in zip(batch, reply):
                    if isinstance(value, str) and chinese(value) and len(value) < 200:
                        translations[source] = converter.convert(value.strip())
            except (httpx.HTTPError, KeyError, ValueError, TypeError):
                return


def localize(rows):
    result = []
    pending = []
    for item in rows:
        raw = item["title"]
        parts = re.split(r"\s+[/／]\s+", raw)
        candidate = next((p.strip() for p in parts if chinese(p)), None)
        title = converter.convert(candidate) if candidate else fallback.get(item["bgm"])
        result.append(
            {
                **item,
                "originalTitle": item.get("originalTitle") or raw,
                "title": title or parts[0],
            }
        )
        if not title:
            pending.append(raw)
    if pending:
        translate(pending)
        for row, item in zip(result, rows):
            if item["title"] in translations:
                row["title"] = translations[item["title"]]
    return result
