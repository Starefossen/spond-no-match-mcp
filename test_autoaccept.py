"""Guards of the auto-accept rule (home-uo2z); one test per guard."""

import json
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
    svc.get_events = AsyncMock(side_effect=RuntimeError("401") if fail else None, return_value=events or [])
    svc.change_response = AsyncMock(return_value={})
    return svc


@pytest.fixture
def calendar(monkeypatch):
    monkeypatch.setattr(autoaccept, "fetch_calendar", AsyncMock(return_value=[]))
    monkeypatch.setattr(autoaccept, "datetime", MagicMock(now=lambda tz=None: NOW))


async def test_run_accepts_by_member_id_and_records(calendar):
    svc = service([event()])
    out = json.loads(await autoaccept.run(svc))
    svc.change_response.assert_awaited_once_with("E1", "M_EMMA", True)
    assert out["accept"] == ["E1"] and out["answered"] == ["E1"]


async def test_run_dry_run_changes_nothing(calendar):
    svc = service([event()])
    await autoaccept.run(svc, dry_run=True)
    svc.change_response.assert_not_awaited()


async def test_spond_error_takes_no_action(calendar):
    svc = service(fail=True)
    with pytest.raises(RuntimeError):
        await autoaccept.run(svc)
    svc.change_response.assert_not_awaited()
