"""Record finished downloads and send the emails that are due.

The Plex server's check-ins already do this about once a minute. The hourly cron
(deploy/notify-ready.sh) is for when that server is down: books do not need it.
"""

from django.core.management.base import BaseCommand, CommandError

from core import arrivals, putio


class Command(BaseCommand):
    help = "Record finished put.io downloads and email whoever asked for them."

    def handle(self, *args, **options):
        try:
            arrivals.settle_downloads(putio.list_finished_transfers())
        except putio.PutioError as exc:
            raise CommandError(f"could not ask put.io what has finished: {exc}") from exc
        finally:
            # Emails already due do not need put.io.
            arrivals.send_due_mail()
