"""Turns a typed request into a list of titles, using the local language model.

The model (Ollama on the desktop) only reads the sentence. It is small and makes
up facts such as season counts, so nothing here decides what gets downloaded:
core/picking.py does that from what the index really holds. The model is never
shown a torrent name, so a hostile name has nothing to talk to.
"""

import json
import re
from dataclasses import dataclass

import requests
from django.conf import settings
from django.db import models

# (connect, read). The first call after a quiet day also loads the model.
REQUEST_TIMEOUT = (5, 90)
MAX_ITEMS = 30
MAX_SEASONS = 60


class Kind(models.TextChoices):
    MOVIE = "movie", "Movie"
    TV_SHOW = "tv_show", "TV show"
    EBOOK = "ebook", "Ebook"
    AUDIOBOOK = "audiobook", "Audiobook"
    MUSIC = "music", "Music"
    COMIC = "comic", "Comic"
    GAME = "game", "Game"
    SOFTWARE = "software", "Software"
    OTHER = "other", "Other"


class ModelError(Exception):
    """The language model was unreachable or gave an unusable answer."""


@dataclass(frozen=True)
class PlannedItem:
    kind: Kind
    title: str
    creator: str
    year: int | None
    seasons: str  # see normalize_seasons; blank unless a show


# Seasons is a short string on purpose. As a list of integers, the model once
# answered a request for films by counting upwards until it was cut off.
SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "maxItems": MAX_ITEMS,
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": Kind.values},
                    "title": {"type": "string", "maxLength": 120},
                    "creator": {"type": ["string", "null"], "maxLength": 80},
                    "year": {"type": ["integer", "null"]},
                    "seasons": {"type": ["string", "null"], "maxLength": 40},
                },
                "required": ["kind", "title", "creator", "year", "seasons"],
            },
        }
    },
    "required": ["items"],
}

SYSTEM_PROMPT = """\
You turn a family member's request into a list of things to download.
Add one item per film, show, book or album. Never add anything they did not ask for: \
no spin-offs, reunions or specials. If they ask for nothing to download, return no items.
title: the full official title only. Leave out seasons, quality, format and words like \
"new" or "extended".
creator: the author or artist of a book, audiobook or music. For films and shows it is null.
year: the year a film was released or a show first aired. null if you are not sure.
seasons: for a TV show, "all" when they want the whole show or name no season, "last" for the \
latest season, "last 2" for the latest two, "3+" for season 3 onwards, otherwise only the numbers \
they named, such as "1" or "2-4". For anything else it is null. A TV show is \
always exactly one item, however many seasons they want.
When they name a film series or trilogy, add every released film in it as its own item."""

RESOLUTIONS = [
    (re.compile(r"\b(4k|2160p?|uhd|ultra ?hd)\b", re.I), "V2160p"),
    (re.compile(r"\b1080p?\b", re.I), "V1080p"),
    (re.compile(r"\b720p?\b", re.I), "V720p"),
]


NUMBER_WORDS = {
    word: str(number)
    for number, pair in enumerate(
        "one/first two/second three/third four/fourth five/fifth six/sixth seven/seventh "
        "eight/eighth nine/ninth ten/tenth".split(),
        start=1,
    )
    for word in pair.split("/")
}


def requested_resolution(prompt: str) -> str:
    """The quality named in the request, as a bitmagnet resolution, or blank.

    Read from the person's words, because the model guesses one unasked.
    """
    for pattern, resolution in RESOLUTIONS:
        if pattern.search(prompt):
            return resolution
    return ""


def normalize_seasons(text: str | None) -> str:
    """Reduce the model's wording to "all", "last", "last 2", "3+" or "2,3,4".

    Raises ValueError for anything else: guessing "all" could send a whole show
    to someone who asked for one season.
    """
    text = (text or "all").lower().strip()
    if re.match(r"(all|every|complete|whole|entire)\b", text):
        return "all"
    text = re.sub(r"\bfirst (?=\d|two|three|four|five|six|seven|eight|nine|ten)", "1-", text)
    text = re.sub(r"[a-z]+", lambda match: NUMBER_WORDS.get(match[0], match[0]), text)
    if latest := re.search(r"\b(?:last|latest|newest)\b\D*(\d+)?", text):
        return f"last {latest[1]}" if latest[1] and int(latest[1]) > 1 else "last"
    if onwards := re.search(r"(\d+)\s*(?:\+|onwards?|and (?:up|later))", text):
        return f"{int(onwards[1])}+"
    seasons: set[int] = set()
    for first, last in re.findall(r"(\d+)(?:\s*(?:-|–|to|through)\s*(\d+))?", text):
        start, end = sorted((int(first), int(last or first)))
        seasons.update(range(start, min(end, start + MAX_SEASONS - 1) + 1))
    # Some shows number their seasons by year.
    usable = sorted(season for season in seasons if 0 < season <= 2100)[:MAX_SEASONS]
    if not usable:
        raise ValueError(f"no season in {text!r}")
    return ",".join(str(season) for season in usable)


def plan(prompt: str) -> list[PlannedItem]:
    """Ask the model what the request names. Raises ModelError."""
    headers = {}
    if settings.ASK_LLM_CLIENT_ID:
        headers = {
            "CF-Access-Client-Id": settings.ASK_LLM_CLIENT_ID,
            "CF-Access-Client-Secret": settings.ASK_LLM_CLIENT_SECRET,
        }
    try:
        response = requests.post(
            f"{settings.ASK_LLM_URL}/api/chat",
            json={
                "model": settings.ASK_LLM_MODEL,
                "stream": False,
                "think": False,
                "format": SCHEMA,
                "options": {"temperature": 0, "num_predict": 3000},
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
            },
            headers=headers,
            timeout=REQUEST_TIMEOUT,
            # Cloudflare Access answers a bad token with a redirect to a login page.
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise ModelError(
            "The language model did not answer. The desktop it runs on may be off."
        ) from exc
    if response.status_code != 200:
        raise ModelError(f"The language model returned HTTP {response.status_code}.")
    try:
        raw_items = json.loads(response.json()["message"]["content"])["items"]
        return _clean(raw_items)
    except (ValueError, KeyError, TypeError) as exc:
        raise ModelError("The language model gave an answer I could not read.") from exc


def _clean(raw_items: list[dict]) -> list[PlannedItem]:
    items: dict[tuple, PlannedItem] = {}
    for raw in raw_items:
        kind = Kind(raw["kind"])
        title = raw["title"].strip()
        if not title:
            continue
        year = raw["year"] if raw["year"] and 1880 <= raw["year"] <= 2100 else None
        item = PlannedItem(
            kind=kind,
            title=title,
            creator=(raw["creator"] or "").strip() if kind in CREATOR_KINDS else "",
            year=year,
            seasons=normalize_seasons(raw["seasons"]) if kind == Kind.TV_SHOW else "",
        )
        # The seasons too: a show listed once per season must keep them all.
        items.setdefault((kind, title.lower(), year, item.seasons), item)
    return list(items.values())[:MAX_ITEMS]


VIDEO_KINDS = (Kind.MOVIE, Kind.TV_SHOW)
# The kinds whose torrents carry the creator in their name. A game never names its developer.
CREATOR_KINDS = (Kind.EBOOK, Kind.AUDIOBOOK, Kind.MUSIC)
