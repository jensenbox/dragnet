"""From a finished put.io transfer to the Plex disk and the email about it."""

import fcntl
import json
from datetime import timedelta
from importlib import import_module
from pathlib import Path

import pytest
import responses
from django.apps import apps
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.urls import reverse
from django.utils import timezone

from core import arrivals, mail, putio
from core.models import DownloadRequest, PlexSync
from core.tests.test_views import MAGNET

pytestmark = pytest.mark.django_db

PLEX, MOVIES, SHOWRSS, ADULT = 10, 11, 12, 99
FOLDER_ID, FILE_ID = 900, 901
SEND_URL = mail.SEND_URL.format(account="acct")


@pytest.fixture(autouse=True)
def configured(settings, tmp_path):
    settings.PUTIO_OAUTH_TOKEN = "t"
    settings.PLEX_SYNC_TOKEN = "plex-token"
    settings.EMAIL_ACCOUNT_ID = "acct"
    settings.EMAIL_API_TOKEN = "mail-token"
    settings.EMAIL_FROM = "dragnet@example.com"
    settings.EMAIL_REPLY_TO = "person@example.com"
    settings.EMAIL_LOCK_PATH = str(tmp_path / "mail.lock")
    settings.DRAGNET_PUBLIC_URL = "https://dragnet.example.com"
    cache.clear()


@pytest.fixture
def kane():
    return User.objects.create_user("kane", email="kane@example.com")


@pytest.fixture
def net():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        yield mocked


def request_for(user, transfer_id=1, **fields):
    defaults = {
        "info_hash": f"{transfer_id:040d}",
        "title": "Big.Film.2026.1080p",
        "magnet_uri": MAGNET,
        "destination": "plex/curated_movies",
        "content_type": "movie",
        "putio_transfer_id": transfer_id,
    }
    return DownloadRequest.objects.create(user=user, **{**defaults, **fields})


def book_for(user, transfer_id=1, **fields):
    return request_for(
        user,
        transfer_id,
        **{
            "title": "A Book",
            "destination": "unclassified/kane",
            "content_type": "ebook",
            **fields,
        },
    )


def transfer(transfer_id=1, parent=MOVIES, status="COMPLETED", file_id=FOLDER_ID, name="Big Film"):
    return {
        "id": transfer_id,
        "status": status,
        "file_id": file_id,
        "save_parent_id": parent,
        "name": name,
        "size": 5,
    }


def folder(folder_id, name):
    return {"id": folder_id, "file_type": "FOLDER", "name": name}


def list_children(net, parent_id, files):
    net.get(
        putio.FILES_LIST_URL,
        json={"status": "OK", "files": files},
        match=[responses.matchers.query_param_matcher({"parent_id": parent_id, "per_page": 1000})],
    )


BOOK = {"id": FILE_ID, "file_type": "FILE", "name": "a.epub", "size": 5}
PROGRAM = {"id": FILE_ID, "file_type": "FILE", "name": "film.exe", "size": 9}


def mock_putio(net, *transfers, holds=BOOK):
    net.upsert("GET", putio.TRANSFERS_LIST_URL, json={"status": "OK", "transfers": list(transfers)})
    list_children(net, 0, [folder(PLEX, "plex"), folder(ADULT, "adult")])
    list_children(net, PLEX, [folder(MOVIES, "curated_movies"), folder(SHOWRSS, "showrss")])
    list_children(net, FOLDER_ID, [holds])
    net.get(
        putio.FILE_URL.format(id=FOLDER_ID),
        json={"status": "OK", "file": folder(FOLDER_ID, "Name On Disk")},
    )


def mock_mail(net, to="kane@example.com"):
    net.post(SEND_URL, json={"success": True, "result": {"delivered": [to]}})


def sent_mail(net):
    return [json.loads(c.request.body) for c in net.calls if c.request.url == SEND_URL]


def later(**delta):
    """Pretend the last look at put.io was a while ago."""
    PlexSync.objects.update(checked_at=timezone.now() - timedelta(**(delta or {"minutes": 2})))


