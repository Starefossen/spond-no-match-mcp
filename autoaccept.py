"""Deterministic Spond auto-accept (home-uo2z, Hans 2026-12-05).

Accept every unanswered event in a kid's own groups up to DAYS ahead, by member id
from family.yaml, unless something below blocks it; blocked events become one
parent line each. Never touch an event the family has answered, and never accept
again an event the watcher's record says we saw answered (Spond resets answers
when an event moves).
"""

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
# Listed further than DAYS so events answered early are in the record before they come into the window.
LIST_DAYS = 30
MAX_EVENTS = 200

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
    r"(?i)(\b(betal\w*|innbetal\w*|forhåndsbetal\w*|vipps\w*|egenandel\w*|\w*kontingent\w*|\w*avgift\w*|pris|prisen|priser"
    r"|kr|kroner|faktura\w*|billett\w*)\b|\b\d+\s*(kr|nok)\b|\b(kr\.?|nok)\s*\d|\bkoster\s+\d|\b\d+,-)"
)
VOLUNTEER = re.compile(r"(?i)(dugnad|kiosk|vakt\b|ryddehjelp|ballhenter|sjåfør|kjøring|frivillig)")
# An all-day family calendar event blocks only if its title clearly means the family is away.
AWAY = re.compile(r"(?i)(ferie|reise|bortreist|borte|hytt|utenlands|\btur\b|\w+tur\b|fly\b|leir)")


CATEGORIES = [
    {"bursdag", "fyller", "jubileum"},
    {"ferie", "fri", "fridag", "planleggingsdag", "høstferie", "vinterferie", "juleferie", "påskeferie", "sommerferie"},
    {"skole", "skolen", "sfo", "foreldremøte", "utviklingssamtale", "lekser", "barnehage", "barnehagen"},
    {"korps", "korpsøvelse", "kor", "musikk", "piano", "gitar", "konsert", "kulturskole", "kulturskolen"},
    {"middag", "lunsj", "frokost", "mat", "kafe", "pizza"},
    {"trening", "fotball", "håndball", "svømming", "kamp", "cup", "turn", "ski", "dans", "klatring", "speider"}
    | {"turnering", "fotballtrening", "håndballtrening", "svømmetrening"},
]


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


def _duration(value: str) -> timedelta:
    m = re.fullmatch(r"P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", value.strip())
    if not m:
        raise ValueError("bad DURATION")
    w, d, h, mi, sec = (int(x or 0) for x in m.groups())
    return timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=sec)


def parse_ical(text: str, start: datetime, end: datetime) -> list[CalEvent]:
    """Events overlapping [start, end); RRULE, EXDATE, DURATION and RECURRENCE-ID handled.
    Not an iCal feed raises ValueError (calendar down); one bad event is skipped."""
    lines = re.sub(r"\r?\n[ \t]", "", text.lstrip("\ufeff")).splitlines()
    if not lines or lines[0].strip() != "BEGIN:VCALENDAR":
        raise ValueError("not an iCal feed")
    raw: list[dict] = []
    ev: dict | None = None
    for line in lines:
        if line == "BEGIN:VEVENT":
            ev = {"ex": [], "props": []}
        elif line == "END:VEVENT" and ev is not None:
            raw.append(ev)
            ev = None
        elif ev is not None and ":" in line:
            ev["props"].append(line.split(":", 1))
    events, overrides = [], {}
    for ev in raw:
        try:
            for prop, value in ev["props"]:
                name = prop.split(";")[0].upper()
                if name in ("DTSTART", "DTEND", "RECURRENCE-ID"):
                    ev[name] = _parse_dt(prop, value)
                elif name == "DURATION":
                    ev["DURATION"] = _duration(value)
                elif name == "SUMMARY":
                    ev["title"] = value.replace("\\,", ",").strip()
                elif name in ("RRULE", "UID", "STATUS"):
                    ev[name] = value.strip()
                elif name == "EXDATE":
                    ev["ex"] += [_parse_dt(prop, v)[0] for v in value.split(",")]
        except ValueError:
            continue
        if "RECURRENCE-ID" in ev:
            overrides.setdefault(ev.get("UID", ""), []).append(ev)
        events.append(ev)
    out: list[CalEvent] = []
    for ev in events:
        if "RECURRENCE-ID" not in ev:
            ev["ex"] += [o["RECURRENCE-ID"][0] for o in overrides.get(ev.get("UID", ""), []) if "UID" in ev]
        try:
            out.extend(_expand(ev, start, end))
        except (ValueError, TypeError, OverflowError) as e:
            logger.warning("autoaccept: skipped a calendar event: %s", type(e).__name__)
    return out


def _rrule(rule: str, all_day: bool) -> str:
    # DTSTART is tz-aware, so dateutil wants UNTIL in UTC; date-only UNTIL means the end of that day.
    def fix(m: re.Match) -> str:
        v = m.group(1)
        if re.fullmatch(r"\d{8}", v):
            return f"UNTIL={v}T235959Z"
        return f"UNTIL={v}" if v.endswith("Z") else f"UNTIL={v[:15]}Z"

    return re.sub(r"UNTIL=([0-9TZ]+)", fix, rule)


