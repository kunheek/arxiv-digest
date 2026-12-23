"""Offline end-to-end test: fake RSS, fake arXiv HTML, fake Claude. Run: python -m pytest -q"""

import contextlib
import json
import os
import re
import sqlite3
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import run  # noqa: E402
from digest import enrich as enrich_mod  # noqa: E402
from digest.fetch import parse_rss  # noqa: E402
from digest.llm import LLM  # noqa: E402

RSS = """<?xml version='1.0' encoding='UTF-8'?>
<rss xmlns:arxiv="http://arxiv.org/schemas/atom" xmlns:dc="http://purl.org/dc/elements/1.1/" version="2.0">
<channel><title>cs.CV updates on arXiv.org</title>
{items}
</channel></rss>"""
ITEM = """<item><title>{title}</title><link>https://arxiv.org/abs/{id}</link>
<description>arXiv:{id}v1 Announce Type: {atype}
Abstract: {abstract}</description>
<guid isPermaLink="false">oai:arXiv.org:{id}v1</guid>
<category>cs.CV</category><category>cs.LG</category>
<arxiv:announce_type>{atype}</arxiv:announce_type>
<dc:creator>{authors}</dc:creator></item>"""

PAPERS = [
    (
        "2610.00001",
        "Caching Attention for Fast Video DiT Inference",
        "Andrea Vedaldi, Jane Doe",
        "new",
        "We cache attention maps across denoising steps in video diffusion transformers. Code: https://github.com/x/fastdit.",
    ),
    (
        "2610.00002",
        "Feed-forward 4D Reconstruction from Monocular Video",
        "John Smith, Kim Lee",
        "cross",
        "A VGGT-style transformer that regresses dynamic pointmaps.",
    ),
    (
        "2610.00003",
        "Federated Learning for Medical Imaging",
        "A B, C D",
        "new",
        "We study federated learning for MRI segmentation.",
    ),
    ("2610.00004", "Replaced Old Paper", "X Y", "replace", "old"),
]


def make_rss():
    return RSS.format(
        items="\n".join(
            ITEM.format(id=i, title=t, authors=a, atype=ty, abstract=ab)
            for i, t, a, ty, ab in PAPERS
        )
    )


class FakeClient:
    """Mimics anthropic.Anthropic().messages.create."""

    def __init__(self):
        self.messages = self
        self.calls = []

    def create(self, model, max_tokens, system, messages, output_config=None):
        schema = output_config["format"]["schema"]
        assert output_config["format"]["type"] == "json_schema"
        assert "minimum" not in json.dumps(schema)  # unsupported by the API
        assert schema.get("additionalProperties") is False  # required by the API
        self.calls.append(model)
        content = messages[0]["content"]
        if "<paper id" in content:  # scoring
            ids = re.findall(r'<paper id="([^"]+)"', content)
            score = {"2610.00001": 9, "2610.00002": 8, "2610.00003": 1}
            # a reason with quotes in it -- the old text-parsing version broke on this
            data = {
                "papers": [
                    {
                        "id": i,
                        "score": score.get(i, 0),
                        "quality": {"2610.00001": 8, "2610.00002": 2}.get(i, 5),
                        "quality_note": "solid ablations",
                        "impact": {"2610.00003": 9}.get(i, 2),
                        "reason": 'uses "TeaCache"-style caching',
                        "tags": ["video-dit"],
                    }
                    for i in ids
                ]
            }
        else:  # summary
            data = {
                "tldr": "Does a thing fast.",
                "why": "Matches your DiT work.",
                "quality": 9,
                "quality_note": "convincing",
                "impact": 3,
            }
        usage = types.SimpleNamespace(
            input_tokens=1000,
            output_tokens=100,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        )
        return types.SimpleNamespace(
            stop_reason="end_turn",
            usage=usage,
            content=[types.SimpleNamespace(type="text", text=json.dumps(data))],
        )


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_zotero(monkeypatch, tmp_path):
    """Never let a test reach your real Zotero library: no key from the shell or .env, unless a
    test sets one itself (and patches `requests`)."""
    from digest import zotero
    monkeypatch.delenv("ZOTERO_API_KEY", raising=False)
    monkeypatch.delenv("ZOTERO_USER_ID", raising=False)
    monkeypatch.setattr(zotero, "ENV_FILE", str(tmp_path / "no.env"))
    monkeypatch.setattr(zotero, "_user", None)

    def no_network(*a, **kw):
        raise AssertionError("a test tried to call the real Zotero API")
    monkeypatch.setattr(zotero.requests, "request", no_network)
    real_load_env = run.load_env
    # run.main() loads the real .env; drop Zotero keys from it so background pushes stay off
    monkeypatch.setattr(run, "load_env", lambda path: (real_load_env(path), os.environ.pop("ZOTERO_API_KEY", None)))


def test_parse_rss():
    ps = parse_rss(make_rss())
    assert [p.id for p in ps] == [
        "2610.00001",
        "2610.00002",
        "2610.00003",
        "2610.00004",
    ]
    assert ps[0].authors == ["Andrea Vedaldi", "Jane Doe"]
    assert ps[1].announce_type == "cross"
    assert ps[0].abstract.startswith("We cache")


def test_institution_matching():
    from digest.fetch import Paper

    p = Paper(
        "1",
        "t",
        "a",
        [],
        [],
        "new",
        "l",
        affiliations=["Work submitted while at Stanford University"],
    )
    enrich_mod.match_institutions(
        p, ["Massachusetts Institute of Technology|MIT", "Stanford"]
    )
    assert p.inst_hits == ["Stanford"]  # 'submitted' must not trigger MIT


def test_end_to_end(tmp_path, monkeypatch):
    def fake_html(p, max_intro_chars=6000):
        p.affiliations = (
            ["University of Oxford"] if p.id == "2610.00001" else ["Some Lab"]
        )
        p.intro = "Introduction text."

    monkeypatch.setattr(enrich_mod, "fetch_html", fake_html)
    monkeypatch.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import numpy as np
    from digest import embed, zotero
    # no model download / network in tests: fake vectors, and Zotero treated as not configured
    monkeypatch.setattr(embed, "encode", lambda texts: np.eye(len(texts), 384, dtype=np.float32))
    monkeypatch.setattr(zotero, "configured", lambda: False)

    def fetcher(cats, types_):
        return [p for p in parse_rss(make_rss()) if p.announce_type in types_]

    client = FakeClient()
    llm = LLM(client)
    state = tmp_path / "seen.json"
    md = tmp_path / "digest.md"
    monkeypatch.setattr(
        run.deliver,
        "to_markdown",
        lambda top, d, s, path, f=run.deliver.to_markdown: f(top, d, s, str(md)),
    )
    # test uses its own watchlists so editing your real config.yaml never breaks it
    import yaml

    cfg = yaml.safe_load(open("config.yaml"))
    cfg["watch_authors"] = ["Andrea Vedaldi"]
    cfg["watch_institutions"] = ["University of Oxford|Oxford"]
    cfg["delivery"].update(site=False, publish=False, discord=False)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg))
    args = [
        "--state",
        str(state),
        "--config",
        str(cfg_path),
        "--db",
        str(tmp_path / "digest.db"),
    ]
    assert run.main(args, llm=llm, fetcher=fetcher) == 0

    out = md.read_text()
    first = out.split("## 2.")[0]
    assert "Caching Attention" in first  # 9 + author bonus + inst bonus
    assert "👤 Andrea Vedaldi" in out and "🏛 University of Oxford" in out
    assert "github.com/x/fastdit" in out
    assert "Replaced Old Paper" not in out  # 'replace' filtered out
    assert set(cfg["models"][k] for k in ("scorer", "summarizer")) <= set(client.calls)
    seen = json.loads(state.read_text())
    assert set(seen) == {"2610.00001", "2610.00002", "2610.00003"}
    con = sqlite3.connect(str(tmp_path / "digest.db"))
    assert con.execute("SELECT COUNT(*) FROM vectors").fetchone()[0] == \
        con.execute("SELECT COUNT(*) FROM papers").fetchone()[0]          # today's papers embedded

    # second run same day: nothing new, no Claude calls
    n = len(client.calls)
    assert run.main(args, llm=llm, fetcher=fetcher) == 0
    assert len(client.calls) == n


