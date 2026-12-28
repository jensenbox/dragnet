"""Look at one Plex-bound download, by file name and size only.

Nothing is opened or fetched: a fake film carries a program. Prints JSON, with
"changed" for whoever runs it from Ansible.
"""

import json
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core import arrivals, putio
from core.models import DownloadRequest


class Command(BaseCommand):
    help = "Show what a Plex-bound download holds on put.io, and refuse or delete a fake."

    def add_arguments(self, parser):
        parser.add_argument("transfer_id", type=int)
        action = parser.add_mutually_exclusive_group()
        action.add_argument(
            "--refuse", action="store_true", help='label it "Not a real video" on the History page'
        )
        action.add_argument(
            "--delete", action="store_true", help="delete a refused download from put.io"
        )

    def handle(self, *args, transfer_id: int, refuse: bool, delete: bool, **options):
        row = DownloadRequest.objects.filter(
            putio_transfer_id=transfer_id, status=DownloadRequest.Status.SENT
        ).first()
        if row is None or not row.goes_to_plex:
            raise CommandError(f"transfer {transfer_id} is not a Plex-bound download of ours")

        try:
            entry, left = _on_putio(row)
            files = _files(entry) if entry else []
            changed = False
            if refuse:
                changed = _refuse(row)
            elif delete and entry:
                if not row.refused_at:
                    raise CommandError("only a refused download is deleted")
                putio.delete_file(entry["id"])
                changed = True
        except putio.PutioError as exc:
            raise CommandError(f"put.io: {exc}") from exc

        row.refresh_from_db()
        self.stdout.write(
            json.dumps(
                {
                    "request": row.pk,
                    "finished": row.finished_at is not None,
                    "on_plex": row.ready_at is not None,
                    "refused": row.refused_at is not None,
                    "on_putio": entry is not None,
                    "files": files,
                    "left_in_folder": left,
                    "changed": changed,
                },
                indent=2,
            )
        )


def _refuse(row: DownloadRequest) -> bool:
    if row.ready_at:
        raise CommandError("it is on Plex")
    if not row.finished_at:
        raise CommandError("put.io has not finished it")
    return bool(
        DownloadRequest.objects.filter(pk=row.pk, ready_at=None, refused_at=None).update(
            refused_at=timezone.now()
        )
    )


def _on_putio(row: DownloadRequest) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """The download's own file or folder, and everything in the folder it was sent to.

    A move takes all but programs, so what stays in that folder was refused.
    """
    name = row.destination.partition("/")[2]
    parents = [pk for pk, folder in arrivals._plex_folders().items() if folder == name]
    left = [entry for parent in parents for entry in putio.list_folder(parent)]
    transfer = putio.list_finished_transfers().get(row.putio_transfer_id)
    own = next((entry for entry in left if transfer and entry["id"] == transfer["file_id"]), None)
    return own, [{"name": entry["name"], "size": entry.get("size")} for entry in left]


def _files(entry: dict[str, Any]) -> list[dict[str, Any]]:
    if entry["file_type"] != "FOLDER":
        return [{"name": entry["name"], "size": entry.get("size")}]
    return [found for child in putio.list_folder(entry["id"]) for found in _files(child)]
