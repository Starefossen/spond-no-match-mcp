"""Spond MCP server — service layer, tool definitions, and formatting."""

import logging
import os
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo

import httpx
from spond.spond import Spond

logger = logging.getLogger(__name__)

WEEKDAYS_NO = ["mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag"]
LOCAL_TZ = ZoneInfo("Europe/Oslo")


class Unauthorized(Exception):
    """Spond answered 401; SpondAuth.run logs in again and retries."""


class ToolError(Exception):
    """A tool failure the caller should see as isError=true; the message is shown after scrubbing.

    link is a URL we built from Spond data (maybe signed); it is appended unscrubbed."""

    def __init__(self, message: str, link: str = ""):
        super().__init__(message)
        self.link = link


class SpondService:
    """Wraps the Spond library with TTL caching and family member resolution."""

    GROUPS_TTL = 3600.0  # 1 hour
    EVENTS_TTL = 300.0  # 5 minutes
    MEMBERS_TTL = 3600.0  # 1 hour

    def __init__(self, client: Spond, kids_config: list[dict] | None = None):
        self._client = client
        self._kids = kids_config or []
        self._cache: dict[str, tuple[Any, float]] = {}
        self._family_members: dict[str, str] | None = None
        self._group_map: dict[str, str] | None = None

    def _get_cached(self, key: str, ttl: float) -> Any | None:
        if key in self._cache:
            data, ts = self._cache[key]
            if time.monotonic() - ts < ttl:
                return data
        return None

    def _set_cached(self, key: str, data: Any) -> None:
        self._cache[key] = (data, time.monotonic())

    def clear_cache(self) -> None:
        self._cache.clear()
        self._family_members = None
        self._group_map = None

    async def get_groups(self) -> list[dict]:
        cached = self._get_cached("groups", self.GROUPS_TTL)
        if cached is not None:
            return cached
        groups = await self._client.get_groups()
        self._set_cached("groups", groups)
        return groups

    async def get_group_map(self) -> dict[str, str]:
        if self._group_map is not None:
            return self._group_map
        groups = await self.get_groups()
        self._group_map = {g["id"]: g["name"] for g in groups}
        return self._group_map

    async def resolve_family_members(self) -> dict[str, str]:
        """Map Spond member IDs to kid names using configured groups + first name matching."""
        if self._family_members is not None:
            return self._family_members

        groups = await self.get_groups()
        family: dict[str, str] = {}

        for kid in self._kids:
            kid_name = kid["name"]
            kid_groups = kid.get("groups", [])

            for group in groups:
                if not fuzzy_match_group(group["name"], kid_groups):
                    continue
                for member in group.get("members", []):
                    if member.get("firstName", "").lower() == kid_name.lower():
                        family[member["id"]] = kid_name
                        break

        self._family_members = family
        return family

    def find_group_id(self, group_name: str, groups: list[dict]) -> str | None:
        name_lower = group_name.lower()
        for g in groups:
            if name_lower in g["name"].lower() or g["name"].lower() in name_lower:
                return g["id"]
        return None

    def get_kid_group_names(self, kid_name: str) -> list[str]:
        for kid in self._kids:
            if kid["name"].lower() == kid_name.lower():
                return kid.get("groups", [])
        return []

    async def get_events(
        self, days: int = 7, group_id: str | None = None, from_days: int = 0, from_midnight: bool = False
    ) -> list[dict]:
        cache_key = f"events:{days}:{from_days}:{group_id or 'all'}:{from_midnight}"
        cached = self._get_cached(cache_key, self.EVENTS_TTL)
        if cached is not None:
            return cached

        now = datetime.now(UTC)
        min_start = now + timedelta(days=from_days) if from_days > 0 else now
        if from_midnight:
            min_start = now.astimezone(LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        events = await self._client.get_events(
            min_start=min_start,
            max_end=now + timedelta(days=from_days + days),
            group_id=group_id,
        )
        self._set_cached(cache_key, events)
        return events

    async def get_event(self, event_id: str) -> dict:
        # The library's get_event only searches the last get_events window, so invites outside it failed.
        return await self._api_get(f"sponds/{event_id}")

    async def change_response(self, event_id: str, member_id: str, accept: bool, decline_message: str = "") -> dict:
        payload = {"accepted": "true"} if accept else {"accepted": "false"}
        if not accept and decline_message:
            payload["declineMessage"] = decline_message
        result = await self._client.change_response(event_id, member_id, payload)
        self.clear_cache()
        if not isinstance(result, dict):
            raise ValueError(f"Unexpected API response type: {type(result).__name__}")
        logger.info(
            "change_response for member %s on event %s: accept=%s result_keys=%s",
            member_id,
            event_id,
            accept,
            list(result.keys()),
        )
        return result

    async def vote_poll(self, post_id: str, option_id: str, member_id: str, value: bool = True) -> dict:
        """PUT core/v1/posts/{post}/poll/vote/{option}/{member} (Spond web app; confirmed by a HAR 2026-12-05).
        value=False removes the vote. Returns the updated post."""
        client = self._client
        if not client.token:
            await client.login()
        url = f"{client.api_url}posts/{post_id}/poll/vote/{option_id}/{member_id}"
        async with client.clientsession.put(url, headers=client.auth_headers, json={"value": value}) as r:
            if r.status != 200:
                raise RuntimeError(f"Spond svarte {r.status} på stemmen")
            return await r.json()

    async def find_member_id(self, kid_name: str) -> str | None:
        family = await self.resolve_family_members()
        for member_id, name in family.items():
            if name.lower() == kid_name.lower():
                return member_id
        return None

    async def close(self) -> None:
        if hasattr(self._client, "clientsession") and self._client.clientsession:
            await self._client.clientsession.close()

    POSTS_TTL = 300.0  # 5 minutes
    CHATS_TTL = 60.0  # 1 minute

    async def _api_get(self, path: str, params: dict | None = None, chat: bool = False) -> Any:
        """GET a Spond endpoint the library does not wrap. Read-only: GET never marks anything as read."""
        client = self._client
        if not client.token:
            await client.login()
        if chat:
            if not client._chat_url:
                await client._login_chat()
            url, headers = f"{client._chat_url}/{path}", {"auth": client._auth}
        else:
            url, headers = f"{client.api_url}{path}", client.auth_headers
        async with client.clientsession.get(url, headers=headers, params=params) as r:
            if r.status != 200:
                raise RuntimeError(f"Spond svarte {r.status} på {path}")
            return await r.json()

    async def get_people_map(self) -> dict[str, str]:
        """Map member, profile and guardian ids to full names (posts, comments and chats use profile ids)."""
        cached = self._get_cached("people", self.MEMBERS_TTL)
        if cached is not None:
            return cached
        people: dict[str, str] = {}
        for group in await self.get_groups():
            for member in group.get("members", []):
                for person in [member, *member.get("guardians", [])]:
                    name = f"{person.get('firstName', '')} {person.get('lastName', '')}".strip()
                    for pid in (person.get("id"), (person.get("profile") or {}).get("id")):
                        if pid and name:
                            people[pid] = name
        self._set_cached("people", people)
        return people

    async def get_posts(self, group_id: str | None = None, max_posts: int = 20) -> list[dict]:
        cache_key = f"posts:{group_id or 'all'}:{max_posts}"
        cached = self._get_cached(cache_key, self.POSTS_TTL)
        if cached is not None:
            return cached
        # The library asks only for type=PLAIN (no polls), and Spond's groupId filter skips newer posts
        # in some groups (live 2026-12-01), so fetch both types unfiltered and filter here.
        posts: list[dict] = []
        for kind in ("PLAIN", "POLL"):
            params = {"type": kind, "max": str(max_posts if not group_id else 50), "includeComments": "true"}
            posts += await self._api_get("posts/", params) or []
        if group_id:
            # shortcut: a quiet group may have no post among the newest 50; page if that bites.
            posts = [p for p in posts if p.get("groupId") == group_id]
        result = sorted(posts, key=lambda p: p.get("timestamp", ""), reverse=True)[:max_posts]
        self._set_cached(cache_key, result)
        return result

    async def get_post(self, post_id: str) -> dict | None:
        return next((p for p in await self.get_posts(max_posts=50) if p.get("id") == post_id), None)

    async def get_chats(self, max_chats: int = 20) -> list[dict]:
        cache_key = f"chats:{max_chats}"
        cached = self._get_cached(cache_key, self.CHATS_TTL)
        if cached is not None:
            return cached
        chats = await self._client.get_messages(max_chats=max_chats)
        result = chats or []
        self._set_cached(cache_key, result)
        return result

    async def get_chat_messages(self, chat_id: str, limit: int = 20) -> list[dict]:
        # spond 1.2.x has no get_msg_history; the web app reads GET {chat_url}/chats/{id}/messages.
        # ponytail: the endpoint returns the newest 10 regardless of params; paging param unknown.
        messages = await self._api_get(f"chats/{chat_id}/messages", {"max": str(limit)}, chat=True) or []
        return sorted(messages, key=lambda m: m.get("msgNum", 0))[-limit:]

    async def get_activities(self, limit: int = 50) -> list[dict]:
        """The app's notification tab (GET /activities), newest first."""
        return await self._api_get("activities", {"max": str(limit)}) or []


def fuzzy_match_group(group_name: str, configured_names: list[str]) -> bool:
    name_lower = group_name.lower()
    for configured in configured_names:
        if configured.lower() in name_lower or name_lower in configured.lower():
            return True
    return False


def parse_timestamp(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.astimezone(LOCAL_TZ)
    except (ValueError, TypeError):
        return None


def norwegian_weekday(weekday: int) -> str:
    return WEEKDAYS_NO[weekday]


def format_event_summary(event: dict, family_members: dict[str, str] | None = None) -> str:
    heading = event.get("heading", "Ukjent")
    start_dt = parse_timestamp(event.get("startTimestamp", ""))
    end_dt = parse_timestamp(event.get("endTimestamp", ""))

    location = event.get("location", {})
    loc_name = location.get("feature", "")

    lines = []

    if start_dt:
        day_name = norwegian_weekday(start_dt.weekday())
        date_str = start_dt.strftime("%d.%m")
        time_str = start_dt.strftime("%H:%M")
        if end_dt:
            time_str += f"-{end_dt.strftime('%H:%M')}"
        lines.append(f"{heading} — {day_name} {date_str} kl. {time_str}")
    else:
        lines.append(heading)

    if loc_name:
        lines.append(f"Sted: {loc_name}")

    if event.get("description"):
        lines.append(cut(event["description"].strip(), 200, f"get_event_details(event_id={event.get('id', '')})"))

    rsvp_dt = parse_timestamp(event.get("rsvpDate", ""))
    if rsvp_dt:
        deadline = rsvp_dt.strftime("%d.%m")
        time = rsvp_dt.strftime("%H:%M")
        lines.append(f"Svarfrist: {norwegian_weekday(rsvp_dt.weekday())} {deadline} kl. {time}")

    if family_members:
        responses = event.get("responses", {})
        accepted = set(responses.get("acceptedIds", []))
        declined = set(responses.get("declinedIds", []))
        unanswered = set(responses.get("unansweredIds", []))

        rsvp_parts = []
        for member_id, name in sorted(family_members.items(), key=lambda x: x[1]):
            if member_id in accepted:
                rsvp_parts.append(f"{name}: bekreftet")
            elif member_id in declined:
                rsvp_parts.append(f"{name}: avslått")
            elif member_id in unanswered:
                rsvp_parts.append(f"{name}: ikke svart")

        if rsvp_parts:
            lines.append("Svar: " + ", ".join(rsvp_parts))

    if event.get("cancelled"):
        lines.append("AVLYST")

    return "\n".join(lines)


def format_event_detail(event: dict, family_members: dict[str, str] | None = None) -> str:
    lines = [format_event_summary({**event, "description": ""}, family_members)]

    location = event.get("location", {})
    if location.get("address"):
        lines.append(f"Adresse: {location['address']}")
    if location.get("latitude") and location.get("longitude"):
        lines.append(f"Kart: {location['latitude']},{location['longitude']}")

    if event.get("description"):
        desc = event["description"].strip()
        lines.append(f"\n{desc}")

    responses = event.get("responses", {})
    n_accepted = len(responses.get("acceptedIds", []))
    n_declined = len(responses.get("declinedIds", []))
    n_unanswered = len(responses.get("unansweredIds", []))
    total = n_accepted + n_declined + n_unanswered
    if total > 0:
        lines.append(f"\nPåmelding: {n_accepted} ja, {n_declined} nei, {n_unanswered} ikke svart (av {total})")

    return "\n".join(lines)


def format_group_summary(group: dict) -> str:
    name = group.get("name", "Ukjent")
    members = group.get("members", [])
    return f"{name} ({len(members)} medlemmer)"


def short_ts(ts: str) -> str:
    dt = parse_timestamp(ts)
    return dt.astimezone(LOCAL_TZ).strftime("%d.%m %H:%M") if dt else ""


def truncate(text: str | None, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def cut(text: str, limit: int, pointer: str) -> str:
    """Cap at limit characters (code points, not bytes) and tell the client where the rest is."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]} [kuttet: {len(text) - limit} tegn til, bruk {pointer}]"


def oneline(text: str | None) -> str:
    return " ".join((text or "").split())


CHAT_TYPES = {"DM": "privat", "GROUP": "gruppe", "CLUB_MESSAGE": "klubb"}


def chat_title(chat: dict, people: dict[str, str]) -> str:
    title = chat.get("name")
    if not title:
        participants = chat.get("participants", [])
        names = [people.get(p, "?") for p in participants[:3]]
        title = ", ".join(names) or "Privat chat"
        if len(participants) > 3:
            title += f" +{len(participants) - 3}"
    return title


def format_chat_summary(chat: dict, people: dict[str, str] | None = None) -> str:
    people = people or {}
    title = chat_title(chat, people)
    kind = CHAT_TYPES.get(chat.get("type", ""), chat.get("type", "").lower())
    line = f"{title} ({kind}"
    msg = chat.get("message") or {}
    if ts := short_ts(msg.get("timestamp") or chat.get("newestTimestamp", "")):
        line += f", {ts}"
    line += ", ulest)" if chat.get("unread") else ")"
    if text := cut(oneline(msg.get("text")), 60, f"get_chat_messages(chat_id={chat['id']})"):
        line += f": {people.get(msg.get('user', ''), 'Ukjent')}: {text}"
    return line + f" [id: {chat['id']}]"


MEDIA_TYPES = {"IMAGE": "bilde", "VIDEO": "video"}


def _url_name(url: str) -> str:
    return unquote(urlparse(url).path.rsplit("/", 1)[-1]) or "vedlegg"


def extract_attachments(obj: dict) -> list[dict]:
    """Attachments as [{name, url, type}] from a chat message, post or comment (live-verified shapes).

    Chat: clubMessage.attachments[] {title, type: 2 = PDF, media} and images[] {url}.
    Post: media[] {type: IMAGE|VIDEO, url}. Comment: image {url}.
    """
    out = []
    for a in (obj.get("clubMessage") or {}).get("attachments") or []:
        url = a.get("media") or ""
        is_pdf = a.get("type") == 2 or urlparse(url).path.lower().endswith(".pdf")
        out.append({"name": a.get("title") or _url_name(url), "url": url, "type": "PDF" if is_pdf else "fil"})
    for img in obj.get("images") or []:
        out.append({"name": _url_name(img.get("url", "")), "url": img.get("url", ""), "type": "bilde"})
    for m in obj.get("media") or []:
        kind = MEDIA_TYPES.get(m.get("type", ""), "fil")
        out.append({"name": _url_name(m.get("url", "")), "url": m.get("url", ""), "type": kind})
    if img := obj.get("image"):
        out.append({"name": _url_name(img.get("url", "")), "url": img.get("url", ""), "type": "bilde"})
    return out


def attachment_lines(obj: dict, id_prefix: str, indent: str = "") -> list[str]:
    return [f"{indent}📎 {a['name']} [vedlegg: {id_prefix}:{i}]" for i, a in enumerate(extract_attachments(obj))]


def format_message_summary(msg: dict, people: dict[str, str] | None = None, chat_id: str = "") -> str:
    sender = (people or {}).get(msg.get("user", ""), "Ukjent")
    text = oneline(msg.get("text")) or f"({msg.get('type', 'melding').lower()})"
    ts = short_ts(msg.get("timestamp", ""))
    line = f"[{ts}] {sender}: {text}" if ts else f"{sender}: {text}"
    msg_key = msg.get("msgNum", msg.get("id", ""))
    return "\n".join([line, *attachment_lines(msg, f"chat:{chat_id}:{msg_key}", "  ")])


def count_comments(comments: list[dict]) -> int:
    return sum(1 + len(c.get("children", [])) for c in comments)


def format_post_summary(
    post: dict,
    group_map: dict[str, str] | None = None,
    people: dict[str, str] | None = None,
    full: bool = False,
) -> str:
    author = (people or {}).get(post.get("ownerId", ""), "Ukjent")
    group_name = (group_map or {}).get(post.get("groupId", ""), "")
    ts = parse_timestamp(post.get("timestamp", ""))

    header = f"Fra {author}"
    if group_name:
        header += f" i {group_name}"
    if ts:
        local = ts.astimezone(LOCAL_TZ)
        header += f" — {norwegian_weekday(local.weekday())} {local.strftime('%d.%m kl. %H:%M')}"
    lines = [header]
    title, body_text = post_text(post)
    if title:
        lines.append(title)
    if full:
        if body := oneline(body_text):
            lines.append(body)
    elif body := truncate(body_text, 200):
        if body.endswith("..."):
            body += " … (avkortet, se get_post_comments)"
        lines.append(body)
    lines.extend(attachment_lines(post, f"post:{post.get('id', '')}"))
    if n := count_comments(post.get("comments", [])):
        lines.append(f"({n} kommentar{'er' if n != 1 else ''}) [id: {post['id']}]")
    else:
        lines.append(f"[id: {post['id']}]")
    return "\n".join(lines)


def post_text(post: dict) -> tuple[str, str]:
    """Title and body of a post; a poll's question, description, options and due date."""
    poll = post.get("poll")
    if not poll:
        return (post.get("title") or "").strip(), post.get("body") or ""
    parts = [poll.get("description") or ""]
    if options := [o.get("text", "") for o in poll.get("options") or []]:
        parts.append("Alternativer: " + " / ".join(options))
    if due := parse_timestamp(poll.get("dueBy", "")):
        parts.append(f"Svarfrist: {norwegian_weekday(due.weekday())} {due.strftime('%d.%m kl. %H:%M')}")
    return f"Avstemning: {(poll.get('question') or '').strip()}", " ".join(p for p in parts if p)


def format_comment(comment: dict, people: dict[str, str], indent: str = "", post_id: str = "") -> list[str]:
    who = people.get(comment.get("fromProfileId", ""), "Ukjent")
    lines = [f"{indent}[{short_ts(comment.get('timestamp', ''))}] {who}: {oneline(comment.get('text'))}"]
    lines.extend(attachment_lines(comment, f"comment:{post_id}:{comment.get('id', '')}", " " * len(indent) + "  "))
    for child in comment.get("children", []):
        lines.extend(format_comment(child, people, indent + "  ↳ ", post_id))
    return lines


ACTIVITY_LABELS = {
    "new_post": "nytt innlegg",
    "comment": "ny kommentar",
    "post_comment": "ny kommentar",
    "chat_mention": "nevnt i chat",
    "schedule_event": "ny aktivitet",
    "update_event": "endret aktivitet",
    "cancel_event": "avlyst aktivitet",
    "update_spond_comment": "kommentar på aktivitet",
    "invite_event": "invitert til aktivitet",
    "nag": "purring på svar",
}
# Reactions and profile edits are noise for a "what's new" summary.
ACTIVITY_SKIP = ("reaction", "update_profile", "update_group", "muted")


def format_activity(act: dict, group_map: dict[str, str], people: dict[str, str]) -> str:
    kind = act.get("type", "")
    user = act.get("user") or {}
    who = user.get("name") or people.get(user.get("id", ""), "")
    group = (act.get("group") or {}).get("name") or group_map.get((act.get("group") or {}).get("id", ""), "")
    parts = [f"[{short_ts(act.get('timestamp', ''))}] {ACTIVITY_LABELS.get(kind, kind.replace('_', ' '))}"]
    if group:
        parts.append(f"i {group}")
    if who:
        parts.append(f"av {who}")
    line = " ".join(parts)
    if heading := (act.get("spond") or {}).get("heading"):
        line += f": {oneline(heading)}"
    if text := (act.get("comment") or {}).get("text"):
        line += f": {oneline(text)}"
    for key, ref in (("post", "post_id"), ("spond", "event_id"), ("chat", "chat_id")):
        if ref_id := (act.get(key) or {}).get("id"):
            line += f" [{ref}: {ref_id}]"
            break
    return line


# --- Tool definitions ---

TOOLS = [
    {
        "name": "list_groups",
        "description": "List alle Spond-grupper med navn og antall medlemmer.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "get_upcoming_events",
        "description": (
            "Hent kommende aktiviteter fra Spond. Kan filtreres på barn eller gruppe. Standard: 7 dager frem."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "Antall dager å inkludere (standard: 7). Vindu = [from_days, from_days+days].",
                    "default": 7,
                },
                "from_days": {
                    "type": "integer",
                    "description": (
                        "Start fra N dager frem i tid (standard: 0 = fra nå). F.eks. from_days=7, days=56 gir uke 2-9."
                    ),
                    "default": 0,
                },
                "group_name": {
                    "type": "string",
                    "description": "Filtrér på gruppenavn (delvis treff, f.eks. 'Fjordvik')",
                },
                "kid_name": {
                    "type": "string",
                    "description": "Filtrér på barnets navn (viser kun aktiviteter i barnets grupper)",
                },
            },
        },
    },
    {
        "name": "get_event_details",
        "description": "Hent detaljer for en spesifikk aktivitet, inkludert beskrivelse, sted og påmeldingsstatus.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {
                    "type": "string",
                    "description": "Aktivitetens ID (fra get_upcoming_events)",
                },
            },
            "required": ["event_id"],
        },
    },
    {
        "name": "get_attendance",
        "description": ("Vis påmeldingsstatus for kommende aktiviteter. Viser hvilke aktiviteter som mangler svar."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kid_name": {
                    "type": "string",
                    "description": "Barnets navn (valgfritt — viser alle hvis ikke satt)",
                },
                "days": {
                    "type": "integer",
                    "description": "Antall dager å inkludere (standard: 14). Vindu = [from_days, from_days+days].",
                    "default": 14,
                },
                "from_days": {
                    "type": "integer",
                    "description": (
                        "Start fra N dager frem i tid (standard: 0 = fra nå). F.eks. from_days=7, days=56 gir uke 2-9."
                    ),
                    "default": 0,
                },
            },
        },
    },
    {
        "name": "vote_poll",
        "description": (
            "Stem i en åpen Spond-avstemning for et barn, på vegne av en forelder. "
            "Bare når en forelder ber om det; aldri på eget initiativ og aldri for et barn. "
            "poll_id er post_id fra «Svar trengs» i get_family_digest. "
            "Svaret er setningen du gir videre."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "poll_id": {"type": "string", "description": "Avstemningens post_id"},
                "option": {"type": "string", "description": "Svaralternativet: eksakt tekst eller nummer (1, 2, ...)"},
                "member": {"type": "string", "description": "Barnets navn"},
            },
            "required": ["poll_id", "option", "member"],
        },
    },
    {
        "name": "respond_to_event",
        "description": "Svar på en aktivitet — aksepter eller avslå for et familiemedlem.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {
                    "type": "string",
                    "description": "Aktivitetens ID",
                },
                "kid_name": {
                    "type": "string",
                    "description": "Barnets navn",
                },
                "accept": {
                    "type": "boolean",
                    "description": "true = aksepter, false = avslå",
                },
                "decline_message": {
                    "type": "string",
                    "description": "Melding ved avslag (valgfritt)",
                },
            },
            "required": ["event_id", "kid_name", "accept"],
        },
    },
    {
        "name": "search_events",
        "description": "Søk i kommende aktiviteter etter tekst i tittel eller beskrivelse.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Søketekst (f.eks. 'cup', 'dugnad', 'kamp')",
                },
                "days": {
                    "type": "integer",
                    "description": "Antall dager å søke i (standard: 30). Vindu = [from_days, from_days+days].",
                    "default": 30,
                },
                "from_days": {
                    "type": "integer",
                    "description": (
                        "Start fra N dager frem i tid (standard: 0 = fra nå). F.eks. from_days=7, days=56 gir uke 2-9."
                    ),
                    "default": 0,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_updates",
        "description": (
            "Hva er nytt i Spond (samme som varslingsfanen i appen): nye innlegg, kommentarer, "
            "chat-omtaler og nye/endrede aktiviteter, nyeste først. Start her, og bruk id-ene med "
            "get_post_comments, get_chat_messages eller get_event_details. Markerer ingenting som lest."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "group_name": {"type": "string", "description": "Filtrér på gruppenavn (delvis treff)."},
                "since_hours": {
                    "type": "integer",
                    "description": "Bare hendelser fra de siste N timene (standard: 48).",
                    "default": 48,
                },
                "limit": {"type": "integer", "description": "Maks antall hendelser (standard: 20).", "default": 20},
            },
        },
    },
    {
        "name": "get_family_digest",
        "description": (
            "Alt nytt i Spond for familien i ett kall. Starter med «Svar trengs»: åpne avstemninger uten stemme, "
            "ubesvarte invitasjoner og purringer, med svarfrist. Så nye innlegg og avstemninger med hele teksten, "
            "nye kommentarer, nye chatmeldinger, endrede, avlyste og nye aktiviteter, purringer og "
            "aktiviteter som mangler svar. Gruppert per gruppe, nyeste først, én linje per ting med id. "
            "Det som ikke kunne hentes, står som «Kunne ikke hente …». Markerer ingenting som lest."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since_hours": {
                    "type": "integer",
                    "description": "Bare det som er nytt de siste N timene (standard: 24, maks 336).",
                    "default": 24,
                },
            },
        },
    },
    {
        "name": "get_posts",
        "description": (
            "Hent innlegg fra gruppeveggen i Spond (beskjeder fra trenere/ledere), med antall kommentarer. "
            "Les kommentarene med get_post_comments."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "group_name": {
                    "type": "string",
                    "description": "Filtrér på gruppenavn (delvis treff). Viser alle grupper hvis tom.",
                },
                "max_posts": {
                    "type": "integer",
                    "description": "Maks antall innlegg å hente (standard: 10).",
                    "default": 10,
                },
                "since_days": {
                    "type": "integer",
                    "description": "Hopp over innlegg eldre enn så mange dager (standard: 14).",
                    "default": 14,
                },
            },
        },
    },
    {
        "name": "get_post_comments",
        "description": "Hent et innlegg med alle kommentarer og svar.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "post_id": {"type": "string", "description": "Innleggets ID (fra get_posts eller get_updates)."},
            },
            "required": ["post_id"],
        },
    },
    {
        "name": "get_chats",
        "description": (
            "Hent nylige chat-samtaler (privat, gruppe og klubb) med siste melding. "
            "Les en samtale med get_chat_messages."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_chats": {
                    "type": "integer",
                    "description": "Maks antall samtaler å hente (standard: 10).",
                    "default": 10,
                },
            },
        },
    },
    {
        "name": "get_chat_messages",
        "description": "Hent meldingshistorikken i en chat-samtale, eldste først. Markerer ikke som lest.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_id": {
                    "type": "string",
                    "description": "ID for samtalen (fra get_chats).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maks antall meldinger (standard og maks: 10, de nyeste).",
                    "default": 10,
                },
            },
            "required": ["chat_id"],
        },
    },
    {
        "name": "get_attachment",
        "description": (
            "Hent et vedlegg (📎) fra en chatmelding, et innlegg eller en kommentar. "
            "PDF-er blir gjort om til tekst; for bilder og andre filer får du navn, type og lenke."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Vedleggs-ID fra [vedlegg: ...] i chat- eller innleggslisten."},
            },
            "required": ["id"],
        },
    },
]


