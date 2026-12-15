"""The decision explorer: "why did (or didn't) this person get it?", in a browser.

A read-only console for operators at ``/console``. It shows what Cue decided and why:
what did not go out in the last day and the reasons, one person's timeline (messages,
events, the consent ledger, addresses), each message's decision in plain words, each
event's rule outcomes, and a dry run of an event against the live rules.

Sign-in takes an ``admin`` API key once; the session is a cookie signed with
``api.secret_key`` that names the key, so revoking the key ends the session. Pages are
server-rendered without JavaScript, never cached or framed, and the only ``POST``s
(sign-in, sign-out, dry run) carry a CSRF token. Nothing here changes data: the dry run
uses the same evaluation as ``POST /v1/rules/evaluate``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from cue_notify.api.deps import RuntimeDep, SessionDep
from cue_notify.api.pages import HEADERS, form_fields
from cue_notify.core.content import DEFAULT_VARIANT
from cue_notify.core.enums import MessageStatus, Scope
from cue_notify.db.models import ApiKey, Event, Message, PreferenceChange, Recipient
from cue_notify.runtime import Runtime
from cue_notify.services import api_keys
from cue_notify.services import events as event_service
from cue_notify.services import recipients as recipient_service
from cue_notify.services.errors import ServiceError

router = APIRouter(prefix="/console", include_in_schema=False)

COOKIE = "cue_console"
SESSION_SECONDS = 8 * 3600
LIST_LIMIT = 50
NOT_SENT = (
    MessageStatus.SUPPRESSED,
    MessageStatus.FAILED,
    MessageStatus.CANCELLED,
    MessageStatus.PENDING_APPROVAL,
)

# --------------------------------------------------------------------------- explanations

REASONS: dict[str, str] = {
    "unsubscribed": "The person unsubscribed from this category.",
    "no_reachable_channel": (
        "No planned channel could reach the person: no enabled address on it, or they muted it."
    ),
    "duplicate": "The same message was already sent (same idempotency key).",
    "cooldown": "The rule's cooldown had not passed since the last message to this person.",
    "frequency_cap": "The category's frequency cap was reached",
    "template_error": "The template could not be rendered",
    "expired": "It expired before it could be sent.",
    "agent_budget": "The agent's attention budget for this person was used up",
    "agent_deleted": "The agent that sent it no longer exists.",
    "agent_not_allowed": "The agent may no longer send it",
    "fatigue": (
        "The person ignored recent messages in this category, so Cue is backing off for a while."
    ),
    "compliance": "Legal texting rules held it back",
    "consent_expired": "The person's recorded consent for this category has expired.",
    "bounced": "The provider reported a bounce",
    "screening": "Screening held it for a person to approve",
    "rejected": "A reviewer rejected it",
    "gave up": "Delivery kept failing and Cue gave up",
    "broadcast cancelled": "Its broadcast was cancelled.",
    "condition_false": "The rule's condition did not match this event and person.",
    "outside_rollout": "The person is outside the rule's rollout percentage.",
    "digested": "It was added to a digest instead of being sent on its own.",
    "misconfigured": "The rule points at a template, category or channel that is missing.",
    "condition_error": "The rule's condition failed to evaluate",
}


def explain(reason: str | None) -> str:
    """A ``status_reason`` or rule-outcome reason in plain words."""
    if not reason:
        return ""
    code, _, detail = reason.partition(":")
    sentence = REASONS.get(code.strip()) or REASONS.get(reason)
    if sentence is None:
        return reason
    detail = detail.strip()
    if sentence.endswith("."):
        return f"{sentence} ({detail})" if detail else sentence
    return f"{sentence}: {detail}." if detail else f"{sentence}."


def explain_message(message: Message, timezone: str | None = None) -> str:
    match message.status:
        case MessageStatus.QUEUED:
            when = _when(message.send_at, timezone)
            return f"Waiting to be sent at {when} (quiet hours, a delay or a retry)."
        case MessageStatus.SENDING:
            return "Being handed to the provider right now."
        case MessageStatus.SENT:
            return f"Handed to {message.channel} at {_when(message.sent_at)}."
        case MessageStatus.DELIVERED:
            return f"Delivered through {message.channel} at {_when(message.delivered_at)}."
        case MessageStatus.PENDING_APPROVAL:
            held = explain(message.status_reason)
            return " ".join(filter(None, ["Waiting for a person to approve it.", held]))
        case _:
            return explain(message.status_reason) or str(message.status)


def _when(value: datetime | None, timezone: str | None = None) -> str:
    """UTC, and also the person's own time when their time zone is known."""
    if value is None:
        return "—"
    utc = value.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    try:
        zone = ZoneInfo(timezone) if timezone else None
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
    if zone is None or zone.key == "UTC":
        return utc
    return f"{value.astimezone(zone).strftime('%Y-%m-%d %H:%M')} {zone.key} ({utc[11:]})"