def test_failed_batch_is_skipped_not_fatal():
    from digest.score import score_all
    import yaml

    cfg = yaml.safe_load(
        open(
            os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "config.yaml",
            )
        )
    )
    papers = parse_rss(make_rss())[:3]

    class Flaky:
        cost = 0
        calls = 0

        def ask_structured(self, *a, **k):
            raise RuntimeError("boom")

    score_all(papers, cfg, Flaky(), [])  # must not raise
    assert all(p.interest == 0 for p in papers)


def test_scoring_outage_saves_nothing_so_the_catch_up_run_retries(tmp_path, monkeypatch):
    """If no paper can be scored (API down, out of credit), the run must fail instead of saving
    the day at relevance 0 and marking it seen, which made the catch-up runs skip it."""
    import numpy as np
    import yaml
    from digest import embed, zotero

    monkeypatch.setattr(enrich_mod, "fetch_html", lambda p, max_intro_chars=6000: None)
    monkeypatch.setattr(embed, "encode", lambda texts: np.eye(len(texts), 384, dtype=np.float32))
    monkeypatch.setattr(zotero, "configured", lambda: False)
    monkeypatch.setattr(run.deliver, "to_markdown", lambda *a, **k: None)
    monkeypatch.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    cfg = yaml.safe_load(open("config.yaml"))
    cfg["delivery"].update(site=False, publish=False, discord=False)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg))
    args = ["--state", str(tmp_path / "seen.json"), "--config", str(cfg_path), "--db", str(tmp_path / "d.db")]

    def fetcher(cats, types_):
        return [p for p in parse_rss(make_rss()) if p.announce_type in types_]

    class Down(FakeClient):
        def create(self, model, max_tokens, system, messages, output_config=None):
            raise RuntimeError("credit balance is too low")

    assert run.main(args, llm=LLM(Down()), fetcher=fetcher) == 1
    assert not (tmp_path / "seen.json").exists()
    assert run.main(args, llm=LLM(FakeClient()), fetcher=fetcher) == 0  # catch-up run
    con = sqlite3.connect(str(tmp_path / "d.db"))
    assert dict(con.execute("SELECT id, interest FROM papers")) == {
        "2610.00001": 9, "2610.00002": 8, "2610.00003": 1}


def test_env_file(tmp_path, monkeypatch):
    from digest.env import load_env

    env = tmp_path / ".env"
    env.write_text(
        '# comment\nexport ANTHROPIC_API_KEY="sk-ant-test"\nAUTO_PULL=0\n'
        "DISCORD_WEBHOOK=from-file\n"
    )
    for k in ["ANTHROPIC_API_KEY", "AUTO_PULL"]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DISCORD_WEBHOOK", "from-shell")  # real env wins over .env
    load_env(str(env))
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-test"
    assert os.environ["AUTO_PULL"] == "0"
    assert os.environ["DISCORD_WEBHOOK"] == "from-shell"


def test_quality_modulates_relevance():
    from digest.enrich import final_score
    from digest.fetch import Paper

    cfg = {
        "ranking": {
            "quality_weight": 0.3,
            "min_interest_for_bonus": 4,
            "author_bonus": 3,
            "institution_bonus": 1.5,
        }
    }
    mk = lambda i, q, **k: Paper(
        "1", "t", "a", [], [], "new", "l", interest=i, quality=q, **k
    )
    assert final_score(mk(8, 10), cfg) == 8.0  # top quality keeps full relevance
    assert final_score(mk(8, 0), cfg) == 5.6  # zero quality keeps 70%
    assert final_score(mk(0, 10), cfg) == 0.0  # quality can't rescue irrelevance
    assert final_score(mk(8, 5), cfg) == 6.8
    assert final_score(mk(8, 10, author_hits=["X"]), cfg) == 11.0
    assert (
        final_score(mk(2, 10, author_hits=["X"]), cfg) == 2.0
    )  # bonus gated by relevance
    # foundational papers are kept regardless of topic
    cfg["ranking"].update(impact_min=7, impact_weight=0.9)
    assert final_score(mk(0, 5, impact=9), cfg) == 8.1  # irrelevant but landmark
    assert final_score(mk(0, 5, impact=6), cfg) == 0.0  # below impact_min: no floor
    assert final_score(mk(8, 10, impact=9), cfg) == 8.1  # floor, not a sum


def test_ratings_roundtrip(tmp_path):
    from digest import db
    from digest.fetch import Paper

    con = db.connect(str(tmp_path / "d.db"))
    db.upsert(
        con,
        [
            Paper("1", "Loved", "a", [], [], "new", "l"),
            Paper("2", "Meh", "a", [], [], "new", "l"),
        ],
        "2026-10-16",
    )
    f = tmp_path / "ratings.json"
    f.write_text(json.dumps({"exported": "x", "ratings": {"1": 5, "2": 2, "3": 9}}))
    assert db.import_ratings(con, str(f)) == 2  # 9 is out of range → ignored
    assert db.liked_titles(con, 4, 10) == ["Loved"]
    f.write_text(json.dumps({"ratings": {"1": 0}}))  # 0 clears
    db.import_ratings(con, str(f))
    assert db.liked_titles(con, 4, 10) == []


def test_old_db_gets_quality_columns(tmp_path):
    import sqlite3
    from digest import db

    p = str(tmp_path / "old.db")
    c = sqlite3.connect(p)
    c.execute(
        "CREATE TABLE papers (id TEXT PRIMARY KEY, date TEXT NOT NULL, title TEXT NOT NULL, abstract TEXT, "
        "authors TEXT, affiliations TEXT, categories TEXT, tags TEXT, announce_type TEXT, link TEXT, "
        "code_url TEXT, interest REAL, final REAL, reason TEXT, tldr TEXT, why TEXT, author_hits TEXT, inst_hits TEXT)"
    )
    c.commit()
    c.close()
    cols = {r["name"] for r in db.connect(p).execute("PRAGMA table_info(papers)")}
    assert {"quality", "quality_note"} <= cols


