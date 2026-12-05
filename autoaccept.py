"""Deterministic Spond auto-accept (home-uo2z, Hans 2026-12-05).

Accept every unanswered event in a kid's own groups up to DAYS ahead, by member id
from family.yaml, unless something below blocks it; blocked events become one
parent line each. Never touch an event the family has answered, and never accept
again an event the watcher's record says we saw answered (Spond resets answers
when an event moves).
"""

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from dateutil.rrule import rruleset, rrulestr

from server import LOCAL_TZ, WEEKDAYS_NO, fuzzy_match_group, parse_timestamp

logger = logging.getLogger(__name__)

DAYS = 7

# Every top-level event field seen in live Spond JSON (193 listed events and a paid event's GET, 2026-12-05). A new
# field may mean payment or something else we do not understand: fail closed.
KNOWN_FIELDS = frozenset(
    "attachments autoAccept autoReminderTime autoReminderType behalfOfIds cancelled cancelledReason clubId clubName "
    "comments commentsDisabled createdTime creatorId description endTimestamp expired heading hidden id lastNagged "
    "location matchEvent maxAccepted meetupPrior meetupTimestamp modifiedFromSeries muted openEnded owners "
    "participantsHidden picture recipients registered replyToEmail responses rsvpDate seriesId seriesOrdinal "
    "startTimestamp tasks type updated visibility".split()
)
ANSWERED = ("acceptedIds", "declinedIds", "waitinglistIds", "unconfirmedIds")
# Spond has no price field, not even on a paid event (HAR 2026-12-05), so paid means these words.
PAID = re.compile(
    r"(?i)\b(betal\w*|vipps|egenandel|kontingent|påmeldingsavgift|pris|kr|nok|\d+\s*(kr|nok)|kr\.?\s*\d+)\b"
)
VOLUNTEER = re.compile(r"(?i)(dugnad|kiosk|vakt\b|ryddehjelp|ballhenter|sjåfør|kjøring|frivillig)")
# An all-day family calendar event blocks only if its title clearly means the family is away.
AWAY = re.compile(r"(?i)(ferie|reise|bortreist|borte|hytt|utenlands|\btur\b|\w+tur\b|fly\b|leir)")


@dataclass
class CalEvent:
    title: str
    start: datetime
    end: datetime
    all_day: bool


def when(dt: datetime) -> str:
    t = dt.astimezone(LOCAL_TZ)
    return f"{WEEKDAYS_NO[t.weekday()][:3]} {t.day}.{t.month} {t:%H:%M}"


def _overlaps(a0, a1, b0, b1) -> bool:
    return a0 < b1 and b0 < a1


def _parse_dt(prop: str, value: str) -> tuple[datetime, bool]:
    params = dict(p.split("=", 1) for p in prop.split(";")[1:] if "=" in p)
    if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", value):
        d = datetime.strptime(value[:8], "%Y%m%d")
        return d.replace(tzinfo=LOCAL_TZ), True
    if value.endswith("Z"):
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=ZoneInfo("UTC")), False
    try:
        tz = ZoneInfo(params.get("TZID", "Europe/Oslo"))
    except Exception:
        tz = LOCAL_TZ
    return datetime.strptime(value[:15], "%Y%m%dT%H%M%S").replace(tzinfo=tz), False


def parse_ical(text: str, start: datetime, end: datetime) -> list[CalEvent]:
    """Events overlapping [start, end); RRULE and EXDATE expanded.
    shortcut: RECURRENCE-ID overrides are ignored (the series slot still counts), upgrade if that blocks wrongly."""
    lines = re.sub(r"\r?\n[ \t]", "", text).splitlines()
    out: list[CalEvent] = []
    ev: dict | None = None
    for line in lines:
        if line == "BEGIN:VEVENT":
            ev = {"ex": []}
        elif line == "END:VEVENT" and ev is not None:
            out.extend(_expand(ev, start, end))
            ev = None
        elif ev is not None and ":" in line:
            prop, value = line.split(":", 1)
            name = prop.split(";")[0].upper()
            if name in ("DTSTART", "DTEND"):
                ev[name] = _parse_dt(prop, value)
            elif name == "SUMMARY":
                ev["title"] = value.replace("\\,", ",").strip()
            elif name == "RRULE":
                ev["rrule"] = value
            elif name == "EXDATE":
                ev["ex"] += [_parse_dt(prop, v)[0] for v in value.split(",")]
            elif name == "RECURRENCE-ID":
                ev["override"] = True
            elif name == "STATUS":
                ev["status"] = value
    return out


