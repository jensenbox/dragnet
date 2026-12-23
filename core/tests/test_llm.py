import json

import pytest
import requests
import responses

from core import llm

CHAT_URL = "http://llm.test/api/chat"


@pytest.fixture(autouse=True)
def llm_settings(settings):
    settings.ASK_LLM_URL = "http://llm.test"
    settings.ASK_LLM_CLIENT_ID = "test-client"
    settings.ASK_LLM_CLIENT_SECRET = "test-secret"


def raw(title="Friends", kind="tv_show", **overrides):
    return {
        "kind": kind,
        "title": title,
        "creator": None,
        "year": None,
        "seasons": "all",
        **overrides,
    }


def mock_model(*items):
    return responses.post(CHAT_URL, json={"message": {"content": json.dumps({"items": items})}})


@responses.activate
def test_plan_reads_items_and_authenticates():
    mock_model(raw(), raw("Dune: Part Two", "movie", year=2024, seasons=None))

    show, film = llm.plan("friends and dune part two")

    assert (show.kind, show.title, show.seasons) == (llm.Kind.TV_SHOW, "Friends", "all")
    assert (film.kind, film.year, film.seasons) == (llm.Kind.MOVIE, 2024, "")
    assert responses.calls[0].request.headers["CF-Access-Client-Id"] == "test-client"


@responses.activate
def test_plan_drops_repeats_and_caps_the_list():
    mock_model(raw(), raw(), *[raw(f"Show {n}") for n in range(40)])
    items = llm.plan("everything")
    assert len(items) == llm.MAX_ITEMS
    assert [item.title for item in items].count("Friends") == 1


@pytest.mark.parametrize(
    "reply",
    [
        {"body": requests.ConnectionError("refused")},
        {"status": 302, "headers": {"Location": "https://login.test/"}},
        {"json": {"message": {"content": '{"items": [{"kind": "tv'}}},
        {"json": {"message": {"content": '{"items": [{"kind": "podcast"}]}'}}},
    ],
)
@responses.activate
def test_plan_reports_a_model_that_cannot_answer(reply):
    responses.post(CHAT_URL, **reply)
    with pytest.raises(llm.ModelError):
        llm.plan("friends")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("all", "all"),
        (None, "all"),
        ("last", "last"),
        ("1", "1"),
        ("2-4", "2,3,4"),
        ("1, 3 to 4", "1,3,4"),
        ("all 10 seasons", "all"),
        ("last 2", "last 2"),
        ("latest season", "last"),
        ("2+", "2+"),
        ("3 onwards", "3+"),
        ("first", "1"),
        ("first two", "1,2"),
        ("4-2", "2,3,4"),
        ("2024", "2024"),
        ("1-999999999", ",".join(str(n) for n in range(1, llm.MAX_SEASONS + 1))),
    ],
)
def test_normalize_seasons(text, expected):
    assert llm.normalize_seasons(text) == expected


@responses.activate
def test_plan_keeps_a_creator_only_where_names_carry_one():
    mock_model(raw("Stardew Valley", "game", creator="Dev"), raw("It", "ebook", creator="King"))
    assert [item.creator for item in llm.plan("both")] == ["", "King"]


@pytest.mark.parametrize("text", ["0", "the good ones"])
def test_unreadable_seasons_never_become_the_whole_show(text):
    with pytest.raises(ValueError):
        llm.normalize_seasons(text)


@responses.activate
def test_plan_keeps_every_season_of_a_show_listed_twice():
    mock_model(raw(seasons="1"), raw(seasons="3"))
    assert [item.seasons for item in llm.plan("friends 1 and 3")] == ["1", "3"]


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [("dune in 4K", "V2160p"), ("friends 1080p", "V1080p"), ("friends", "")],
)
def test_requested_resolution(prompt, expected):
    assert llm.requested_resolution(prompt) == expected
