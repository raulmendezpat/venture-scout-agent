import email
from datetime import date, timedelta

import run
from agents import analyst, trends
from agents.common import load_config, load_sources
from agents.store import Store


def test_mock_run_end_to_end(tmp_path):
    db = tmp_path / "v.db"
    assert run.main(["--mock", "--weekly", "--db", str(db), "--today", "2026-11-05"]) == 0
    s = Store(str(db))
    assert s.db.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 4 * len(load_sources()["groups"])
    ledger = s.idea_ledger()
    assert {l["title"] for l in ledger} >= {"Recepcionista IA para clínicas"}
    # second run two days later: items dedupe, ideas keep one history row per run
    assert run.main(["--mock", "--db", str(db), "--today", "2026-11-07"]) == 0
    assert s.db.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 4 * len(load_sources()["groups"])
    assert s.db.execute("SELECT COUNT(*) FROM idea_scores").fetchone()[0] == 6


def test_filters_and_evidence():
    cfg = load_config()
    from tests.fakes import fake_llm
    from agents.common import LLM
    items = [{"url": "https://example.org/news/0", "title": "t", "summary": "s"}]
    out = analyst.analyse_ideas(LLM(fake=fake_llm), cfg, {}, items, {}, [])
    by = {i["title"]: i for i in out["ideas"]}
    good = by["Recepcionista IA para clínicas"]
    assert good["passes"] and good["evidence_urls"] == ["https://example.org/news/0"]
    assert not by["Plataforma SaaS de cumplimiento"]["passes"]
    assert "conflicto alto con QFD" in by["Asesoría de resiliencia para consejos municipales"]["fails"]
    assert out["ideas"][0]["title"] == good["title"]


