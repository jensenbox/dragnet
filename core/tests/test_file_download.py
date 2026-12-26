"""Choosing the file to hand over, and the link that hands it over."""

import pytest
import responses
from django.contrib.auth.models import Permission, User
from django.urls import reverse

from core import putio
from core.models import DownloadRequest
from core.tests.test_views import MAGNET

pytestmark = pytest.mark.django_db

FOLDER_ID = 900
FILE_ID = 901


@pytest.fixture
def requester():
    return User.objects.create_user("kane", email="kane@example.com", password="pw")


@pytest.fixture
def row(requester):
    return DownloadRequest.objects.create(
        user=requester,
        info_hash="a" * 40,
        title="Red Sky Mourning",
        magnet_uri=MAGNET,
        destination="unclassified/kane",
        content_type="ebook",
        putio_transfer_id=555,
    )


# --- the picker ------------------------------------------------------------


@responses.activate
def test_picker_descends_the_folder_and_prefers_a_readable_format(settings):
    """The EPUB matters; the cover art and readme shipped beside it do not."""
    settings.PUTIO_OAUTH_TOKEN = "t"
    responses.get(
        putio.FILE_URL.format(id=FOLDER_ID),
        json={"status": "OK", "file": {"id": FOLDER_ID, "file_type": "FOLDER", "name": "pack"}},
    )
    responses.get(
        putio.FILES_LIST_URL,
        json={
            "status": "OK",
            "files": [
                {"id": 1, "file_type": "FILE", "name": "cover.jpg", "size": 9_000_000},
                {"id": 2, "file_type": "FILE", "name": "readme.txt", "size": 100},
                {"id": 3, "file_type": "FILE", "name": "book.epub", "size": 4_000_000},
            ],
        },
    )
    assert putio.pick_downloadable_file(FOLDER_ID)["id"] == 3


@responses.activate
def test_picker_falls_back_to_the_largest_file(settings):
    """No readable format present — a video or a lone archive. Biggest wins."""
    settings.PUTIO_OAUTH_TOKEN = "t"
    responses.get(
        putio.FILE_URL.format(id=FOLDER_ID),
        json={"status": "OK", "file": {"id": FOLDER_ID, "file_type": "FOLDER", "name": "pack"}},
    )
    responses.get(
        putio.FILES_LIST_URL,
        json={
            "status": "OK",
            "files": [
                {"id": 1, "file_type": "FILE", "name": "sample.mkv", "size": 1_000},
                {"id": 2, "file_type": "FILE", "name": "movie.mkv", "size": 9_000_000},
            ],
        },
    )
    assert putio.pick_downloadable_file(FOLDER_ID)["id"] == 2


# --- the download link -----------------------------------------------------


def test_download_requires_login(client, row):
    response = client.get(reverse("file_download", args=[row.pk]))
    assert response.status_code == 302
    assert "/accounts/login/" in response["Location"]


@responses.activate
def test_download_redirects_to_a_signed_putio_url(client, row, requester, settings):
    settings.PUTIO_OAUTH_TOKEN = "t"
    row.putio_file_id = FILE_ID
    row.save()
    client.force_login(requester)
    responses.get(
        putio.FILE_DOWNLOAD_URL.format(id=FILE_ID),
        json={"status": "OK", "url": "https://s1.put.io/download/901?u=sig"},
    )
    response = client.get(reverse("file_download", args=[row.pk]))
    assert response.status_code == 302
    assert response["Location"] == "https://s1.put.io/download/901?u=sig"


def test_download_of_an_unresolved_row_redirects_with_a_message(client, row, requester):
    client.force_login(requester)
    response = client.get(reverse("file_download", args=[row.pk]), follow=True)
    assert b"isn&#x27;t ready yet" in response.content


@responses.activate
def test_download_reports_a_putio_failure_rather_than_500ing(client, row, requester, settings):
    settings.PUTIO_OAUTH_TOKEN = "t"
    row.putio_file_id = FILE_ID
    row.save()
    client.force_login(requester)
    responses.get(putio.FILE_DOWNLOAD_URL.format(id=FILE_ID), json={"status": "ERROR"}, status=404)
    response = client.get(reverse("file_download", args=[row.pk]), follow=True)
    assert b"could not provide that file" in response.content


def test_download_hides_legacy_adult_rows_from_the_family(client, requester, settings):
    """Adult sends write no row at all now, but a legacy one must not be
    fetchable by someone without the permission."""
    adult_row = DownloadRequest.objects.create(
        user=requester,
        info_hash="c" * 40,
        title="secret",
        magnet_uri=MAGNET,
        destination=settings.PUTIO_ADULT_FOLDER,
        putio_file_id=FILE_ID,
    )
    client.force_login(requester)
    assert client.get(reverse("file_download", args=[adult_row.pk])).status_code == 404

    requester.user_permissions.add(Permission.objects.get(codename="view_adult_content"))
    requester = User.objects.get(pk=requester.pk)  # drop the cached permissions
    client.force_login(requester)
    # Now visible: it gets past the 404 and fails on put.io instead.
    assert client.get(reverse("file_download", args=[adult_row.pk])).status_code != 404