async def handle_list_groups(service: SpondService) -> str:
    groups = await service.get_groups()
    if not groups:
        return "Ingen grupper funnet."
    lines = [f"Spond-grupper ({len(groups)} stk):"]
    for g in sorted(groups, key=lambda x: x.get("name", "")):
        lines.append(f"  {format_group_summary(g)}")
    return "\n".join(lines)


async def handle_get_upcoming_events(
    service: SpondService, days: int = 7, group_name: str = "", kid_name: str = "", from_days: int = 0
) -> str:
    group_id = None

    if kid_name:
        kid_group_names = service.get_kid_group_names(kid_name)
        if not kid_group_names:
            raise ToolError(f"Ukjent barn: {kid_name}")
        groups = await service.get_groups()
        all_events: list[dict] = []
        seen_ids: set[str] = set()
        for gname in kid_group_names:
            gid = service.find_group_id(gname, groups)
            if gid:
                events = await service.get_events(days=days, group_id=gid, from_days=from_days)
                for e in events:
                    eid = e.get("id", "")
                    if eid not in seen_ids:
                        seen_ids.add(eid)
                        all_events.append(e)
        events = sorted(all_events, key=lambda e: e.get("startTimestamp", ""))
    elif group_name:
        groups = await service.get_groups()
        group_id = service.find_group_id(group_name, groups)
        if not group_id:
            return f"Fant ingen gruppe som matcher '{group_name}'"
        events = await service.get_events(days=days, group_id=group_id, from_days=from_days)
    else:
        events = await service.get_events(days=days, from_days=from_days)

    if not events:
        scope = f" for {kid_name}" if kid_name else (f" i {group_name}" if group_name else "")
        return f"Ingen aktiviteter de neste {days} dagene{scope}."

    family = await service.resolve_family_members()
    lines = []
    for event in sorted(events, key=lambda e: e.get("startTimestamp", "")):
        lines.append(format_event_summary(event, family))
        lines.append("")

    header = f"Aktiviteter neste {days} dager"
    if kid_name:
        header += f" for {kid_name}"
    elif group_name:
        header += f" i {group_name}"
    header += f" ({len(events)} stk):"

    return header + "\n\n" + "\n".join(lines).strip()