# --------------------------------------------------------------------------- session


def _signing_key(runtime: Runtime) -> bytes | None:
    secret = runtime.settings.api.secret_key
    if secret is None or not runtime.settings.api.console:
        return None
    return hmac.new(secret.get_secret_value().encode(), b"cue-console-v1", hashlib.sha256).digest()


def _mac(key: bytes, text: str) -> str:
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()


def _session_value(key: bytes, key_id: UUID, expires: int) -> str:
    payload = f"{key_id}.{expires}.{uuid4().hex}"
    return f"{payload}.{_mac(key, payload)}"


def csrf_token(key: bytes, session_value: str) -> str:
    return _mac(key, f"csrf.{session_value}")[:40]


async def _signed_in(
    request: Request, session: AsyncSession, key: bytes
) -> tuple[ApiKey, str] | None:
    """The admin key behind a valid session cookie, and the cookie, if any."""
    value = request.cookies.get(COOKIE, "")
    payload, _, mac = value.rpartition(".")
    if not payload or not hmac.compare_digest(_mac(key, payload).encode(), mac.encode()):
        return None
    key_id, expires, _ = [*payload.split("."), "", ""][:3]
    if not expires.isdigit() or int(expires) < time.time():
        return None
    try:
        api_key = await session.get(ApiKey, UUID(key_id))
    except ValueError:
        return None
    if api_key is None or not _usable(api_key):
        return None  # revoked, expired or no longer admin: the session ends with it
    return api_key, value


def _usable(api_key: ApiKey) -> bool:
    now = datetime.now(UTC)
    if api_key.revoked_at is not None or api_key.agent_key is not None:
        return False
    if api_key.expires_at is not None and api_key.expires_at <= now:
        return False
    return api_keys.allows(api_key, Scope.ADMIN)


def _secure(request: Request, runtime: Runtime) -> bool:
    public = runtime.settings.api.public_url or ""
    return request.url.scheme == "https" or public.startswith("https://")


# --------------------------------------------------------------------------- templates