def test_parse_affiliations():
    from bs4 import BeautifulSoup
    from digest.enrich import parse_affiliations

    contact = BeautifulSoup(
        '<div class="ltx_authors"><span class="ltx_creator"><span class="ltx_personname">A B</span>'
        '<span class="ltx_contact ltx_role_affiliation"><span class="ltx_contact_name">Affiliation: </span>'
        "Shanghai AI Laboratory  Beihang University\n</span>"
        '<span class="ltx_contact ltx_role_email"><span class="ltx_contact_name">Email: </span>a@b.c</span>'
        "</span></div>",
        "html.parser",
    )
    assert parse_affiliations(contact, ["A B"]) == [
        "Shanghai AI Laboratory",
        "Beihang University",
    ]
    plain = BeautifulSoup(
        '<div class="ltx_authors"><span class="ltx_personname"><span class="ltx_p">'
        '<span class="ltx_font_bold">Yi Li<sup>1</sup>, Jo Ng<sup>2</sup></span>Cornell University\n'
        "<sup>2</sup>University of Pennsylvania</span></span></div>",
        "html.parser",
    )
    assert parse_affiliations(plain, ["Yi Li", "Jo Ng"]) == [
        "Cornell University",
        "University of Pennsylvania",
    ]
    names_only = BeautifulSoup(
        '<div class="ltx_authors"><span class="ltx_personname">Yi Li</span>'
        '<span class="ltx_personname">Jo Ng</span></div>',
        "html.parser",
    )
    assert parse_affiliations(names_only, ["Yi Li", "Jo Ng"]) == []


def test_discord_is_a_single_summary_message(monkeypatch):
    from digest import deliver

    sent = []
    resp = types.SimpleNamespace(status_code=200, raise_for_status=lambda: None)
    monkeypatch.setattr(
        deliver.requests, "post", lambda url, json, timeout: sent.append(json) or resp
    )
    deliver.to_discord(
        "2026-10-17",
        {"total": 454, "on_site": 172, "top": 14},
        "http://hook",
        "https://u.github.io/r/#/?d=2026-10-17",
    )
    assert len(sent) == 1 and "embeds" not in sent[0]
    msg = sent[0]["content"]
    assert (
        "updated" in msg
        and "454" in msg
        and "172" in msg
        and "<https://u.github.io/r/#/?d=2026-10-17>" in msg
    )


def test_empty_feed_notifies_but_processed_day_does_not(tmp_path, monkeypatch):
    import yaml
    sent = []
    monkeypatch.setattr(run.deliver, "notify", lambda hook, text: sent.append(text))
    monkeypatch.setenv("DISCORD_WEBHOOK", "http://hook")
    monkeypatch.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    cfg = yaml.safe_load(open("config.yaml"))
    cfg["delivery"].update(site=False, publish=False, discord=True)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg))
    args = ["--state", str(tmp_path / "seen.json"), "--config", str(cfg_path), "--db", str(tmp_path / "d.db")]
    assert run.main(args, llm=object(), fetcher=lambda *a: []) == 0          # empty feed
    assert len(sent) == 1 and "no new papers" in sent[0]
    seen = {p.id: "2026-10-19" for p in parse_rss(make_rss())}
    (tmp_path / "seen.json").write_text(json.dumps(seen))
    assert run.main(args, llm=object(), fetcher=lambda *a: parse_rss(make_rss())) == 0   # all seen
    assert len(sent) == 1                                                    # stays quiet


def _paper(pid, **kw):
    from digest.fetch import Paper
    return Paper(pid, f"Title {pid}", "abs", ["A B"], ["cs.CV"], "new", "l", **kw)


def test_prune_is_fifo_and_keeps_special_papers(tmp_path):
    from digest import db
    con = db.connect(str(tmp_path / "d.db"))
    for day, ids in (("2026-10-01", ["a1", "a2", "a3"]), ("2026-10-02", ["b1", "b2", "b3"]),
                     ("2026-10-03", ["c1", "c2", "c3"])):
        db.upsert(con, [_paper(i, final=5) for i in ids], day, {"total": 3, "cost": 0, "calls": 0})
    db.set_rating(con, "a1", 4)          # rated → never deleted
    db.set_bookmark(con, "b2", True)     # bookmarked → never deleted
    assert db.prune(con, 5) == 2         # 7 ordinary papers, limit 5 → drop the 2 oldest ordinary
    left = {r["id"] for r in con.execute("SELECT id FROM papers")}
    assert {"a1", "b2"} <= left and not ({"a2", "a3"} & left)
    assert {"b1", "b3", "c1", "c2", "c3"} <= left
    assert db.prune(con, 5) == 0 and db.prune(con, 0) == 0
    db.prune(con, 1)
    assert "2026-10-03" in {r["date"] for r in con.execute("SELECT date FROM days")}
    assert {"a1", "b2"} <= {r["id"] for r in con.execute("SELECT id FROM papers")}


def test_import_bookmarks_and_ratings(tmp_path):
    from digest import db
    con = db.connect(str(tmp_path / "d.db"))
    f = tmp_path / "r.json"
    f.write_text(json.dumps({"ratings": {"x": 5}, "bookmarks": ["y"]}))
    db.import_ratings(con, str(f))
    assert db.ratings(con) == {"x": 5} and db.bookmarks(con) == ["y"]


def test_local_server_serves_everything_and_saves_state(tmp_path):
    import gzip
    import http.server
    import threading
    import urllib.request
    from digest import db, serve
    path = str(tmp_path / "d.db")
    con = db.connect(path)
    db.upsert(con, [_paper("2610.0001", interest=0, final=0), _paper("2610.0002", interest=9, final=9)],
              "2026-10-16", {"total": 2, "cost": 0, "calls": 0})
    con.close()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(path, "T"))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        idx = json.loads(gzip.decompress(urllib.request.urlopen(base + "/data/index.json").read()))
        assert {r[0] for r in idx["papers"]} == {"2610.0001", "2610.0002"}          # includes irrelevant paper
        shard = json.loads(urllib.request.urlopen(base + "/data/d/2026-10-16.json").read())
        assert set(shard) == {"2610.0001", "2610.0002"}
        post = lambda p, b: urllib.request.urlopen(urllib.request.Request(
            base + p, json.dumps(b).encode(), {"Content-Type": "application/json"})).read()
        post("/api/rating", {"id": "2610.0002", "rating": 5})
        post("/api/bookmark", {"id": "2610.0001", "on": True})
        post("/api/like", {"id": "2610.0002", "on": True})
        st = json.loads(urllib.request.urlopen(base + "/api/state").read())
        assert st.pop("explained") == [] and st.pop("explain_on") in (True, False)
        assert st.pop("login_on") is False and st.pop("user") == ""
        assert st == {"ratings": {"2610.0002": 5}, "bookmarks": ["2610.0001"], "likes": ["2610.0002"]}
        assert b"app.js" in urllib.request.urlopen(base + "/").read()
        assert urllib.request.urlopen(base + "/app.js").status == 200
        # the index is revalidated, not re-sent: 304 until papers change (picks don't count)
        import urllib.error
        etag = urllib.request.urlopen(base + "/data/index.json").headers["ETag"]
        again = lambda: urllib.request.urlopen(urllib.request.Request(
            base + "/data/index.json", headers={"If-None-Match": etag}))
        with pytest.raises(urllib.error.HTTPError) as e:
            again()
        assert e.value.code == 304
        con = db.connect(path)
        db.upsert(con, [_paper("2610.0003")], "2026-10-17", {"total": 1, "cost": 0, "calls": 0})
        con.close()
        r = again()
        assert r.status == 200 and r.headers["ETag"] != etag
        day = urllib.request.urlopen(urllib.request.Request(base + "/data/d/2026-10-16.json",
                                                            headers={"Accept-Encoding": "gzip"}))
        assert set(json.loads(gzip.decompress(day.read()))) == {"2610.0001", "2610.0002"}
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(base + "/data/d/2026-10-16.json",
                                                          headers={"If-None-Match": day.headers["ETag"]}))
        assert e.value.code == 304
    finally:
        httpd.shutdown()