async def handle_get_event_details(service: SpondService, event_id: str) -> str:
    event = await service.get_event(event_id)
    family = await service.resolve_family_members()
    return format_event_detail(event, family)


async def handle_get_attendance(service: SpondService, kid_name: str = "", days: int = 14, from_days: int = 0) -> str:
    if kid_name:
        kid_group_names = service.get_kid_group_names(kid_name)
        if not kid_group_names:
            raise ToolError(f"Ukjent barn: {kid_name}")
        groups = await service.get_groups()
        all_events: list[dict] = []
        seen_ids: set[str] = set()
        for gname in kid_group_names:
            gid = service.find_group_id(gname, groups)
            if gid:
                for e in await service.get_events(days=days, group_id=gid, from_days=from_days):
                    if e.get("id", "") not in seen_ids:
                        seen_ids.add(e["id"])
                        all_events.append(e)
        events = all_events
    else:
        events = await service.get_events(days=days, from_days=from_days)

    if not events:
        return "Ingen kommende aktiviteter."

    family = await service.resolve_family_members()
    if not family:
        return "Ingen familiemedlemmer funnet i Spond-grupper."

    unanswered_events = []
    for event in sorted(events, key=lambda e: e.get("startTimestamp", "")):
        responses = event.get("responses", {})
        unanswered_ids = set(responses.get("unansweredIds", []))
        missing = []
        for mid, name in sorted(family.items(), key=lambda x: x[1]):
            if kid_name and name.lower() != kid_name.lower():
                continue
            if mid in unanswered_ids:
                missing.append(name)
        if missing:
            heading = event.get("heading", "Ukjent")
            start_dt = parse_timestamp(event.get("startTimestamp", ""))
            date_str = ""
            if start_dt:
                day_name = norwegian_weekday(start_dt.weekday())
                date_str = f" — {day_name} {start_dt.strftime('%d.%m')}"
            unanswered_events.append(
                f"{heading}{date_str}: mangler svar fra {', '.join(missing)} (id: {event.get('id', '')})"
            )

    if not unanswered_events:
        scope = f" for {kid_name}" if kid_name else ""
        return f"Alle aktiviteter{scope} er besvart de neste {days} dagene."

    header = f"Ubesvarte aktiviteter ({len(unanswered_events)} stk):"
    return header + "\n" + "\n".join(f"  {e}" for e in unanswered_events)


