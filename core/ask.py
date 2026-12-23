"""Works through typed requests: plan with the model, search, pick, send.

There is no task queue. A background thread in one web worker drains the
unfinished requests, one search at a time because the index sits on a slow disk.
A file lock keeps it to one thread across all web workers and lets go by itself
if that worker dies. The page restarts the thread while it polls, and every item
is saved as it finishes, so a restart repeats at most the item in flight.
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
MAX_PICKS_PER_REQUEST = 40
MAX_BYTES_PER_REQUEST = 500 * picking.GB
CONTENT_TYPES = {
    llm.Kind.MOVIE: "movie",
    llm.Kind.TV_SHOW: "tv_show",
    llm.Kind.EBOOK: "ebook",
    llm.Kind.AUDIOBOOK: "audiobook",
    llm.Kind.MUSIC: "music",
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
            for item in planned:
                AskItem.objects.create(
                    request=ask_request,
                    kind=item.kind,
                    title=item.title,
                    creator=item.creator,
                    year=item.year,
                    seasons=item.seasons,
                )
            ask_request.resolution = llm.requested_resolution(ask_request.prompt)
            ask_request.status = AskRequest.Status.RUNNING
            ask_request.save(update_fields=["resolution", "status"])

    for item in ask_request.items.filter(status=AskItem.Status.PENDING):
        _run_item(ask_request, item)
    _finish(ask_request)


def _run_item(ask_request: AskRequest, item: AskItem) -> None:
    try:
        picks, missing = find(item, ask_request.resolution)
        free = putio.free_bytes() if picks else 0
    except (bitmagnet.BitmagnetError, putio.PutioError) as exc:
        item.status, item.note = AskItem.Status.FAILED, str(exc)
        item.save(update_fields=["status", "note"])
        return
    for pick in picks:
        free -= _send(ask_request, item, pick, free)
    item.status = AskItem.Status.DONE if picks else AskItem.Status.NOT_FOUND
    if missing:
        item.note = "Not found: season " + ", ".join(str(season) for season in missing)
    item.save(update_fields=["status", "note"])


def find(item: AskItem, resolution: str) -> tuple[list[picking.Pick], list[int]]:
    """Search the index and choose what to send for one item."""
    if item.kind not in llm.VIDEO_KINDS:
        candidates = _search(item, item.title, year="")
        return picking.pick_by_name(candidates, item.title, item.creator), []

    matches = []
    if item.year:
        matches = _matches(item, item.title, item.year)
        opening = " ".join(item.title.split()[:2])
        if not matches and opening != item.title:
            # Some films go by another name in the index: Sorcerer's Stone is
            # Philosopher's Stone. The year keeps such a short search small.
            matches = _matches(item, opening, item.year)
    if not matches:
        # The model gave no year, or a wrong one. A common title is buried under
        # other shows without it, so take the year from the index and look again.
        matches = _matches(item, item.title, None)
        if matches and matches[0].year:
            matches = _matches(item, item.title, matches[0].year) or matches
    if item.kind == llm.Kind.MOVIE:
        return picking.pick_movie(matches, resolution), []
    return picking.pick_show(matches, item.seasons, resolution)


def _matches(item: AskItem, query: str, year: int | None) -> list[picking.Candidate]:
    candidates = _search(item, query, year=str(year or ""))
    return picking.same_title(candidates, item.title, year or item.year)


def _search(item: AskItem, query: str, *, year: str) -> list[picking.Candidate]:
    # Names in the index carry no "(US)" tag, and !, | and " are search operators.
    query = re.sub(r"\([^)]*\)|[^\w\s'’-]", " ", query)
    search_input = bitmagnet.build_search_input(
        query=" ".join(query.split()),
        content_type=CONTENT_TYPES.get(item.kind, ""),
        year=year,
        limit=SEARCH_LIMIT,
        adult=False,
    )
    return [picking.Candidate.from_item(row) for row in bitmagnet.search(search_input)["items"]]


def _send(ask_request: AskRequest, item: AskItem, pick: picking.Pick, free: int) -> int:
    """Send one pick and record the outcome. Returns the bytes it will use."""
    candidate = pick.candidate
    if item.picks.filter(info_hash=candidate.info_hash).exists():
        return 0  # handled before a restart

    sent = AskPick.objects.filter(item__request=ask_request, status=AskPick.Status.SENT)
    sizes = list(sent.values_list("size", flat=True))
    status, note = AskPick.Status.SKIPPED, ""
    if len(sizes) >= MAX_PICKS_PER_REQUEST:
        note = f"One request sends at most {MAX_PICKS_PER_REQUEST} torrents."
    elif sum(sizes) + candidate.size > MAX_BYTES_PER_REQUEST:
        note = f"One request sends at most {MAX_BYTES_PER_REQUEST // picking.GB} GB."
    elif candidate.size > free:
        note = "Not enough free space on put.io."
    else:
        try:
            services.send_download(
                ask_request.user,
                info_hash=candidate.info_hash,
                title=candidate.name,
                magnet_uri=candidate.magnet_uri,
                content_type=candidate.content_type,
                size=candidate.size,
            )
            status = AskPick.Status.SENT
        except services.DuplicateDownload as exc:
            status, note = AskPick.Status.DUPLICATE, str(exc)
        except putio.PutioError as exc:
            status, note = AskPick.Status.FAILED, str(exc)
    AskPick.objects.create(
        item=item,
        label=pick.label,
        info_hash=candidate.info_hash,
        name=candidate.name,
        size=candidate.size,
        status=status,
        note=note,
    )
    return candidate.size if status == AskPick.Status.SENT else 0
