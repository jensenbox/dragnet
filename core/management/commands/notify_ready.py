"""Record finished downloads and send the emails that are due.

The Plex server's check-ins already do this about once a minute. The hourly cron
(deploy/notify-ready.sh) is for when that server is down: books do not need it.
"""

from django.core.management.base import BaseCommand

from core import arrivals, putio


class Command(BaseCommand):
    help = "Record finished put.io downloads and email whoever asked for them."

    def handle(self, *args, **options):
        arrivals.settle_downloads(putio.list_finished_transfers())
        arrivals.send_due_mail()
