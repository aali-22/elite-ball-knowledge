"""The site server (ebk/): read-only, hardened, and complete on the invented demo database."""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from ebk import demo, ratelimit
from ebk.app import create_app
from ebk.settings import Settings


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    path = tmp_path_factory.mktemp("site") / "site.db"
    counts = demo.build(path, seed=7)
    assert counts == {"nba": 6, "nfl": 6, "soccer": 5}
    return path


@pytest.fixture
def client(site):
    ratelimit.reset()
    return TestClient(create_app(Settings(site_db=str(site), public_rate_per_min=10_000, public_burst=10_000)))


def test_demo_database_is_reproducible(site, tmp_path):
    now = datetime(2026, 1, 5, 12, tzinfo=UTC)
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    demo.build(a, seed=3, now=now)
    demo.build(b, seed=3, now=now)
    dump = lambda p: sqlite3.connect(p).execute("SELECT group_concat(body, '') FROM (SELECT body FROM board ORDER BY event_id)").fetchone()[0]  # noqa: E731
    assert dump(a) == dump(b)
    tables = {r[0] for r in sqlite3.connect(site).execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables == {"board", "doc"}


def test_slate_game_league_team_player(client):
    slate = client.get("/public/analytics/slate").json()
    assert len(slate["games"]) == 17 and slate["sports"] == ["nba", "nfl", "soccer"]
    starts = [g["start"] for g in slate["games"]]
    assert starts == sorted(starts)
    for sport in slate["sports"]:
        g = next(x for x in slate["games"] if x["sport"] == sport)
        assert g["headline"] and -1 <= g["tilt"] <= 1
        board = client.get(f"/public/analytics/game/{g['event_id'].replace(':', '-')}").json()
        assert board["insights"] and board["matchups"] and board["traits"] and board["mechanisms"]
        assert all(m["claims"] == [] for m in board["matchups"])
        kinds = {i["kind"] for i in board["insights"]}
        assert "balance" in kinds and ("sim" in kinds) == (sport == "nfl")
        # every rank a finding quotes is a rank on the board
        ranks = {t[k] for side in ("home", "away") for t in board[side]["traits"] for k in ("rank", "adj_rank")}
        ranks |= {p["rank"] for side in ("home", "away") for p in board[side]["players"]} | {t["sos_rank"] for side in ("home", "away") for t in board[side]["traits"]}
        assert all(n["rank"] in ranks for i in board["insights"] for n in i["numbers"] if n["rank"] is not None)
        league = client.get(f"/public/analytics/league/{sport}").json()
        assert {t["team"] for t in league["teams"]} >= {g["home"]["team"], g["away"]["team"]}
        team = client.get(f"/public/analytics/team/{sport}/{g['home']['team'].replace(':', '-')}").json()
        assert team["traits"] and team["games"][0]["event_id"] == g["event_id"]
        if team["players"]:
            pid = team["players"][0]["player_id"]
            player = client.get(f"/public/analytics/player/{pid.replace(':', '-')}").json()
            assert player["player_id"] == pid and player["team"] == g["home"]["team"]


def test_search_findings_leaders_compare(client):
    idx = client.get("/public/analytics/index").json()
    assert len(idx["teams"]) == 34 and len(idx["games"]) == 17 and idx["players"]
    assert all(t["name"] and t["full_name"] for t in idx["teams"])
    fd = client.get("/public/analytics/findings").json()
    assert fd["findings"] and sum(fd["kinds"].values()) >= len(fd["findings"])
    scores = [f["insight"]["score"] for f in fd["findings"]]
    assert scores == sorted(scores, reverse=True)
    only = client.get("/public/analytics/findings", params={"sport": "nfl", "kind": "sim"}).json()["findings"]
    assert only and {f["sport"] for f in only} == {"nfl"} and {f["insight"]["kind"] for f in only} == {"sim"}
    boards = client.get("/public/analytics/leaders/nba").json()["boards"]
    assert boards and all([x["rank"] for x in b["leaders"]] == sorted(x["rank"] for x in b["leaders"]) for b in boards)
    a, b = [t["team"] for t in idx["teams"] if t["sport"] == "nba"][:2]
    cmp = client.get(f"/public/analytics/compare/nba/{a}/{b}").json()
    assert cmp["home"]["team"] == a and cmp["away"]["team"] == b and cmp["matchups"] and cmp["insights"] and cmp["start"] is None
    # the same formula as a real board: attack percentile + (1 - resist percentile) - 1
    e = cmp["matchups"][0]
    pct = lambda t: t["adj_percentile"] if t["adj_percentile"] is not None else t["percentile"]  # noqa: E731
    assert abs(e["edge"] - (pct(e["attack"]) + (1 - pct(e["resist"])) - 1)) < 0.002
    assert client.get(f"/public/analytics/compare/nba/{a}/{a}").status_code == 404


def _ord(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def test_a_sentence_and_its_chart_show_the_same_rank(client):
    """Every rank a finding's chart prints is the rank its sentence says (one number per stat)."""
    for g in client.get("/public/analytics/slate").json()["games"]:
        board = client.get(f"/public/analytics/game/{g['event_id'].replace(':', '-')}").json()
        for f in board["insights"]:
            if f["viz"]["type"] in ("duel", "split"):
                for n in f["numbers"]:
                    assert f"{_ord(n['rank'])}" in f["claim"], (f["id"], n, f["claim"])
            if f["viz"]["type"] == "rank_shift":
                assert _ord(f["viz"]["raw_rank"]) in f["claim"] and (f["viz"]["adj_rank"] is None or _ord(f["viz"]["adj_rank"]) in f["claim"])


def test_league_ranks_are_unique_and_cards_agree_with_their_lean(client):
    for sport in ("nba", "nfl"):
        teams = client.get(f"/public/analytics/league/{sport}").json()["teams"]
        by_trait = {}
        for t in teams:
            assert t["wins"] + t["losses"] + t["draws"] > 0
            for v in t["traits"]:
                by_trait.setdefault(v["trait"], []).append(v)
        for trait, vs in by_trait.items():
            for key in ("rank", "adj_rank"):
                ranks = sorted(v[key] for v in vs if v[key] is not None)
                assert ranks == list(range(1, len(ranks) + 1)), (sport, trait, key, ranks)
        for b in client.get(f"/public/analytics/leaders/{sport}").json()["boards"]:
            values = [x["value"] for x in b["leaders"]]
            assert values == sorted(values, reverse=b["trait"]["good_high"]), b["trait"]["id"]
    for g in client.get("/public/analytics/slate").json()["games"]:
        if g["lean"] and g["headline"]["team"] is not None and g["headline"]["kind"] in ("mismatch", "star", "sim"):
            assert g["headline"]["team"] == g["lean"], (g["label"], g["headline"]["title"])  # the side the card's words name


def test_history_and_tree(client):
    games = client.get("/public/analytics/slate").json()["games"]
    for sport in ("nba", "nfl"):
        g = next(x for x in games if x["sport"] == sport)
        gid = g["event_id"].replace(":", "-")
        h = client.get(f"/public/analytics/game/{gid}/history").json()
        assert len(h["meetings"]) == 4 and sum(h["record"].values()) == 4 and set(h["form"]) == {g["home"]["team"], g["away"]["team"]}
        assert "spread_home" not in h["meetings"][0] and "total_line" not in h["meetings"][0]
        t = client.get(f"/public/analytics/game/{gid}/tree").json()
        assert [lv["key"] for lv in t["levels"]] == ["winner", "half", "margin"] and "lines" not in t
        for lv in t["levels"]:  # each level is a partition of the game
            assert abs(sum(n["p"] for n in t["nodes"] if n["level"] == lv["level"]) - 1) < 0.01
        assert all("markets" not in n for n in t["nodes"])
    soccer = next(x for x in games if x["sport"] == "soccer")["event_id"].replace(":", "-")
    assert client.get(f"/public/analytics/game/{soccer}/history").status_code == 404
    assert client.get("/public/analytics/game/nba-nope/tree").status_code == 404


def test_publishable_shapes_drop_lines_and_markets():
    from ebk.game_extras import public_history, public_tree

    tree = public_tree({"event_id": "nfl:x", "sport": "nfl", "lines": {"spread": -3.5, "total": 44.5, "origin": "market"},
                        "levels": [{"level": 0, "key": "winner", "label": "W"}, {"level": 1, "key": "total", "label": "T"}],
                        "nodes": [{"id": "w:home", "level": 0, "label": "H win", "p": 1.0, "p_cond": 1.0, "source": "model",
                                   "markets": [{"market": "spread", "side": "home", "line": -3.5, "p": 0.6, "p_base": 0.5}]},
                                  {"id": "w:home/t:hi", "level": 1, "parent": "w:home", "label": "49+", "p": 0.4, "p_cond": 0.4, "source": "model"}]})
    assert [n["id"] for n in tree["nodes"]] == ["w:home"] and "markets" not in tree["nodes"][0] and "lines" not in tree
    assert public_tree({"event_id": "nfl:x", "sport": "nfl", "available": False}) is None
    assert public_history({"event_id": "nfl:x", "sport": "nfl", "home": "A", "away": "B", "before": "2026-01-01T00:00:00Z"}) is None


def test_picklab_documents(client):
    assert len(client.get("/public/picks", params={"back": 3, "days": 14}).json()["games"]) >= len(client.get("/public/picks", params={"days": 14}).json()["games"])
    feed = client.get("/public/picks", params={"tz": "America/Toronto", "days": 14}).json()
    assert feed["games"] and all(p["sources"][0]["url"].startswith("https://example.com/") for g in feed["games"] for p in g["picks"])
    assert client.get("/public/picks", params={"sport": "nfl"}).json()["games"] == [g for g in client.get("/public/picks").json()["games"] if g["sport"] == "nfl"]
    since = lambda days: client.get("/public/records", params={"days": days}).json()["since"]  # noqa: E731
    assert since(25) == since(30) != since(7) and since(500) == since(90)  # the nearest stored window
    assert len(client.get("/public/records", params={"sport": "curling"}).json()["experts"]) == 0
    ids = [s["id"] for s in client.get("/public/strategies").json()]
    assert ids == ["control_favorite", "model_edge"] and client.get("/public/strategies/model_edge").json()["stats"]["picks"] == 24
    assert client.get("/public/sources").json()["excluded"]


@pytest.mark.parametrize("path", ["/public/analytics/game/nba-nope", "/public/analytics/game/mlb-1", "/public/analytics/league/chess",
                                  "/public/analytics/team/nba/ZZZ", "/public/analytics/player/nba-p1", "/public/strategies/nope",
                                  "/public/strategies/..%2F..%2Fetc", "/docs", "/openapi.json", "/nothing"])
def test_unknown_things_are_plain_404s(client, path):
    r = client.get(path)
    assert r.status_code == 404 and "Traceback" not in r.text


def test_bad_time_zone_is_a_400(client):
    assert client.get("/public/picks", params={"tz": "Not/AZone"}).status_code == 400


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_read_only(client, method):
    r = getattr(client, method)("/public/picks")
    assert r.status_code == 405 and r.headers["allow"] == "GET, HEAD, OPTIONS"


def test_security_headers_and_cache(client):
    h = client.get("/public/analytics/slate").headers
    assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY" and h["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "geolocation=()" in h["permissions-policy"] and h["cache-control"] == "public, max-age=60"
    assert "access-control-allow-origin" not in client.get("/health", headers={"origin": "https://evil.example"}).headers


def test_rate_limit_hosts_and_cors(site):
    ratelimit.reset()
    c = TestClient(create_app(Settings(site_db=str(site), public_burst=3, public_hosts="ebk.example", public_origin="https://ebk.example")),
                   base_url="http://ebk.example")
    codes = [c.get("/health").status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    blocked = c.get("/health")
    assert int(blocked.headers["retry-after"]) >= 1 and blocked.headers["x-frame-options"] == "DENY"
    ratelimit.reset()
    assert c.get("/health", headers={"host": "other.example"}).status_code == 400
    assert c.get("/health", headers={"origin": "https://ebk.example"}).headers["access-control-allow-origin"] == "https://ebk.example"


def test_a_missing_database_is_a_generic_500(tmp_path):
    ratelimit.reset()
    c = TestClient(create_app(Settings(site_db=str(tmp_path / "none.db"))), raise_server_exceptions=False)
    r = c.get("/public/analytics/slate")
    assert r.status_code == 500 and r.json() == {"detail": "Internal error"} and r.headers["x-frame-options"] == "DENY"
    assert c.get("/public/picks").status_code == 500


def test_the_server_cannot_write(site):
    from ebk.store import Store

    with Store(site)._db() as db, pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM doc")
    assert json.loads(sqlite3.connect(site).execute("SELECT body FROM doc WHERE key = 'strategies'").fetchone()[0])


def test_a_refresh_lets_the_stale_value_go_first(tmp_path):
    """The boards parse to hundreds of MB: a cache refresh must not hold the old copy while it builds the new one."""
    import gc
    import weakref

    from ebk.store import Store

    class Big:
        pass

    store, first = Store(tmp_path / "none.db", ttl=0), Big()
    old = weakref.ref(first)
    store._cached("boards", lambda: first)
    del first
    freed = []

    def rebuild():
        gc.collect()
        freed.append(old() is None)
        return Big()

    assert isinstance(store._cached("boards", rebuild), Big) and freed == [True]


def test_one_rank_per_stat_on_every_page(client):
    """A stat has one rank site-wide: an upcoming game, each side's team page and the compare page read the same league,
    the card and the page count the same findings, and the simulation's shares add up and match its own histogram."""
    slate = client.get("/public/analytics/slate?days=14").json()
    checked = 0
    for g in slate["games"]:
        if g["sport"] == "soccer":
            continue  # a soccer game page keeps its board as built (its competition's ranks then); see test_soccer_is_one_competition_per_page
        slug = g["event_id"].replace(":", "-")
        board = client.get(f"/public/analytics/game/{slug}").json()
        for side in ("home", "away"):
            code = board[side]["team"].split(":")[-1]
            team = client.get(f"/public/analytics/team/{g['sport']}/{code}").json()
            mine = {t["trait"]: (t["rank"], t["adj_rank"]) for t in team["traits"]}
            assert all(mine[t["trait"]] == (t["rank"], t["adj_rank"]) for t in board[side]["traits"])
            checked += 1
        what_if = client.get(f"/public/analytics/compare/{g['sport']}/{board['home']['team'].split(':')[-1]}/{board['away']['team'].split(':')[-1]}").json()
        balance = lambda b: [f["claim"] for f in b["insights"] if f["kind"] == "balance"]  # noqa: E731
        assert balance(what_if) == balance(board)
        assert g["findings"] == sum(f["kind"] != "balance" for f in board["insights"])
        sim = board["simulation"]
        if sim and sim.get("margin_dist"):
            assert abs(sim["home_win"] + sim["away_win"] + sim["tie"] - 1) < 1e-3
            total = sum(p for _, p in sim["margin_dist"])
            assert abs(sim["home_win"] - sum(p for x, p in sim["margin_dist"] if x > 0) / total) < 1e-3
    assert checked >= 12


def test_track_record_grades_only_boards_built_before_their_game(client):
    r = client.get("/public/analytics/record").json()
    assert "before it started" in r["method"]
    for sp in r["sports"]:
        assert all(0 <= t["right"] <= t["of"] <= sp["games"] for t in sp["tallies"])
        assert "Home team wins" in {t["method"] for t in sp["tallies"]}  # a baseline always sits beside the site's own calls
    for g in r["games"]:
        teams = g["label"].split(" at ")
        assert len(teams) == 2 and g["score"].startswith(teams[0])  # the score reads in the label's order


def test_schedule_ranks_fit_the_league_and_cards_lead_with_the_page_s_number(client):
    """A schedule's rank is counted among the teams the trait is ranked among (never "the -2th-easiest"), and a card's
    win share is the one its game page leads with: the simulation's, else the score model's "who wins" shares."""
    import re
    from insights.engine import _sched

    assert _sched(30, 27) == "" and _sched(27, 27) == "the easiest schedule" and _sched(25, 27) == "the 3rd-easiest schedule"
    slate = client.get("/public/analytics/slate?days=14").json()
    seen = 0
    for g in slate["games"]:
        slug = g["event_id"].replace(":", "-")
        board = client.get(f"/public/analytics/game/{slug}").json()
        for side in ("home", "away"):
            for t in board[side]["traits"]:
                assert g["sport"] == "soccer" or t["sos_rank"] is None or not t["of"] or 1 <= t["sos_rank"] <= t["of"]
        assert not any(re.search(r"-\d+(st|nd|rd|th)", f["claim"]) for f in board["insights"])
        sim = board["simulation"] or {}
        if sim.get("home_win") is not None:
            best = max(sim["home_win"], sim.get("away_win", 1 - sim["home_win"]))
            assert g["model"] and g["model"]["source"] == "sim" and abs(g["model"]["p"] - best) < 1e-3
            seen += 1
        else:
            tree = client.get(f"/public/analytics/game/{slug}/tree")
            p = {n["id"]: n["p"] for n in tree.json()["nodes"]} if tree.status_code == 200 else {}
            if "w:home" in p and "w:away" in p:
                assert g["model"] and g["model"]["source"] == "score" and abs(g["model"]["p"] - max(p["w:home"], p["w:away"])) < 1e-3
                assert g["model"]["team"] == (board["home"]["team"] if p["w:home"] >= p["w:away"] else board["away"]["team"])
                seen += 1
            else:
                assert g["model"] is None
    assert seen >= 6


def test_track_record_grades_each_game_once_by_the_verdict_its_page_shows(client):
    """A call in the record is the verdict on the game's own page, every graded game is listed, and a result belongs to
    one game only: when two teams meet on consecutive days, the second game is never graded with the first one's score."""
    from datetime import timedelta
    from types import SimpleNamespace as N

    from ebk.analytics import _result_of

    r = client.get("/public/analytics/record").json()
    ids = [g["event_id"] for g in r["games"]]
    assert len(ids) == len(set(ids)) and sum(s["games"] for s in r["sports"]) <= len(ids)
    assert "60%" in r["method"]
    for g in r["games"][:10]:
        board = client.get(f"/public/analytics/game/{g['event_id'].replace(':', '-')}").json()
        assert g["lean"] == next(f["team"] for f in board["insights"] if f["kind"] == "balance")
    for s in r["sports"]:
        assert 0 <= s["last_season"] <= s["games"] and s["waiting"] >= 0 and s["late"] >= 0

    first = datetime(2026, 11, 11, 4, tzinfo=UTC)
    second = first + timedelta(hours=23)
    met = lambda when, res, score: N(opponent="OKC", result=res, date=when, score=score)  # noqa: E731
    # the second game's board was built after the first game: it already holds that result, which is not its own
    board2 = N(home=N(team="POR", opponents=[met(first, "W", "123-103")]), away=N(team="OKC"))
    assert _result_of(board2, second, N(opponents=[met(first, "W", "123-103")])) is None
    both = N(opponents=[met(first, "W", "123-103"), met(second, "L", "108-118")])
    assert _result_of(board2, second, both).score == "108-118"
    board1 = N(home=N(team="POR", opponents=[]), away=N(team="OKC"))
    assert _result_of(board1, first, both).score == "123-103"


def test_each_finding_number_names_its_stat_and_the_stat_can_be_drawn_across_the_league(client):
    """A finding's numbers carry their stat's id, and that stat (a team stat) comes back for every team on one scale,
    with the ranks the finding prints."""
    found = client.get("/public/analytics/findings?days=14&limit=200").json()["findings"]
    checked = 0
    for f in found:
        i = f["insight"]
        if i["kind"] in ("form", "sim"):
            continue
        for n in i["numbers"]:
            assert n["trait"], f"{i['id']} has a number without its stat"
            within = f"?competition={f['competition']}" if f["sport"] == "soccer" else ""  # soccer: the game's own competition
            r = client.get(f"/public/analytics/trait/{f['sport']}/{n['trait']}{within}")
            if ".player." in n["trait"]:
                assert r.status_code == 404  # players are ranked within a position, not drawn as teams
                continue
            assert r.status_code == 200
            body = r.json()
            assert body["trait"]["id"] == n["trait"] and len(body["teams"]) >= 8
            row = next(t for t in body["teams"] if t["team"] == n["team"])
            assert n["rank"] in (row["rank"], row["adj_rank"])
            checked += 1
    assert checked >= 10
    assert client.get("/public/analytics/trait/nba/nba.off.nope").status_code == 404
    assert client.get("/public/analytics/trait/mlb/x").status_code == 404


def test_a_slate_game_lists_the_stats_behind_its_other_findings(client):
    """A game's card draws one picture per part of the game its other findings are about: the slate names those stats,
    each once, and never repeats the headline's own."""
    games = client.get("/public/analytics/slate?days=14").json()["games"]
    listed = 0
    for g in games:
        also = g["also"]
        assert len(also) == len(set(also)) and len(also) <= 8 and all(isinstance(t, str) and "." in t for t in also)
        assert len(also) <= g["findings"]
        listed += bool(also)
    assert listed, "no game listed a stat behind its other findings"


def test_the_site_says_how_fresh_its_data_is(site, tmp_path):
    """One small answer for the line every page shows: when the database was built and each league's newest board."""
    import shutil

    path = shutil.copy2(site, tmp_path / "site.db")
    ratelimit.reset()
    c = TestClient(create_app(Settings(site_db=str(path))))
    body = c.get("/public/meta").json()
    assert body["built_at"] is None and set(body["boards"]) == {"nba", "nfl", "soccer"}  # the demo database carries no stamp
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO doc VALUES ('meta', ?)", (json.dumps({"built_at": "2026-11-12T22:39:45+00:00"}),))
    ratelimit.reset()
    c = TestClient(create_app(Settings(site_db=str(path))))
    assert c.get("/public/meta").json()["built_at"] == "2026-11-12T22:39:45+00:00"
    assert c.get("/public/meta").headers["cache-control"].startswith("public")


def test_a_card_s_two_readings_are_kept_apart_and_its_bar_is_the_count_its_words_give(client):
    """The win share and the matchup count are different questions. A card says whether they name the same team, and
    carries the count itself, so its bar and its words can't point opposite ways (a weighted tilt could)."""
    games = client.get("/public/analytics/slate?days=14").json()["games"]
    seen = set()
    for g in games:
        board = client.get(f"/public/analytics/game/{g['event_id'].replace(':', '-')}").json()
        balance = next((f for f in board["insights"] if f["kind"] == "balance"), None)
        assert g["lean"] == (balance["team"] if balance else None)
        if balance:
            m = g["matchups"]
            assert (m["home"], m["away"], m["of"]) == (balance["viz"]["home_wins"], balance["viz"]["away_wins"], balance["viz"]["of"])
            if g["lean"]:  # the named side is the one with more of the count
                assert (m["home"] > m["away"]) == (g["lean"] == g["home"]["team"])
        else:
            assert g["matchups"] is None
        want = None if not (g["model"] and g["lean"]) else g["model"]["team"] == g["lean"]
        assert g["agree"] is want
        seen.add(want)
        if g["lean"] and g["headline"] and g["headline"]["team"]:  # the card's sentence is about the side its words name
            assert g["headline"]["team"] == g["lean"] or g["headline"]["kind"] == "balance"
        assert g["home"]["carried"] in (True, False)
    assert None in seen and (True in seen or False in seen)


def test_picklab_by_invitation_answers_only_the_key(site):
    """Private PickLab: to a request without the key its routes don't exist and the sources list the analytics alone,
    exactly as on a site with no PickLab; with the key everything is there, and never stored on the way. Private with
    no key configured lets nobody in."""
    ratelimit.reset()
    c = TestClient(create_app(Settings(site_db=str(site), picklab=True, picklab_private=True, picklab_key="k-" + "x" * 30)))
    key = {"x-picklab-key": "k-" + "x" * 30}
    assert c.get("/health").json()["picklab"] is True and c.get("/health").json()["picklab_private"] is True
    assert "k-xxx" not in c.get("/health").text
    for path in ("/public/picks", "/public/records", "/public/strategies", "/public/strategies/model_edge"):
        assert c.get(path).status_code == 404 and c.get(path, headers={"x-picklab-key": "wrong"}).status_code == 404
        r = c.get(path, headers=key)
        assert r.status_code == 200 and r.headers["cache-control"] == "private, no-store"
    closed, opened = c.get("/public/sources"), c.get("/public/sources", headers=key)
    assert closed.json()["sources"] == [] and closed.json()["strategies"] == [] and closed.json()["data"]
    assert opened.json()["sources"] and "no-store" in closed.headers["cache-control"] and "no-store" in opened.headers["cache-control"]
    assert c.get("/public/analytics/slate").status_code == 200  # the analytics are untouched
    ratelimit.reset()
    locked = TestClient(create_app(Settings(site_db=str(site), picklab=True, picklab_private=True, picklab_key="")))
    assert locked.get("/public/picks").status_code == 404 and locked.get("/public/picks", headers={"x-picklab-key": ""}).status_code == 404
    ratelimit.reset()
    plain = TestClient(create_app(Settings(site_db=str(site), picklab=True)))  # not private: as before
    assert plain.get("/public/picks").status_code == 200 and plain.get("/health").json()["picklab_private"] is False


# ---- college football: team addresses, one FBS-wide ranking, a per-sport cap on the games list --------------------------
def test_a_college_team_s_address_is_safe_in_a_link_and_reads_back_to_its_code():
    from ebk.teams import SCHOOLS, team_from_slug, team_slug
    assert team_slug("ncaaf", "TA&M") == "ta-and-m" and team_slug("ncaaf", "M-OH") == "m-oh" and team_slug("ncaaf", "AVE M") == "ave-m"
    assert team_slug("nfl", "NYG") == "NYG"  # professional codes are left alone
    slugs = [team_slug("ncaaf", c) for c in SCHOOLS["ncaaf"]]
    assert len(slugs) == len(set(slugs)), "two college codes share an address"
    assert all(s == s.lower() and "&" not in s and " " not in s for s in slugs)
    for code in ("TA&M", "M-OH", "W&M", "ALA"):
        assert team_from_slug("ncaaf", team_slug("ncaaf", code)) == code
        assert team_from_slug("ncaaf", code.lower()) == code  # the code itself is read too
    assert team_from_slug("ncaaf", "no-such-team") is None
    assert team_from_slug("ncaaf", "x-y", {"X-Y", "X Y"}) is None  # two codes on one address: neither, never a guess


def _college_site(path, n_games=4, nba=3):
    from datetime import timedelta

    from ebk import store
    from schemas.tactics import OpponentFaced, Source, TacticalReport, TeamIdentity, TraitValue
    from tactics.ontology import traits

    codes = ["TA&M", "M-OH", "UGA", "TEX", "OHIO", "LSU", "USC", "ORE", "ALA", "MICH"]
    spec = traits("ncaaf")
    now = datetime.now(UTC)
    ident = {}
    for i, c in enumerate(codes):
        tvs = []
        for tid in spec:
            ranks = sorted(range(1, len(codes) + 1), key=lambda k: (k * 7 + len(tid)) % len(codes))
            r = ranks[i]
            tvs.append(TraitValue(trait=tid, team=c, value=round(1 / r, 4), rank=r, of=len(codes), percentile=round(1 - (r - 1) / 9, 3),
                                  n=900, adj_value=round(1 / r, 4), adj_rank=r, adj_percentile=round(1 - (r - 1) / 9, 3), sos=0.5, sos_rank=r,
                                  sources=[Source(kind="stat", site="CollegeFootballData", ref="CFBD 2026 wk 1–11, 739 games (n=900)")]))
        ident[c] = TeamIdentity(team=c, name={"TA&M": "Texas A&M", "M-OH": "Miami (OH)"}.get(c, c.title()), traits=tvs,
                                group="SEC" if i % 2 == 0 else "MAC",
                                opponents=[OpponentFaced(opponent=codes[(i + 1) % 10], result="W", score="30-20", date=now - timedelta(days=7))])
    db = store.create(path)
    for g in range(n_games):
        h, a = codes[(2 * g) % 10], codes[(2 * g + 1) % 10]
        start = now + timedelta(days=1, hours=g)
        rep = TacticalReport(event_id=f"ncaaf:{start:%Y%m%d}.40{g}", sport="ncaaf", created_at=now, status="ready", start=start,
                             label=f"{a} at {h}", home=ident[h], away=ident[a])
        store.put_board(db, rep, start)
    for g in range(nba):
        start = now + timedelta(days=1, hours=g)
        rep = TacticalReport(event_id=f"nba:{start:%Y%m%d}.50{g}", sport="nba", created_at=now, status="ready", start=start,
                             home=TeamIdentity(team="BOS", name="Celtics"), away=TeamIdentity(team="NY", name="Knicks"))
        store.put_board(db, rep, start)
    store.put_doc(db, "meta", {"built_at": now.isoformat()})
    db.commit()
    db.close()


def test_college_games_teams_league_and_compare_by_address(tmp_path):
    path = tmp_path / "site.db"
    _college_site(path)
    ratelimit.reset()
    c = TestClient(create_app(Settings(site_db=str(path), public_rate_per_min=10_000, public_burst=10_000)))
    slate = c.get("/public/analytics/slate").json()
    assert "ncaaf" in slate["sports"]
    g = next(x for x in slate["games"] if x["sport"] == "ncaaf")
    board = c.get(f"/public/analytics/game/{g['event_id'].replace(':', '-')}").json()
    assert board["sport"] == "ncaaf" and board["insights"] and board["matchups"]
    assert c.get("/public/analytics/game/ncaaf-nope").status_code == 404
    team = c.get("/public/analytics/team/ncaaf/ta-and-m").json()
    assert team["team"] == "TA&M" and team["name"] == "Texas A&M" and team["games"]
    assert c.get("/public/analytics/team/ncaaf/m-oh").json()["team"] == "M-OH"
    assert c.get("/public/analytics/team/ncaaf/TA%26M").json()["team"] == "TA&M"  # the code itself, escaped, also works
    assert c.get("/public/analytics/team/ncaaf/zz-and-zz").status_code == 404
    what_if = c.get("/public/analytics/compare/ncaaf/ta-and-m/m-oh").json()
    assert {what_if["home"]["team"], what_if["away"]["team"]} == {"TA&M", "M-OH"} and what_if["insights"]
    league = c.get("/public/analytics/league/ncaaf").json()
    assert {t["group"] for t in league["teams"]} == {"SEC", "MAC"} and league["of"] == 10
    # every board read the same history: the ranks are the boards' own FBS-wide ones, each once per stat
    for tid in {v["trait"] for t in league["teams"] for v in t["traits"]}:
        ranks = sorted(v["rank"] for t in league["teams"] for v in t["traits"] if v["trait"] == tid)
        assert ranks == sorted(set(ranks)), tid
    idx = c.get("/public/analytics/index").json()
    assert {t["team"] for t in idx["teams"] if t["sport"] == "ncaaf"} >= {"TA&M", "M-OH"}


def test_the_games_list_caps_each_sport_on_its_own(tmp_path):
    path = tmp_path / "site.db"
    _college_site(path, n_games=5, nba=3)
    ratelimit.reset()
    c = TestClient(create_app(Settings(site_db=str(path), public_rate_per_min=10_000, public_burst=10_000)))
    from collections import Counter
    every = Counter(g["sport"] for g in c.get("/public/analytics/slate").json()["games"])
    assert every == {"ncaaf": 5, "nba": 3}
    two = Counter(g["sport"] for g in c.get("/public/analytics/slate", params={"limit": 2}).json()["games"])
    assert two == {"ncaaf": 2, "nba": 2}  # a big college day never pushes another league off the list


def test_soccer_is_one_competition_per_page(client):
    """A soccer league page is one competition, from its full table (every club, not only the clubs on boards); a game,
    a finding and a team page each say which competition their ranks are within."""
    league = client.get("/public/analytics/league/soccer").json()
    assert league["competition"] == "eng.1" and league["full_table"] and len(league["teams"]) == 10
    assert [t["position"] for t in league["teams"]] == list(range(1, 11))
    assert [c["code"] for c in league["competitions"]] == ["eng.1"]
    assert client.get("/public/analytics/league/soccer?competition=uefa.champions").json()["teams"] == []
    assert client.get("/public/analytics/league/soccer?competition=nowhere").status_code == 404
    slate = client.get("/public/analytics/slate?days=14").json()["games"]
    g = next(x for x in slate if x["sport"] == "soccer")
    assert g["competition"] == "eng.1"
    assert client.get(f"/public/analytics/game/{g['event_id'].replace(':', '-')}").json()["competition"] == "eng.1"
    team = client.get(f"/public/analytics/team/soccer/{g['home']['team'].replace(':', '-')}").json()
    assert team["competition"] == "eng.1" and team["competitions"] == ["eng.1"]
    what_if = client.get(f"/public/analytics/compare/soccer/{g['home']['team'].replace(':', '-')}/{g['away']['team'].replace(':', '-')}")
    assert what_if.status_code == 200 and what_if.json()["competition"] == "eng.1"