async def handle_respond_to_event(
    service: SpondService,
    event_id: str,
    kid_name: str,
    accept: bool,
    decline_message: str = "",
) -> str:
    member_id = await service.find_member_id(kid_name)
    if not member_id:
        raise ToolError(f"Fant ikke {kid_name} i noen Spond-gruppe.")

    try:
        result = await service.change_response(event_id, member_id, accept, decline_message)
    except Exception as e:
        logger.error("change_response failed for %s event %s: %s", kid_name, event_id, type(e).__name__)
        raise ToolError(f"Kunne ikke sende svar for {kid_name}. Prøv igjen senere eller bruk Spond-appen.")

    if isinstance(result, dict) and "error" in result:
        logger.error("Spond API error for %s event %s: %s", kid_name, event_id, str(result.get("error"))[:200])
        raise ToolError(f"Spond ga feil ved svar for {kid_name}. Prøv igjen senere eller bruk Spond-appen.")

    accepted_ids = set()
    declined_ids = set()
    if isinstance(result, dict):
        accepted_ids = set(result.get("acceptedIds", []))
        declined_ids = set(result.get("declinedIds", []))

    if accept and member_id in accepted_ids:
        return f"Aktivitet akseptert for {kid_name}."
    elif not accept and member_id in declined_ids:
        return f"Aktivitet avslått for {kid_name}."
    else:
        action = "akseptert" if accept else "avslått"
        logger.warning(
            "Response may not have been saved for %s (member %s) on event %s. API returned: %s",
            kid_name,
            member_id,
            event_id,
            result,
        )
        return f"Svar sendt for {kid_name}, men kunne ikke bekrefte at det ble {action}. Sjekk Spond-appen."