STYLE = Markup("""<style>
:root { color-scheme: light dark; --fg:#1d1d1f; --muted:#6e6e73; --line:#d2d2d7;
  --bg:#fff; --card:#f5f5f7; --accent:#0a66c2; --on-accent:#fff; --ok:#1a7f37;
  --warn:#9a6700; --bad:#cf222e; }
@media (prefers-color-scheme: dark) { :root { --fg:#f5f5f7; --muted:#a1a1a6; --line:#3a3a3c;
  --bg:#000; --card:#1c1c1e; --accent:#4c9eff; --on-accent:#001a3d; --ok:#3fb950;
  --warn:#d29922; --bad:#f85149; } }
* { box-sizing: border-box; }
body { margin:0; font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  color:var(--fg); background:var(--bg); }
header { border-bottom:1px solid var(--line); }
header div, main { max-width:1040px; margin:0 auto; padding:12px 16px; }
header div { display:flex; flex-wrap:wrap; gap:16px; align-items:center; }
header strong { margin-right:auto; }
main { padding-bottom:64px; }
h1 { font-size:1.4rem; margin:16px 0 4px; } h2 { font-size:1.1rem; margin:28px 0 8px; }
p.lead { color:var(--muted); margin:0 0 16px; }
a { color:var(--accent); }
.card { background:var(--card); border-radius:10px; padding:12px 16px; margin:12px 0; }
.why { border-left:4px solid var(--accent); }
.table { overflow-x:auto; }
table { border-collapse:collapse; width:100%; }
th, td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--line);
  vertical-align:top; }
th { color:var(--muted); font-weight:600; white-space:nowrap; }
td.nowrap { white-space:nowrap; }
.s-sent, .s-delivered, .s-yes { color:var(--ok); }
.s-suppressed, .s-cancelled, .s-pending_approval, .s-queued, .s-no { color:var(--warn); }
.s-failed { color:var(--bad); }
dl { display:grid; grid-template-columns:max-content 1fr; gap:4px 16px; margin:0; }
dt { color:var(--muted); } dd { margin:0; overflow-wrap:anywhere; }
pre { background:var(--card); padding:12px; border-radius:8px; overflow-x:auto;
  white-space:pre-wrap; overflow-wrap:anywhere; margin:0; }
form.inline { display:flex; flex-wrap:wrap; gap:8px; }
input, textarea { font:inherit; padding:8px; border:1px solid var(--line); border-radius:8px;
  background:var(--bg); color:var(--fg); }
input[type=text], input[type=password] { min-width:240px; flex:1; }
textarea { width:100%; min-height:120px; font-family:ui-monospace,monospace; }
button { font:inherit; border-radius:8px; padding:8px 16px; cursor:pointer;
  border:1px solid var(--accent); background:var(--accent); color:var(--on-accent); }
button.link { background:none; border:0; color:var(--accent); padding:0; }
.error { color:var(--bad); }
small, .muted { color:var(--muted); }
@media (max-width:640px) { th { display:none; } tr, td { display:block; }
  tr { border-bottom:1px solid var(--line); padding:8px 0; } td { border:0; padding:2px 0; } }
</style>""")

# Templates live next to this module, in templates/console/.
ENV = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates" / "console"), autoescape=True
)


def _base(request: Request) -> str:
    """The path prefix the app is mounted under (``api.root_path``), for links."""
    return str(request.scope.get("root_path", "")).rstrip("/")


def _page(request: Request, template: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    context.setdefault("title", "Decision explorer")
    html = ENV.get_template(f"{template}.html").render(style=STYLE, base=_base(request), **context)
    return HTMLResponse(html, status_code=status_code, headers=HEADERS)


def _to_login(request: Request) -> RedirectResponse:
    return RedirectResponse(f"{_base(request)}/console/login", status_code=303, headers=HEADERS)


def _message_rows(
    messages: list[Message],
    recipients: dict[UUID, str] | None = None,
    timezone: str | None = None,
) -> list[dict[str, Any]]:
    return [
        {
            "id": m.id,
            "when": _when(m.created_at),
            "recipient": (recipients or {}).get(m.recipient_id, ""),
            "recipient_path": quote((recipients or {}).get(m.recipient_id, ""), safe=""),
            "status": m.status.value,
            "category": m.category_key,
            "why": explain_message(m, timezone),
        }
        for m in messages
    ]


def _outcome_rows(outcomes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "rule": o.get("rule"),
            "matched": bool(o.get("matched")),
            "message_id": o.get("message_id"),
            "status": o.get("status"),
            "why": explain(o.get("reason")),
        }
        for o in outcomes
    ]


