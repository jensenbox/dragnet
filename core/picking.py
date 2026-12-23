"""Chooses which torrents to send. Plain rules over search results, no model.

Identity comes from bitmagnet's own TMDB match (title and year), not from the
torrent name, because a search for "friends" is mostly other shows.
"""

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

GB = 10**9
HEALTHY_SEEDERS = 5
CAMERA_SOURCES = {"CAM", "TELESYNC", "TELECINE", "WORKPRINT"}
SOURCE_RANK = {"BluRay": 3, "WEBDL": 3, "WEBRip": 2, "TV": 1, "DVD": 1}
# With no quality asked for, 1080p first. 4K is rarely worth its size unasked.
RESOLUTION_RANK = {"V1080p": 4, "V720p": 3, "V2160p": 2, "V1440p": 2, "V480p": 1}
IGNORED_WORDS = {"the", "a", "an", "and", "of"}


@dataclass(frozen=True)
class Candidate:
    info_hash: str
    name: str
    magnet_uri: str
    size: int
    content_type: str
    seeders: int
    resolution: str
    source: str
    title: str
    year: int | None
    languages: tuple[str, ...] = ()
    # season number -> episode numbers; an empty tuple means the whole season
    seasons: dict[int, tuple[int, ...]] = field(default_factory=dict, hash=False)

    @classmethod
    def from_item(cls, item: dict) -> "Candidate":
        content = item.get("content") or {}
        episodes = item.get("episodes") or {}
        return cls(
            info_hash=item["infoHash"],
            name=item["torrent"]["name"],
            magnet_uri=item["torrent"]["magnetUri"],
            size=item["torrent"]["size"] or 0,
            content_type=item.get("contentType") or "",
            seeders=item.get("seeders") or 0,
            resolution=item.get("videoResolution") or "",
            source=item.get("videoSource") or "",
            title=content.get("title") or "",
            year=content.get("releaseYear"),
            languages=tuple(entry["name"] for entry in item.get("languages") or []),
            seasons={
                entry["season"]: tuple(entry.get("episodes") or ())
                for entry in episodes.get("seasons") or []
            },
        )

    @property
    def is_season_pack(self) -> bool:
        return bool(self.seasons) and not any(self.seasons.values())


@dataclass(frozen=True)
class Pick:
    label: str
    candidate: Candidate


def words(text: str) -> list[str]:
    """Lowercase words without accents, punctuation or a "(US)" style tag."""
    text = re.sub(r"\((us|uk|\d{4})\)", " ", text, flags=re.I)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"['’`]", "", text.lower()).replace("&", " and ")
    return [word for word in re.findall(r"[a-z0-9]+", text) if word not in IGNORED_WORDS]


def _overlap(left: str, right: str) -> float:
    a, b = set(words(left)), set(words(right))
    return len(a & b) / len(a | b) if a and b else 0.0


def same_title(candidates: Iterable[Candidate], title: str, year: int | None) -> list[Candidate]:
    """The candidates that are the one film or show asked for.

    The exact title wins. A known year then settles which remake, and lets a
    different spelling through (Sorcerer's Stone is Philosopher's Stone to TMDB).
    """
    groups: dict[tuple[str, int | None], list[Candidate]] = defaultdict(list)
    for candidate in candidates:
        if candidate.title:
            groups[candidate.title, candidate.year].append(candidate)

    def years_off(group_year: int | None) -> int:
        return abs(group_year - year) if year and group_year else 99

    exact = [key for key in groups if words(key[0]) == words(title)]
    near = [key for key in exact if years_off(key[1]) <= 1]
    alike = [key for key in groups if years_off(key[1]) == 0 and _overlap(key[0], title) >= 0.4]
    choices = near or alike or exact
    if not choices:
        return []
    best = max(
        choices,
        key=lambda key: (
            -min(years_off(key[1]), 2),
            round(_overlap(key[0], title), 2),
            sum(candidate.seeders for candidate in groups[key]),
        ),
    )
    return groups[best]


def _score(candidate: Candidate, resolution: str) -> tuple:
    return (
        bool(resolution) and candidate.resolution == resolution,
        candidate.seeders >= HEALTHY_SEEDERS,
        not candidate.languages or "English" in candidate.languages,
        RESOLUTION_RANK.get(candidate.resolution, 0),
        # Dubbed copies often play the other language first.
        set(candidate.languages) <= {"English"},
        candidate.seeders >= 4 * HEALTHY_SEEDERS,
        SOURCE_RANK.get(candidate.source, 1),
        candidate.seeders,
    )


