"""RFC-028 sender tokens: a port of libs/attest VerifyClaims (v3, v4 and v5) for spond.

Token: v3.<b64 sender>.<b64 server.tool>.<exp>.<nonce>.<dm|group>.<hmac> or v4 with
<b64 origin>.<b64 text>.<b64 msgid> before the hmac; v5 adds <solo|mixed> after that.
Only a v5 solo or a 1:1 token names its sender; any other group run is MIXED_SENDER. v2 is not accepted here: spond
only needs the chat claim. Keys come from ATTEST_KEYS (comma-separated, >= 32 chars).
"""

import base64
import binascii
import hashlib
import hmac
import json
import logging
import threading
import time
from dataclasses import dataclass

logger = logging.getLogger("spond-mcp.attest")

HEADER = "x-varden-attest"
TTL = 60
SKEW = 5
MIN_KEY_LEN = 32
MAX_LEN = 2048

# Sentences Varden relays as they are (same text as libs/attest).
REFUSED = "Jeg fikk ikke bekreftet hvem som spør, så jeg kan ikke gjøre det nå."
DM_ONLY = "i en egen melding til meg"
GROUP_REFUSED = "Dette kan bare mamma eller pappa gjøre, " + DM_ONLY + "."
MIXED_REFUSED = "Flere skrev samtidig i gruppa. Prøv igjen om litt, eller skriv til meg direkte."
MIXED_SENDER = "mixed-run"


@dataclass
class Claims:
    sender: str = ""
    dm: bool = False
    text: str = ""
    message_id: str = ""


def _b64(s: str) -> bytes:
    if "=" in s:
        raise ValueError("padded")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Verifier:
    def __init__(self, env: str):
        self.keys = []
        for k in (env or "").split(","):
            k = k.strip()
            if k and len(k) < MIN_KEY_LEN:
                logger.warning("attest: key shorter than minimum dropped")
            elif k:
                self.keys.append(k.encode())
        # shortcut: nonce cache is per process; with maxScale 2 a replay within 60 s can land on
        # the other pod. Pin maxScale 1 or share the cache before vote_poll goes live.
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()

    def verify(self, token: str, tool: str, now: float | None = None) -> tuple[Claims, str]:
        """Claims and "ok", or empty Claims and missing/malformed/bad_signature/expired/wrong_tool/replay."""
        now = int(time.time() if now is None else now)
        if not token:
            return Claims(), "missing"
        if len(token) > MAX_LEN:
            return Claims(), "malformed"
        parts = token.split(".")
        chat_ok = len(parts) > 5 and parts[5] in ("dm", "group")
        run_ok = len(parts) == 11 and parts[9] in ("solo", "mixed")
        if not chat_ok or not (
            (parts[0] == "v3" and len(parts) == 7)
            or (parts[0] == "v4" and len(parts) == 10)
            or (parts[0] == "v5" and run_ok)
        ):
            return Claims(), "malformed"
        try:
            sig = _b64(parts[-1])
        except (ValueError, binascii.Error):
            return Claims(), "malformed"
        signed = ".".join(parts[:-1]).encode()
        if not any(hmac.compare_digest(sig, hmac.new(k, signed, hashlib.sha256).digest()) for k in self.keys):
            return Claims(), "bad_signature"
        try:
            sender = _b64(parts[1]).decode()
            bound = _b64(parts[2]).decode()
            exp = int(parts[3])
            text = _b64(parts[7]).decode() if parts[0] in ("v4", "v5") else ""
            msg_id = _b64(parts[8]).decode() if parts[0] in ("v4", "v5") else ""
        except (ValueError, binascii.Error, UnicodeDecodeError):
            return Claims(), "malformed"
        if not sender or not parts[4]:
            return Claims(), "malformed"
        if now > exp + SKEW:
            return Claims(), "expired"
        if exp > now + TTL + SKEW:
            return Claims(), "malformed"
        if bound != tool:
            return Claims(), "wrong_tool"
        with self._lock:
            self._seen = {n: e for n, e in self._seen.items() if now <= e + SKEW}
            if parts[4] in self._seen:
                return Claims(), "replay"
            self._seen[parts[4]] = exp
        c = Claims(sender=sender, dm=parts[5] == "dm", text=text, message_id=msg_id)
        if (parts[0] == "v5" and parts[9] != "solo") or (parts[0] != "v5" and not c.dm):
            c.sender, c.text, c.message_id = MIXED_SENDER, "", ""
        return c, "ok"


def handle(s: str) -> str:
    """Port of nett's attestHandle: lowercase, no spaces, no scheme prefix."""
    s = "".join(s.lower().split())
    for p in ("imessage:", "sms:", "tel:", "mailto:"):
        s = s.removeprefix(p)
    return s


def parent_handles(contacts_json: str) -> set[str]:
    """Parents' phone handles from CONTACTS_JSON (Secret fleet-family-contacts), as nett reads them.
    An e-mail sender is not strong enough. Empty when unset or unparseable: every parent call is refused."""
    try:
        parents = json.loads(contacts_json or "").get("parents") or []
    except (ValueError, AttributeError):
        return set()
    out = set()
    for p in parents if isinstance(parents, list) else []:
        for c in (p.get("contacts") or []) if isinstance(p, dict) else []:
            if isinstance(c, str) and (h := handle(c)).startswith("+"):
                out.add(h)
    return out