def test_public_site_is_capped_but_db_is_not(tmp_path):
    from digest import db, site
    con = db.connect(str(tmp_path / "d.db"))
    for i, day in enumerate(["2026-10-01", "2026-10-02", "2026-10-03"]):
        db.upsert(con, [_paper(f"2610.0{i}00{j}", interest=5, final=5) for j in range(2)], day,
                  {"total": 2, "cost": 0, "calls": 0})
    out = str(tmp_path / "site")
    assert site.build(con, out, "T", 2, 11, max_papers=4) == 4          # newest 4 of 6
    idx = json.load(open(os.path.join(out, "data", "index.json")))
    assert {r[1] for r in idx["papers"]} == {"2026-10-02", "2026-10-03"}
    assert con.execute("SELECT COUNT(*) FROM papers").fetchone()[0] == 6   # DB untouched
    assert not any(f.endswith(".db") for _, _, fs in os.walk(out) for f in fs)


def test_public_site_mirrors_local_preferences(tmp_path):
    from digest import db, site
    con = db.connect(str(tmp_path / "d.db"))
    for i, day in enumerate(["2026-10-01", "2026-10-02", "2026-10-03"]):
        db.upsert(con, [_paper(f"2610.0{i}00{j}", interest=5, final=5) for j in range(2)], day,
                  {"total": 2, "cost": 0, "calls": 0})
    db.set_rating(con, "2610.00000", 5)       # oldest day: outside the cap, but rated
    db.set_bookmark(con, "2610.00001", True)
    out = str(tmp_path / "site")
    site.build(con, out, "T", 2, 11, max_papers=2)
    prefs = json.load(open(os.path.join(out, "data", "prefs.json")))
    assert prefs == {"ratings": {"2610.00000": 5}, "bookmarks": ["2610.00001"], "likes": [], "explained": []}
    idx = json.load(open(os.path.join(out, "data", "index.json")))
    assert {"2610.00000", "2610.00001"} <= {r[0] for r in idx["papers"]}
    assert "export" not in open(os.path.join(out, "index.html")).read().lower()


def test_likes_protected_and_used_as_examples(tmp_path):
    from digest import db
    con = db.connect(str(tmp_path / "d.db"))
    db.upsert(con, [_paper("2610.00001"), _paper("2610.00002")], "2026-10-01",
              {"total": 2, "cost": 0, "calls": 0})
    db.set_like(con, "2610.00001", True)
    assert db.likes(con) == ["2610.00001"]
    assert len(db.liked_titles(con)) == 1
    db.prune(con, 1)
    assert con.execute("SELECT COUNT(*) FROM papers WHERE id='2610.00001'").fetchone()[0] == 1
    db.set_like(con, "2610.00001", False)
    assert db.likes(con) == []


def test_bookmarks_used_as_examples(tmp_path):
    from digest import db
    con = db.connect(str(tmp_path / "d.db"))
    db.upsert(con, [_paper("2610.00001"), _paper("2610.00002")], "2026-10-01",
              {"total": 2, "cost": 0, "calls": 0})
    db.set_bookmark(con, "2610.00001", True)
    db.set_like(con, "2610.00001", True)
    assert len(db.liked_titles(con)) == 1  # bookmarked + liked counts once
    db.set_bookmark(con, "2610.00002", True)
    assert len(db.liked_titles(con)) == 2
    db.set_rating(con, "2610.00002", 2)  # bookmarked but rated low → not an example
    assert len(db.liked_titles(con)) == 1


def test_embeddings_taste_and_similar(tmp_path, monkeypatch):
    import numpy as np
    from digest import db, embed
    con = db.connect(str(tmp_path / "d.db"))
    papers = [_paper(f"2610.{i:05d}") for i in range(12)]
    db.upsert(con, papers, "2026-10-01", {"total": 12, "cost": 0, "calls": 0})
    # two topics: even ids ≈ axis 0, odd ids ≈ axis 1
    def fake(texts):
        out = []
        for t in texts:
            k = int(t.split("#")[1][:4]) if "#" in t else 0
            v = np.array([1.0, 0.05 * k] if k % 2 == 0 else [0.05 * k, 1.0], np.float32)
            out.append(v / np.linalg.norm(v))
        return np.pad(np.array(out), ((0, 0), (0, 382)))
    monkeypatch.setattr(embed, "encode", fake)
    for p in papers:
        con.execute("UPDATE papers SET title=? WHERE id=?", (f"x #{int(p.id[5:]):04d}", p.id))
    assert embed.embed_missing(con) == 12 and embed.embed_missing(con) == 0
    assert embed.taste_scores(con) == {}                       # no picks yet
    for i in (0, 2, 4, 6):
        db.set_like(con, f"2610.{i:05d}", True)
    ts = embed.taste_scores(con)
    even = [v for k, v in ts.items() if int(k[5:]) % 2 == 0]
    odd = [v for k, v in ts.items() if int(k[5:]) % 2 == 1]
    assert min(even) > max(odd)                                # liked topic ranks above the other
    sim = embed.similar(con, "2610.00000")
    assert all(int(i[5:]) % 2 == 0 for i, _ in sim[:5])
    db.prune(con, 3)
    assert con.execute("SELECT COUNT(*) FROM vectors").fetchone()[0] == con.execute("SELECT COUNT(*) FROM papers").fetchone()[0]


class FakeZotero:
    """Just enough of api.zotero.org for zotero.py: collections, item search, item writes."""

    def __init__(self, library=None):
        self.collections, self.items, self.calls = [], dict(library or {}), []

    def __call__(self, method, url, headers=None, timeout=None, params=None, json=None):
        path = url.split("api.zotero.org")[1]
        self.calls.append((method, path, json))
        assert headers["Zotero-API-Key"] == "k" and headers["Zotero-API-Version"] == "3"
        if method == "POST":
            assert headers.get("Zotero-Write-Token")
        r = types.SimpleNamespace(status_code=200, headers={}, raise_for_status=lambda: None)
        if path.endswith("/collections") and method == "GET":
            r.json = lambda: [{"key": k, "data": {"name": n}} for k, n in self.collections]
        elif path.endswith("/collections"):
            self.collections.append(("COLL0001", json[0]["name"]))
            r.json = lambda: {"successful": {"0": {"key": "COLL0001"}}, "failed": {}}
        elif path.endswith("/items/top"):
            # like the real API: quick search matches titles (and creators/year), never URL or ids
            assert params["qmode"] == "titleCreatorYear"
            q = params["q"].lower()
            r.json = lambda: [{"key": k, "version": 3, "data": d} for k, d in self.items.items()
                              if d.get("title") and all(w in d["title"].lower() for w in q.split())]
        elif path.endswith("/items") and method == "POST":
            keys = {}
            for n, it in enumerate(json):
                k = f"ITEM{len(self.items):04d}"
                self.items[k] = it
                keys[str(n)] = {"key": k}
            r.json = lambda: {"successful": keys, "failed": {}}
        elif method == "PATCH":
            assert headers["If-Unmodified-Since-Version"] == "3"
            self.items[path.rsplit("/", 1)[1]].update(json)
            r.json = lambda: {}
        return r