def post(client, name, body=None, token="plex-token"):
    return client.post(
        reverse(name),
        data=json.dumps(body or {}),
        content_type="application/json",
        headers={"Authorization": f"Bearer {token}"},
    )


# --- what the Plex server is told -------------------------------------------


def test_a_finished_transfer_is_offered_until_a_move_succeeds(net):
    mock_putio(net, transfer(7))
    offer = arrivals.check_in()
    assert offer["run"] is True
    assert offer["transfers"] == [{"id": 7, "path": "curated_movies/Name On Disk", "size": 5}]

    arrivals.report(error="rclone exited 1", transfer_ids=[7], landed_ids=[])
    later()
    assert arrivals.check_in()["run"] is True

    arrivals.report(error="", transfer_ids=[7], landed_ids=[7])
    later()
    assert arrivals.check_in() == {"run": False, "transfers": [], "mail_failing": 0}


def test_an_unfinished_transfer_is_not_offered(net):
    mock_putio(
        net,
        transfer(1, status="DOWNLOADING", file_id=None),
        transfer(2, status="COMPLETING", file_id=None),
    )
    assert arrivals.check_in()["run"] is False


def test_an_automatic_download_nobody_asked_for_is_offered_too(net):
    mock_putio(net, transfer(3, parent=SHOWRSS))
    assert arrivals.check_in()["transfers"][0]["path"] == "showrss/Name On Disk"


def test_adult_and_book_transfers_are_not_offered(net, caplog):
    mock_putio(net, transfer(4, parent=ADULT, name="secret"), transfer(5, parent=555))
    assert arrivals.check_in()["run"] is False
    assert "secret" not in caplog.text
    assert PlexSync.current().moved_transfer_ids == []


def test_a_transfer_already_moved_keeps_its_name(net):
    """The move takes the folder with it, so put.io answers 404 for it."""
    mock_putio(net, transfer(6))
    net.replace("GET", putio.FILE_URL.format(id=FOLDER_ID), json={}, status=404)
    assert arrivals.check_in()["transfers"] == [
        {"id": 6, "path": "curated_movies/Big Film", "size": 5}
    ]


def test_moved_transfers_are_forgotten_once_putio_drops_them(net):
    mock_putio(net, transfer(7), transfer(8))
    arrivals.check_in()
    arrivals.report(error="", transfer_ids=[7, 8], landed_ids=[7])
    mock_putio(net, transfer(8))
    later()
    arrivals.check_in()
    assert PlexSync.current().moved_transfer_ids == [8]


def test_putio_is_asked_at_most_once_a_minute(net):
    mock_putio(net)
    arrivals.check_in()
    arrivals.check_in()
    assert len([c for c in net.calls if "transfers/list" in c.request.url]) == 1


def test_the_button_starts_one_move_at_once(net, client, kane):
    mock_putio(net)
    arrivals.check_in()
    client.force_login(kane)
    client.post(reverse("sync_now"))
    assert arrivals.check_in()["run"] is True
    # The answer may never have arrived, so it stands until a move is reported.
    assert arrivals.check_in()["run"] is True
    assert arrivals.check_in(moving=True)["run"] is False
    arrivals.report(error="", transfer_ids=[], landed_ids=[])
    assert arrivals.check_in()["run"] is False


def test_a_press_during_a_move_gets_a_move_of_its_own(net, client, kane):
    mock_putio(net)
    arrivals.check_in(moving=True)
    client.force_login(kane)
    client.post(reverse("sync_now"))
    arrivals.report(error="", transfer_ids=[], landed_ids=[])
    assert arrivals.check_in()["run"] is True


def test_books_do_not_wait_for_a_long_move(net, kane):
    row = book_for(kane, 7)
    mock_putio(net, transfer(7, parent=555), transfer(8))
    mock_mail(net)
    assert arrivals.check_in(moving=True) == {"run": False, "transfers": [], "mail_failing": 0}
    row.refresh_from_db()
    assert row.notified_at


def test_what_landed_counts_even_when_the_move_failed(net, kane):
    row = request_for(kane, 7)
    mock_putio(net, transfer(7), transfer(8))
    mock_mail(net)
    arrivals.report(error="rclone move exited 1", transfer_ids=[7, 8], landed_ids=[7])
    row.refresh_from_db()
    assert row.notified_at
    assert [t["id"] for t in arrivals.check_in()["transfers"]] == [8]


