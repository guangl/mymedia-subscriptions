"""Match a single catalogue number without treating titles as search queries."""

import re
import unicodedata
from string import ascii_lowercase, ascii_uppercase

# Keep the compact forms and special prefixes in step with MyMedia's private
# library scanner. Consume FC2 and maker prefixes before trying a shorter code.
_CODE = re.compile(
    r"(?<![A-Z0-9])(?:"
    r"FC2[ .-]*(?:PPV[ .-]*)?(?P<fc2>[0-9]{3,10})"
    r"|(?P<maker>[0-9]{3}[A-Z]{2,8}|MY[ .-]*WIFE|HEYZO|RJ|VJ|BJ|MDX?|MDS)[ .-]*(?P<serial>[0-9]{3,10})"
    r"|HEYDOUGA[ .-]*(?P<company>[0-9]{4})[ .-](?P<item>[0-9]{3,6})"
    r"|(?:TOKYO[ .-]*HOT[ .-]*)?N[ .-]*(?P<tokyo>[0-9]{4,6})"
    r"|(?P<studio>1PONDO|CARIB(?:BEANCOM)?|CARIBPR|10MUSUME|PACOPACOMAMA)[ .-]+"
    r"(?P<date>[0-9]{6})[ .-](?P<index>[0-9]{2,4})"
    r"|(?P<prefix>[A-Z]{2,8})(?: *- *)?(?P<number>[0-9]{3,6})"
    r")(?![A-Z0-9])"
)
_TAGS = frozenset("HEVC AVC AAC WEB HD DVD TMDB DTS HDR XVID MPEG HVC".split())
_FOLD = str.maketrans(ascii_lowercase + "–—−_", ascii_uppercase + "----")
_UNSUITABLE = re.compile(
    r"合集|合輯|合订|合訂|全集|打包|套装|套裝|总集|総集|分卷|分割|[上下]集|[前后後]篇|"
    r"预告|預告|予告|样片|樣片|花絮|第\s*[一二三四五六七八九十0-9]+\s*(?:部分|[段集卷])|"
    r"(?<![A-Z0-9-])(?:[2-9]|[1-9][0-9]+)\s*(?:部|个|個)?\s*(?:视频|視頻|影片|电影|電影|VIDEOS?|MOVIES?)|"
    r"(?<![A-Z0-9])(?:PACK|BATCH|COLLECTION|COMPILATION|SAMPLE|TRAILER|TEASER|PREVIEW|S[0-9]+E[0-9]+|"
    r"(?:CD|DVD|DIS[CK]|PART|PT|VOL)[ .-]*(?:[0-9]+|[A-Z]))(?![A-Z0-9])|"
    r"\.(?:RAR|ZIP|7Z|SRT|ASS|VTT|EXE|LNK|ISO|SCR|APK)(?![A-Z0-9])|"
    r"\.(?:MKV|MP4|AVI|MOV|M4V|TS|WEBM)\.[0-9]{3}(?![A-Z0-9])"
)
# Apply numeric suffix rules *after* the full code. A dotted catalogue number
# such as HEYZO.123 is distinct from a segmented file like HEYZO.123.001.
_PART = re.compile(
    r"(?: *[~至到ー+&-] *(?:[0-9]{1,6}|[AB])|\.[0-9]{3}|"
    r"[ .-]*\(?[1-9](?:/| OF |OF)[2-9]\)?)(?![A-Z0-9])"
)
_INVALID = "请输入一个完整有效的番号"


def _text(value):
    return unicodedata.normalize("NFKC", value).translate(_FOLD).strip(" ")


def _format(m):
    if m["fc2"]:
        return "FC2-PPV-" + m["fc2"]
    if m["maker"]:
        maker = re.sub(r"[ .-]", "", m["maker"])
        if maker[0].isdigit() and len(m["serial"]) > 6:
            return None
        return maker + "-" + m["serial"]
    if m["company"]:
        return f"HEYDOUGA-{m['company']}-{m['item']}"
    if m["tokyo"]:
        return "N" + m["tokyo"]
    if date := m["date"]:
        if 1 <= int(date[:2]) <= 12 and 1 <= int(date[2:4]) <= 31:
            studio = "CARIB" if m["studio"] == "CARIBBEANCOM" else m["studio"]
            return f"{studio}-{date}-{m['index']}"
        return None
    prefix, number = m["prefix"], m["number"]
    if prefix in _TAGS or (len(number) == 4 and 1900 <= int(number) <= 2039):
        return None
    return prefix + "-" + number


def normalize(value: str) -> str:
    if isinstance(value, str) and len(value) <= 96:
        text = _text(value)
        if text.isascii() and text.isprintable() and (match := _CODE.fullmatch(text)):
            if code := _format(match):
                return code
    raise ValueError(_INVALID)


def _numbers(text):
    for match in _CODE.finditer(text):
        if number := _format(match):
            yield number, match.end()


def extract(title: str) -> str | None:
    """A split file still counts in a library, but never as a download candidate."""
    if not isinstance(title, str) or len(title) > 1024:
        return None
    codes = {code for code, _ in _numbers(_text(title))}
    return codes.pop() if len(codes) == 1 else None


def matches(title: str, code: str) -> bool:
    if not isinstance(title, str) or len(title) > 1024:
        return False
    try:
        code = normalize(code)
    except ValueError:
        return False
    text = _text(title)
    if not text.isprintable() or _UNSUITABLE.search(text):
        return False
    found = False
    for number, end in _numbers(text):
        if number != code or _PART.match(text, end):
            return False
        found = True
    return found