def test_zotero_push_adds_once_and_links_existing(tmp_path, monkeypatch):
    from digest import db, zotero
    monkeypatch.setenv("ZOTERO_API_KEY", "k")
    monkeypatch.setenv("ZOTERO_USER_ID", "42")
    monkeypatch.setattr(zotero, "_user", None)
    fake = FakeZotero({"MINE0001": {"itemType": "preprint", "title": "Title 2610.00002",
                                    "url": "http://arxiv.org/abs/2610.00002", "collections": []}})
    monkeypatch.setattr(zotero.requests, "request", fake)
    con = db.connect(str(tmp_path / "d.db"))
    db.upsert(con, [_paper("2610.00001", tags=["3D"], tldr="short"), _paper("2610.00002")], "2026-10-01",
              {"total": 2, "cost": 0, "calls": 0})
    db.set_like(con, "2610.00001", True)
    db.set_bookmark(con, "2610.00002", True)
    assert zotero.pending(con) == ["2610.00001", "2610.00002"]
    cfg = {"zotero": {"collection": "arxiv-digest", "tag": "arxiv-digest"}}
    assert zotero.sync(con, cfg) == "1 added, 1 linked"
    item = next(d for d in fake.items.values() if d.get("archiveID") == "arXiv:2610.00001")
    assert item["itemType"] == "preprint" and item["collections"] == ["COLL0001"]
    assert {"tag": "3D"} in item["tags"] and item["creators"][0] == {"creatorType": "author", "firstName": "A", "lastName": "B"}
    kids = [d for d in fake.items.values() if d.get("parentItem")]
    assert {k["itemType"] for k in kids} == {"note", "attachment"} and "short" in next(k["note"] for k in kids if k["itemType"] == "note")
    assert fake.items["MINE0001"]["collections"] == ["COLL0001"]           # your copy filed, not duplicated
    n = len(fake.calls)
    assert zotero.sync(con, cfg) == "nothing to push" and zotero.push(con, "2610.00001", cfg) == "already"
    assert len(fake.calls) == n                                              # no API calls once synced


def test_zotero_not_configured_is_a_noop(tmp_path, monkeypatch):
    from digest import zotero
    monkeypatch.delenv("ZOTERO_API_KEY", raising=False)
    monkeypatch.setattr(zotero, "ENV_FILE", str(tmp_path / "missing.env"))
    assert not zotero.configured()
    (tmp_path / "late.env").write_text("ZOTERO_API_KEY=added-later\n")   # key added while the server runs
    monkeypatch.setattr(zotero, "ENV_FILE", str(tmp_path / "late.env"))
    assert zotero.configured()