async def _external_ids(session: AsyncSession, ids: set[UUID]) -> dict[UUID, str]:
    if not ids:
        return {}
    rows = await session.execute(
        select(Recipient.id, Recipient.external_id).where(Recipient.id.in_(ids))
    )
    return {row.id: row.external_id for row in rows}


# --------------------------------------------------------------------------- routes


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, runtime: RuntimeDep) -> Response:
    if _signing_key(runtime) is None:
        return _unavailable(request, runtime)
    return _page(request, "login")


def _unavailable(request: Request, runtime: Runtime) -> HTMLResponse:
    reason = (
        "The console is turned off (api.console = false)."
        if not runtime.settings.api.console
        else "Set api.secret_key to use the console: it signs the session."
    )
    return _page(request, "login", 404, unavailable=reason)


@router.post("/login", response_class=HTMLResponse)
async def login(request: Request, session: SessionDep, runtime: RuntimeDep) -> Response:
    key = _signing_key(runtime)
    if key is None:
        return _unavailable(request, runtime)
    form = await form_fields(request)
    raw = (form.get("key") or [""])[0].strip()
    api_key = await api_keys.authenticate(session, raw) if raw else None
    if api_key is None or not _usable(api_key):
        return _page(request, "login", 401, error="That is not an active admin API key.")
    expires = int(time.time()) + SESSION_SECONDS
    response = RedirectResponse(f"{_base(request)}/console", status_code=303, headers=HEADERS)
    response.set_cookie(
        COOKIE,
        _session_value(key, api_key.id, expires),
        max_age=SESSION_SECONDS,
        path=f"{_base(request)}/console",
        httponly=True,
        secure=_secure(request, runtime),
        samesite="strict",
    )
    return response


@router.post("/logout")
async def logout(request: Request, session: SessionDep, runtime: RuntimeDep) -> Response:
    response = _to_login(request)
    key = _signing_key(runtime)
    signed = await _signed_in(request, session, key) if key else None
    form = await form_fields(request)
    if (
        key
        and signed
        and hmac.compare_digest(
            (form.get("csrf") or [""])[0].encode(), csrf_token(key, signed[1]).encode()
        )
    ):
        response.delete_cookie(COOKIE, path=f"{_base(request)}/console")
    return response


async def _signed_in_csrf(
    request: Request, session: AsyncSession, runtime: Runtime
) -> str | Response:
    """The CSRF token of a signed-in admin, or the response that sends them elsewhere."""
    key = _signing_key(runtime)
    if key is None:
        return _unavailable(request, runtime)
    signed = await _signed_in(request, session, key)
    if signed is None:
        return _to_login(request)
    return csrf_token(key, signed[1])


@router.get("", response_class=HTMLResponse)
async def overview(request: Request, session: SessionDep, runtime: RuntimeDep) -> Response:
    csrf = await _signed_in_csrf(request, session, runtime)
    if isinstance(csrf, Response):
        return csrf
    since = datetime.now(UTC) - timedelta(hours=24)
    statuses = (
        await session.execute(
            select(Message.status, func.count())
            .where(Message.created_at >= since)
            .group_by(Message.status)
            .order_by(func.count().desc())
        )
    ).all()
    reasons_raw = (
        await session.execute(
            select(Message.status_reason, func.count())
            .where(
                Message.created_at >= since,
                Message.status.in_(NOT_SENT),
                Message.status_reason.is_not(None),
            )
            .group_by(Message.status_reason)
            .order_by(func.count().desc())
            .limit(200)
        )
    ).all()
    grouped: dict[str, int] = {}
    for reason, count in reasons_raw:
        label = explain(str(reason).split(":", 1)[0])
        grouped[label] = grouped.get(label, 0) + int(count)
    latest = list(
        await session.scalars(
            select(Message)
            .where(Message.status.in_(NOT_SENT))
            .order_by(Message.created_at.desc())
            .limit(LIST_LIMIT)
        )
    )
    names = await _external_ids(session, {m.recipient_id for m in latest})
    return _page(
        request,
        "overview",
        csrf=csrf,
        statuses=[(status.value, count) for status, count in statuses],
        reasons=sorted(grouped.items(), key=lambda item: -item[1])[:10],
        messages=_message_rows(latest, names),
        show_recipient=True,
    )