def test_rising_terms(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    cfg = load_config()
    today = date(2026, 11, 20)
    old = (today - timedelta(days=20)).isoformat()
    for n in range(4):
        s.add_item({"url": f"https://a/{n}", "title": "x", "keywords": ["ai agents"], "_words": []}, "r", old)
        s.add_item({"url": f"https://b/{n}", "title": "y", "keywords": ["ai receptionist", "ai agents"], "_words": []},
                   "r", today.isoformat())
    tr = trends.analyse(s, today.isoformat(), cfg)
    assert tr["rising_tags"][0]["term"] == "ai receptionist"


def test_words_drop_stopwords():
    w = trends.words("The new AI receptionist for Brisbane clinics")
    assert "ai receptionist" in w and "the" not in w and "brisbane" not in w


def test_mock_email_written(tmp_path, monkeypatch):
    db = tmp_path / "v.db"
    run.main(["--mock", "--db", str(db), "--today", "2026-11-05"])
    emls = sorted(run.ROOT.glob("out/2026-11-05_*/report.eml"))
    msg = email.message_from_bytes(emls[-1].read_bytes())
    assert "Venture Scout" in msg["Subject"] and "Recepcionista" in msg["Subject"]


def test_email_uses_secrets(monkeypatch):
    from agents import report
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None): sent["host"] = (host, port)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, u, p): sent["login"] = (u, p)
        def send_message(self, m): sent["to"], sent["from"] = m["To"], m["From"]

    monkeypatch.setattr(report.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setenv("GMAIL_USER", "me@gmail.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
    monkeypatch.delenv("EMAIL_TO", raising=False)
    cfg = load_config()
    assert report.recipient(cfg) == "me@gmail.com"
    report.send("s", "# hola", report.recipient(cfg))
    assert sent["login"] == ("me@gmail.com", "abcdefghijklmnop") and sent["to"] == "me@gmail.com"
    monkeypatch.setenv("EMAIL_TO", "other@example.com")
    assert report.recipient(cfg) == "other@example.com"
    assert run.main(["--test-email"]) == 0 and sent["to"] == "other@example.com"


def _msg(content, stop):
    import anthropic
    return anthropic.types.Message.model_validate({
        "id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "content": content,
        "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 10, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                  "server_tool_use": {"web_search_requests": 1, "web_fetch_requests": 0}}})


SEARCH = {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": [
    {"type": "web_search_result", "url": "https://example.org/a", "title": "A", "page_age": "2 days ago",
     "encrypted_content": "x"}]}
SCHEMA = {"type": "object", "properties": {"items": {"type": "array"}}, "required": ["items"]}


def _client(responses, calls):
    class M:
        def create(self, **kw):
            calls.append(kw)
            return responses.pop(0) if responses else _msg([{"type": "text", "text": "still thinking"}], "end_turn")

    class C:
        messages = M()
    return C()


def test_truncated_answer_is_retried_with_more_tokens():
    from agents.common import LLM
    calls = []
    cut = _msg([{"type": "tool_use", "id": "t1", "name": "report", "input": {"items": [1]}}], "max_tokens")
    ok = _msg([{"type": "tool_use", "id": "t2", "name": "report", "input": {"items": [1, 2]}}], "tool_use")
    llm = LLM(client=_client([cut, ok], calls))
    out = llm.structured(model="claude-haiku-5-5", system="s", user="u", schema=SCHEMA, name="report",
                         max_tokens=1000, server_tools=[{"type": "web_search_20250305", "name": "web_search"}])
    assert out == {"items": [1, 2]} and calls[1]["max_tokens"] == 2000
    assert calls[1]["messages"][-1]["content"][0]["type"] == "tool_result"


def test_salvage_when_model_never_answers():
    from agents.common import LLM
    calls = []
    first = _msg([{"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "q"}},
                  SEARCH, {"type": "text", "text": "Found A."}], "end_turn")
    responses = [first] + [_msg([{"type": "text", "text": "more"}], "end_turn") for _ in range(7)]
    responses.append(_msg([{"type": "tool_use", "id": "t9", "name": "report", "input": {"items": ["A"]}}], "tool_use"))
    llm = LLM(client=_client(responses, calls))
    out = llm.structured(model="claude-haiku-5-5", system="s", user="u", schema=SCHEMA, name="report",
                         server_tools=[{"type": "web_search_20250305", "name": "web_search"}])
    assert out == {"items": ["A"]}
    last = calls[-1]
    assert all(t.get("name") != "web_search" for t in last["tools"]) and "https://example.org/a" in last["messages"][0]["content"]


def test_network_section_only_verified(tmp_path):
    db = tmp_path / "v.db"
    run.main(["--mock", "--db", str(db), "--today", "2026-11-05"])
    md = sorted(run.ROOT.glob("out/2026-11-05_*/reports/2026-11-05.md"))[-1].read_text(encoding="utf-8")
    net = md[md.index("## Red de contactos"):md.index("## Ideas que no pasan")]
    assert "Brisbane AI Builders" in net and "Invented Group" not in net
    assert "Presenciales en Brisbane" in net and "Brisbane AI Founders Night" in net
    assert "Online agents workshop" in net.split("**En línea**")[1] and "Past event" not in net
    assert "linkedin.com/in/alex-example" in net and "linkedin.com/in/invented" not in net
    assert "Invented Person" not in net


def test_migrates_old_database(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.executescript("CREATE TABLE people (key TEXT PRIMARY KEY, name TEXT, role TEXT, org TEXT, url TEXT, themes TEXT, "
                    "why TEXT, first_seen TEXT, last_seen TEXT, mentions INTEGER DEFAULT 0);"
                    "CREATE TABLE events (key TEXT PRIMARY KEY, name TEXT, event_date TEXT, location TEXT, url TEXT, "
                    "why TEXT, first_seen TEXT);")
    c.commit(); c.close()
    s = Store(str(db))
    s.add_event({"name": "e", "date": "2099-01-01", "format": "online", "url": "u"}, "2026-11-05")
    s.upsert_person({"name": "n", "org": "o", "linkedin_url": "https://www.linkedin.com/in/n"}, "2026-11-05")
    assert s.upcoming_events("2026-11-05", 100000)[0]["format"] == "online"


def test_linkedin_url_variants_match():
    assert analyst.norm_url("https://au.linkedin.com/in/jane-doe/?trk=x") == analyst.norm_url("https://www.linkedin.com/in/jane-doe")
    assert analyst.norm_url("http://www.example.org/a/") == "example.org/a"


def test_cost_table_with_totals(tmp_path):
    from agents import report
    s = Store(str(tmp_path / "c.db"))
    s.save_run("2026-10-30_0500", "2026-10-30", 1, 1, 1.0, [])
    s.save_run("2026-11-02_0500", "2026-11-02", 1, 1, 2.0, [])
    cfg = load_config()
    cost = {"usd": 1.0, "aud": 1.42, "per_model": {
        "claude-haiku-5-5": {"calls": 9, "input": 1000, "output": 200, "cache_write": 0, "cache_read": 0,
                             "web_searches": 40, "usd": 0.6},
        "claude-sonnet-5-5": {"calls": 2, "input": 5000, "output": 900, "cache_write": 0, "cache_read": 0,
                              "web_searches": 0, "usd": 0.4}}}
    L = "\n".join(report.cost_section(cost, cfg["pricing"], cfg["models"], s.cost_totals("2026-11-04", "x")))
    assert "| claude-haiku-5-5 | collector | 9 | 1,000 | 200 | 40 | 0.60 |" in L
    assert "**Total ejecución** | | **11** | | | **40** | **1.00** | **1.42**" in L
    assert "Acumulado del mes (2 ejecuciones)" in L and "| 3.42 |" in L
    assert "Acumulado desde 2026-10-30 (3 ejecuciones)" in L and "| 4.42 |" in L


def test_calls_are_streamed_when_client_supports_it():
    from agents.common import LLM
    seen = {}
    final = _msg([{"type": "tool_use", "id": "t1", "name": "report", "input": {"items": [1]}}], "tool_use")

    class Stream:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get_final_message(self): return final

    class M:
        def stream(self, **kw):
            seen.update(kw)
            return Stream()
        def create(self, **kw):
            raise AssertionError("must stream")

    class C:
        messages = M()
    out = LLM(client=C()).structured(model="claude-sonnet-5-5", system="s", user="u", schema=SCHEMA, name="report",
                                     max_tokens=24000)
    assert out == {"items": [1]} and seen["max_tokens"] == 24000


def test_brisbane_trends_section(tmp_path):
    db = tmp_path / "v.db"
    run.main(["--mock", "--db", str(db), "--today", "2026-11-05"])
    md = sorted(run.ROOT.glob("out/2026-11-05_*/reports/2026-11-05.md"))[-1].read_text(encoding="utf-8")
    sec = md[md.index("## Tendencias de emprendimiento en Brisbane"):md.index("## Red de contactos")]
    assert "Cafeterías de especialidad en Moreton Bay" in sec and "Tema sin evidencia" not in sec
    assert "Actividad por sector en Brisbane y Queensland" in sec and "Salud y bienestar" in sec
    assert "Tecnología e IA" not in sec.split("Actividad por sector")[1]   # australia-scoped items are excluded
    s = Store(str(db))
    assert s.local_topics()[0]["title"] == "Cafeterías de especialidad en Moreton Bay"
    run.main(["--mock", "--db", str(db), "--today", "2026-11-07"])
    assert s.local_topics()[0]["runs"] == 2


def test_report_goes_to_extra_recipients(monkeypatch):
    from agents import report
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, u, p): pass
        def send_message(self, m): sent["to"] = m["To"]

    monkeypatch.setattr(report.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setenv("GMAIL_USER", "me@gmail.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "x")
    monkeypatch.delenv("EMAIL_TO", raising=False)
    cfg = load_config()
    to = report.report_recipients(cfg)
    assert to == "me@gmail.com, Lumendez7@hotmail.com"
    report.send("s", "# hola", to)
    assert sent["to"] == "me@gmail.com, Lumendez7@hotmail.com"
    assert report.recipient(cfg) == "me@gmail.com"   # failure notices and test emails: main recipient only


def test_stringified_lists_are_repaired():
    from agents.common import coerce, schema_errors
    raw = {"market_summary": "x",
           "domain_scores": '[{"domain": "d", "score": 70, "reason": "r"}]',
           "ideas": "[]"}
    fixed = coerce(raw, analyst.IDEAS_SCHEMA)
    assert fixed["domain_scores"][0]["score"] == 70 and fixed["ideas"] == []
    assert schema_errors(fixed, analyst.IDEAS_SCHEMA) == []
    assert schema_errors({"market_summary": "x", "domain_scores": "oops", "ideas": []}, analyst.IDEAS_SCHEMA)


def test_invalid_result_is_retried():
    from agents.common import LLM
    calls = []
    bad = _msg([{"type": "tool_use", "id": "t1", "name": "report", "input": {"items": "not a list"}}], "tool_use")
    ok = _msg([{"type": "tool_use", "id": "t2", "name": "report", "input": {"items": [1]}}], "tool_use")
    out = LLM(client=_client([bad, ok], calls)).structured(model="claude-sonnet-5-5", system="s", user="u",
                                                           schema=SCHEMA, name="report")
    assert out == {"items": [1]}
    assert "Invalid result" in calls[1]["messages"][-1]["content"][0]["content"]


def test_run_survives_idea_analyst_failure(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("Model did not return rank_ideas")
    monkeypatch.setattr(analyst, "analyse_ideas", boom)
    assert run.main(["--mock", "--db", str(tmp_path / "v.db"), "--today", "2026-12-06"]) == 0
    md = sorted(run.ROOT.glob("out/2026-12-06_*/reports/2026-12-06.md"))[-1].read_text(encoding="utf-8")
    assert "Error en ideas" in md and "## Red de contactos" in md