def test_a_name_putio_did_not_give_is_not_guessed(net):
    mock_putio(net, transfer(7))
    net.replace("GET", putio.FILE_URL.format(id=FOLDER_ID), json={}, status=502)
    assert arrivals.check_in()["run"] is False


def test_a_long_backlog_is_offered_in_parts(net):
    mock_putio(net, *[transfer(pk) for pk in range(1, 121)])
    sizes = []
    for _ in range(4):
        ids = [t["id"] for t in arrivals.check_in()["transfers"]]
        sizes.append(len(ids))
        arrivals.report(error="", transfer_ids=ids, landed_ids=[])
        later()
    assert sizes == [50, 50, 20, 0]


def test_the_button_works_while_putio_is_failing(net, client, kane):
    net.get(putio.TRANSFERS_LIST_URL, status=500)
    client.force_login(kane)
    client.post(reverse("sync_now"))
    assert arrivals.check_in() == {"run": True, "transfers": [], "mail_failing": 0}


def test_the_button_needs_a_login(client):
    assert "/accounts/login/" in client.post(reverse("sync_now"))["Location"]
    assert not PlexSync.objects.exists()


@pytest.mark.parametrize("name", ["api_plex_sync", "api_plex_sync_report"])
def test_the_api_needs_its_own_token(client, settings, name):
    settings.DRAGNET_API_TOKEN = "other-token"
    assert post(client, name, token="other-token").status_code == 401
    settings.PLEX_SYNC_TOKEN = ""
    assert post(client, name, token="").status_code == 503


def test_the_api_carries_a_move_from_offer_to_email(client, net, kane):
    row = request_for(kane, 7)
    mock_putio(net, transfer(7))
    mock_mail(net)
    assert post(client, "api_plex_sync").json()["transfers"][0]["id"] == 7
    assert sent_mail(net) == []
    response = post(client, "api_plex_sync_report", {"error": "", "transfers": [7], "landed": [7]})
    assert response.status_code == 200
    row.refresh_from_db()
    assert row.ready_at and row.notified_at
    assert [m["subject"] for m in sent_mail(net)] == ["Big.Film.2026.1080p is on Plex"]


@pytest.mark.parametrize("body", [{}, {"error": "", "transfers": ["x"], "landed": []}])
def test_a_malformed_report_is_refused(client, body):
    assert post(client, "api_plex_sync_report", body).status_code == 400


# --- when a download counts as ready ----------------------------------------


def test_a_film_is_not_ready_until_it_lands(net, kane):
    row = request_for(kane, 7)
    mock_putio(net, transfer(7))
    mock_mail(net)
    arrivals.check_in()
    arrivals.report(error="", transfer_ids=[7], landed_ids=[])
    row.refresh_from_db()
    assert row.finished_at and row.ready_at is None
    assert sent_mail(net) == []


def test_a_book_is_ready_when_it_can_be_downloaded(net, kane):
    row = book_for(kane, 7)
    mock_putio(net, transfer(7, parent=555))
    mock_mail(net)
    arrivals.check_in()
    row.refresh_from_db()
    assert row.putio_file_id == FILE_ID
    [message] = sent_mail(net)
    assert message["to"] == "kane@example.com"
    assert message["reply_to"] == "person@example.com"
    assert f"https://dragnet.example.com/files/{row.pk}/" in message["text"]
    assert "Send to Kindle" in message["text"]


def test_a_book_deleted_from_putio_is_not_asked_about_again(net, kane):
    row = book_for(kane, 7)
    mock_putio(net, transfer(7, parent=555))
    net.replace("GET", putio.FILE_URL.format(id=FOLDER_ID), json={}, status=404)
    call_command("notify_ready")
    row.refresh_from_db()
    assert row.finished_at and row.ready_at is None


def test_a_putio_hiccup_is_tried_again(net, kane):
    row = book_for(kane, 7)
    mock_putio(net, transfer(7, parent=555))
    net.replace("GET", putio.FILE_URL.format(id=FOLDER_ID), json={}, status=502)
    call_command("notify_ready")
    row.refresh_from_db()
    assert row.finished_at is None


