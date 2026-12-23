import fcntl
import json

import pytest
import responses
from django.contrib.auth.models import User
from django.urls import reverse

from core import ask, bitmagnet, llm, picking, putio, services
from core.llm import Kind, PlannedItem
from core.models import AskItem, AskPick, AskRequest, DownloadRequest
from core.tests.test_bitmagnet import GRAPHQL_URL, search_payload
from core.tests.test_picking import make

pytestmark = pytest.mark.django_db


@pytest.fixture
def user(client):
    user = User.objects.create_user("alice", password="test-password")
    client.force_login(user)
    return user


@pytest.fixture(autouse=True)
def ask_settings(settings, tmp_path):
    settings.ASK_LLM_URL = "http://llm.test"
    settings.ASK_LOCK_PATH = str(tmp_path / "ask.lock")


@pytest.fixture
def started(monkeypatch):
    """Replace the background thread and count how often it would start."""
    calls = []
    monkeypatch.setattr(ask, "start", lambda: calls.append(1))
    return calls


@pytest.fixture
def world(monkeypatch):
    """A model, an index and a put.io that each test can bend."""

    class World:
        plan = [PlannedItem(Kind.MOVIE, "Dune", "", 2021, "")]
        rows = [make("dune", title="Dune", year=2021)]
        free = 1000 * picking.GB
        sent = []
        searches = []

    world = World()
    world.sent, world.searches = [], []

    def matches(item, query, *, year):
        world.searches.append((query, year))
        return world.rows

    def send(user, **kwargs):
        world.sent.append(kwargs)

    monkeypatch.setattr(llm, "plan", lambda prompt: world.plan)
    monkeypatch.setattr(ask, "_search", matches)
    monkeypatch.setattr(putio, "free_bytes", lambda: world.free)
    monkeypatch.setattr(services, "send_download", send)
    return world


def run(user, prompt="get me dune"):
    ask_request = AskRequest.objects.create(user=user, prompt=prompt)
    ask.run_pending()
    ask_request.refresh_from_db()
    return ask_request


def statuses(ask_request):
    picks = AskPick.objects.filter(item__request=ask_request)
    return [(pick.name, pick.status) for pick in picks]


def test_a_request_is_planned_picked_and_sent(user, world):
    ask_request = run(user)
    assert ask_request.status == AskRequest.Status.DONE
    assert ask_request.items.get().status == AskItem.Status.DONE
    assert statuses(ask_request) == [("dune", AskPick.Status.SENT)]
    assert [sent["info_hash"] for sent in world.sent] == ["dune"]


def test_a_missing_year_is_taken_from_the_index(user, world):
    world.plan = [PlannedItem(Kind.MOVIE, "Dune", "", None, "")]
    run(user)
    assert world.searches == [("Dune", ""), ("Dune", "2021")]
    assert len(world.sent) == 1


def test_a_film_filed_under_another_name_is_found_by_its_first_words(user, world, monkeypatch):
    world.plan = [PlannedItem(Kind.MOVIE, "Harry Potter and the Sorcerer's Stone", "", 2001, "")]
    film = make("hp", title="Harry Potter and the Philosopher's Stone", year=2001)
    monkeypatch.setattr(
        ask, "_search", lambda item, query, *, year: [film] if query == "Harry Potter" else []
    )
    assert statuses(run(user)) == [("hp", AskPick.Status.SENT)]


@responses.activate
def test_search_text_suits_the_index(user):
    index = responses.post(GRAPHQL_URL, json=search_payload([]))
    item = AskItem(kind=Kind.TV_SHOW, title="Grey's Anatomy: The Office (US)")
    ask._search(item, item.title, year="2005")
    query = json.loads(index.calls[0].request.body)["variables"]["input"]["queryString"]
    assert query == "Grey's Anatomy The Office"


def test_a_duplicate_is_reported_not_forced(user, world, monkeypatch):
    earlier = DownloadRequest.objects.create(user=user, title="dune", info_hash="dune")

    def duplicate(user, **kwargs):
        raise services.DuplicateDownload(earlier)

    monkeypatch.setattr(services, "send_download", duplicate)
    assert statuses(run(user)) == [("dune", AskPick.Status.DUPLICATE)]