async def handle_search_events(service: SpondService, query: str, days: int = 30, from_days: int = 0) -> str:
    events = await service.get_events(days=days, from_days=from_days)
    query_lower = query.lower()

    matches = []
    for event in events:
        heading = event.get("heading", "").lower()
        description = event.get("description", "").lower()
        if query_lower in heading or query_lower in description:
            matches.append(event)

    if not matches:
        return f"Ingen aktiviteter matcher '{query}' de neste {days} dagene."

    family = await service.resolve_family_members()
    lines = []
    for event in sorted(matches, key=lambda e: e.get("startTimestamp", "")):
        lines.append(format_event_summary(event, family))
        lines.append("")

    header = f"Søkeresultat for '{query}' ({len(matches)} treff):"
    return header + "\n\n" + "\n".join(lines).strip()


async def resolve_group(service: SpondService, group_name: str) -> str | None:
    for g in await service.get_groups():
        if group_name.lower() in g.get("name", "").lower():
            return g["id"]
    return None


async def handle_get_posts(
    service: SpondService, group_name: str = "", max_posts: int = 10, since_days: int = 14
) -> str:
    group_id = None
    if group_name:
        group_id = await resolve_group(service, group_name)
        if not group_id:
            return f"Fant ingen gruppe som matcher '{group_name}'."

    capped = min(max_posts, 50)
    posts = await service.get_posts(group_id=group_id, max_posts=capped)
    fetched = len(posts)
    cutoff = datetime.now(UTC) - timedelta(days=since_days)
    posts = [p for p in posts if (ts := parse_timestamp(p.get("timestamp", ""))) is None or ts >= cutoff]
    if not posts:
        return f"Ingen innlegg siste {since_days} dager."

    group_map = await service.get_group_map()
    people = await service.get_people_map()
    lines = [f"Innlegg ({len(posts)} stk):"]
    for post in posts:
        lines.append("")
        lines.append(format_post_summary(post, group_map, people))
    if fetched >= capped:
        lines.append("")
        lines.append(more_note(capped, max_posts, "max_posts", "innlegg"))
    return "\n".join(lines)


def more_note(capped: int, asked: int, arg: str, what: str) -> str:
    if asked > capped:
        return f"Viser høyst {capped} {what} (maks); eldre {what} kan finnes, men nås ikke herfra."
    return f"Kan finnes flere {what} – bruk {arg} (maks 50)."


async def handle_get_post_comments(service: SpondService, post_id: str) -> str:
    post = await service.get_post(post_id)
    if not post:
        return f"Fant ikke innlegget {post_id} blant de 50 nyeste innleggene."
    people = await service.get_people_map()
    lines = [format_post_summary(post, await service.get_group_map(), people, full=True)]
    comments = post.get("comments", [])
    if not comments:
        lines.append("Ingen kommentarer.")
    for comment in comments:
        lines.extend(format_comment(comment, people, post_id=post_id))
    return "\n".join(lines)


async def handle_get_chats(service: SpondService, max_chats: int = 10) -> str:
    capped = min(max_chats, 50)
    chats = await service.get_chats(max_chats=capped)
    if not chats:
        return "Ingen chat-samtaler funnet."

    people = await service.get_people_map()
    lines = [f"Nylige samtaler ({len(chats)} stk):"]
    for chat in chats:
        lines.append(f"  • {format_chat_summary(chat, people)}")
    if len(chats) >= capped:
        lines.append(more_note(capped, max_chats, "max_chats", "samtaler"))
    return "\n".join(lines)


async def handle_get_chat_messages(service: SpondService, chat_id: str, limit: int = 10) -> str:
    messages = await service.get_chat_messages(chat_id, limit=max(1, min(limit, 10)))
    if not messages:
        return "Ingen meldinger funnet i denne samtalen."

    people = await service.get_people_map()
    lines = [f"Meldinger i samtalen ({len(messages)} stk, eldste først):"]
    lines.extend(format_message_summary(msg, people, chat_id) for msg in messages)
    oldest = min((m.get("msgNum") for m in messages if isinstance(m.get("msgNum"), int)), default=None)
    if oldest and oldest > 1:
        lines.append(f"({oldest - 1} eldre meldinger finnes; Spond gir bare de 10 nyeste. Les dem i Spond-appen.)")
    elif limit > 10:
        lines.append("(Spond gir høyst de 10 nyeste meldingene.)")
    return "\n".join(lines)


async def handle_get_updates(
    service: SpondService, group_name: str = "", since_hours: int = 48, limit: int = 20
) -> str:
    group_id = None
    if group_name:
        group_id = await resolve_group(service, group_name)
        if not group_id:
            return f"Fant ingen gruppe som matcher '{group_name}'."

    cutoff = datetime.now(UTC) - timedelta(hours=since_hours)
    group_map = await service.get_group_map()
    people = await service.get_people_map()
    # ponytail: /activities ignores paging params, so 100 is the reach; older items need get_posts/get_chats.
    lines: list[str] = []
    seen: dict[tuple, int] = {}
    counts: dict[tuple, int] = {}
    more = 0
    reached_cutoff = False
    activities = await service.get_activities(100)
    for act in activities:
        ts = parse_timestamp(act.get("timestamp", ""))
        if ts and ts < cutoff:
            reached_cutoff = True
            break
        if any(skip in act.get("type", "") for skip in ACTIVITY_SKIP):
            continue
        if group_id and (act.get("group") or {}).get("id") != group_id:
            continue
        key = (
            act.get("type"),
            next(filter(None, ((act.get(k) or {}).get("id") for k in ("post", "spond", "chat"))), None),
            (act.get("user") or {}).get("id") or (act.get("user") or {}).get("name"),
        )
        counts[key] = counts.get(key, 0) + 1
        if key in seen:
            continue
        if len(lines) >= limit:
            if counts[key] == 1:
                more += 1
            continue
        seen[key] = len(lines)
        lines.append(format_activity(act, group_map, people))
    for key, i in seen.items():
        if counts[key] > 1:
            lines[i] += f" (×{counts[key]})"
    if not lines:
        return f"Ingen nye hendelser de siste {since_hours} timene."
    if more:
        lines.append(f"{more} flere – bruk limit")
    if not reached_cutoff and len(activities) >= 100:
        lines.append("Eldre hendelser i tidsvinduet nås ikke (Spond gir de 100 nyeste); bruk get_posts/get_chats.")
    return f"Nytt i Spond siste {since_hours} t ({len(seen)} stk, nyeste først):\n" + "\n".join(lines)


DIGEST_BODY_LIMIT = 1500
DIGEST_TEXT_LIMIT = 500
DIGEST_CHAT_MESSAGES = 5
DIGEST_EVENT_KINDS = ("schedule_event", "update_event", "cancel_event", "invite_event", "update_spond_comment")


def voter_id(vote: Any) -> str | None:
    """A vote is a member id (live 2026-12-01); object shapes are accepted, anything else is None (unknown)."""
    if isinstance(vote, str):
        return vote
    if isinstance(vote, dict):
        return next((vote[k] for k in ("id", "memberId", "profileId") if isinstance(vote.get(k), str)), None)
    return None


def event_line(event: dict, family: dict[str, str]) -> str:
    line = " · ".join(format_event_summary({**event, "description": ""}, family).splitlines())
    if desc := oneline(event.get("description")):
        line += " · " + cut(desc, DIGEST_TEXT_LIMIT, f"get_event_details(event_id={event.get('id', '')})")
    return line