def _expand(ev: dict, start: datetime, end: datetime) -> list[CalEvent]:
    if "DTSTART" not in ev or ev.get("override") or ev.get("status") == "CANCELLED":
        return []
    s, all_day = ev["DTSTART"]
    e = ev["DTEND"][0] if "DTEND" in ev else s + (timedelta(days=1) if all_day else timedelta(0))
    dur = e - s
    starts = [s]
    if "rrule" in ev:
        rs = rruleset()
        rs.rrule(rrulestr(ev["rrule"], dtstart=s, ignoretz=False))
        for x in ev["ex"]:
            rs.exdate(x)
        starts = rs.between(start - dur - timedelta(days=1), end, inc=True)
    title = ev.get("title", "")
    return [CalEvent(title, x, x + dur, all_day) for x in starts if _overlaps(x, x + dur, start, end)]


def calendar_blocks(cal: list[CalEvent], s: datetime, e: datetime) -> CalEvent | None:
    for c in cal:
        if _overlaps(c.start, c.end, s, e) and (not c.all_day or AWAY.search(c.title)):
            return c
    return None


def free_parents(cal: list[CalEvent], parents: list[str], s: datetime, e: datetime) -> list[str]:
    """Parents with nothing overlapping that names them; an overlapping event that names
    no parent makes everyone busy (the family calendar does not say whose it is)."""
    busy: set[str] = set()
    for c in cal:
        if not _overlaps(c.start, c.end, s, e) or (c.all_day and not AWAY.search(c.title)):
            continue
        named = {p for p in parents if re.search(rf"(?i)\b{re.escape(p)}\b", c.title)}
        busy |= named or set(parents)
    return [p for p in parents if p not in busy]


