from core import picking
from core.picking import GB, Candidate


def make(name="x", *, title="Friends", year=1994, size=5, seeders=50, seasons=None, **extra):
    return Candidate(
        info_hash=name,
        name=name,
        magnet_uri="magnet:",
        size=int(size * GB),
        content_type="tv_show" if seasons else "movie",
        seeders=seeders,
        resolution=extra.pop("resolution", "V1080p"),
        source=extra.pop("source", "BluRay"),
        title=title,
        year=year,
        seasons=seasons or {},
        **extra,
    )


def names(picks):
    return [pick.candidate.name for pick in picks]


def test_same_title_ignores_shows_that_only_share_a_word():
    wanted = make("right")
    other = make("wrong", title="Friends with Benefits", year=2011, seeders=900)
    unmatched = make("unknown", title="", year=None, seeders=900)
    assert picking.same_title([other, wanted, unmatched], "friends", None) == [wanted]


def test_same_title_uses_the_year_to_choose_a_remake():
    old, new = (
        make("old", title="Dune", year=1984, seeders=900),
        make("new", title="Dune", year=2021),
    )
    assert picking.same_title([old, new], "Dune", 2021) == [new]


def test_same_title_accepts_another_spelling_from_the_same_year():
    film = make("hp", title="Harry Potter and the Philosopher's Stone", year=2001)
    assert picking.same_title([film], "Harry Potter and the Sorcerer's Stone", 2001) == [film]


def test_same_title_finds_nothing_when_nothing_fits():
    assert picking.same_title([make(title="Severance", year=2022)], "Friends", 1994) == []


def test_pick_movie_skips_camera_copies_dead_torrents_and_samples():
    good = make("good", size=8, seeders=20)
    bad = [
        make("cam", seeders=900, source="CAM"),
        make("dead", seeders=0),
        make("sample", size=0.05, seeders=900),
        make("huge", size=200, seeders=900),
    ]
    assert names(picking.pick_movie([*bad, good], "")) == ["good"]
    assert picking.pick_movie(bad, "") == []


def test_pick_movie_honours_a_requested_quality():
    hd, uhd = make("hd", seeders=500), make("uhd", size=60, seeders=10, resolution="V2160p")
    assert names(picking.pick_movie([hd, uhd], "")) == ["hd"]
    assert names(picking.pick_movie([hd, uhd], "V2160p")) == ["uhd"]


def test_pick_movie_prefers_english_only_over_a_dub():
    dub = make("dub", seeders=90, languages=("English", "Russian"))
    english = make("english", seeders=10, languages=("English",))
    assert names(picking.pick_movie([dub, english], "")) == ["english"]


def test_pick_show_prefers_one_complete_pack():
    everything = make("all", size=60, seasons={1: (), 2: (), 3: ()})
    each = [make(f"s{n}", seasons={n: ()}) for n in (1, 2, 3)]
    picks, missing = picking.pick_show([*each, everything], "all", "")
    assert (names(picks), missing) == (["all"], [])
    assert picks[0].label == "S01–S03"


def test_pick_show_fills_a_missing_pack_with_episodes_and_reports_the_rest():
    candidates = [
        make("s1", seasons={1: ()}),
        make("s2e1", size=1, seasons={2: (1,)}),
        make("s2e1-worse", size=1, seeders=1, seasons={2: (1,)}),
        make("s2e2", size=1, seasons={2: (2,)}),
    ]
    picks, missing = picking.pick_show(candidates, "1,2,3", "")
    assert names(picks) == ["s1", "s2e1", "s2e2"]
    assert missing == [3]


def test_pick_show_does_not_send_seasons_nobody_asked_for():
    everything = make("all", size=60, seasons={1: (), 2: (), 3: ()})
    assert picking.pick_show([everything], "2", "") == ([], [2])


def test_pick_show_last_season():
    candidates = [make(f"s{n}", seasons={n: ()}) for n in (0, 1, 2)]
    assert names(picking.pick_show(candidates, "last", "")[0]) == ["s2"]


def test_pick_by_name_prefers_the_right_author():
    right = make("Andy Weir - The Martian (Unabridged)", seeders=3)
    wrong = make("The Martian Chronicles", seeders=90)
    assert picking.pick_by_name([wrong, right], "The Martian", "Andy Weir")[0].candidate is right
    assert picking.pick_by_name([wrong], "Artemis", "Andy Weir") == []
    assert picking.pick_by_name([make("Make It Stick - Peter Brown")], "It", "Stephen King") == []


def test_same_title_never_swaps_one_part_for_another():
    first = make(title="Kill Bill: Vol. 1", year=2003)
    assert picking.same_title([first], "Kill Bill: Vol. 2", 2003) == []
    part = make(title="Dune: Part Two", year=2024)
    assert picking.same_title([part], "Dune Part 2", None) == [part]


def test_same_title_reads_other_alphabets():
    brother = make(title="Брат", year=1997)
    older = make(title="Старший брат", year=2000, seeders=900)
    assert picking.same_title([older, brother], "Брат", None) == [brother]


def test_pick_show_accepts_a_pack_that_also_holds_specials():
    pack = make("all", size=60, seasons={0: (), 1: (), 2: ()})
    assert names(picking.pick_show([pack], "all", "V2160p")[0]) == ["all"]
    single = make("one", size=10, seasons={0: (), 1: ()})
    assert names(picking.pick_show([single], "all", "")[0]) == ["one"]


def test_pick_show_reports_a_gap_between_seasons():
    candidates = [make("s1", seasons={1: ()}), make("s3", seasons={3: ()})]
    picks, missing = picking.pick_show(candidates, "all", "")
    assert (names(picks), missing) == (["s1", "s3"], [2])


def test_pick_show_understands_open_ended_seasons():
    candidates = [make(f"s{n}", seasons={n: ()}) for n in (1, 2, 3, 4)]
    assert names(picking.pick_show(candidates, "last 2", "")[0]) == ["s3", "s4"]
    assert names(picking.pick_show(candidates, "3+", "")[0]) == ["s3", "s4"]


def test_pick_show_passes_over_a_nearly_dead_pack():
    dying = make("dying", seeders=1, seasons={1: ()})
    both = make("both", size=20, seasons={1: (), 2: ()})
    episodes = [make(f"e{n}", size=1, seasons={1: (n,)}) for n in range(1, 7)]
    assert names(picking.pick_show([dying, both], "all", "")[0]) == ["both"]
    assert len(picking.pick_show([dying, *episodes], "1", "")[0]) == 6
    # A few loose episodes are not the season, so the weak pack still wins.
    assert names(picking.pick_show([dying, *episodes[2:]], "1", "")[0]) == ["dying"]