@router.get("/recipients", response_class=HTMLResponse)
async def find_recipient(
    request: Request, session: SessionDep, runtime: RuntimeDep, id: str = ""
) -> Response:
    """The search box: shows the person's page itself, so no URL is built from input."""
    return await recipient_page(id.strip(), request, session, runtime)


@router.get("/recipients/{external_id:path}", response_class=HTMLResponse)
async def recipient_page(
    external_id: str, request: Request, session: SessionDep, runtime: RuntimeDep
) -> Response:
    csrf = await _signed_in_csrf(request, session, runtime)
    if isinstance(csrf, Response):
        return csrf
    recipient = await session.scalar(select(Recipient).where(Recipient.external_id == external_id))
    if recipient is None:
        return _page(request, "missing", 404, csrf=csrf, message=f"No recipient {external_id!r}.")
    messages = list(
        await session.scalars(
            select(Message)
            .where(Message.recipient_id == recipient.id)
            .order_by(Message.created_at.desc())
            .limit(LIST_LIMIT)
        )
    )
    events = list(
        await session.scalars(
            select(Event)
            .where(Event.recipient_id == recipient.id)
            .order_by(Event.received_at.desc())
            .limit(LIST_LIMIT)
        )
    )
    changes = list(
        await session.scalars(
            select(PreferenceChange)
            .where(PreferenceChange.recipient_id == recipient.id)
            .order_by(PreferenceChange.created_at.desc())
            .limit(20)
        )
    )
    prefs = recipient_service.preferences(recipient)
    quiet = prefs.quiet_hours
    return _page(
        request,
        "recipient",
        title=recipient.external_id,
        csrf=csrf,
        recipient=recipient,
        prefs={
            "muted_channels": sorted(prefs.muted_channels),
            "unsubscribed_categories": sorted(prefs.unsubscribed_categories),
        },
        quiet_hours=f"{quiet.start} to {quiet.end}" if quiet else "category and default policy",
        addresses=sorted(recipient.addresses, key=lambda a: (a.channel, a.value)),
        messages=_message_rows(messages, timezone=recipient.timezone),
        show_recipient=False,
        events=[
            {
                "id": e.id,
                "when": _when(e.received_at),
                "name": e.name,
                "summary": _event_summary(e),
            }
            for e in events
        ],
        changes=[
            {
                "when": _when(c.created_at),
                "source": c.source.value,
                "changes": json.dumps(c.changes, ensure_ascii=False, sort_keys=True),
            }
            for c in changes
        ],
    )


def _event_summary(event: Event) -> str:
    if event.error:
        return f"error: {event.error}"[:200]
    outcomes = event.outcome or []
    if not outcomes:
        return "no rule listens for it" if event.status.value != "pending" else "pending"
    matched = sum(1 for o in outcomes if o.get("matched"))
    return f"{matched} of {len(outcomes)} rules matched"


@router.get("/messages/{message_id}", response_class=HTMLResponse)
async def message_page(
    message_id: str, request: Request, session: SessionDep, runtime: RuntimeDep
) -> Response:
    csrf = await _signed_in_csrf(request, session, runtime)
    if isinstance(csrf, Response):
        return csrf
    message = await session.get(Message, _uuid(message_id)) if _uuid(message_id) else None
    if message is None:
        return _page(request, "missing", 404, csrf=csrf, message="No such message.")
    person = await session.get(Recipient, message.recipient_id)
    recipient = person.external_id if person else ""
    timezone = person.timezone if person else None
    content = message.content.get(DEFAULT_VARIANT) or next(iter(message.content.values()), {})
    times = {
        name: _when(getattr(message, name), timezone)
        for name in (
            "send_at",
            "sent_at",
            "delivered_at",
            "opened_at",
            "expires_at",
            "reviewed_at",
        )
    }
    return _page(
        request,
        "message",
        title=str(content.get("title") or message.template_key or "Message"),
        csrf=csrf,
        m=message,
        recipient=recipient,
        recipient_path=quote(recipient, safe=""),
        why=explain_message(message, timezone),
        times=times,
        content=content,
        screening=json.dumps(message.screening, indent=2, ensure_ascii=False)
        if message.screening
        else None,
    )


