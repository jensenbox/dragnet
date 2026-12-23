"""Works through typed requests: plan with the model, search, pick, send.

There is no task queue. A background thread in one web worker drains the
unfinished requests, one search at a time because the index sits on a slow disk.
A file lock keeps it to one thread across all web workers and lets go by itself
if that worker dies. A new web worker picks the queue up again, as does the page
while it polls. Picks are saved before they are sent, so a restart carries on
with the same ones.
"""

import fcntl
import logging
import re
import threading
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections, transaction

from . import bitmagnet, llm, picking, putio, services
from .models import AskItem, AskPick, AskRequest

logger = logging.getLogger(__name__)

SEARCH_LIMIT = 200
MAX_SHOW_PAGES = 3  # a long-running show has hundreds of torrents
MAX_PICKS_PER_REQUEST = 40
MAX_BYTES_PER_REQUEST = 500 * picking.GB
CONTENT_TYPES = {
    llm.Kind.MOVIE: "movie",
    llm.Kind.TV_SHOW: "tv_show",
    llm.Kind.EBOOK: "ebook",
    llm.Kind.AUDIOBOOK: "audiobook",
    llm.Kind.MUSIC: "music",
    llm.Kind.COMIC: "comic",
    llm.Kind.GAME: "software",  # bitmagnet files nothing under its own "game" type
    llm.Kind.SOFTWARE: "software",
}


def start() -> None:
    """Make sure something is working through the queue. Cheap to call often."""
    if AskRequest.objects.filter(status__in=AskRequest.UNFINISHED).exists():
        threading.Thread(target=_run_in_thread, name="ask", daemon=True).start()


def _run_in_thread() -> None:
    try:
        run_pending()
    finally:
        close_old_connections()


def run_pending() -> None:
    """Drain the queue, unless another thread or worker already is."""
    with Path(settings.ASK_LOCK_PATH).open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        while ask_request := (
            AskRequest.objects.filter(status__in=AskRequest.UNFINISHED).order_by("pk").first()
        ):
            try:
                _run(ask_request)
            except Exception:
                # Saved as failed, or this one request would block the queue forever.
                logger.exception("ask request %s failed", ask_request.pk)
                _finish(ask_request, error="Something went wrong in Dragnet. It has been logged.")


def _finish(ask_request: AskRequest, *, error: str = "") -> None:
    ask_request.status = AskRequest.Status.FAILED if error else AskRequest.Status.DONE
    ask_request.error = error
    ask_request.save(update_fields=["status", "error"])


def _run(ask_request: AskRequest) -> None:
    if ask_request.status == AskRequest.Status.QUEUED:
        try:
            planned = llm.plan(ask_request.prompt)
        except llm.ModelError as exc:
            _finish(ask_request, error=str(exc))
            return
        if not planned:
            _finish(ask_request, error="I could not find anything to download in that request.")
            return
        with transaction.atomic():
            for number, item in enumerate(planned, start=1):
                AskItem.objects.create(
                    request=ask_request,
                    kind=item.kind,
                    title=item.title,
                    creator=item.creator,
                    year=item.year,
                    seasons=item.seasons,
                    note=f"The list stops here: one request covers at most {number} titles."
                    if number == llm.MAX_ITEMS
                    else "",
                )
            ask_request.resolution = llm.requested_resolution(ask_request.prompt)
            ask_request.status = AskRequest.Status.RUNNING
            ask_request.save(update_fields=["resolution", "status"])

    # Read once: put.io may not count a transfer it has only just queued.
    try:
        free = putio.free_bytes()
    except putio.PutioError as exc:
        _finish(ask_request, error=str(exc))
        return
    for item in ask_request.items.filter(status=AskItem.Status.PENDING):
        try:
            free -= _run_item(ask_request, item, free)
        except Exception as exc:
            known = isinstance(exc, bitmagnet.BitmagnetError)
            if not known:
                logger.exception("ask item %s failed", item.pk)
            item.status = AskItem.Status.FAILED
            item.note = str(exc) if known else "Something went wrong here. It has been logged."
            item.save(update_fields=["status", "note"])
    _finish(ask_request)


def _run_item(ask_request: AskRequest, item: AskItem, free: int) -> int:
    """Find and send one item. Returns the bytes it will use on put.io."""
    if not item.picks.exists():
        picks, missing = find(item, ask_request.resolution)
        _save_picks(item, picks, missing)
    used = 0
    for pick in item.picks.filter(status=AskPick.Status.PENDING):
        used += _send(ask_request, pick, free - used)
    outcomes = set(item.picks.values_list("status", flat=True))
    if not outcomes:
        item.status = AskItem.Status.NOT_FOUND
    elif outcomes & {AskPick.Status.SENT, AskPick.Status.DUPLICATE}:
        item.status = AskItem.Status.DONE
    else:
        item.status = AskItem.Status.FAILED
    item.save(update_fields=["status"])
    return used