def _usable(candidate: Candidate, *, smallest: float, largest: float) -> bool:
    if candidate.resolution == "V2160p":
        largest *= 2.5
    return (
        candidate.seeders > 0
        and candidate.source not in CAMERA_SOURCES
        and smallest * GB <= candidate.size <= largest * GB
    )


def _best(candidates: Iterable[Candidate], resolution: str) -> Candidate | None:
    return max(candidates, key=lambda candidate: _score(candidate, resolution), default=None)


def pick_movie(candidates: Iterable[Candidate], resolution: str) -> list[Pick]:
    best = _best(
        (c for c in candidates if not c.seasons and _usable(c, smallest=0.3, largest=40)),
        resolution,
    )
    return [Pick("", best)] if best else []


def pick_by_name(candidates: Iterable[Candidate], title: str, creator: str) -> list[Pick]:
    """Books and music have no TMDB match, so the torrent name has to do."""
    wanted = set(words(title))
    named = [c for c in candidates if c.seeders > 0 and wanted and wanted <= set(words(c.name))]
    by_creator = [c for c in named if set(words(creator)[-1:]) <= set(words(c.name))]
    best = max(by_creator or named, key=lambda c: c.seeders, default=None)
    return [Pick("", best)] if best else []


def pick_show(
    candidates: Iterable[Candidate], seasons: str, resolution: str
) -> tuple[list[Pick], list[int]]:
    """Cover the wanted seasons; returns the picks and the seasons not found.

    `seasons` is "all", "last" or "2,3,4". "All" means every season the index
    holds. One pack of everything beats season packs, which beat episodes.
    """
    candidates = list(candidates)
    packs = [
        c
        for c in candidates
        if c.is_season_pack
        and _usable(c, smallest=0.3 * len(c.seasons), largest=80 * len(c.seasons))
    ]
    singles = [
        c
        for c in candidates
        if len(c.seasons) == 1 and not c.is_season_pack and _usable(c, smallest=0.03, largest=12)
    ]
    # Season 0 is specials.
    available = {season for c in packs + singles for season in c.seasons if season > 0}
    if seasons == "all":
        wanted = available
    elif seasons == "last":
        wanted = {max(available)} if available else set()
    else:
        wanted = {int(season) for season in seasons.split(",")}

    if len(wanted) > 1:
        complete = _best((c for c in packs if set(c.seasons) - {0} == wanted), resolution)
        if (
            complete
            and complete.seeders >= HEALTHY_SEEDERS
            and (not resolution or complete.resolution == resolution)
        ):
            return [Pick(_label(wanted), complete)], []

    picks: list[Pick] = []
    missing: list[int] = []
    covered: set[int] = set()
    for season in sorted(wanted):
        if season in covered:
            continue
        pack = _best((c for c in packs if set(c.seasons) == {season}), resolution) or _best(
            (c for c in packs if season in c.seasons and set(c.seasons) <= wanted - covered),
            resolution,
        )
        if pack:
            covered |= set(pack.seasons)
            picks.append(Pick(_label(pack.seasons), pack))
            continue
        episodes = _pick_episodes(singles, season, resolution)
        picks += episodes
        if not episodes:
            missing.append(season)
    return picks, missing


def _pick_episodes(singles: list[Candidate], season: int, resolution: str) -> list[Pick]:
    in_season = [c for c in singles if season in c.seasons]
    picks: list[Pick] = []
    covered: set[int] = set()
    for episode in sorted({number for c in in_season for number in c.seasons[season]}):
        if episode in covered:
            continue
        best = _best((c for c in in_season if episode in c.seasons[season]), resolution)
        covered |= set(best.seasons[season])
        picks.append(Pick(f"S{season:02}E{episode:02}", best))
    return picks


def _label(seasons: Iterable[int]) -> str:
    ordered = sorted(season for season in seasons if season > 0)
    if len(ordered) > 2 and ordered[-1] - ordered[0] == len(ordered) - 1:
        return f"S{ordered[0]:02}–S{ordered[-1]:02}"
    return ", ".join(f"S{season:02}" for season in ordered)
