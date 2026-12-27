"""Resolve regular cast only for unambiguous series and guest cast by episode."""

import re

from ..video.catalogue import clean_text, release_year


def search(read, query):
    for result in read(
        "/search/people", operation=dict(op="maze_people", query=query), q=query
    )[:20]:
        person = result["person"]
        if type(person.get("id")) is not int:
            continue
        country = clean_text((person.get("country") or {}).get("name"))
        born = clean_text(person.get("birthday"))
        yield (
            person["id"],
            person.get("name"),
            " · ".join(filter(None, (country, born))),
        )


def _show_id(item):
    href = item.get("_links", {}).get("show", {}).get("href")
    match = isinstance(href, str) and re.fullmatch(
        r"https://api\.tvmaze\.com/shows/([1-9][0-9]{0,11})", href
    )
    return int(match[1]) if match else None


def _regular(item):
    return type(item) is int and 1 <= item <= 999


def credits(read, kind, role, number):
    cast = {}
    for row in read(
        f"/people/{number}/castcredits",
        operation=dict(op="maze_credits", id=int(number), guest=False),
        embed="show",
    ):
        if row.get("self"):
            continue
        show = row["_embedded"]["show"]
        uid = _show_id(row)
        if uid and type(show["id"]) is int and show["id"] == uid:
            cast[uid] = clean_text(show.get("premiered"))

    guests = {}
    recent = cast.copy()
    for row in read(
        f"/people/{number}/guestcastcredits",
        operation=dict(op="maze_credits", id=int(number), guest=True),
        embed="episode",
    ):
        if row.get("self"):
            continue
        episode = row["_embedded"]["episode"]
        uid = _show_id(episode)
        season = episode.get("season")
        if uid and episode.get("type") == "regular" and _regular(season):
            guests.setdefault(uid, set()).add(season)
            recent[uid] = max(recent.get(uid, ""), clean_text(episode.get("airdate")))

    for uid in sorted(recent, key=lambda i: (recent[i], i), reverse=True)[:10]:
        show = read(
            f"/shows/{uid}",
            operation=dict(op="maze_show", id=uid, seasons=True),
            embed="seasons",
        )
        if type(show["id"]) is not int or show["id"] != uid:
            raise ValueError("TVmaze 剧集编号不匹配")
        if show.get("type") not in ("Scripted", "Animation"):
            continue
        numbers = [s.get("number") for s in show["_embedded"]["seasons"]]
        confirmed = {n for n in numbers if _regular(n)} & guests.get(uid, set())
        # Main cast has no per-season information in this API. In a show with
        # multiple seasons we cannot infer the actor was in any specific one.
        if uid in cast and len(numbers) == 1 and _regular(numbers[0]):
            confirmed.add(numbers[0])
        for season in confirmed:
            yield dict(
                ref=f"tvmaze:{uid}",
                title=show.get("name"),
                year=release_year(show.get("premiered")),
                image=(show.get("image") or {}).get("medium") or "",
                season=season,
            )