async def handle_get_family_digest(service: SpondService, since_hours: int = 24) -> str:
    since_hours = max(1, min(int(since_hours), 336))
    cutoff = datetime.now(UTC) - timedelta(hours=since_hours)
    groups: dict[str, list[tuple[datetime, str]]] = {}
    failures: list[str] = []
    failed: list[str] = []

    def when(ts: str | None) -> datetime | None:
        dt = parse_timestamp(ts or "")
        return dt if dt and dt >= cutoff else None

    def add(group: str, dt: datetime, line: str) -> None:
        groups.setdefault(group or "Uten gruppe", []).append((dt, f"[{dt.strftime('%d.%m %H:%M')}] {line}"))

    async def attempt(what: str, call):
        try:
            return await call
        except Unauthorized:
            raise
        except Exception as e:
            logger.warning("get_family_digest: %s failed: %s", what.split(" ")[0], type(e).__name__)
            failures.append(f"Kunne ikke hente {what} ({type(e).__name__}).")
            failed.append(what)
            return None

    group_map = await attempt("gruppene", service.get_group_map()) or {}
    people = await attempt("navn", service.get_people_map()) or {}
    family = await attempt("familiemedlemmer", service.resolve_family_members()) or {}

    posts = await attempt("innlegg", service.get_posts(max_posts=50))
    post_titles = {p.get("id"): truncate(" ".join(filter(None, post_text(p))), 40) for p in posts or []}
    post_ids = set(post_titles)
    # Svar trengs: target id -> (deadline or None, line); first source wins, so each target shows once.
    needs: dict[str, tuple[datetime | None, str]] = {}

    def need(target: str, deadline: datetime | None, what: str, group: str, ref: str) -> None:
        if target in needs:
            return
        due = (
            f", svarfrist {norwegian_weekday(deadline.weekday())} {deadline.strftime('%d.%m kl. %H:%M')}"
            if deadline
            else ""
        )
        needs[target] = (
            deadline,
            f"{what}{f' i {group}' if group else ''}{due}" + (f" [{ref}: {target}]" if ref else ""),
        )

    closed_polls = set()
    # Polls come separately: in the merged newest-50, older open polls fall off behind plain posts.
    polls = await attempt("avstemninger", service._api_get("posts/", {"type": "POLL", "max": "50"})) or []
    if len(polls) >= 50 and not (polls[-1].get("poll") or {}).get("expired"):
        need(
            "_poll_cap", None, "Kunne ikke hente alle avstemninger (Spond gir de 50 nyeste); se Spond-appen", "", "cap"
        )
    for post in polls:
        poll = post.get("poll")
        if not poll:
            continue
        if poll.get("expired"):
            closed_polls.add(post.get("id"))
            continue
        votes = [v for o in poll.get("options") or [] for v in o.get("votes") or []] + list(
            poll.get("blankVotes") or []
        )
        voters = {voter_id(v) for v in votes}
        mine = set(poll.get("behalfOfIds") or [])
        if mine and None not in voters and mine <= voters:
            closed_polls.add(post.get("id"))
            continue
        if not mine or None in voters:
            status = "kunne ikke sjekke stemme"
        else:
            status = "mangler stemme fra " + ", ".join(sorted(people.get(m, family.get(m, "?")) for m in mine - voters))
        need(
            post.get("id", ""),
            parse_timestamp(poll.get("dueBy", "")),
            f"avstemning «{oneline(poll.get('question'))}» ({status})",
            group_map.get(post.get("groupId", ""), ""),
            "post_id",
        )

    for event in await attempt("kommende aktiviteter", service.get_events(days=14)) or []:
        missing = sorted(
            n for m, n in family.items() if m in set((event.get("responses") or {}).get("unansweredIds", []))
        )
        if missing and not event.get("cancelled"):
            start = parse_timestamp(event.get("startTimestamp", ""))
            when_txt = f" {norwegian_weekday(start.weekday())} {start.strftime('%d.%m')}" if start else ""
            group = group_map.get(((event.get("recipients") or {}).get("group") or {}).get("id", ""), "")
            need(
                event.get("id", ""),
                parse_timestamp(event.get("rsvpDate", "")),
                f"invitasjon «{oneline(event.get('heading'))}»{when_txt}: mangler svar fra {', '.join(missing)}",
                group,
                "event_id",
            )
    for post in posts or []:
        pid, group = post.get("id", ""), group_map.get(post.get("groupId", ""), "")
        title, body = post_text(post)
        if dt := when(post.get("timestamp")):
            text = cut(
                oneline(f"{title}: {body}" if title and body else title or body),
                DIGEST_BODY_LIMIT,
                f"get_post_comments(post_id={pid})",
            )
            files = "".join(
                f" 📎 {a['name']} [vedlegg: post:{pid}:{i}]" for i, a in enumerate(extract_attachments(post))
            )
            kind = "ny avstemning" if post.get("poll") else "nytt innlegg"
            add(
                group, dt, f"{kind} fra {people.get(post.get('ownerId', ''), 'Ukjent')}: {text}{files} [post_id: {pid}]"
            )
        about = truncate(title or body, 40)
        for comment in post.get("comments") or []:
            for c in (comment, *comment.get("children", [])):
                if dt := when(c.get("timestamp")):
                    text = cut(oneline(c.get("text")), DIGEST_TEXT_LIMIT, f"get_post_comments(post_id={pid})")
                    who = people.get(c.get("fromProfileId", ""), "Ukjent")
                    add(group, dt, f"kommentar fra {who} på «{about}»: {text} [post_id: {pid}]")
    if posts and len(posts) >= 50 and when(posts[-1].get("timestamp")):
        failures.append("Kunne ikke hente alle innlegg i tidsvinduet (Spond gir de 50 nyeste); bruk get_posts.")

    chats = await attempt("chatter", service.get_chats(max_chats=20)) or []
    if len(chats) >= 20:
        failures.append(
            "Kunne ikke hente alle chatter: flere chatter kan finnes (Spond gir de 20 nyeste); bruk get_chats."
        )
    for chat in chats:
        cid = chat.get("id", "")
        # Hans 2026-12-01 (RFC-030): group chats only; one-to-one chats stay out of the family digest.
        if chat.get("type") not in ("GROUP", "CLUB_MESSAGE") and len(chat.get("participants") or []) <= 2:
            continue
        if not when(chat.get("newestTimestamp") or (chat.get("message") or {}).get("timestamp")):
            continue
        title = chat_title(chat, people)
        messages = await attempt(f"chatten «{title}»", service.get_chat_messages(cid, limit=10))
        if messages is None:
            continue
        new = sorted((m for m in messages if when(m.get("timestamp"))), key=lambda m: m.get("msgNum", 0), reverse=True)
        group = group_map.get(chat.get("groupId", ""), "") or "Chatter"
        for m in new[:DIGEST_CHAT_MESSAGES]:
            sender = people.get(m.get("user", ""), "Ukjent")
            text = cut(
                oneline(m.get("text")) or f"({m.get('type', 'melding').lower()})",
                DIGEST_TEXT_LIMIT,
                f"get_chat_messages(chat_id={cid})",
            )
            add(group, when(m.get("timestamp")), f"chat «{title}»: {sender}: {text} [chat_id: {cid}]")
        hidden = len(new) - DIGEST_CHAT_MESSAGES
        if hidden > 0 or len(new) >= 10:
            more = f"{hidden} eldre nye meldinger" if len(new) < 10 else "flere nye meldinger kan finnes"
            add(
                group,
                when(new[-1].get("timestamp")),
                f"chat «{title}»: {more}; bruk get_chat_messages [chat_id: {cid}]",
            )

    activities = await attempt("varsler (aktiviteter og purringer)", service.get_activities(100))
    seen_events: set[str] = set()
    reached_cutoff = False
    undated = 0
    for act in activities or []:
        raw = parse_timestamp(act.get("timestamp") or "")
        if raw is None:
            undated += 1
            continue
        dt = when(act.get("timestamp"))
        if not dt:
            reached_cutoff = True
            break
        kind = act.get("type", "")
        group = (act.get("group") or {}).get("name") or group_map.get((act.get("group") or {}).get("id", ""), "")
        event_id = (act.get("spond") or {}).get("id", "")
        if kind in DIGEST_EVENT_KINDS and event_id:
            seen_key = f"{event_id}:{(act.get('comment') or {}).get('text') or ''}"
            if seen_key in seen_events:
                continue
            seen_events.add(seen_key)
            event = await attempt(f"aktiviteten {event_id}", service.get_event(event_id))
            if event:
                label = "AVLYST" if event.get("cancelled") else ACTIVITY_LABELS.get(kind, kind)
                if text := oneline((act.get("comment") or {}).get("text")):
                    label += f" «{cut(text, DIGEST_TEXT_LIMIT, f'get_event_details(event_id={event_id})')}»"
                add(group, dt, f"{label}: {event_line(event, family)} [event_id: {event_id}]")
        elif kind == "nag":
            post_id, nag_event = (act.get("post") or {}).get("id"), (act.get("spond") or {}).get("id")
            if post_id and post_id not in closed_polls:
                need(post_id, None, f"purring om «{post_titles.get(post_id) or 'innlegg'}»", group, "post_id")
            elif nag_event:
                need(nag_event, None, "purring på svar om en aktivitet", group, "event_id")
        elif kind in ("comment", "post_comment") and (act.get("post") or {}).get("id") not in post_ids:
            line = format_activity(act, group_map, people).split("] ", 1)[1]
            if about := post_titles.get((act.get("post") or {}).get("id")):
                line = line.replace(" [post_id:", f" om «{about}» [post_id:", 1)
            add(group, dt, line)
    if undated:
        failures.append(f"Kunne ikke lese {undated} varsel uten tidspunkt; se Spond-appen.")
    if activities and not reached_cutoff and len(activities) >= 100:
        failures.append("Kunne ikke hente eldre varsler i tidsvinduet (Spond gir de 100 nyeste).")

    far = datetime.max.replace(tzinfo=UTC)
    lines = ["Svar trengs:"]
    lines += [f"- {line}" for _, line in sorted(needs.values(), key=lambda n: n[0] or far)]
    lines += [
        f"- Kunne ikke hente {what} – listen kan være ufullstendig"
        for what in failed
        if what
        in ("innlegg", "avstemninger", "kommende aktiviteter", "familiemedlemmer", "varsler (aktiviteter og purringer)")
    ]
    if len(lines) == 1:
        lines.append("- ingenting")
    lines += ["", f"Nytt i Spond siste {since_hours} t (gruppert per gruppe, nyeste først):", *failures]
    order = sorted(groups.items(), key=lambda kv: max(dt for dt, _ in kv[1]), reverse=True)
    for group, items in order:
        lines.append(f"\n{group}:")
        lines.extend(f"- {line}" for _, line in sorted(items, key=lambda i: i[0], reverse=True))
    if not groups:
        lines.append("Ingen nye innlegg, kommentarer, chatmeldinger eller aktivitetsendringer.")
    return "\n".join(lines)


