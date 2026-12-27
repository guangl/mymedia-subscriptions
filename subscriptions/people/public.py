"""Find public identities by name, then follow credits by provider ID only."""

import re
from time import monotonic

from ..video.catalogue import clean_text
from ..video.catalogue.request import get, use_tmdb
from ..video.model import SOURCES, video_input
from . import _tmdb, _tvmaze, _wikidata
from .rules import REFS, identity, person_name, scope

_PROVIDERS = {"tmdb": _tmdb, "wikidata": _wikidata, "tvmaze": _tvmaze}
_DEFAULT = {"movie": "wikidata", "series": "tvmaze"}
_FIELDS = {"kind", "ref", "title", "originalTitle", "year", "season", "image"}


def _reader(source):
    # Reserve time for the last request and the shared catalogue's slot wait.
    deadline = monotonic() + 25

    def read(path, **params):
        if monotonic() >= deadline:
            raise ValueError(f"{SOURCES[source]} 获取人物作品超时，请稍后再试")
        return get(source, path, **params)

    return read


def search(kind, role, q):
    scope(dict(kind=kind, role=role), private_enabled=False)
    query = person_name(q)
    source = "tmdb" if use_tmdb() else _DEFAULT[kind]
    people = {}
    try:
        for number, name, hint in _PROVIDERS[source].search(_reader(source), query):
            ref = f"{source}:{number}"
            name = clean_text(name)
            if (
                re.fullmatch(REFS[kind], ref)
                and name
                and len(name) <= 120
                and name.isprintable()
            ):
                people[ref] = dict(ref=ref, name=name, hint=clean_text(hint)[:160])
    except (KeyError, TypeError, AttributeError, IndexError):
        raise ValueError(f"{SOURCES[source]} 人物资料格式无效") from None
    return list(people.values())


def credits(kind, role, ref):
    identity(dict(kind=kind, role=role, ref=ref), private_enabled=False)
    # Changing the default source must never reinterpret an existing identity.
    source, number = ref.split(":")
    rows = {}
    try:
        for item in _PROVIDERS[source].credits(_reader(source), kind, role, number):
            title = clean_text(item.get("title"))
            if not title:
                continue
            try:
                show = video_input(
                    {
                        **item,
                        "kind": kind,
                        "title": title,
                        "originalTitle": clean_text(item.get("originalTitle")) or title,
                    }
                )
            except ValueError:
                # Discard invalid names and IDs rather than poisoning all credits.
                continue
            rows[show.ref, show.season] = show.model_dump(include=_FIELDS)
    except (KeyError, TypeError, AttributeError, IndexError):
        raise ValueError(f"{SOURCES[source]} 人物作品资料格式无效") from None
    return sorted(
        rows.values(),
        key=lambda row: (row["year"], row["ref"], row["season"]),
        reverse=True,
    )[:48]