def test_like_on_local_server_pushes_to_zotero(tmp_path, monkeypatch):
    import http.server, threading, urllib.request
    from digest import db, serve, zotero
    path = str(tmp_path / "d.db")
    con = db.connect(path)
    db.upsert(con, [_paper("2610.00001")], "2026-10-01", {"total": 1, "cost": 0, "calls": 0})
    con.close()
    pushed = threading.Event()
    monkeypatch.setattr(zotero, "configured", lambda: True)
    monkeypatch.setattr(zotero, "push", lambda con, pid, cfg: pushed.set() or "added")
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(path, "T", {}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        post = lambda p, b: json.loads(urllib.request.urlopen(urllib.request.Request(
            base + p, json.dumps(b).encode(), {"Content-Type": "application/json"})).read())
        assert post("/api/like", {"id": "2610.00001", "on": False}) == {"ok": True}
        assert not pushed.wait(0.3)                                           # un-like: no push
        assert post("/api/like", {"id": "2610.00001", "on": True}) == {"ok": True}
        assert pushed.wait(5)
    finally:
        httpd.shutdown()


def test_bibtex_entry():
    from digest import bibtex
    p = {"id": "2610.01234", "date": "2026-10-20", "title": "The  Sheaf & Graph\nNetworks",
         "authors": ['Kurt G\\"odel', "Ada Lovelace"], "categories": ["cs.LG", "math.AT"]}
    e = bibtex.entry(p)
    assert e.startswith("@article{godel2026sheaf,")
    assert "title={The Sheaf \\& Graph Networks}" in e and "author={Kurt Gödel and Ada Lovelace}" in e
    assert "journal={arXiv preprint arXiv:2610.01234}" in e and "year={2026}" in e
    assert bibtex.title("RayCo4D: Ray-Conditioned 4D Motion on $\\mathrm{SE}(3)$ with NeRF/3DGS") == \
        "{RayCo4D:} Ray-Conditioned {4D} Motion on $\\mathrm{SE}(3)$ with {NeRF}/{3DGS}"


def test_taste_never_scores_a_reference_paper_against_itself(tmp_path):
    import numpy as np
    from digest import db, embed
    con = db.connect(str(tmp_path / "d.db"))
    ids = [f"2610.{i:05d}" for i in range(6)]
    db.upsert(con, [_paper(i) for i in ids], "2026-10-01", {"total": 6, "cost": 0, "calls": 0})
    rng = np.random.default_rng(0)
    for i in ids:
        v = rng.normal(size=384).astype(np.float32)
        con.execute("INSERT INTO vectors VALUES (?,?)", (i, (v / np.linalg.norm(v)).astype(np.float16).tobytes()))
    con.commit()
    for i in ids[:3]:
        db.set_like(con, i, True)
    db.set_rating(con, ids[3], 1)                                  # disliked
    ix = embed.Index(con)
    raw = embed._taste_loo(ix, [ids[3]], ids[:3], [ids[3]])[0]
    # with only itself as a negative, leaving it out means no negative penalty at all
    assert abs(raw - embed.taste_raw(ix.rows([ids[3]]), ix.rows(ids[:3]), ix.rows([]))[0]) < 1e-6
    assert set(embed.taste_scores(con, ix)) == set(ids)


def test_zotero_child_failure_does_not_duplicate(tmp_path, monkeypatch):
    from digest import db, zotero
    monkeypatch.setenv("ZOTERO_API_KEY", "k")
    monkeypatch.setenv("ZOTERO_USER_ID", "42")
    fake = FakeZotero()

    def flaky(method, url, **kw):
        if method == "POST" and url.endswith("/items") and kw["json"][0].get("parentItem"):
            raise zotero.requests.ConnectionError("network blip")         # note/PDF link fails
        return fake(method, url, **kw)
    monkeypatch.setattr(zotero.requests, "request", flaky)
    con = db.connect(str(tmp_path / "d.db"))
    db.upsert(con, [_paper("2410.00001")], "2026-10-01", {"total": 1, "cost": 0, "calls": 0})
    db.set_like(con, "2410.00001", True)
    cfg = {"zotero": {}}
    assert zotero.sync(con, cfg) == "1 added"
    assert zotero.sync(con, cfg) == "nothing to push"                     # mapped: no second item
    items = [d for d in fake.items.values() if d.get("itemType") == "preprint"]
    assert len(items) == 1 and items[0]["date"] == "2024"                 # submission year, not digest date


def test_impact_review_rescues_underrated_paper():
    import yaml
    from digest.enrich import final_score
    from digest.score import build_system, review_impact

    cfg = yaml.safe_load(open("config.yaml"))
    assert "Adam: A Method for Stochastic Optimization" in build_system(cfg, [])

    class StubLLM:
        def __init__(self):
            self.seen = []

        def ask_structured(self, model, system, user, schema, max_tokens=0):
            self.seen.append((model, system, user))
            return {"papers": [{"id": "2610.00002", "impact": 8}]}

    papers = [_paper("2610.00001"), _paper("2610.00002"), _paper("2610.00003")]
    for p, i in zip(papers, (5, 4, 1)):
        p.interest, p.quality, p.impact = 1, 5, i
    cfg["ranking"]["impact_review_n"] = 2
    llm = StubLLM()
    assert review_impact(papers, cfg, llm) == [papers[1]]
    model, system, user = llm.seen[0]
    assert model == cfg["models"]["summarizer"] and "Attention Is All You Need" in system
    assert "2610.00003" not in user  # only the top N by impact are reviewed
    assert papers[1].impact == 8 and final_score(papers[1], cfg) >= 7


def test_zotero_disabled_in_config_never_pushes(tmp_path, monkeypatch):
    from digest import db, serve, zotero
    monkeypatch.setenv("ZOTERO_API_KEY", "k")                      # a key is present, but the config says no
    pushed = []
    monkeypatch.setattr(zotero, "push", lambda con, pid, cfg: pushed.append(pid))
    path = str(tmp_path / "d.db")
    db.connect(path).close()
    assert zotero.enabled({}) and zotero.enabled({"zotero": {}}) and zotero.enabled({"zotero": None})
    serve._push_to_zotero(path, "2610.00001", {"zotero": {"enabled": False}})
    assert pushed == [] and not zotero.enabled({"zotero": {"enabled": False}})
    serve._push_to_zotero(path, "2610.00001", {"zotero": {}})
    assert pushed == ["2610.00001"]
    cfg = tmp_path / "lab.yaml"
    cfg.write_text("zotero: {enabled: false}\ndelivery: {}\n")
    assert run.main(["--config", str(cfg), "--zotero-sync", "--db", path]) == 1


def test_db_is_wal_and_index_rev_ignores_picks(tmp_path):
    from digest import db
    con = db.connect(str(tmp_path / "d.db"))
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    r0 = db.papers_rev(con)
    db.upsert(con, [_paper("2610.00001"), _paper("2610.00002")], "2026-10-01", {"total": 2, "cost": 0, "calls": 0})
    r1 = db.papers_rev(con)
    db.set_rating(con, "2610.00001", 5)
    db.set_like(con, "2610.00001", True)
    db.set_bookmark(con, "2610.00002", True)
    assert r0 != r1 == db.papers_rev(con)                       # picks don't force an index rebuild
    db.upsert(con, [_paper("2610.00002")], "2026-10-01")         # a rescore of the newest paper
    r2 = db.papers_rev(con)
    assert r2 != r1
    db.upsert(con, [_paper("2610.00003"), _paper("2610.00004")], "2026-10-02")
    r3 = db.papers_rev(con)
    assert db.prune(con, 1) == 1 and db.papers_rev(con) != r3   # picks are kept; one of the two others goes


class FakeStreamClient:
    """Mimics anthropic.Anthropic().beta.messages.stream(...) for paper explanations."""

    def __init__(self):
        self.beta = types.SimpleNamespace(messages=self)
        self.requests = []
        self.uploaded, self.deleted = [], []
        self.files = types.SimpleNamespace(
            upload=lambda file, **kw: self.uploaded.append(file) or types.SimpleNamespace(id="file_1"),
            delete=lambda fid: self.deleted.append(fid),
        )

    @contextlib.contextmanager
    def stream(self, **kw):
        self.requests.append(kw)
        msg = types.SimpleNamespace(
            model=kw["model"],
            stop_reason="end_turn",
            usage=types.SimpleNamespace(input_tokens=28781, output_tokens=13527),
            content=[
                types.SimpleNamespace(type="thinking", thinking=""),
                types.SimpleNamespace(type="text", text="## In short\nIt fixes softmax."),
            ],
        )
        yield types.SimpleNamespace(get_final_message=lambda: msg)


def test_explain_cli_stores_explanation_and_logs_cost(tmp_path, monkeypatch):
    from digest import db, explain

    pdfs = []
    monkeypatch.setattr(explain, "fetch_pdf", lambda pid: pdfs.append(pid) or b"%PDF-1.7 fake")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    client = FakeStreamClient()
    path = str(tmp_path / "d.db")
    args = ["--config", os.path.join(root, "config.yaml"), "--db", path, "--explain",
            "https://arxiv.org/abs/2610.31642v2", "not-an-id", "arXiv:2610.00001"]
    assert run.main(args, llm=LLM(client)) == 1  # the bad id fails, the other two still run

    assert pdfs == ["2610.31642", "2610.00001"]  # versionless: the same row as the site's
    req = client.requests[0]
    assert req["model"] == run.yaml.safe_load(open(args[1]))["explain"]["model"] and req["fallbacks"] == "default"
    assert req["messages"][0]["content"][0]["type"] == "document"
    assert "Do not review" in req["system"]
    con = db.connect(path)
    x = db.get_explanation(con, "2610.31642")
    assert x["status"] == "done" and x["text"] == "## In short\nIt fixes softmax."
    one = (28781 * 4 + 13527 * 20) / 1e6
    assert x["cost"] == pytest.approx(one)
    assert db.explain_spent(con) == (2, pytest.approx(2 * one))
    # re-explaining replaces the text but keeps both costs in the log
    assert run.main(args[:-2], llm=LLM(client)) == 0
    assert db.explain_spent(con) == (3, pytest.approx(3 * one))


def test_site_button_explains_once_within_budget(tmp_path, monkeypatch):
    import http.server
    import threading
    import time
    import urllib.error
    import urllib.request
    from digest import db, explain, serve, site

    monkeypatch.setattr(explain, "fetch_pdf", lambda pid: b"%PDF-1.7 fake")
    path = str(tmp_path / "d.db")
    con = db.connect(path)
    db.upsert(con, [_paper(f"2610.000{i}", interest=9, final=9) for i in (1, 2, 3)],
              "2026-10-16", {"total": 3, "cost": 0, "calls": 0})
    client = FakeStreamClient()
    cfg = {"explain": {"enabled": True, "daily_budget_usd": 0.5}}
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(path, "T", cfg, LLM(client)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def call(p, body=None):
        req = urllib.request.Request(base + p, json.dumps(body).encode() if body else None,
                                     {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def wait(pid):
        for _ in range(100):
            code, x = call(f"/data/x/{pid}.json")
            if x.get("status") != "pending":
                return x
            time.sleep(0.02)

    try:
        assert call("/api/state")[1]["explain_on"] is True
        assert call("/data/x/2610.0001.json")[0] == 404
        code, x = call("/api/explain", {"id": "2610.0001"})
        assert code == 202 and x["status"] in ("pending", "done")
        x = wait("2610.0001")
        assert x["status"] == "done" and "It fixes softmax." in x["text"] and x["cost"] > 0.38
        assert call("/api/explain", {"id": "2610.0001"})[0] == 200   # done: no second call
        assert len(client.requests) == 1
        assert call("/api/state")[1]["explained"] == ["2610.0001"]
        assert call("/api/explain", {"id": "2610.9999"})[0] == 404    # not in the database
        code, x = call("/api/explain", {"id": "2610.0002"})           # $0.39 spent of $0.50: allowed
        assert code == 202 and wait("2610.0002")["status"] == "done"
        code, x = call("/api/explain", {"id": "2610.0003"})           # $0.77 spent: over budget
        assert code == 429 and "budget" in x["error"]
        assert len(client.requests) == 2
    finally:
        httpd.shutdown()

    # a failed call is marked failed (so the page stops waiting) and can be retried
    monkeypatch.setattr(explain, "fetch_pdf", lambda pid: (_ for _ in ()).throw(ValueError("no PDF")))
    assert db.claim_explanation(con, "2610.0003")
    with pytest.raises(ValueError):
        explain.explain(con, "2610.0003", cfg, LLM(client))
    assert db.get_explanation(con, "2610.0003")["status"] == "failed"
    assert db.claim_explanation(con, "2610.0003") and not db.claim_explanation(con, "2610.0003")

    # the public site publishes finished explanations read-only; explained papers survive pruning
    site.build(con, str(tmp_path / "site"))
    prefs = json.loads((tmp_path / "site/data/prefs.json").read_text())
    assert prefs["explained"] == ["2610.0001", "2610.0002"]
    assert json.loads((tmp_path / "site/data/x/2610.0001.json").read_text())["status"] == "done"
    assert not (tmp_path / "site/data/x/2610.0003.json").exists()
    db.prune(con, 1)
    assert {r[0] for r in con.execute("SELECT id FROM papers")} >= {"2610.0001", "2610.0002"}


def test_big_pdf_is_uploaded_not_inlined(monkeypatch):
    """A 28 MB PDF is 37 MB as base64, over the 32 MB request limit: upload it, then delete it."""
    from digest import llm as llm_mod

    monkeypatch.setattr(llm_mod, "INLINE_PDF_BYTES", 10)
    client = FakeStreamClient()
    LLM(client).ask_document("claude-opus-5-5", "sys", b"%PDF-small", "Explain.")
    assert client.requests[0]["messages"][0]["content"][0]["source"]["type"] == "base64"
    assert client.uploaded == []
    LLM(client).ask_document("claude-opus-5-5", "sys", b"%PDF-1.7 a bigger file", "Explain.")
    assert client.requests[1]["messages"][0]["content"][0]["source"] == {"type": "file", "file_id": "file_1"}
    assert client.uploaded[0][2] == "application/pdf" and client.deleted == ["file_1"]


def test_about_dialog_follows_config(tmp_path):
    import http.server
    import threading
    import urllib.request
    import yaml
    from digest import db, serve, site
    cfg = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "..", "config.kcvl.yaml")))
    html = site.about_html(cfg)
    for c in cfg["categories"]:
        assert f"<code>{c}</code>" in html
    assert site._model_name(cfg["models"]["scorer"]) in html
    assert site._model_name(cfg["explain"]["model"]) in html
    assert "a &amp; b" in site.about_html({"interest_profile": "a & b"})  # the profile is escaped
    path = str(tmp_path / "d.db")
    db.connect(path).close()
    for flag in (True, False):  # the server adds the dialog only when delivery.about is set
        h = serve.make_handler(path, "T", {**cfg, "delivery": {"about": flag}})
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), h)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            page = urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_address[1]}/").read().decode()
        finally:
            httpd.shutdown()
        assert ('id="aboutbox"' in page) == flag and "{{ABOUT}}" not in page


