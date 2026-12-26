"""From "put.io has finished it" to "the person has it, and knows".

The Plex server runs the move, because the files end up on its disk. It asks
check_in() every few seconds whether there is anything to move, moves, and
report()s what landed. A transfer stays on the list until a move that was told
about it succeeds, so a crash, a failed move or a lost report only means it is
offered again; moving something already moved does nothing.

Adult transfers are ignored by folder and never recorded, here or in the log.
"""

import fcntl
import logging
from collections import defaultdict
from datetime import timedelta
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db.models import Max
from django.template.loader import render_to_string
from django.utils import timezone

from . import mail, putio
from .models import DownloadRequest, PlexSync

logger = logging.getLogger(__name__)

# The Plex server asks every few seconds, for the sake of the button. put.io is
# asked for its transfers no more often than this.
CHECK_EVERY = timedelta(seconds=55)
FOLDER_CACHE_SECONDS = 3600

# A person gets the first email at once, and then whatever else has arrived in
# one email per interval: a request for a whole series is dozens of downloads.
MAIL_EVERY = timedelta(minutes=30)
MAIL_RETRY_AFTER = timedelta(hours=1)
# Later than this, news of a download is no news.
MAIL_WITHIN = timedelta(days=3)


def check_in() -> dict[str, Any]:
    """Answer the Plex server: whether to move now, and what has finished.

    Saying yes counts as the move having started.
    """
    now = timezone.now()
    sync = PlexSync.current()
    was_requested = sync.requested_at is not None
    PlexSync.objects.filter(pk=sync.pk).update(seen_at=now)

    pending: list[dict[str, Any]] = []
    if was_requested or not sync.checked_at or now - sync.checked_at > CHECK_EVERY:
        PlexSync.objects.filter(pk=sync.pk).update(checked_at=now)
        try:
            finished = putio.list_finished_transfers()
            settle_downloads(finished)
            pending = _pending_moves(sync, finished)
        except putio.PutioError as exc:
            # A move that was asked for does not need the list.
            logger.warning("could not ask put.io what has finished: %s", exc)
        send_due_mail()

    run = was_requested or bool(pending)
    if run:
        PlexSync.objects.filter(pk=sync.pk).update(started_at=now)
        if was_requested:
            # Only the request answered here; a newer one still gets its own move.
            PlexSync.objects.filter(pk=sync.pk, requested_at=sync.requested_at).update(
                requested_at=None
            )
    return {"run": run, "transfers": pending, "mail_failing": failing_mail_count()}


def report(*, error: str, transfer_ids: list[int], landed_ids: list[int]) -> None:
    """Record how a move went. `landed_ids` are the transfers now on the Plex disk."""
    now = timezone.now()
    sync = PlexSync.current()
    sync.finished_at = now
    sync.error = error[:500]
    fields = ["finished_at", "error"]
    if not error:
        sync.moved_transfer_ids = sorted({*sync.moved_transfer_ids, *transfer_ids})
        fields.append("moved_transfer_ids")
        DownloadRequest.objects.filter(
            putio_transfer_id__in=landed_ids,
            status=DownloadRequest.Status.SENT,
            ready_at=None,
        ).update(ready_at=now, finished_at=now)
    sync.save(update_fields=fields)
    send_due_mail()