ATTACHMENT_TEXT_LIMIT = 15000
ATTACHMENT_MAX_BYTES = 20 * 1024 * 1024


def http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=120, follow_redirects=True)


ATTACHMENT_HOST = "spond.com"


class AttachmentRejected(Exception):
    pass


def allowed_attachment_url(url: str) -> bool:
    try:
        u = httpx.URL(url)
    except (httpx.InvalidURL, TypeError):
        return False
    return u.scheme == "https" and u.host == ATTACHMENT_HOST and not u.userinfo and u.port in (None, 443)


async def fetch_attachment(http: httpx.AsyncClient, url: str) -> bytes:
    """Download a Spond file: https://spond.com only, same-host redirects, size capped while streaming."""
    for _ in range(4):
        if not allowed_attachment_url(url):
            raise AttachmentRejected("ikke en Spond-fil")
        async with http.stream("GET", url, follow_redirects=False) as r:
            if r.is_redirect:
                url = str(r.url.join(r.headers.get("location", "")))
                continue
            r.raise_for_status()
            data = bytearray()
            async for chunk in r.aiter_bytes():
                data += chunk
                if len(data) > ATTACHMENT_MAX_BYTES:
                    raise AttachmentRejected("for stor")
            return bytes(data)
    raise AttachmentRejected("for mange omdirigeringer")


async def find_attachment(service: SpondService, attachment_id: str) -> dict | str:
    """Resolve chat:<chat>:<msg>:<n>, post:<post>:<n> or comment:<post>:<comment>:<n>."""
    kind, _, rest = attachment_id.partition(":")
    parts = rest.split(":")
    try:
        index = int(parts[-1])
    except ValueError:
        raise ToolError(f"Ugyldig vedleggs-ID: {attachment_id}")
    if kind == "chat" and len(parts) == 3:
        msgs = await service.get_chat_messages(parts[0], limit=10)
        item = next((m for m in msgs if str(m.get("msgNum", m.get("id", ""))) == parts[1]), None)
        missing = "Fant ikke meldingen blant de 10 nyeste i samtalen."
    elif kind in ("post", "comment") and len(parts) == (2 if kind == "post" else 3):
        item = await service.get_post(parts[0])
        if item and kind == "comment":
            flat = [c for top in item.get("comments", []) for c in (top, *top.get("children", []))]
            item = next((c for c in flat if c.get("id") == parts[1]), None)
        missing = "Fant ikke innlegget eller kommentaren blant de 50 nyeste innleggene."
    else:
        raise ToolError(f"Ugyldig vedleggs-ID: {attachment_id}")
    if not item:
        return missing
    attachments = extract_attachments(item)
    if not 0 <= index < len(attachments):
        raise ToolError(f"Fant ikke vedlegg nr. {index} her.")
    return attachments[index]


async def convert_pdf(docling_url: str, data: bytes, filename: str) -> str:
    async with http_client() as http:
        r = await http.post(
            f"{docling_url.rstrip('/')}/v1/convert/file",
            files={"files": (filename, data, "application/pdf")},
            data={"to_formats": "text"},
        )
        r.raise_for_status()
        return (r.json().get("document") or {}).get("text_content") or ""


async def handle_get_attachment(service: SpondService, attachment_id: str) -> str:
    found = await find_attachment(service, attachment_id)
    if isinstance(found, str):
        return found
    name, url, ftype = found["name"], found["url"], found["type"]
    header = f"📎 {name}" + (f" ({ftype})" if ftype else "")
    trusted = len(url) <= 500 and allowed_attachment_url(url)
    link = f"Lenke: {url}" if trusted else "Ingen lenke til filen."
    is_pdf = "pdf" in ftype.lower() or name.lower().endswith(".pdf") or urlparse(url).path.lower().endswith(".pdf")
    if not is_pdf or not url:
        return f"{header}\n{link}"
    docling_url = os.environ.get("DOCLING_URL", "").strip()
    if not docling_url:
        return f"{header}\nPDF-lesing er ikke satt opp (DOCLING_URL mangler).\n{link}"
    try:
        async with http_client() as http:
            data = await fetch_attachment(http, url)
        text = (await convert_pdf(docling_url, data, name)).strip()
    except AttachmentRejected as e:
        raise ToolError(f"{header}\nKan ikke lese filen ({e}).", link=link)
    except httpx.HTTPError as e:
        logger.warning("get_attachment %s failed: %s", attachment_id, e)
        raise ToolError(f"{header}\nKlarte ikke å lese PDF-en ({type(e).__name__}).", link=link)
    if not text:
        return f"{header}\nFant ingen tekst i PDF-en.\n{link}"
    if len(text) > ATTACHMENT_TEXT_LIMIT:
        rest = len(text) - ATTACHMENT_TEXT_LIMIT
        text = text[:ATTACHMENT_TEXT_LIMIT] + f"… (avkortet, {rest} tegn til)"
    return f"{header}\n\n{text}"


def option_list(options: list[dict]) -> str:
    return "Alternativer: " + "; ".join(f"{i}. {oneline(o.get('text'))}" for i, o in enumerate(options, 1))