def test_index_says_when_papers_were_last_added(tmp_path):
    import datetime as dt
    from digest import db, site
    con = db.connect(str(tmp_path / "d.db"))
    assert db.updated_at(con) == ""  # a database from before this
    db.upsert(con, [_paper("2610.0001")], "2026-10-16", {"total": 1, "cost": 0, "calls": 0})
    t = dt.datetime.fromisoformat(db.updated_at(con))
    assert abs((dt.datetime.now(dt.timezone.utc) - t).total_seconds()) < 60
    out = str(tmp_path / "site")
    site.build(con, out, "T")
    assert json.load(open(os.path.join(out, "data", "index.json")))["updated"] == db.updated_at(con)


def test_server_counts_visitors_without_keeping_ips(tmp_path):
    import http.server
    import threading
    import urllib.request
    from digest import db, serve
    path = str(tmp_path / "d.db")
    con = db.connect(path)
    db.upsert(con, [_paper("2610.0001")], "2026-10-16", {"total": 1, "cost": 0, "calls": 0})
    con.close()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(path, "T"))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    get = lambda p, h={}: urllib.request.urlopen(urllib.request.Request(base + p, headers=h)).read()
    try:
        get("/"); get("/"); get("/app.js"); get("/data/index.json")    # only page loads count
        get("/", {"X-Forwarded-For": "100.64.0.7"})                    # behind tailscale serve
        urllib.request.urlopen(urllib.request.Request(
            base + "/api/like", json.dumps({"id": "2610.0001", "on": True}).encode(),
            {"Content-Type": "application/json"})).read()
    finally:
        httpd.shutdown()
    con = db.connect(path)
    rows = sorted(tuple(r)[2:] for r in con.execute("SELECT * FROM visits"))
    assert rows == [(1, 0), (2, 1)]                     # two visitors: 2 loads + 1 click, 1 load
    stored = " ".join(r[1] for r in con.execute("SELECT * FROM visits"))
    assert "127.0.0.1" not in stored and "100.64" not in stored
    report = db.visit_report(con)
    assert "2 distinct visitors" in report


def test_login_keeps_picks_personal_and_logged_out_picks_shared(tmp_path):
    import http.server
    import threading
    import urllib.error
    import urllib.request
    from digest import db, serve
    path = str(tmp_path / "d.db")
    con = db.connect(path)
    db.upsert(con, [_paper("2610.0001"), _paper("2610.0002")], "2026-10-16")
    con.close()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(path, "T", {"delivery": {"login": True}}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def call(p, body=None, cookie=""):
        req = urllib.request.Request(base + p, json.dumps(body).encode() if body is not None else None,
                                     {"Content-Type": "application/json", "Cookie": cookie})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read()), r.headers.get("Set-Cookie", "")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()), ""

    try:
        call("/api/like", {"id": "2610.0001", "on": True})                       # logged out: the lab's
        code, j, ck = call("/api/login", {"name": " Alice "})                   # a new ID: an account
        assert code == 200 and j["user"] == "alice" and ck.startswith("user=alice;")
        alice = ck.split(";")[0]
        assert call("/api/login", {"name": "a b"})[0] == 400                      # not a valid ID
        call("/api/bookmark", {"id": "2610.0002", "on": True}, alice)
        call("/api/rating", {"id": "2610.0002", "rating": 5}, alice)
        _, st, _ = call("/api/state", cookie=alice)
        assert st["user"] == "alice" and st["likes"] == [] and st["bookmarks"] == ["2610.0002"]
        assert st["ratings"] == {"2610.0002": 5}
        _, st, _ = call("/api/state")
        assert st["user"] == "" and st["login_on"] and st["likes"] == ["2610.0001"] and st["bookmarks"] == []
        code, _, ck = call("/api/login", {"name": "ALICE"})                     # same ID, same picks
        assert code == 200 and ck.split(";")[0] == alice
        _, _, ck = call("/api/logout", {}, alice)
        assert "Max-Age=0" in ck
        _, st, _ = call("/api/state", cookie="user=mallory")                     # an ID nobody logged in as
        assert st["user"] == "" and st["likes"] == ["2610.0001"]
    finally:
        httpd.shutdown()
    con = db.connect(path)
    assert db.liked_titles(con) == [db.get_paper(con, "2610.0001")["title"]]   # the scorer sees shared picks only
    assert "alice" in db.user_report(con)
    # pruning never drops a paper someone saved in their own account
    db.upsert(con, [_paper("2610.0003")], "2026-10-17")
    db.prune(con, 1)
    assert db.get_paper(con, "2610.0002") and db.get_paper(con, "2610.0001")