def test_one_failed_send_does_not_stop_the_rest(user, world, monkeypatch):
    world.plan = [PlannedItem(Kind.TV_SHOW, "Friends", "", 1994, "all")]
    world.rows = [make("s1", seasons={1: ()}), make("s2", seasons={2: ()})]

    def flaky(user, **kwargs):
        if kwargs["info_hash"] == "s1":
            raise putio.PutioError("put.io said no")

    monkeypatch.setattr(services, "send_download", flaky)
    assert statuses(run(user)) == [("s1", AskPick.Status.FAILED), ("s2", AskPick.Status.SENT)]


def test_a_full_account_stops_sends(user, world):
    world.free = picking.GB
    assert statuses(run(user)) == [("dune", AskPick.Status.SKIPPED)]
    assert world.sent == []


def test_a_request_stays_under_its_size_limit(user, world, monkeypatch):
    monkeypatch.setattr(ask, "MAX_BYTES_PER_REQUEST", 8 * picking.GB)
    world.plan = [PlannedItem(Kind.TV_SHOW, "Friends", "", 1994, "all")]
    world.rows = [make("s1", seasons={1: ()}), make("s2", seasons={2: ()})]
    assert statuses(run(user)) == [("s1", AskPick.Status.SENT), ("s2", AskPick.Status.SKIPPED)]


def test_free_space_is_shared_by_every_title(user, world):
    world.free = 8 * picking.GB
    world.plan = [PlannedItem(Kind.MOVIE, title, "", 2021, "") for title in ("Dune", "Luca")]
    world.rows = [make("dune", title="Dune", year=2021), make("luca", title="Luca", year=2021)]
    assert statuses(run(user)) == [("dune", AskPick.Status.SENT), ("luca", AskPick.Status.SKIPPED)]


def test_a_year_that_is_one_off_finds_the_right_part(user, world, monkeypatch):
    world.plan = [PlannedItem(Kind.MOVIE, "Deathly Hallows: Part 2", "", 2010, "")]
    parts = [
        make("one", title="Deathly Hallows: Part 1", year=2010, seeders=900),
        make("two", title="Deathly Hallows: Part 2", year=2011),
    ]
    monkeypatch.setattr(
        ask, "_search", lambda item, query, *, year: [p for p in parts if year in ("", str(p.year))]
    )
    assert statuses(run(user)) == [("two", AskPick.Status.SENT)]


def test_loose_episodes_and_a_full_list_are_mentioned(user, world, monkeypatch):
    monkeypatch.setattr(llm, "MAX_ITEMS", 1)
    world.plan = [PlannedItem(Kind.TV_SHOW, "Friends", "", 1994, "1,2")]
    world.rows = [make("s2e5", size=1, seasons={2: (5,)})]
    note = run(user).items.get().note
    assert "at most 1 titles" in note
    assert "Not found: season 1." in note
    assert "S02 came as single episodes" in note


@responses.activate
def test_games_are_looked_for_under_software(user):
    index = responses.post(GRAPHQL_URL, json=search_payload([]))
    ask._search(AskItem(kind=Kind.GAME, title="Stardew Valley"), "Stardew Valley", year="")
    facets = json.loads(index.calls[0].request.body)["variables"]["input"]["facets"]
    assert facets["contentType"] == {"filter": ["software"]}


def test_other_things_are_never_a_film(user, world):
    world.plan = [PlannedItem(Kind.OTHER, "Dune", "", None, "")]
    assert run(user).items.get().status == AskItem.Status.NOT_FOUND


@responses.activate
def test_a_long_show_is_read_to_its_last_page(user):
    payloads = [search_payload([]) for _ in range(2)]
    payloads[0]["data"]["torrentContent"]["search"]["hasNextPage"] = True
    payloads[1]["data"]["torrentContent"]["search"]["hasNextPage"] = False
    for payload in payloads:
        responses.post(GRAPHQL_URL, json=payload)
    ask._search(AskItem(kind=Kind.TV_SHOW, title="Friends"), "Friends", year="")
    assert len(responses.calls) == 2


@pytest.mark.parametrize("error", [bitmagnet.BitmagnetError("timed out"), ValueError("not JSON")])
def test_a_failed_search_fails_that_item_only(user, world, monkeypatch, error):
    world.plan = [
        PlannedItem(Kind.MOVIE, "Broken", "", 2020, ""),
        PlannedItem(Kind.MOVIE, "Dune", "", 2021, ""),
    ]
    search = ask._search

    def flaky(item, query, *, year):
        if item.title == "Broken":
            raise error
        return search(item, query, year=year)

    monkeypatch.setattr(ask, "_search", flaky)
    ask_request = run(user)
    assert [item.status for item in ask_request.items.all()] == ["failed", "done"]
    assert ask_request.status == AskRequest.Status.DONE


