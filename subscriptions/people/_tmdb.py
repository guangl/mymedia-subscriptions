"""Read person credits without treating a crew department as a directing job."""

import re

from ..video.catalogue import clean_text, release_year


def _id(value):
    return type(value) is int and 0 < value < 10**12


def search(read, query):
    people = read(
        "/search/person",
        operation=dict(op="tmdb_people", query=query),
        query=query,
        include_adult="false",
    )["results"]
    for row in people[:20]:
        if not _id(row.get("id")) or row.get("adult"):
            continue
        roles = [
            clean_text(work.get("title") or work.get("name"))
            for work in (row.get("known_for") or [])[:3]
            if not work.get("adult")
        ]
        hint = "、".join(filter(None, roles)) or row.get("known_for_department")
        yield row["id"], row.get("name") or row.get("original_name"), hint


def _seasons(read, person_id, show_id, credit_id):
    # The person endpoint only gives an episode count. The individual credit
    # identifies regular seasons and/or the episodes of guest appearances.
    detail = read(
        f"/credit/{credit_id}", operation=dict(op="tmdb_credit", id=credit_id)
    )
    person, media = detail["person"], detail["media"]
    if (
        detail["id"] != credit_id
        or detail["credit_type"] != "cast"
        or detail["media_type"] != "tv"
        or not _id(person["id"])
        or person["id"] != person_id
        or media.get("media_type", "tv") != "tv"
        or not _id(media["id"])
        or media["id"] != show_id
        or person.get("adult")
        or media.get("adult")
    ):
        raise ValueError("TMDB 演出资料不匹配")
    # TMDB normally nests both arrays under media. Also accept top-level
    # lists, but only after validating the same person, show and cast ID.
    seasons = media.get("seasons") or detail.get("seasons", [])
    episodes = media.get("episodes") or detail.get("episodes", [])
    if not any(key in media or key in detail for key in ("seasons", "episodes")):
        raise ValueError("TMDB 缺少演出季资料")
    for row in seasons + episodes:
        season = row.get("season_number")
        if (
            type(season) is int
            and 1 <= season <= 999
            and _id(row.get("show_id", show_id))
            and row.get("show_id", show_id) == show_id
            and row.get("episode_type") != "special"
        ):
            yield season


def _actor(row):
    character = clean_text(row.get("character"))
    return not re.search(
        r"^(?:self|himself|herself|themselves)\b|\barchive footage\b", character, re.I
    )


def credits(read, kind, role, number):
    movie = kind == "movie"
    path = "movie_credits" if movie else "tv_credits"
    person = read(
        f"/person/{number}",
        operation=dict(op="tmdb_credits", id=int(number), movie=movie),
        append_to_response=path,
    )
    if not _id(person["id"]) or person["id"] != int(number) or person.get("adult"):
        raise ValueError("TMDB 人物资料不匹配")
    entries = person[path]
    if entries.get("id", person["id"]) != person["id"]:
        raise ValueError("TMDB 人物作品编号不匹配")
    director = role == "director"
    eligible = {}
    for row in entries["crew" if director else "cast"]:
        if row.get("adult") or not _id(row.get("id")):
            continue
        if director and row.get("job") != "Director":
            continue
        if not director and not _actor(row):
            continue
        if movie:
            eligible[row["id"]] = row
        else:
            if {10763, 10764, 10767}.intersection(row.get("genre_ids") or []):
                continue  # News, reality and talk shows.
            credit_id = row.get("credit_id")
            if isinstance(credit_id, str) and re.fullmatch("[0-9a-f]{24}", credit_id):
                eligible[credit_id] = row

    key = "title" if movie else "name"
    date = "release_date" if movie else "first_air_date"
    # Keep the request count bounded even for actors with hundreds of credits.
    recent = sorted(
        eligible, key=lambda k: (clean_text(eligible[k].get(date)), k), reverse=True
    )
    for credit in recent[: 48 if movie else 10]:
        row = eligible[credit]
        seasons = [1] if movie else _seasons(read, person["id"], row["id"], credit)
        for season in seasons:
            yield dict(
                ref=f"tmdb:{row['id']}",
                title=row.get(key) or row.get("original_" + key),
                originalTitle=row.get("original_" + key),
                year=release_year(row.get(date)),
                image=f"https://image.tmdb.org/t/p/w342{row.get('poster_path') or ''}",
                season=season,
            )