def _pending_moves(sync: PlexSync, finished: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    """Finished transfers in the Plex folders that no successful move has covered."""
    still_listed = [pk for pk in sync.moved_transfer_ids if pk in finished]
    if still_listed != sync.moved_transfer_ids:
        PlexSync.objects.filter(pk=sync.pk).update(moved_transfer_ids=still_listed)
    folders = _plex_folders()
    return [
        {"id": pk, "path": f"{folders[transfer['save_parent_id']]}/{_entry_name(transfer)}"}
        for pk, transfer in finished.items()
        if transfer.get("save_parent_id") in folders and pk not in still_listed
    ]


def _plex_folders() -> dict[int, str]:
    """Id to name of the folders that are moved to the Plex server."""
    folders = cache.get("plex_folders")
    if not folders:
        base = next(
            (
                entry["id"]
                for entry in putio.list_folder(0)
                if entry["file_type"] == "FOLDER" and entry["name"] == settings.PUTIO_BASE_FOLDER
            ),
            None,
        )
        if base is None:
            return {}
        folders = {
            entry["id"]: entry["name"]
            for entry in putio.list_folder(base)
            if entry["file_type"] == "FOLDER"
        }
        cache.set("plex_folders", folders, FOLDER_CACHE_SECONDS)
    return folders


def _entry_name(transfer: dict[str, Any]) -> str:
    """What the finished transfer is called on disk."""
    try:
        return putio.get_file(transfer["file_id"])["name"]
    except putio.PutioError:
        # An earlier move already took it. The transfer has the same name.
        return transfer["name"]


def settle_downloads(finished: dict[int, dict[str, Any]]) -> None:
    """Record which requested downloads put.io has finished.

    A film or show is not ready until it is on the Plex server. Anything else is
    ready once there is a file to download.
    """
    now = timezone.now()
    rows = DownloadRequest.objects.filter(
        status=DownloadRequest.Status.SENT, finished_at=None, putio_transfer_id__in=list(finished)
    )
    for row in rows:
        if not row.goes_to_plex:
            try:
                chosen = putio.pick_downloadable_file(finished[row.putio_transfer_id]["file_id"])
            except putio.PutioError as exc:
                if exc.status_code != 404:
                    logger.warning("could not look for the file of request %s: %s", row.pk, exc)
                    continue
                chosen = None  # deleted from put.io
            if chosen:
                row.putio_file_id = chosen["id"]
                row.ready_at = now
        row.finished_at = now
        row.save(update_fields=["finished_at", "putio_file_id", "ready_at"])


def _due_mail():
    return (
        DownloadRequest.objects.filter(
            status=DownloadRequest.Status.SENT,
            notified_at=None,
            ready_at__gte=timezone.now() - MAIL_WITHIN,
        )
        .exclude(user__email="")
        .select_related("user")
    )


def failing_mail_count() -> int:
    return _due_mail().exclude(mail_failed_at=None).count()


def send_due_mail() -> None:
    """Tell people what has arrived for them, unless another worker is doing so."""
    if not mail.is_configured():
        return
    with Path(settings.EMAIL_LOCK_PATH).open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        by_user = defaultdict(list)
        for row in _due_mail().order_by("ready_at", "pk"):
            by_user[row.user].append(row)
        for user, rows in by_user.items():
            _mail_person(user, rows)


def _mail_person(user, rows: list[DownloadRequest]) -> None:
    now = timezone.now()
    failed_at = max((row.mail_failed_at for row in rows if row.mail_failed_at), default=None)
    if failed_at and now - failed_at < MAIL_RETRY_AFTER:
        return
    last_mail = user.download_requests.aggregate(last=Max("notified_at"))["last"]
    if last_mail and now - last_mail < MAIL_EVERY:
        return

    due = DownloadRequest.objects.filter(pk__in=[row.pk for row in rows])
    context = {
        "on_plex": [row for row in rows if row.goes_to_plex],
        "downloads": [row for row in rows if not row.goes_to_plex],
        "has_ebook": any(row.content_type == "ebook" for row in rows),
        "base_url": settings.DRAGNET_PUBLIC_URL.rstrip("/"),
    }
    try:
        mail.send(
            to=user.email,
            subject=_subject(rows),
            text_body=render_to_string("core/email/ready.txt", context),
            html_body=render_to_string("core/email/ready.html", context),
        )
    except mail.EmailError as exc:
        logger.warning("could not mail user %s: %s", user.pk, exc)
        due.update(mail_failed_at=now)
        return
    due.update(notified_at=now, mail_failed_at=None)


def _subject(rows: list[DownloadRequest]) -> str:
    if len(rows) > 1:
        return f"{len(rows)} downloads are ready"
    title = " ".join(rows[0].title.split())[:120]
    if rows[0].goes_to_plex:
        return f"{title} is on Plex"
    return f"Your download is ready: {title}"