def test_a_book_whose_files_are_not_listed_yet_is_looked_for_again(net, kane):
    row = book_for(kane, 7)
    mock_putio(net, transfer(7, parent=555, file_id=902))
    net.get(
        putio.FILE_URL.format(id=902), json={"status": "OK", "file": folder(902, "Name On Disk")}
    )
    list_children(net, 902, [])
    call_command("notify_ready")
    row.refresh_from_db()
    assert row.finished_at is None

    DownloadRequest.objects.update(created_at=timezone.now() - timedelta(days=4))
    call_command("notify_ready")
    row.refresh_from_db()
    assert row.finished_at and row.ready_at is None


def test_a_report_that_comes_in_meanwhile_is_kept(net, kane, monkeypatch):
    # Newest first: the book is looked at while the film's row is already loaded.
    film = request_for(kane, 8)
    book = book_for(kane, 7)

    def slow_look(_file_id):
        arrivals.report(error="", transfer_ids=[8], landed_ids=[8])
        return {"id": FILE_ID}

    monkeypatch.setattr(putio, "pick_downloadable_file", slow_look)
    mock_mail(net)
    arrivals.settle_downloads({7: transfer(7), 8: transfer(8)})
    film.refresh_from_db()
    book.refresh_from_db()
    assert film.ready_at and book.ready_at


def test_due_emails_go_out_while_putio_is_down(net, kane):
    ready(kane, 1)
    net.get(putio.TRANSFERS_LIST_URL, status=503)
    mock_mail(net)
    with pytest.raises(CommandError):
        call_command("notify_ready")
    assert len(sent_mail(net)) == 1


# --- the email ---------------------------------------------------------------


def ready(user, transfer_id, make=request_for, **fields):
    return make(user, transfer_id, ready_at=timezone.now(), **fields)


def test_nobody_is_mailed_twice(net, kane):
    ready(kane, 1)
    mock_mail(net)
    arrivals.send_due_mail()
    DownloadRequest.objects.update(notified_at=timezone.now() - timedelta(days=1))
    arrivals.send_due_mail()
    assert len(sent_mail(net)) == 1


def test_a_series_is_a_few_emails_not_dozens(net, kane):
    ready(kane, 1)
    mock_mail(net)
    arrivals.send_due_mail()
    for transfer_id in range(2, 12):
        ready(kane, transfer_id, content_type="tv_show", destination="plex/tv_series")
        arrivals.send_due_mail()
    assert len(sent_mail(net)) == 1

    DownloadRequest.objects.filter(pk__isnull=False, notified_at__isnull=False).update(
        notified_at=timezone.now() - timedelta(minutes=31)
    )
    arrivals.send_due_mail()
    assert sent_mail(net)[1]["subject"] == "10 downloads are ready"
    assert not DownloadRequest.objects.filter(notified_at=None).exists()


def test_a_failed_email_is_counted_and_sent_later(net, kane):
    row = ready(kane, 1)
    net.post(SEND_URL, json={"success": False, "errors": [{"code": 10004}]}, status=429)
    arrivals.send_due_mail()
    arrivals.send_due_mail()
    assert len(sent_mail(net)) == 1
    assert arrivals.failing_mail_count() == 1

    DownloadRequest.objects.update(mail_failed_at=timezone.now() - timedelta(minutes=61))
    net.remove("POST", SEND_URL)
    mock_mail(net)
    arrivals.send_due_mail()
    row.refresh_from_db()
    assert row.notified_at and row.mail_failed_at is None
    assert arrivals.failing_mail_count() == 0


def test_an_address_cloudflare_refuses_is_a_failure(net, kane):
    ready(kane, 1)
    net.post(
        SEND_URL,
        json={
            "success": True,
            "result": {"delivered": [], "suppressed_recipients": ["kane@example.com"]},
        },
    )
    arrivals.send_due_mail()
    assert arrivals.failing_mail_count() == 1