def _uuid(value: str) -> UUID | None:
    try:
        return UUID(value)
    except ValueError:
        return None


@router.get("/events/{event_id}", response_class=HTMLResponse)
async def event_page(
    event_id: str, request: Request, session: SessionDep, runtime: RuntimeDep
) -> Response:
    csrf = await _signed_in_csrf(request, session, runtime)
    if isinstance(csrf, Response):
        return csrf
    event = await session.get(Event, _uuid(event_id)) if _uuid(event_id) else None
    if event is None:
        return _page(request, "missing", 404, csrf=csrf, message="No such event.")
    names = await _external_ids(session, {event.recipient_id} if event.recipient_id else set())
    recipient = names.get(event.recipient_id, "") if event.recipient_id else ""
    return _page(
        request,
        "event",
        title=event.name,
        csrf=csrf,
        e=event,
        recipient=recipient,
        recipient_path=quote(recipient, safe=""),
        occurred=_when(event.occurred_at),
        outcomes=_outcome_rows(event.outcome or []),
        data=json.dumps(event.data, indent=2, ensure_ascii=False),
    )


@router.get("/simulate", response_class=HTMLResponse)
async def simulate_page(request: Request, session: SessionDep, runtime: RuntimeDep) -> Response:
    csrf = await _signed_in_csrf(request, session, runtime)
    if isinstance(csrf, Response):
        return csrf
    return _page(request, "simulate", title="Dry run", csrf=csrf, name="", recipient="", data="")


@router.post("/simulate", response_class=HTMLResponse)
async def simulate(request: Request, session: SessionDep, runtime: RuntimeDep) -> Response:
    form = await form_fields(request)
    csrf = await _signed_in_csrf(request, session, runtime)
    if isinstance(csrf, Response):
        return csrf
    if not hmac.compare_digest((form.get("csrf") or [""])[0].encode(), csrf.encode()):
        return _page(request, "missing", 403, csrf=csrf, message="The form expired; open it again.")
    name = (form.get("name") or [""])[0].strip()[:255]
    external_id = (form.get("recipient") or [""])[0].strip()[:255]
    raw = (form.get("data") or [""])[0]
    context: dict[str, Any] = {
        "title": "Dry run",
        "csrf": csrf,
        "name": name,
        "recipient": external_id,
        "data": raw,
    }
    try:
        data: Any = json.loads(raw) if raw.strip() else {}
    except ValueError as exc:
        return _page(
            request, "simulate", 422, error=f"The data is not valid JSON: {exc}", **context
        )
    if not isinstance(data, dict):
        return _page(request, "simulate", 422, error="The data must be a JSON object.", **context)
    try:
        recipient = await recipient_service.get(session, external_id)
    except ServiceError as exc:
        return _page(request, "simulate", 404, error=exc.detail, **context)
    now = datetime.now(UTC)
    event = Event(
        id=uuid4(),
        source="console-dry-run",
        name=name,
        recipient_id=recipient.id,
        data=data,
        occurred_at=now,
        received_at=now,
    )
    outcomes = await event_service.evaluate(session, runtime, event, recipient, dry_run=True)
    return _page(
        request,
        "simulate",
        ran=True,
        outcomes=_outcome_rows([outcome.as_dict() for outcome in outcomes]),
        **context,
    )
