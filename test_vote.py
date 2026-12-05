"""vote_poll: option matching, closed polls, idempotency, digest after a vote, and the RFC-028 parent gate."""

import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

import attest
import main
from server import ToolError, handle_tool_call

KEY = "k" * 32
PARENT = "+4790000001"


def _at(hours):
    return (datetime.now(UTC) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def poll(**kw):
    p = {
        "question": "Øystese Cup 2027",
        "expired": False,
        "dueBy": _at(48),
        "behalfOfIds": ["MEMBER_OLIVER"],
        "options": [{"id": "O1", "text": "Ja", "votes": []}, {"id": "O2", "text": "Nei", "votes": []}],
    }
    return {"id": "POLL_V", "type": "POLL", "groupId": "GROUP_NORDVIK", "timestamp": _at(-1), "poll": {**p, **kw}}


@pytest.fixture
def svc(service):
    service.mock_posts = [poll()]

    async def vote(post_id, option_id, member_id, value=True):
        for o in service.mock_posts[0]["poll"]["options"]:
            if o["id"] == option_id:
                o["votes"] = [v for v in o["votes"] if v != member_id] + ([member_id] if value else [])
        return json.loads(json.dumps(service.mock_posts[0]))

    service.vote_poll = AsyncMock(side_effect=vote)
    return service


def call(svc, option, member="Oliver", poll_id="POLL_V"):
    return handle_tool_call(svc, "vote_poll", {"poll_id": poll_id, "option": option, "member": member})


@pytest.mark.parametrize("option", ["Ja", " ja ", "1"])
async def test_votes_by_text_or_index(svc, option):
    assert await call(svc, option) == "Stemte «Ja» for Oliver i «Øystese Cup 2027»."
    svc.vote_poll.assert_awaited_once_with("POLL_V", "O1", "MEMBER_OLIVER", True)


async def test_revote_same_option_is_ok(svc):
    await call(svc, "Ja")
    assert "allerede registrert" in await call(svc, "Ja")
    assert svc.vote_poll.await_count == 1


@pytest.mark.parametrize("option", ["Kanskje", "3", "0"])
async def test_unknown_option_lists_options(svc, option):
    with pytest.raises(ToolError, match="1. Ja; 2. Nei"):
        await call(svc, option)
    svc.vote_poll.assert_not_awaited()


async def test_ambiguous_option_refused(svc):
    svc.mock_posts = [poll(options=[{"id": "A", "text": "Ja"}, {"id": "B", "text": "ja"}])]
    with pytest.raises(ToolError, match="flere alternativer"):
        await call(svc, "Ja")


@pytest.mark.parametrize("kw", [{"expired": True}, {"dueBy": _at(-1)}])
async def test_closed_poll_refused(svc, kw):
    svc.mock_posts = [poll(**kw)]
    with pytest.raises(ToolError, match="stengt"):
        await call(svc, "Ja")
    svc.vote_poll.assert_not_awaited()


@pytest.mark.parametrize("member", ["Emma", "Ukjent"])
async def test_member_not_in_behalf_refused(svc, member):
    with pytest.raises(ToolError, match="kan ikke stemme"):
        await call(svc, "Ja", member=member)


async def test_unknown_poll_refused(svc):
    with pytest.raises(ToolError, match="Fant ikke avstemningen"):
        await call(svc, "Ja", poll_id="NOPE")


async def test_digest_drops_poll_after_vote(svc):
    before = await handle_tool_call(svc, "get_family_digest", {})
    assert "POLL_V" in before.split("Svar trengs:", 1)[1].split("\n\n", 1)[0]
    await call(svc, "Nei")
    after = await handle_tool_call(svc, "get_family_digest", {})
    assert "POLL_V" not in after.split("Svar trengs:", 1)[1].split("\n\n", 1)[0]


async def test_single_choice_votes_first_then_removes_old_if_still_there(svc):
    svc.mock_posts = [
        poll(options=[{"id": "O1", "text": "Ja", "votes": ["MEMBER_OLIVER"]}, {"id": "O2", "text": "Nei", "votes": []}])
    ]
    await call(svc, "Nei")
    assert [c.args for c in svc.vote_poll.await_args_list] == [
        ("POLL_V", "O2", "MEMBER_OLIVER", True),
        ("POLL_V", "O1", "MEMBER_OLIVER", False),
    ]


async def test_single_choice_replaced_by_spond_needs_no_unvote(svc):
    svc.mock_posts = [
        poll(options=[{"id": "O1", "text": "Ja", "votes": ["MEMBER_OLIVER"]}, {"id": "O2", "text": "Nei", "votes": []}])
    ]
    replaced = poll(
        options=[{"id": "O1", "text": "Ja", "votes": []}, {"id": "O2", "text": "Nei", "votes": ["MEMBER_OLIVER"]}]
    )
    svc.vote_poll = AsyncMock(return_value=replaced)
    await call(svc, "Nei")
    svc.vote_poll.assert_awaited_once_with("POLL_V", "O2", "MEMBER_OLIVER", True)


async def test_partial_failure_says_what_state_it_is_in(svc):
    svc.mock_posts = [
        poll(options=[{"id": "O1", "text": "Ja", "votes": ["MEMBER_OLIVER"]}, {"id": "O2", "text": "Nei", "votes": []}])
    ]
    both = poll(
        options=[
            {"id": "O1", "text": "Ja", "votes": ["MEMBER_OLIVER"]},
            {"id": "O2", "text": "Nei", "votes": ["MEMBER_OLIVER"]},
        ]
    )
    svc.vote_poll = AsyncMock(side_effect=[both, RuntimeError("500")])
    with pytest.raises(ToolError, match="Stemte «Nei» for Oliver, men den gamle stemmen «Ja» står fortsatt"):
        await call(svc, "Nei")


async def test_unparseable_due_by_refuses(svc):
    svc.mock_posts = [poll(dueBy="snart")]
    with pytest.raises(ToolError, match="stengt"):
        await call(svc, "Ja")
    svc.vote_poll.assert_not_awaited()


async def test_multiple_choice_keeps_other_votes(svc):
    svc.mock_posts = [
        poll(
            multipleChoice=True,
            options=[{"id": "O1", "text": "Ja", "votes": ["MEMBER_OLIVER"]}, {"id": "O2", "text": "Nei", "votes": []}],
        )
    ]
    await call(svc, "Nei")
    svc.vote_poll.assert_awaited_once_with("POLL_V", "O2", "MEMBER_OLIVER", True)


@pytest.mark.parametrize("reply", [{}, {"poll": {"options": [{"id": "O1", "votes": []}]}}, None])
async def test_unconfirmed_vote_is_an_error(svc, reply):
    svc.vote_poll = AsyncMock(return_value=reply)
    with pytest.raises(ToolError, match="bekreftet ikke"):
        await call(svc, "Ja")


async def test_real_service_puts_vote_with_bearer(service):
    from unittest.mock import MagicMock

    resp = MagicMock(status=200, json=AsyncMock(return_value={"poll": {}}))
    ctx = MagicMock(__aenter__=AsyncMock(return_value=resp), __aexit__=AsyncMock(return_value=False))
    client = service._client
    client.token, client.api_url, client.auth_headers = (
        "t",
        "https://api.spond.com/core/v1/",
        {"Authorization": "Bearer t"},
    )
    client.clientsession = MagicMock(put=MagicMock(return_value=ctx))
    await service.vote_poll("P", "O", "M", False)
    client.clientsession.put.assert_called_once_with(
        "https://api.spond.com/core/v1/posts/P/poll/vote/O/M",
        headers={"Authorization": "Bearer t"},
        json={"value": False},
    )


# --- RFC-028 verifier (port of libs/attest) ---


def b64(s):
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def mint(sender=PARENT, tool="spond.vote_poll", exp=None, nonce=None, chat="dm", v4=False, key=KEY, run=None):
    exp = int(time.time()) + 60 if exp is None else exp
    nonce = nonce or b64(str(time.monotonic_ns()))
    signed = f"v3.{b64(sender)}.{b64(tool)}.{exp}.{nonce}.{chat}"
    if v4:
        signed = "v4" + signed[2:] + f".{b64('imessage:x')}.{b64('stem ja')}.{b64('m1')}"
    if run:
        signed = "v5" + signed[2:] + f".{b64('imessage:x')}.{b64('stem ja')}.{b64('m1')}.{run}"
    sig = base64.urlsafe_b64encode(hmac.new(key.encode(), signed.encode(), hashlib.sha256).digest()).decode()
    return signed + "." + sig.rstrip("=")


def test_go_vector():
    # Same token as libs/attest Mint("k"*32, "+4790000001", "spond.vote_poll", 1700000060, "n1", "dm").
    v = attest.Verifier(KEY)
    tok = "v3.KzQ3OTAwMDAwMDE.c3BvbmQudm90ZV9wb2xs.1700000060.n1.dm.jxhf0PPwRN6ibxQC_qowH_bRW8ihGozLm_umASQU6N0"
    assert mint(exp=1700000060, nonce="n1") == tok
    assert v.verify(tok, "spond.vote_poll", 1700000000) == (attest.Claims(sender=PARENT, dm=True), "ok")


def test_go_v5_vector():
    # Same token as libs/attest TestRunClaim (minted by the Varden plugin).
    v = attest.Verifier("new-key-0123456789abcdef0123456789")
    tok = (
        "v5.KzQ3OTAwMDAwMDI.ZmxlZXQuc2NyZWVuX2NvcnJlY3Q.1000060.bm9uY2U.group.Y2hhdF9pZDoy"
        ".Z2kgS3Jpc3RpYW4gNSBtaW4.bXNnLTE.solo.XhRgnNwuy0aYvq8ycYzsdAlhMzGqcckkE0NQzarJR80"
    )
    c, s = v.verify(tok, "fleet.screen_correct", 1_000_000)
    assert s == "ok" and c == attest.Claims(sender="+4790000002", text="gi Kristian 5 min", message_id="msg-1")


def test_verifier_statuses():
    v = attest.Verifier(KEY)
    now = time.time()
    assert v.verify("", "spond.vote_poll")[1] == "missing"
    assert v.verify("v3.a.b", "spond.vote_poll")[1] == "malformed"
    assert v.verify(mint(key="x" * 32), "spond.vote_poll")[1] == "bad_signature"
    assert v.verify(mint(exp=int(now) - 30), "spond.vote_poll")[1] == "expired"
    assert v.verify(mint(exp=int(now) + 600), "spond.vote_poll")[1] == "malformed"
    assert v.verify(mint(tool="spond.respond_to_event"), "spond.vote_poll")[1] == "wrong_tool"
    tok = mint()
    assert v.verify(tok, "spond.vote_poll")[1] == "ok"
    assert v.verify(tok, "spond.vote_poll")[1] == "replay"
    c, s = v.verify(mint(v4=True, chat="group"), "spond.vote_poll")
    assert s == "ok" and not c.dm and c == attest.Claims(sender=attest.MIXED_SENDER)
    c, s = v.verify(mint(run="solo", chat="group"), "spond.vote_poll")
    assert s == "ok" and c == attest.Claims(sender=PARENT, text="stem ja", message_id="m1")
    for chat in ("group", "dm"):
        c, s = v.verify(mint(run="mixed", chat=chat), "spond.vote_poll")
        assert s == "ok" and c.sender == attest.MIXED_SENDER and c.text == ""
    c, s = v.verify(mint(run="solo"), "spond.vote_poll")
    assert s == "ok" and c.dm and c.sender == PARENT
    assert v.verify(mint(run="x"), "spond.vote_poll")[1] == "malformed"
    p = mint(run="mixed").split(".")
    p[9] = "solo"
    assert v.verify(".".join(p), "spond.vote_poll")[1] == "bad_signature"
    assert attest.Verifier("short").verify(mint(), "spond.vote_poll")[1] == "bad_signature"


def test_parent_handles():
    js = json.dumps(
        {"parents": [{"contacts": ["imessage:+47 900 00 001", "a@b.no"]}], "kids": [{"contacts": ["+4799"]}]}
    )
    assert attest.parent_handles(js) == {PARENT}
    assert attest.parent_handles("") == set() and attest.parent_handles("[1]") == set()


@pytest.fixture
def gate(monkeypatch, svc):
    monkeypatch.setattr(main, "verifier", attest.Verifier(KEY))
    monkeypatch.setattr(main, "parents", {PARENT})

    async def run(fn):
        return await fn(svc)

    monkeypatch.setattr(main.auth, "run", run, raising=False)
    monkeypatch.setattr(main.auth, "call", lambda n, a: handle_tool_call(svc, n, a), raising=False)
    return svc


ARGS = {"poll_id": "POLL_V", "option": "Ja", "member": "Oliver"}


@pytest.mark.parametrize(
    "token,refusal",
    [
        ("", attest.REFUSED),
        ("forged", attest.REFUSED),
        (lambda: mint(sender="+4711111111"), attest.REFUSED),
        (lambda: mint(chat="group"), attest.MIXED_REFUSED),
        (lambda: mint(v4=True, chat="group"), attest.MIXED_REFUSED),
        (lambda: mint(run="mixed", chat="group"), attest.MIXED_REFUSED),
        (lambda: mint(run="mixed"), attest.MIXED_REFUSED),
        (lambda: mint(run="solo", chat="group"), attest.GROUP_REFUSED),
    ],
)
async def test_gate_refuses(gate, token, refusal):
    tok = token() if callable(token) else token
    r = await main.run_tool("vote_poll", {**ARGS, main.ATTEST_ARG: tok})
    assert r.isError and r.content[0].text == refusal
    gate.vote_poll.assert_not_awaited()


@pytest.mark.parametrize("kw", [{"v4": True}, {"run": "solo"}])
async def test_gate_allows_dm_parent(gate, kw):
    r = await main.run_tool("vote_poll", {**ARGS, main.ATTEST_ARG: mint(**kw)})
    assert not r.isError and r.content[0].text.startswith("Stemte «Ja» for Oliver")


async def test_gate_fails_closed_without_keys(gate, monkeypatch):
    monkeypatch.setattr(main, "verifier", attest.Verifier(""))
    r = await main.run_tool("vote_poll", {**ARGS, main.ATTEST_ARG: mint()})
    assert r.content[0].text == attest.REFUSED


def test_with_attest_overwrites_caller_value():
    body = json.dumps(
        [
            {"method": "tools/call", "params": {"name": "vote_poll", "arguments": {main.ATTEST_ARG: "model", "a": 1}}},
            {"method": "tools/call", "params": {"name": "vote_poll"}},
            {"method": "ping"},
        ]
    ).encode()
    out = json.loads(main.with_attest(body, "hdr"))
    assert out[0]["params"]["arguments"] == {main.ATTEST_ARG: "hdr", "a": 1}
    assert out[1]["params"]["arguments"] == {main.ATTEST_ARG: "hdr"}
    assert "params" not in out[2]