def _expand(ev: dict, start: datetime, end: datetime) -> list[CalEvent]:
    if "DTSTART" not in ev or ev.get("STATUS") == "CANCELLED":
        return []
    s, all_day = ev["DTSTART"]
    if "DTEND" in ev:
        e = ev["DTEND"][0]
    elif "DURATION" in ev:
        e = s + ev["DURATION"]
    else:
        e = s + (timedelta(days=1) if all_day else timedelta(0))
    dur = e - s
    starts = [s]
    if "RRULE" in ev and "RECURRENCE-ID" not in ev:
        rs = rruleset()
        rs.rrule(rrulestr(_rrule(ev["RRULE"], all_day), dtstart=s, ignoretz=False))
        for x in ev["ex"]:
            rs.exdate(x)
        starts = rs.between(start - dur - timedelta(days=1), end, inc=True)
    title = ev.get("title", "")
    return [CalEvent(title, x, x + dur, all_day) for x in starts if _overlaps(x, x + dur, start, end)]


def _words(title: str) -> list[str]:
    return re.findall(r"[\wæøå]+", title.lower())


def _key(title: str, kid: str) -> str:
    k = kid.lower()
    return " ".join(w for w in _words(title) if w != k and w.removesuffix("s") != k)


def _category(title: str) -> int:
    for i, c in enumerate(CATEGORIES):
        for w in _words(title):
            if w in c or (len(w) > 8 and any(len(x) > 3 and w.endswith(x) for x in c)):
                return i
    return -1


def same_event(heading: str, s: datetime, e: datetime, c: "CalEvent", kid: str, kids: list[str]) -> bool:
    """Port of min-side sameEvent: the calendar copy of the kid's Spond activity is not a clash.
    Same title once the kid's name is out, starting within 15 min; or the same category with start
    and end within 15 min when the calendar title names this kid and no other kid."""
    if c.all_day:
        return False
    near = lambda a, b: abs(a - b) <= timedelta(minutes=15)  # noqa: E731
    kh, kc = _key(heading, kid), _key(c.title, kid)
    if kh and kh == kc and near(s, c.start):
        return True
    named = {k for k in kids if any(w == k.lower() or w.removesuffix("s") == k.lower() for w in _words(c.title))}
    if named != {kid}:
        return False
    cat = _category(c.title)
    return cat >= 0 and cat == _category(heading) and near(s, c.start) and near(e, c.end)


def calendar_blocks(
    cal: list[CalEvent], s: datetime, e: datetime, heading: str = "", kid_names: tuple = (), kids: list[str] = ()
) -> CalEvent | None:
    for c in cal:
        if any(same_event(heading, s, e, c, k, list(kids)) for k in kid_names):
            continue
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
        group = str(((ev.get("recipients") or {}).get("group") or {}).get("name") or "").strip()
        if not group:
            continue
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
            stamp = re.sub(r"[^0-9A-Za-z]", "", str(ev.get("updated", "")))[:24]
            say(f"moved:{eid}-{stamp}", f"{what}: endret, og svaret ble nullstilt. Svar selv i Spond.")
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
        if unknown := sorted(set(ev) - KNOWN_FIELDS):
            field = re.sub(r"[^A-Za-z0-9]", "", unknown[0])[:40] or "x"
            say(f"unknown:{field}", f"{what}: ukjent felt «{field}» i Spond, meld på selv.")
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
        kid_names = tuple(dict.fromkeys(k["name"] for k, _ in cands))
        if c := calendar_blocks(cal, s, t, ev.get("heading", ""), kid_names, [k["name"] for k in kids]):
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


async def run(service, known: list[str], dry_run: bool = False) -> dict:
    """POST /api/autoaccept/run: one fresh Spond listing (no cache, so a parent's answer a minute
    ago is seen), the plan, then the accepts by member id."""
    now = datetime.now(UTC)
    events = await service._client.get_events(
        min_start=now, max_end=now + timedelta(days=LIST_DAYS), max_events=MAX_EVENTS
    )
    if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
        raise ValueError("Spond events answer is not a list")
    if len(events) >= MAX_EVENTS:
        # A full page may hide events (and their answers): fail rather than plan on a truncated list.
        raise ValueError("Spond listing hit max_events")
    cal = await fetch_calendar(os.environ.get("CALENDAR_URL", ""), now, now + timedelta(days=DAYS + 1))
    parents = [p.strip() for p in os.environ.get("PARENT_NAMES", "").split(",") if p.strip()]
    p = plan(events, service._kids, cal, set(known), parents, now)
    done: list[str] = []
    for eid, mid in p["accept"]:
        if not dry_run:
            await service.change_response(eid, mid, True)
            logger.info("autoaccept: accepted event %s member %s…", eid, mid[:4])
        done.append(eid)
    done = list(dict.fromkeys(done))
    return {"accept": done, "answered": p["answered"] + done, "notify": p["notify"], "dry_run": dry_run}