def test_a_restart_does_not_plan_or_send_twice(user, world):
    ask_request = AskRequest.objects.create(
        user=user, prompt="dune", status=AskRequest.Status.RUNNING
    )
    item = AskItem.objects.create(request=ask_request, kind=Kind.MOVIE, title="Dune", year=2021)
    AskPick.objects.create(item=item, info_hash="dune", name="dune", status=AskPick.Status.SENT)
    ask.run_pending()
    ask_request.refresh_from_db()
    assert ask_request.status == AskRequest.Status.DONE
    assert ask_request.items.count() == 1
    assert world.sent == []


def test_a_restart_sends_the_picks_already_chosen(user, world):
    ask_request = AskRequest.objects.create(
        user=user, prompt="dune", status=AskRequest.Status.RUNNING
    )
    item = AskItem.objects.create(request=ask_request, kind=Kind.MOVIE, title="Dune", year=2021)
    AskPick.objects.create(item=item, info_hash="chosen", name="chosen")
    ask.run_pending()
    assert statuses(ask_request) == [("chosen", AskPick.Status.SENT)]
    assert world.searches == []


def test_an_unexpected_error_does_not_block_the_queue(user, world, monkeypatch):
    def plan(prompt):
        if prompt == "bad":
            raise RuntimeError("boom")
        return world.plan

    monkeypatch.setattr(llm, "plan", plan)
    bad = AskRequest.objects.create(user=user, prompt="bad")
    good = run(user)
    bad.refresh_from_db()
    assert (bad.status, good.status) == (AskRequest.Status.FAILED, AskRequest.Status.DONE)


def test_a_model_that_is_down_is_shown(client, user, world, monkeypatch):
    def down(prompt):
        raise llm.ModelError("The desktop it runs on may be off.")

    monkeypatch.setattr(llm, "plan", down)
    ask_request = run(user)
    page = client.get(reverse("ask_detail", args=[ask_request.pk]))
    assert "The desktop it runs on may be off." in page.content.decode()


def test_only_one_worker_drains_the_queue(user, world, settings):
    with open(settings.ASK_LOCK_PATH, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert run(user).status == AskRequest.Status.QUEUED
    assert world.sent == []


def test_posting_a_prompt_queues_it(client, user, started):
    response = client.post(reverse("ask"), {"prompt": " all of friends "})
    ask_request = AskRequest.objects.get()
    assert (ask_request.prompt, ask_request.user) == ("all of friends", user)
    assert response["Location"] == reverse("ask_detail", args=[ask_request.pk])
    assert started


@pytest.mark.parametrize("prompt", ["", "x" * 301])
def test_a_bad_prompt_is_refused(client, user, started, prompt):
    assert client.post(reverse("ask"), {"prompt": prompt}).status_code == 200
    assert not AskRequest.objects.exists()


def test_the_daily_limit(client, user, started, settings):
    settings.ASK_REQUESTS_PER_DAY = 1
    client.post(reverse("ask"), {"prompt": "one"})
    client.post(reverse("ask"), {"prompt": "two"})
    assert AskRequest.objects.count() == 1


def test_an_unfinished_request_keeps_polling_and_restarts_the_work(client, user, started):
    ask_request = AskRequest.objects.create(user=user, prompt="friends")
    url = reverse("ask_detail", args=[ask_request.pk])
    assert "data-unfinished" in client.get(url).content.decode()
    assert started
    AskRequest.objects.update(status=AskRequest.Status.DONE)
    assert "data-unfinished" not in client.get(url).content.decode()


def test_requests_are_private(client, user, started):
    other = AskRequest.objects.create(user=User.objects.create_user("bob"), prompt="secret plan")
    assert client.get(reverse("ask_detail", args=[other.pk])).status_code == 404
    assert "secret plan" not in client.get(reverse("ask")).content.decode()


def test_the_page_is_hidden_without_a_model(client, user, settings):
    assert reverse("ask") in client.get(reverse("history")).content.decode()
    settings.ASK_LLM_URL = ""
    assert client.get(reverse("ask")).status_code == 404
    assert f'href="{reverse("ask")}"' not in client.get(reverse("history")).content.decode()


@responses.activate
def test_free_bytes(settings):
    settings.PUTIO_OAUTH_TOKEN = "test-token"
    responses.get(putio.ACCOUNT_INFO_URL, json={"status": "OK", "info": {"disk": {"avail": 123}}})
    assert putio.free_bytes() == 123
