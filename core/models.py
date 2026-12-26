from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone


class DownloadRequest(models.Model):
    """A torrent a family member sent to put.io."""

    class Status(models.TextChoices):
        SENT = "sent", "Sent to put.io"
        FAILED = "failed", "Failed"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="download_requests",
    )
    info_hash = models.CharField(max_length=40, db_index=True)
    title = models.CharField(max_length=1024)
    size = models.BigIntegerField(null=True, blank=True)
    magnet_uri = models.TextField()
    destination = models.CharField(max_length=255, blank=True, default="")
    # The bitmagnet contentType this was sent as. Stored because `destination`
    # alone can't answer "who downloaded which book" — every unclassified type
    # shares one folder root, so ebooks, music and games look identical in the
    # log. Blank for rows written before this field existed, and for torrents
    # bitmagnet could not classify.
    content_type = models.CharField(max_length=32, blank=True, default="")
    putio_transfer_id = models.BigIntegerField(null=True, blank=True)
    # The single downloadable file chosen out of the finished transfer. Null
    # until the transfer completes and notify_ready resolves it — put.io wraps
    # even single-file torrents in a folder, so this is not the transfer's own
    # file id. Stays null forever if put.io has since dropped the file.
    putio_file_id = models.BigIntegerField(null=True, blank=True)
    # put.io has finished with it, so it is not looked at again.
    finished_at = models.DateTimeField(null=True, blank=True)
    # The person can have it: it is on the Plex server, or can be downloaded.
    ready_at = models.DateTimeField(null=True, blank=True)
    # Set once the email saying so has gone out, so nobody is mailed twice.
    notified_at = models.DateTimeField(null=True, blank=True)
    mail_failed_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.SENT)
    error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        permissions = [
            ("view_adult_content", "Can browse and send adult content"),
        ]

    @property
    def sender_label(self) -> str:
        """Short name for the log. Cloudflare Access provisions family accounts
        with the email address as the username, and a column full of
        kanequinton@gmail.com is wide enough to push the action column off the
        right of the page. The full address stays in the cell's title attribute
        and is still what the sender filter matches on."""
        return (self.user.email or self.user.username).split("@")[0]

    @property
    def goes_to_plex(self) -> bool:
        return self.destination.startswith(f"{settings.PUTIO_BASE_FOLDER}/")

    def __str__(self):
        return f"{self.title} ({self.get_status_display()})"


class PlexSync(models.Model):
    """The state of the move from put.io to the Plex server. One row."""

    # Someone pressed "Sync to Plex now" and the Plex server has not seen it yet.
    requested_at = models.DateTimeField(null=True, blank=True)
    # When the Plex server last asked, and when put.io was last asked for it.
    seen_at = models.DateTimeField(null=True, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True, default="")
    # Finished put.io transfers a successful move has already covered.
    moved_transfer_ids = models.JSONField(default=list, blank=True)

    SILENT_AFTER = timedelta(minutes=5)
    LONGEST_MOVE = timedelta(hours=6)

    @classmethod
    def current(cls) -> "PlexSync":
        return cls.objects.get_or_create(pk=1)[0]

    @property
    def is_moving(self) -> bool:
        if not self.started_at or timezone.now() - self.started_at > self.LONGEST_MOVE:
            return False
        return not self.finished_at or self.finished_at < self.started_at

    @property
    def is_silent(self) -> bool:
        """The Plex server has stopped asking. It does not ask while it moves."""
        if self.is_moving:
            return False
        return not self.seen_at or timezone.now() - self.seen_at > self.SILENT_AFTER

    def __str__(self):
        return "Plex sync"


class AskRequest(models.Model):
    """A typed request, such as "all seasons of Friends", worked through in the background."""

    class Status(models.TextChoices):
        QUEUED = "queued", "Waiting"
        RUNNING = "running", "Working"
        DONE = "done", "Finished"
        FAILED = "failed", "Failed"

    UNFINISHED = (Status.QUEUED, Status.RUNNING)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ask_requests"
    )
    prompt = models.CharField(max_length=300)
    # A bitmagnet resolution such as V1080p; blank when no quality was asked for.
    resolution = models.CharField(max_length=16, blank=True, default="")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def is_unfinished(self) -> bool:
        return self.status in self.UNFINISHED

    def __str__(self):
        return self.prompt


class AskItem(models.Model):
    """One film, show, book or album the language model read out of a request."""

    class Status(models.TextChoices):
        PENDING = "pending", "Looking"
        DONE = "done", "Done"
        NOT_FOUND = "not_found", "Not found"
        FAILED = "failed", "Failed"

    request = models.ForeignKey(AskRequest, on_delete=models.CASCADE, related_name="items")
    kind = models.CharField(max_length=16)
    title = models.CharField(max_length=200)
    creator = models.CharField(max_length=100, blank=True, default="")
    year = models.PositiveSmallIntegerField(null=True, blank=True)
    # As llm.normalize_seasons leaves it; blank unless a TV show.
    seasons = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    note = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["pk"]

    @property
    def seasons_label(self) -> str:
        if self.seasons.startswith("last "):
            return f"latest {self.seasons[5:]} seasons"
        return {"": "", "all": "all seasons", "last": "latest season"}.get(
            self.seasons, "season " + self.seasons.replace(",", ", ")
        )

    def __str__(self):
        return self.title


class AskPick(models.Model):
    """One torrent chosen for an item, and what happened to it."""

    class Status(models.TextChoices):
        PENDING = "pending", "Waiting"
        SENT = "sent", "Sent"
        DUPLICATE = "duplicate", "Already sent"
        SKIPPED = "skipped", "Skipped"
        FAILED = "failed", "Failed"

    item = models.ForeignKey(AskItem, on_delete=models.CASCADE, related_name="picks")
    label = models.CharField(max_length=100, blank=True, default="")
    info_hash = models.CharField(max_length=40)
    name = models.CharField(max_length=1024)
    magnet_uri = models.TextField(default="")
    content_type = models.CharField(max_length=32, blank=True, default="")
    size = models.BigIntegerField(default=0)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    note = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["item", "info_hash"], name="one_pick_per_torrent")
        ]

    def __str__(self):
        return self.name