def test_taste_follows_the_lab_or_the_logged_in_user(tmp_path):
    import http.server
    import threading
    import urllib.request
    import numpy as np
    from digest import db, serve
    path = str(tmp_path / "d.db")
    con = db.connect(path)
    ids = [f"2610.000{i}" for i in range(8)]
    db.upsert(con, [_paper(i) for i in ids], "2026-10-16")
    rng = np.random.default_rng(0)
    for i in ids:
        v = rng.normal(size=384).astype(np.float32)
        con.execute("INSERT INTO vectors VALUES (?,?)", (i, (v / np.linalg.norm(v)).astype(np.float16).tobytes()))
    con.commit()
    for i in ids[:3]:
        db.set_like(con, i, True)                      # the lab's picks
    alice = db.login(con, "alice")
    for i in ids[4:7]:
        db.set_bookmark(con, i, True, alice)           # alice's own
    con.close()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(path, "T", {"delivery": {"login": True}}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    get = lambda c="": json.loads(urllib.request.urlopen(urllib.request.Request(
        base + "/api/taste", headers={"Cookie": c})).read())
    try:
        lab, mine = get(), get(f"user={alice}")
        assert get() == lab                            # served from the cache
    finally:
        httpd.shutdown()
    assert len(lab) == len(mine) == 8 and lab != mine


def test_accounts_are_off_unless_configured(tmp_path):
    import http.server
    import threading
    import urllib.error
    import urllib.request
    from digest import db, serve
    path = str(tmp_path / "d.db")
    db.connect(path).close()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(path, "T", {}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        req = urllib.request.Request(base + "/api/login", b'{"name":"a"}',
                                     {"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        assert e.value.code == 404
        st = json.loads(urllib.request.urlopen(base + "/api/state").read())
        assert st["login_on"] is False and st["user"] == ""
    finally:
        httpd.shutdown()


ATOM_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
<entry><id>http://arxiv.org/abs/2608.07408v2</id>
<published>2026-08-07T17:59:01Z</published>
<title>Addressable Memory
  for Video World Models</title>
<summary>  We give video world
 models a memory. </summary>
<author><name>Xindi Wu</name></author><author><name>Olga Russakovsky</name></author>
<category term="cs.CV" scheme="http://arxiv.org/schemas/atom"/><category term="cs.LG"/>
</entry>
<entry><id>http://arxiv.org/abs/hep-th/9901001v1</id><published>1999-01-04T00:00:00Z</published>
<title>Old style</title><summary>x</summary><author><name>A B</name></author></entry>
<entry><id>http://arxiv.org/api/errors#incorrect_id_format_for_bogus</id><title>Error</title>
<summary>incorrect id format for bogus</summary></entry>
</feed>"""


def test_parse_arxiv_api():
    from digest.fetch import parse_api
    got = parse_api(ATOM_FEED)
    assert [(p.id, d) for p, d in got] == [("2608.07408", "2026-08-07"), ("hep-th/9901001", "1999-01-04")]
    p = got[0][0]
    assert p.title == "Addressable Memory for Video World Models" and p.abstract == "We give video world models a memory."
    assert p.authors == ["Xindi Wu", "Olga Russakovsky"] and p.categories == ["cs.CV", "cs.LG"]
    assert p.link == "https://arxiv.org/abs/2608.07408"


def test_add_papers_by_id(tmp_path, monkeypatch, capsys):
    import numpy as np
    from digest import db, embed, fetch
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = str(tmp_path / "d.db")
    con = db.connect(path)
    db.upsert(con, [_paper("2610.00001", tldr="keep me", interest=8.0)], "2026-10-01")
    con.close()
    asked = []
    monkeypatch.setattr(fetch, "fetch_by_id", lambda ids: asked.append(ids) or fetch.parse_api(ATOM_FEED))
    monkeypatch.setattr(embed, "encode", lambda texts: np.eye(len(texts), 384, dtype=np.float32))
    args = ["--config", os.path.join(root, "config.yaml"), "--db", path, "--like", "--add",
            "https://arxiv.org/pdf/2608.07408v2", "arXiv:2610.00001", "2608.07408"]
    assert run.main(args) == 0
    assert asked == [["2608.07408"]]                       # only the new one is looked up, once
    con = db.connect(path)
    assert db.get_paper(con, "2610.00001")["tldr"] == "keep me"   # existing paper not overwritten
    p = db.get_paper(con, "2608.07408")
    assert p["date"] == "2026-08-07" and p["title"].startswith("Addressable")
    assert sorted(db.likes(con)) == ["2608.07408", "2610.00001"] and db.bookmarks(con) == []
    assert con.execute("SELECT COUNT(*) FROM vectors WHERE id='2608.07408'").fetchone()[0] == 1
    out = capsys.readouterr().out
    assert "2610.00001: already in the database" in out and "2608.07408: added (2026-08-07)" in out
    monkeypatch.setattr(fetch, "fetch_by_id", lambda ids: [])
    assert run.main(["--config", os.path.join(root, "config.yaml"), "--db", path, "--add", "2611.99999"]) == 1
    assert "2611.99999: not found on arXiv" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        run.main(["--config", os.path.join(root, "config.yaml"), "--db", path, "--like"])


def test_page_title_and_icon_follow_config():
    from digest import site
    page = site.page_html("KCVL arXiv digest")
    assert "<title>KCVL arXiv digest</title>" in page and 'href="favicon.svg"' in page and "{{" not in page
    lab = site.page_html("T", icon="lab")
    assert 'href="favicon-lab.svg"' in lab and 'href="favicon-lab.png"' in lab
    for name in ("favicon.svg", "favicon.png", "favicon-lab.svg", "favicon-lab.png"):
        assert os.path.isfile(os.path.join(site.ASSETS, name))


def test_configured_models_have_prices():
    """An unpriced model would be logged at the wrong cost, which explain.daily_budget_usd relies on."""
    import yaml
    from digest.llm import PRICES
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in ("config.yaml", "config.kcvl.yaml"):
        c = yaml.safe_load(open(os.path.join(root, name)))
        assert {c["models"]["scorer"], c["models"]["summarizer"], c["explain"]["model"]} <= set(PRICES)


def test_schema_failure_is_retried():
    usage = types.SimpleNamespace(input_tokens=1, output_tokens=1)
    replies = [("schema_enforcement_failed", '{"half": 1}'), ("end_turn", '{"ok": 1}')]

    def create(**kw):
        stop, text = replies.pop(0)
        return types.SimpleNamespace(
            stop_reason=stop, usage=usage, content=[types.SimpleNamespace(type="text", text=text)])

    llm = LLM(types.SimpleNamespace(messages=types.SimpleNamespace(create=create)))
    assert llm.ask_structured("claude-sonnet-5-6", "s", "u", {}) == {"ok": 1}


def test_two_processes_can_upgrade_an_old_database_at_once(tmp_path):
    """Both see last_seen missing; the one whose ALTER comes second must carry on."""
    from digest import db
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE users (name TEXT PRIMARY KEY, created_at TEXT)")
    old.commit()

    class Racing(sqlite3.Connection):
        def execute(self, sql, *a):
            if sql.startswith("ALTER TABLE users"):
                old.execute(sql)  # the other process gets there first
                old.commit()
            return super().execute(sql, *a)

    con = sqlite3.connect(path, factory=Racing)
    con.row_factory = sqlite3.Row
    db._add_column(con, "users", "last_seen", "TEXT")
    assert "last_seen" in {r["name"] for r in con.execute("PRAGMA table_info(users)")}