async def handle_vote_poll(service: SpondService, poll_id: str, option: str, member: str) -> str:
    polls = await service._api_get("posts/", {"type": "POLL", "max": "50"}) or []
    post = next((p for p in polls if p.get("id") == poll_id and p.get("poll")), None)
    if not post:
        raise ToolError("Fant ikke avstemningen. Bruk post_id fra «Svar trengs».")
    poll = post["poll"]
    question = oneline(poll.get("question"))
    due = parse_timestamp(poll.get("dueBy") or "")
    if poll.get("expired") or (due and due < datetime.now(UTC)) or (poll.get("dueBy") and not due):
        raise ToolError(f"Avstemningen «{question}» er stengt.")
    member_id = await service.find_member_id(member)
    if not member_id or member_id not in (poll.get("behalfOfIds") or []):
        raise ToolError(f"{member} kan ikke stemme i «{question}».")
    options = poll.get("options") or []
    wanted = option.strip()
    if wanted.isdigit() and 1 <= int(wanted) <= len(options):
        hits = [options[int(wanted) - 1]]
    else:
        hits = [o for o in options if oneline(o.get("text")).casefold() == wanted.casefold()]
    if len(hits) != 1:
        why = "flere alternativer heter det" if hits else "fant ikke det alternativet"
        raise ToolError(f"Kunne ikke stemme: {why}. {option_list(options)}")
    chosen, text = hits[0], oneline(hits[0].get("text"))
    done = f"Stemte «{text}» for {member} i «{question}»"
    if member_id in {voter_id(v) for v in chosen.get("votes") or []}:
        return done + " (stemmen var allerede registrert)."
    single = not poll.get("multipleChoice")

    def votes_of(post: Any) -> dict:
        after = post.get("poll") if isinstance(post, dict) else None
        return {
            o.get("id"): member_id in {voter_id(v) for v in o.get("votes") or []}
            for o in (after or {}).get("options") or []
        }

    try:
        voted = votes_of(await service.vote_poll(poll_id, chosen.get("id", ""), member_id, True))
    except Exception:
        logger.exception("vote_poll: PUT failed on post %s", poll_id)
        raise ToolError("Spond tok ikke imot stemmen. Sjekk avstemningen i Spond-appen.") from None
    finally:
        service.clear_cache()
    if not voted.get(chosen.get("id")):
        logger.error("vote_poll: Spond did not confirm the vote on post %s", poll_id)
        raise ToolError("Spond bekreftet ikke stemmen. Sjekk avstemningen i Spond-appen.")
    # Single choice: Spond's replace behaviour is unknown, so remove an old vote only if it is still there.
    for old in [o for o in options if single and o is not chosen and voted.get(o.get("id"))]:
        stuck = ToolError(
            f"Stemte «{text}» for {member}, men den gamle stemmen «{oneline(old.get('text'))}» står fortsatt. "
            "Fjern den i Spond-appen."
        )
        try:
            voted = votes_of(await service.vote_poll(poll_id, old.get("id", ""), member_id, False))
        except Exception:
            logger.exception("vote_poll: unvote failed on post %s", poll_id)
            raise stuck from None
        if voted.get(old.get("id")) or not voted.get(chosen.get("id")):
            raise stuck
    logger.info("vote_poll: member %s… voted on post %s", member_id[:4], poll_id)
    return done + "."


async def handle_tool_call(service: SpondService, name: str, arguments: dict | None) -> str:
    args = arguments or {}

    if name == "list_groups":
        return await handle_list_groups(service)
    elif name == "get_upcoming_events":
        return await handle_get_upcoming_events(
            service,
            days=args.get("days", 7),
            group_name=args.get("group_name", ""),
            kid_name=args.get("kid_name", ""),
            from_days=args.get("from_days", 0),
        )
    elif name == "get_event_details":
        event_id = args.get("event_id", "")
        if not event_id:
            raise ToolError("event_id er påkrevd.")
        return await handle_get_event_details(service, event_id)
    elif name == "get_attendance":
        return await handle_get_attendance(
            service,
            kid_name=args.get("kid_name", ""),
            days=args.get("days", 14),
            from_days=args.get("from_days", 0),
        )
    elif name == "respond_to_event":
        event_id = args.get("event_id", "")
        kid_name = args.get("kid_name", "")
        accept = args.get("accept")
        if not event_id or not kid_name or accept is None:
            raise ToolError("event_id, kid_name og accept er påkrevd.")
        return await handle_respond_to_event(
            service,
            event_id=event_id,
            kid_name=kid_name,
            accept=accept,
            decline_message=args.get("decline_message", ""),
        )
    elif name == "vote_poll":
        poll_id, option, member = (str(args.get(k) or "") for k in ("poll_id", "option", "member"))
        if not poll_id or not option or not member:
            raise ToolError("poll_id, option og member er påkrevd.")
        return await handle_vote_poll(service, poll_id, option, member)
    elif name == "search_events":
        query = args.get("query", "")
        if not query:
            raise ToolError("query er påkrevd.")
        return await handle_search_events(
            service,
            query=query,
            days=args.get("days", 30),
            from_days=args.get("from_days", 0),
        )
    elif name == "get_posts":
        return await handle_get_posts(
            service,
            group_name=args.get("group_name", ""),
            max_posts=args.get("max_posts", 10),
            since_days=args.get("since_days", 14),
        )
    elif name == "get_post_comments":
        post_id = args.get("post_id", "")
        if not post_id:
            raise ToolError("post_id er påkrevd.")
        return await handle_get_post_comments(service, post_id)
    elif name == "get_updates":
        return await handle_get_updates(
            service,
            group_name=args.get("group_name", ""),
            since_hours=args.get("since_hours", 48),
            limit=args.get("limit", 20),
        )
    elif name == "get_family_digest":
        return await handle_get_family_digest(service, since_hours=args.get("since_hours", 24))
    elif name == "get_chats":
        return await handle_get_chats(
            service,
            max_chats=args.get("max_chats", 10),
        )
    elif name == "get_chat_messages":
        chat_id = args.get("chat_id", "")
        if not chat_id:
            raise ToolError("chat_id er påkrevd.")
        return await handle_get_chat_messages(
            service,
            chat_id=chat_id,
            limit=args.get("limit", 10),
        )
    elif name == "get_attachment":
        attachment_id = args.get("id", "")
        if not attachment_id:
            raise ToolError("id er påkrevd.")
        return await handle_get_attachment(service, attachment_id)
    else:
        raise ToolError(f"Ukjent verktøy: {name}")


async def kid_events(service: SpondService, kid_name: str, days: int = 1) -> list[dict] | None:
    """Min side (RFC-011): the kid's own events, None for an unknown kid. Only
    events the kid is invited to, from the kid's own groups; no description,
    no other members."""
    kid_groups = service.get_kid_group_names(kid_name)
    if not kid_name or not kid_groups:
        return None
    family = await service.resolve_family_members()
    me = {mid for mid, name in family.items() if name.lower() == kid_name.lower()}
    groups = await service.get_groups()
    out: dict[str, dict] = {}
    for gname in kid_groups:
        gid = service.find_group_id(gname, groups)
        if not gid:
            continue
        for e in await service.get_events(days=days, group_id=gid, from_midnight=True):
            r = e.get("responses", {})
            if not me & {
                i
                for k in ("accepted", "declined", "unanswered", "waitinglist", "unconfirmed")
                for i in r.get(f"{k}Ids", [])
            }:
                continue
            out[e.get("id", "")] = {
                "heading": e.get("heading", ""),
                "start": e.get("startTimestamp", ""),
                "end": e.get("endTimestamp", ""),
                "location": e.get("location", {}).get("feature", ""),
                "cancelled": bool(e.get("cancelled")),
            }
    return sorted(out.values(), key=lambda e: e["start"])


# Hans 2026-11-16: every yes in an exercise group counts, except these.
NOT_EXERCISE = ("møte", "dugnad", "ryddehjelp", "ballhenter", "foreldre", "sosial", "fest", "pizza")


async def kid_trainings(
    service: SpondService, kid_name: str, days: int, now: datetime | None = None
) -> list[dict] | None:
    """fleet (RFC-026 §12): minutes of ended, not cancelled events in the kid's
    exercise groups that the kid said yes to, per Oslo day over the last `days`
    days; headings with a NOT_EXERCISE word are skipped. None for an unknown
    kid. No names, places or other members; Spond does not report whether the
    kid actually came, so fleet marks these unverified."""
    kid = next((k for k in service._kids if kid_name and k["name"].lower() == kid_name.lower()), None)
    if kid is None:
        return None
    kid_groups = kid.get("exercise_groups", [])
    family = await service.resolve_family_members()
    me = {mid for mid, name in family.items() if name.lower() == kid_name.lower()}
    now = now or datetime.now(UTC)
    groups = await service.get_groups()
    seen: set[str] = set()
    out: dict[str, int] = {}
    for gname in kid_groups:
        gid = service.find_group_id(gname, groups)
        if not gid:
            continue
        for e in await service._client.get_events(min_start=now - timedelta(days=days), max_end=now, group_id=gid):
            start, end = parse_timestamp(e.get("startTimestamp", "")), parse_timestamp(e.get("endTimestamp", ""))
            if (
                e.get("id") in seen
                or e.get("cancelled")
                or any(w in e.get("heading", "").lower() for w in NOT_EXERCISE)
                or not me & set(e.get("responses", {}).get("acceptedIds", []))
                or not start
                or not end
                or end > now
            ):
                continue
            seen.add(e.get("id"))
            day = start.astimezone(LOCAL_TZ).date().isoformat()
            out[day] = out.get(day, 0) + int((end - start).total_seconds() // 60)
    return [{"day": d, "minutes": m} for d, m in sorted(out.items())]