def test_an_address_is_the_same_in_any_case(net):
    ready(User.objects.create_user("kane", email="Kane@Example.com"), 1)
    mock_mail(net)
    arrivals.send_due_mail()
    assert arrivals.failing_mail_count() == 0


def test_one_persons_failure_does_not_hold_up_another(net, kane):
    ready(kane, 1)
    other = ready(User.objects.create_user("bo", email="bo@example.com"), 2)
    mock_mail(net, to="bo@example.com")
    arrivals.send_due_mail()
    other.refresh_from_db()
    assert other.notified_at
    assert arrivals.failing_mail_count() == 1


@pytest.mark.parametrize("missing", ["EMAIL_API_TOKEN", "EMAIL_REPLY_TO"])
def test_unconfigured_mail_is_not_sent_and_not_a_failure(net, kane, settings, missing):
    setattr(settings, missing, "")
    ready(kane, 1)
    arrivals.send_due_mail()
    assert arrivals.failing_mail_count() == 0


def test_no_address_and_old_news_are_not_mailed(net, kane):
    ready(User.objects.create_user("claude"), 1)
    request_for(kane, 2, ready_at=timezone.now() - timedelta(days=4))
    arrivals.send_due_mail()
    assert sent_mail(net) == []


def test_only_one_worker_sends_at_a_time(net, kane, settings):
    ready(kane, 1)
    with Path(settings.EMAIL_LOCK_PATH).open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        arrivals.send_due_mail()
    assert sent_mail(net) == []


def test_a_title_cannot_put_markup_in_the_email(net, kane):
    ready(kane, 1, title="<b>Tom</b> & Jerry")
    mock_mail(net)
    arrivals.send_due_mail()
    [message] = sent_mail(net)
    assert "&lt;b&gt;Tom&lt;/b&gt; &amp; Jerry" in message["html"]
    assert "<b>Tom</b> & Jerry" in message["text"]


def test_the_migration_leaves_no_old_request_to_mail(net, kane):
    row = request_for(kane, 7)
    import_module("core.migrations.0007_plex_sync").settle_backlog(apps, None)
    mock_putio(net, transfer(7))
    mock_mail(net)
    arrivals.check_in()
    arrivals.report(error="", transfer_ids=[7], landed_ids=[7])
    row.refresh_from_db()
    assert row.ready_at
    assert sent_mail(net) == []


# --- the history page ---------------------------------------------------------


def history(client, user):
    client.force_login(user)
    return " ".join(client.get(reverse("history")).content.decode().split())


def test_history_says_where_things_are(client, kane):
    now = timezone.now()
    ready(kane, 1, putio_file_id=5)
    PlexSync.objects.create(pk=1, seen_at=now, finished_at=now)
    page = history(client, kane)
    assert "On Plex" in page
    assert "Last moved to Plex" in page
    assert ">Download</a>" not in page

    PlexSync.objects.update(error="rclone exited 1")
    assert "failed: rclone exited 1" in history(client, kane)
    PlexSync.objects.update(moving_since=now)
    assert "Moving to Plex since" in history(client, kane)
    PlexSync.objects.update(seen_at=now - timedelta(minutes=6))
    assert "has not checked in since" in history(client, kane)


def badge(client, user):
    page = history(client, user)
    labels = ["On Plex", "Not a real video", "Downloaded", "Sent", "Failed"]
    return [label for label in labels if f">{label}</span>" in page]


def test_a_normal_film_goes_from_sent_to_downloaded_to_on_plex(client, net, kane):
    request_for(kane, 7)
    assert badge(client, kane) == ["Sent"]
    mock_putio(net, transfer(7))
    arrivals.check_in()
    assert badge(client, kane) == ["Downloaded"]
    arrivals.report(error="", transfer_ids=[7], landed_ids=[7])
    assert badge(client, kane) == ["On Plex"]


def test_a_download_with_no_film_in_it_says_so(client, net, kane):
    row = request_for(kane, 7)
    mock_putio(net, transfer(7))
    mock_mail(net)
    arrivals.check_in()
    arrivals.report(error="", transfer_ids=[7], landed_ids=[])
    assert badge(client, kane) == ["Not a real video"]
    row.refresh_from_db()
    assert row.ready_at is None
    assert sent_mail(net) == []

    # Someone put the real thing there after all.
    arrivals.report(error="", transfer_ids=[], landed_ids=[7])
    assert badge(client, kane) == ["On Plex"]
    row.refresh_from_db()
    assert row.refused_at is None


