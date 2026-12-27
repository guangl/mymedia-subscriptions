"""Search the Wikidata index, then verify type and role against current claims."""

import re
from itertools import batched

from ..video.catalogue.wikidata import FILM_FILTER, LANGUAGES, claims, film_metadata


def _items(read, query, limit, operation, **options):
    hits = read(
        "/w/api.php",
        format="json",
        operation=operation,
        action="query",
        list="search",
        srsearch=query,
        srnamespace=0,
        srprop="",
        srlimit=limit,
        **options,
    )["query"]["search"]
    ids = dict.fromkeys(
        hit["title"]
        for hit in hits[:limit]
        if re.fullmatch(r"Q[1-9][0-9]{0,11}", hit["title"])
    )
    # Prominent works can each have several hundred KiB of claims.
    for batch in batched(ids, 12):
        entries = read(
            "/w/api.php",
            format="json",
            operation=dict(op="wiki_entities", ids=list(batch), aliases=False),
            action="wbgetentities",
            ids="|".join(batch),
            props="labels|claims|descriptions",
            languages="|".join(LANGUAGES),
        )["entities"]
        for qid in batch:
            # A vanished entity is explicitly marked missing. An omitted
            # entity means the batch is incomplete and cannot seed a baseline.
            item = entries[qid]
            if "missing" not in item and item.get("id") == qid and "claims" in item:
                yield item


def _localized(item, field):
    for language in LANGUAGES:
        text = item.get(field, {}).get(language, {}).get("value")
        if text:
            return text


def search(read, query):
    text = query.replace('"', " ").replace("\\", " ").strip()
    if not text:
        return
    for item in _items(
        read,
        f'inlabel:"{text}" haswbstatement:P31=Q5',
        12,
        dict(op="wiki_people", query=text),
    ):
        if any(value.get("id") == "Q5" for value in claims(item, "P31")):
            yield (
                item["id"],
                _localized(item, "labels"),
                _localized(item, "descriptions"),
            )


def credits(read, kind, role, number):
    prop = "P57" if role == "director" else "P161"
    query = f"haswbstatement:{prop}={number} haswbstatement:{FILM_FILTER}"
    for item in _items(
        read,
        query,
        48,
        dict(op="wiki_credits", id=number, director=role == "director"),
        srsort="create_timestamp_desc",
    ):
        if any(value.get("id") == number for value in claims(item, prop)):
            if film := film_metadata(item):
                yield dict(ref=f"wikidata:{item['id']}", **film)
