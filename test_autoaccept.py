"""Guards of the auto-accept rule (home-uo2z); one test per guard."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

import autoaccept
from autoaccept import CalEvent, parse_ical, plan

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
KIDS = [
    {"name": "Emma", "groups": ["Solvik IL 2017"], "member_ids": ["M_EMMA"]},
    {"name": "Oliver", "groups": ["Fjordvik FK G2013"], "member_ids": ["M_OLIVER"]},
]
PARENTS = ["Ola", "Kari"]


def ts(hours: float) -> str:
    return (NOW + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def event(eid="E1", start=30, hours=1.5, group="Solvik IL 2017", unanswered=("M_EMMA",), **kw):
    e = {
        "id": eid,
        "heading": "Trening",
        "description": "",
        "startTimestamp": ts(start),
        "endTimestamp": ts(start + hours),
        "recipients": {"group": {"name": group}},
        "behalfOfIds": ["M_EMMA", "M_OLIVER"],
        "responses": {"acceptedIds": [], "declinedIds": [], "unansweredIds": list(unanswered)},
        "type": "EVENT",
    }
    e.update(kw)
    return e


def run_plan(events, cal=(), known=()):
    return plan(events, KIDS, None if cal is None else list(cal), set(known), PARENTS, NOW)


def keys(p):
    return [n["key"].split(":")[0] for n in p["notify"]]


def test_accepts_unanswered_event_by_member_id():
    p = run_plan([event()])
    assert p["accept"] == [("E1", "M_EMMA")] and p["notify"] == []


def test_overlapping_spond_event_for_same_kid_blocks():
    other = event("E2", start=31, unanswered=(), responses={"acceptedIds": ["M_EMMA"]})
    p = run_plan([event(), other])
    assert p["accept"] == [] and keys(p) == ["clash"]


def test_overlapping_calendar_event_blocks():
    cal = [CalEvent("Tannlege", NOW + timedelta(hours=30), NOW + timedelta(hours=31), False)]
    p = run_plan([event()], cal)
    assert p["accept"] == [] and keys(p) == ["cal"]


def test_all_day_calendar_event_blocks_only_when_away():
    day = NOW.replace(hour=0) + timedelta(days=1)
    bday = [CalEvent("Bursdag mormor", day, day + timedelta(days=1), True)]
    assert run_plan([event()], bday)["accept"] == [("E1", "M_EMMA")]
    trip = [CalEvent("Hyttetur", day, day + timedelta(days=1), True)]
    assert run_plan([event()], trip)["accept"] == []


def test_paid_event_is_never_accepted():
    p = run_plan([event(description="Egenandel 200 kr betales med Vipps")])
    assert p["accept"] == [] and keys(p) == ["paid"]


def test_unknown_field_fails_closed():
    p = run_plan([event(payment={"amount": 200})])
    assert p["accept"] == [] and keys(p) == ["unknown"]


def test_dugnad_suggests_a_free_parent():
    cal = [CalEvent("Ola fotball", NOW + timedelta(hours=30), NOW + timedelta(hours=31), False)]
    p = run_plan([event(heading="Dugnad kiosk")], cal)
    assert p["accept"] == [] and keys(p) == ["dugnad"] and "Kari ser ledig ut" in p["notify"][0]["line"]
    p = run_plan([event(tasks={"openTasks": [{"id": "T"}]})], [CalEvent("Møte", NOW, NOW + timedelta(days=3), False)])
    assert p["accept"] == [] and "Ingen av dere ser ledige ut" in p["notify"][0]["line"]


def test_event_answered_by_family_is_never_touched():
    declined = event(responses={"declinedIds": ["M_OLIVER"], "unansweredIds": ["M_EMMA"]})
    p = run_plan([declined])
    assert p["accept"] == [] and p["notify"] == [] and p["answered"] == ["E1"]


def test_reset_after_move_is_not_accepted_again():
    p = run_plan([event()], known=["E1"])
    assert p["accept"] == [] and keys(p) == ["moved"]


def test_wrong_member_is_never_accepted():
    # Another child named Emma in the group, not in family.yaml member ids and not ours to answer for.
    p = run_plan([event(unanswered=("M_OTHER_EMMA",), behalfOfIds=["M_OTHER_EMMA"])])
    assert p["accept"] == []
    # Our id but in a group that is not Emma's.
    assert run_plan([event(group="Fremmed IL")])["accept"] == []
    # Our id, but the account may not answer for it.
    assert run_plan([event(behalfOfIds=[])])["accept"] == []


def test_window_is_seven_days():
    assert run_plan([event(start=8 * 24)])["accept"] == []
    assert run_plan([event(start=-1)])["accept"] == []


def test_calendar_down_accepts_nothing_and_says_so_once():
    p = run_plan([event("E1"), event("E2", start=60)], cal=None)
    assert p["accept"] == [] and keys(p) == ["caldown"]


def test_parse_ical_expands_rrule_and_exdate():
    feed = (
        "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:Piano\r\nDTSTART;TZID=Europe/Oslo:20261201T170000\r\n"
        "DTEND;TZID=Europe/Oslo:20261201T180000\r\nRRULE:FREQ=WEEKLY\r\nEXDATE;TZID=Europe/Oslo:20261208T170000\r\n"
        "END:VEVENT\r\nBEGIN:VEVENT\r\nSUMMARY:Ferie\r\nDTSTART;VALUE=DATE:20261210\r\n"
        "DTEND;VALUE=DATE:20261211\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    evs = parse_ical(feed, NOW, NOW + timedelta(days=10))
    got = sorted((e.title, e.start.strftime("%m-%d"), e.all_day) for e in evs)
    assert got == [("Ferie", "12-10", True), ("Piano", "12-15", False)]


def service(events=None, fail=False):
    svc = MagicMock()
    svc._kids = KIDS
    svc.get_events = AsyncMock(return_value=[])
    svc._client.get_events = AsyncMock(side_effect=RuntimeError("401") if fail else None, return_value=events or [])
    svc.change_response = AsyncMock(return_value={})
    return svc


@pytest.fixture
def calendar(monkeypatch):
    monkeypatch.setattr(autoaccept, "fetch_calendar", AsyncMock(return_value=[]))
    monkeypatch.setattr(autoaccept, "datetime", MagicMock(now=lambda tz=None: NOW))


async def test_run_accepts_by_member_id_and_records(calendar):
    svc = service([event()])
    out = await autoaccept.run(svc, [])
    svc.change_response.assert_awaited_once_with("E1", "M_EMMA", True)
    assert out["accept"] == ["E1"] and out["answered"] == ["E1"]


async def test_run_lists_fresh_30_days_not_the_cache(calendar):
    svc = service([event()])
    await autoaccept.run(svc, [])
    svc.get_events.assert_not_awaited()
    kw = svc._client.get_events.await_args.kwargs
    assert kw["max_end"] - kw["min_start"] == timedelta(days=30)


def test_answered_beyond_seven_days_is_recorded_but_not_accepted():
    far = event("E5", start=20 * 24, responses={"acceptedIds": ["M_EMMA"]})
    p = run_plan([far, event("E6", start=20 * 24)])
    assert p["answered"] == ["E5"] and p["accept"] == []


async def test_run_dry_run_changes_nothing(calendar):
    svc = service([event()])
    await autoaccept.run(svc, [], dry_run=True)
    svc.change_response.assert_not_awaited()


async def test_spond_error_takes_no_action(calendar):
    svc = service(fail=True)
    with pytest.raises(RuntimeError):
        await autoaccept.run(svc, [])
    svc.change_response.assert_not_awaited()


def test_calendar_copy_of_the_same_activity_does_not_block():
    s, e = NOW + timedelta(hours=30), NOW + timedelta(hours=31.5)
    assert run_plan([event()], [CalEvent("Emma trening", s, e, False)])["accept"] == [("E1", "M_EMMA")]
    near = [CalEvent("Emmas fotball", s + timedelta(minutes=10), e - timedelta(minutes=5), False)]
    assert run_plan([event()], near)["accept"] == [("E1", "M_EMMA")]
    other_kid = [CalEvent("Oliver trening", s, e, False)]
    assert run_plan([event()], other_kid)["accept"] == []


def test_empty_group_name_matches_no_kid():
    assert run_plan([event(group="")])["accept"] == []


def test_second_move_notifies_again():
    k1 = run_plan([event(updated=1)], known=["E1"])["notify"][0]["key"]
    k2 = run_plan([event(updated=2)], known=["E1"])["notify"][0]["key"]
    assert k1.startswith("moved:E1") and k1 != k2


def test_unknown_field_notice_names_the_field():
    n = run_plan([event(payment={})])["notify"][0]
    assert n["key"] == "unknown:payment" and "«payment»" in n["line"]


@pytest.mark.parametrize(
    "text,paid",
    [
        ("Egenandel 200", True),
        ("Egenandelen dekker buss", True),
        ("Prisen er 150", True),
        ("Priser kommer", True),
        ("Cupavgift", True),
        ("Treningskontingent for våren", True),
        ("Innbetaling innen fredag", True),
        ("Forhåndsbetaling", True),
        ("Koster 100 kroner", True),
        ("Inngang 50,-", True),
        ("Vippser til kasserer", True),
        ("Faktura sendes", True),
        ("Billetter til kampen", True),
        ("NOK 200", True),
        ("200 NOK", True),
        ("Det koster 50", True),
        ("Ta med nok drikke", False),
        ("Trening som vanlig", False),
        ("Kristiansand-tur", False),
    ],
)
def test_paid_words(text, paid):
    assert bool(autoaccept.PAID.search(text)) is paid


CAL = "BEGIN:VCALENDAR\r\n{}END:VCALENDAR\r\n"


def vevent(*props):
    return "BEGIN:VEVENT\r\n" + "".join(p + "\r\n" for p in props) + "END:VEVENT\r\n"


def titles(feed):
    return sorted(
        (e.title, e.start.strftime("%m-%d %H:%M"), e.end.strftime("%H:%M"))
        for e in parse_ical(feed, NOW, NOW + timedelta(days=10))
    )


def test_ical_date_only_until_and_one_bad_event_skipped():
    feed = CAL.format(
        vevent(
            "SUMMARY:Piano",
            "DTSTART;TZID=Europe/Oslo:20261201T170000",
            "DTEND;TZID=Europe/Oslo:20261201T180000",
            "RRULE:FREQ=WEEKLY;UNTIL=20261210",
        )
        + vevent("SUMMARY:Bad", "DTSTART:garbage")
        + vevent("SUMMARY:Ok", "DTSTART:20261209T100000Z", "DURATION:PT2H")
    )
    assert titles(feed) == [("Ok", "12-09 10:00", "12:00"), ("Piano", "12-08 17:00", "18:00")]


def test_ical_recurrence_id_moves_one_occurrence():
    feed = CAL.format(
        vevent(
            "UID:u1",
            "SUMMARY:Korps",
            "DTSTART;TZID=Europe/Oslo:20261201T170000",
            "DTEND;TZID=Europe/Oslo:20261201T180000",
            "RRULE:FREQ=WEEKLY",
        )
        + vevent(
            "UID:u1",
            "SUMMARY:Korps",
            "RECURRENCE-ID;TZID=Europe/Oslo:20261208T170000",
            "DTSTART;TZID=Europe/Oslo:20261209T190000",
            "DTEND;TZID=Europe/Oslo:20261209T200000",
        )
    )
    assert titles(feed) == [("Korps", "12-09 19:00", "20:00"), ("Korps", "12-15 17:00", "18:00")]


def test_not_an_ical_feed_is_calendar_down():
    with pytest.raises(ValueError):
        parse_ical("<html>login</html>", NOW, NOW + timedelta(days=1))


@pytest.fixture
def client(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    import main
    import mcpauth

    for group, name, tok in [("read", "varden", "read-token-xyz-0001"), ("write", "varden", "write-token-xyz-001")]:
        (tmp_path / group).mkdir()
        (tmp_path / group / name).write_text(tok + "\n")
    (tmp_path / "autoaccept").mkdir()
    (tmp_path / "autoaccept" / "watcher").write_text("autoaccept-token-xyz\n")
    run = AsyncMock(return_value={"accept": [], "answered": [], "notify": [], "dry_run": False})
    monkeypatch.setattr(main.auth, "run", run)
    return TestClient(main.build_app(mcpauth.load(str(tmp_path))), raise_server_exceptions=False), run


def test_endpoint_only_for_the_watcher_key(client):
    c, run = client
    for tok in ("read-token-xyz-0001", "write-token-xyz-001", "nope"):
        assert (
            c.post("/api/autoaccept/run", json={"known": []}, headers={"Authorization": f"Bearer {tok}"}).status_code
            == 401
        )
    assert c.post("/sse", headers={"Authorization": "Bearer autoaccept-token-xyz"}).status_code == 401
    ok = c.post("/api/autoaccept/run", json={"known": []}, headers={"Authorization": "Bearer autoaccept-token-xyz"})
    assert ok.status_code == 200 and run.await_count == 1


@pytest.mark.parametrize("body", [{}, {"known": "E1,E2"}, {"known": ["bad;id"]}, {"known": [1]}])
def test_endpoint_requires_known(client, body):
    c, run = client
    r = c.post("/api/autoaccept/run", json=body, headers={"Authorization": "Bearer autoaccept-token-xyz"})
    assert r.status_code == 400 and run.await_count == 0


def test_auto_accept_is_not_an_mcp_tool():
    from server import TOOLS

    assert "auto_accept" not in {t["name"] for t in TOOLS}


async def test_full_listing_page_fails_instead_of_truncating(calendar):
    svc = service([event(f"E{i}") for i in range(autoaccept.MAX_EVENTS)])
    with pytest.raises(ValueError):
        await autoaccept.run(svc, [])
    svc.change_response.assert_not_awaited()


def test_ical_leading_bom_is_ok():
    feed = "\ufeff" + CAL.format(vevent("SUMMARY:Ok", "DTSTART:20261209T100000Z", "DURATION:PT1H"))
    assert titles(feed) == [("Ok", "12-09 10:00", "11:00")]