def test_a_failed_move_refuses_nothing(client, net, kane):
    request_for(kane, 7)
    mock_putio(net, transfer(7))
    arrivals.check_in()
    arrivals.report(error="rclone move exited 1", transfer_ids=[7], landed_ids=[])
    assert badge(client, kane) == ["Downloaded"]


def test_a_film_already_on_plex_is_not_refused_later(client, kane):
    ready(kane, 7)
    arrivals.report(error="", transfer_ids=[7], landed_ids=[])
    assert badge(client, kane) == ["On Plex"]


def test_the_migration_corrects_only_the_one_mistake(client, kane):
    migration = import_module("core.migrations.0008_downloadrequest_refused_at")
    mistake = ready(kane, migration.MISTAKEN_FOR_A_FILM)
    film = ready(kane, 8)
    migration.correct_the_mistake(apps, None)
    mistake.refresh_from_db()
    film.refresh_from_db()
    assert mistake.refused_at
    assert not mistake.ready_at
    assert film.ready_at
    assert not film.refused_at


# --- looking at a suspicious download -----------------------------------------


def check_download(capsys, transfer_id, *flags):
    call_command("check_download", str(transfer_id), *flags)
    return json.loads(capsys.readouterr().out)


def fake_on_putio(net):
    mock_putio(net, transfer(7), holds=PROGRAM)
    list_children(net, MOVIES, [folder(FOLDER_ID, "Big Film"), folder(950, "Other")])
    net.post(putio.FILES_DELETE_URL, json={"status": "OK"})


def deletions(net):
    return [c.request.body for c in net.calls if c.request.url == putio.FILES_DELETE_URL]


def test_a_look_shows_names_and_sizes_and_changes_nothing(net, kane, capsys):
    request_for(kane, 7, finished_at=timezone.now())
    fake_on_putio(net)
    seen = check_download(capsys, 7)
    assert seen["files"] == [{"name": "film.exe", "size": 9}]
    assert [entry["name"] for entry in seen["left_in_folder"]] == ["Big Film", "Other"]
    assert (seen["refused"], seen["changed"]) == (False, False)
    assert deletions(net) == []


def test_a_fake_is_refused_and_then_deleted(net, client, kane, capsys):
    request_for(kane, 7, finished_at=timezone.now())
    fake_on_putio(net)
    with pytest.raises(CommandError, match="only a refused"):
        check_download(capsys, 7, "--delete")
    assert deletions(net) == []

    assert check_download(capsys, 7, "--refuse")["changed"] is True
    assert check_download(capsys, 7, "--refuse")["changed"] is False
    assert badge(client, kane) == ["Not a real video"]
    assert check_download(capsys, 7, "--delete")["changed"] is True
    assert deletions(net) == [f"file_ids={FOLDER_ID}"]


def test_a_download_gone_from_putio_can_still_be_refused(net, kane, capsys):
    request_for(kane, 7, finished_at=timezone.now())
    mock_putio(net)
    list_children(net, MOVIES, [])
    seen = check_download(capsys, 7, "--refuse")
    assert (seen["on_putio"], seen["refused"]) == (False, True)
    assert check_download(capsys, 7, "--delete")["changed"] is False


def test_a_film_on_plex_and_an_unfinished_one_are_not_refused(net, kane, capsys):
    ready(kane, 7)
    request_for(kane, 8)
    book_for(kane, 9)
    fake_on_putio(net)
    for transfer_id, reason in ((7, "on Plex"), (8, "not finished"), (9, "not a Plex-bound")):
        with pytest.raises(CommandError, match=reason):
            check_download(capsys, transfer_id, "--refuse")


def test_history_has_no_button_when_no_plex_server_is_set_up(client, kane, settings):
    settings.PLEX_SYNC_TOKEN = ""
    assert "Sync to Plex now" not in history(client, kane)