@transaction.atomic
def _save_picks(item: AskItem, picks: list[picking.Pick], missing: list[int]) -> None:
    notes = [item.note] if item.note else []
    if missing:
        notes.append("Not found: season " + ", ".join(str(season) for season in missing) + ".")
    if loose := sorted({pick.label.split("E")[0] for pick in picks if pick.is_episode}):
        notes.append(f"{', '.join(loose)} came as single episodes, so some may be missing.")
    item.note = " ".join(notes)
    item.save(update_fields=["note"])
    for pick in picks:
        AskPick.objects.create(
            item=item,
            label=pick.label,
            info_hash=pick.candidate.info_hash,
            name=pick.candidate.name,
            magnet_uri=pick.candidate.magnet_uri,
            content_type=pick.candidate.content_type,
            size=pick.candidate.size,
        )


def find(item: AskItem, resolution: str) -> tuple[list[picking.Pick], list[int]]:
    """Search the index and choose what to send for one item."""
    if item.kind == llm.Kind.MOVIE:
        return picking.pick_movie(_find_title(item), resolution), []
    if item.kind == llm.Kind.TV_SHOW:
        return picking.pick_show(_find_title(item), item.seasons, resolution)
    candidates = _search(item, item.title, year="")
    if item.kind == llm.Kind.OTHER:
        # A film often shares its name with the thing asked for, and has more seeders.
        candidates = [c for c in candidates if c.content_type not in llm.VIDEO_KINDS]
    return picking.pick_by_name(candidates, item.title, item.creator), []


def _find_title(item: AskItem) -> list[picking.Candidate]:
    """Every torrent of the one film or show the item names."""
    alike = []
    if item.year:
        alike = _matches(item, item.title, item.year)
        if alike and picking.is_exact(alike[0].title, item.title):
            return alike
        # Some films go by another name in the index: Sorcerer's Stone is
        # Philosopher's Stone. The year keeps such a short search small.
        opening = " ".join(item.title.split()[:2])
        if not alike and opening != item.title:
            alike = _matches(item, opening, item.year)

    # No exact title: the model may have given no year, or one that is a little off.
    anywhere = _matches(item, item.title, None)
    if not anywhere:
        return alike
    found = anywhere[0]
    if alike and not (
        picking.is_exact(found.title, item.title) and abs((found.year or 0) - item.year) <= 1
    ):
        return alike
    # A common title is buried under other shows, so look again with its year.
    return (found.year and _matches(item, item.title, found.year)) or anywhere


def _matches(item: AskItem, query: str, year: int | None) -> list[picking.Candidate]:
    candidates = _search(item, query, year=str(year or ""))
    return picking.same_title(candidates, item.title, year or item.year)


def _search(item: AskItem, query: str, *, year: str) -> list[picking.Candidate]:
    # Names in the index carry no "(US)" tag, and !, | and " are search operators.
    query = re.sub(r"\([^)]*\)|[^\w\s'’-]", " ", query)
    pages = MAX_SHOW_PAGES if item.kind == llm.Kind.TV_SHOW else 1
    candidates = []
    for page in range(1, pages + 1):
        found = bitmagnet.search(
            bitmagnet.build_search_input(
                query=" ".join(query.split()),
                content_type=CONTENT_TYPES.get(item.kind, ""),
                year=year,
                page=page,
                limit=SEARCH_LIMIT,
                adult=False,
            )
        )
        candidates += [picking.Candidate.from_item(row) for row in found["items"]]
        if not found.get("hasNextPage"):
            break
    return candidates


def _send(ask_request: AskRequest, pick: AskPick, free: int) -> int:
    """Send one pick and record the outcome. Returns the bytes it will use."""
    sent = AskPick.objects.filter(item__request=ask_request, status=AskPick.Status.SENT)
    sizes = list(sent.values_list("size", flat=True))
    pick.status = AskPick.Status.SKIPPED
    if len(sizes) >= MAX_PICKS_PER_REQUEST:
        pick.note = f"One request sends at most {MAX_PICKS_PER_REQUEST} torrents."
    elif sum(sizes) + pick.size > MAX_BYTES_PER_REQUEST:
        pick.note = f"One request sends at most {MAX_BYTES_PER_REQUEST // picking.GB} GB."
    elif pick.size > free:
        pick.note = "Not enough free space on put.io."
    else:
        try:
            services.send_download(
                ask_request.user,
                info_hash=pick.info_hash,
                title=pick.name,
                magnet_uri=pick.magnet_uri,
                content_type=pick.content_type,
                size=pick.size,
            )
            pick.status = AskPick.Status.SENT
        except services.DuplicateDownload as exc:
            pick.status, pick.note = AskPick.Status.DUPLICATE, str(exc)
        except putio.PutioError as exc:
            pick.status, pick.note = AskPick.Status.FAILED, str(exc)
    pick.save(update_fields=["status", "note"])
    return pick.size if pick.status == AskPick.Status.SENT else 0