def plan(
    events: list[dict],
    kids: list[dict],
    cal: list[CalEvent] | None,
    known: set[str],
    parents: list[str],
    now: datetime,
) -> dict:
    """{accept: [(event_id, member_id)], answered: [event ids], notify: [{key, line}]}; no I/O."""
    accept: list[tuple[str, str]] = []
    answered: list[str] = []
    notify: list[dict] = []
    ours = {m for k in kids for m in k.get("member_ids", [])}

    def say(key: str, line: str) -> None:
        notify.append({"key": key, "line": line})

    def kid_window(e: dict) -> tuple[datetime, datetime] | None:
        s, t = parse_timestamp(e.get("startTimestamp", "")), parse_timestamp(e.get("endTimestamp", ""))
        return (s, t or s) if s else None

    cal_down_said = False
    for ev in events:
        eid = ev.get("id")
        if not isinstance(eid, str) or not re.fullmatch(r"[0-9A-Za-z_]+", eid):
            continue
        r = ev.get("responses") if isinstance(ev.get("responses"), dict) else {}
        family = ours | set(ev.get("behalfOfIds") or [])
        if any(family & set(r.get(k) or []) for k in ANSWERED):
            answered.append(eid)
            continue
        win = kid_window(ev)
        if ev.get("cancelled") or ev.get("expired") or not win or not (now < win[0] <= now + timedelta(days=DAYS)):
            continue
        group = ((ev.get("recipients") or {}).get("group") or {}).get("name", "")
        unanswered = set(r.get("unansweredIds") or []) & set(ev.get("behalfOfIds") or [])
        cands = [
            (k, m)
            for k in kids
            if fuzzy_match_group(group, k.get("groups", []))
            for m in k.get("member_ids", [])
            if m in unanswered
        ]
        if not cands:
            continue
        s, t = win
        names = " og ".join(dict.fromkeys(k["name"] for k, _ in cands))
        what = f"Spond: {names}, {ev.get('heading', '').strip()[:60]} {when(s)}"
        if eid in known:
            say(f"moved:{eid}", f"{what}: endret, og svaret ble nullstilt. Svar selv i Spond.")
            continue
        text = f"{ev.get('heading', '')} {ev.get('description', '')}"
        tasks = ev.get("tasks") or {}
        if VOLUNTEER.search(text) or tasks.get("openTasks") or tasks.get("assignedTasks"):
            if cal is None:
                who = "Kalenderen kunne ikke leses"
            elif free := free_parents(cal, parents, s, t):
                who = f"{' eller '.join(free)} ser ledig ut"
            else:
                who = "Ingen av dere ser ledige ut"
            say(f"dugnad:{eid}", f"{what}: dugnad/oppgave, meldes ikke på automatisk. {who}.")
            continue
        if set(ev) - KNOWN_FIELDS:
            say(f"unknown:{eid}", f"{what}: ukjent felt i Spond, meld på selv.")
            continue
        if PAID.search(text):
            say(f"paid:{eid}", f"{what}: koster trolig penger, meld på selv.")
            continue
        mine = {m for k, _ in cands for m in k.get("member_ids", [])}

        def busy(o: dict) -> bool:
            ro = o.get("responses") or {}
            ow = kid_window(o)
            return bool(
                o is not ev
                and not o.get("cancelled")
                and ow
                and _overlaps(ow[0], ow[1], s, t)
                and mine & set((ro.get("acceptedIds") or []) + (ro.get("unansweredIds") or []))
            )

        clash = next((o for o in events if busy(o)), None)
        if clash:
            say(f"clash:{eid}", f"{what}: kolliderer med {clash.get('heading', '').strip()[:40]} i Spond. Svar selv.")
            continue
        if cal is None:
            if not cal_down_said:
                say(
                    f"caldown:{now.astimezone(LOCAL_TZ):%Y-%m-%d}",
                    "Spond: familiekalenderen kunne ikke leses, så ingen ble meldt på i dag.",
                )
                cal_down_said = True
            continue
        if c := calendar_blocks(cal, s, t):
            say(f"cal:{eid}", f"{what}: kolliderer med «{c.title[:40]}» i familiekalenderen. Svar selv.")
            continue
        accept += [(eid, m) for _, m in cands]
    return {"accept": accept, "answered": answered, "notify": notify}


async def fetch_calendar(url: str, start: datetime, end: datetime) -> list[CalEvent] | None:
    """None when the feed is not configured or cannot be read; the caller then accepts nothing."""
    if not url:
        return None
    url = re.sub(r"^webcal://", "https://", url.strip())
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as http:
            res = await http.get(url)
            res.raise_for_status()
            if len(res.content) > 4 << 20:
                raise ValueError("feed too large")
            return parse_ical(res.text, start, end)
    except Exception as e:
        logger.warning("autoaccept: calendar unavailable: %s", type(e).__name__)
        return None


async def run(service, known: str = "", dry_run: bool = False) -> str:
    """The auto_accept tool: one Spond listing, the plan, then the accepts by member id."""
    now = datetime.now(UTC)
    events = await service.get_events(days=DAYS)
    if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
        raise ValueError("Spond events answer is not a list")
    cal = await fetch_calendar(os.environ.get("CALENDAR_URL", ""), now, now + timedelta(days=DAYS + 1))
    parents = [p.strip() for p in os.environ.get("PARENT_NAMES", "").split(",") if p.strip()]
    known_ids = {k for k in known.split(",") if k}
    p = plan(events, service._kids, cal, known_ids, parents, now)
    done: list[str] = []
    for eid, mid in p["accept"]:
        if not dry_run:
            await service.change_response(eid, mid, True)
            logger.info("autoaccept: accepted event %s member %s…", eid, mid[:4])
        done.append(eid)
    done = list(dict.fromkeys(done))
    return json.dumps(
        {"accept": done, "answered": p["answered"] + done, "notify": p["notify"], "dry_run": dry_run},
        ensure_ascii=False,
    )
