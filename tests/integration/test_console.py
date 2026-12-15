"""The decision explorer at /console: sign-in, explanations and the dry run."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator

import httpx
import pytest

from cue_notify.api.app import create_app
from cue_notify.runtime import Runtime
from cue_notify.settings import ApiSettings, Settings
from tests.helpers import create_recipient, create_rule, create_template, drain


def _browser(runtime: Runtime) -> httpx.AsyncClient:
    app = create_app(runtime=runtime)
    app.state.runtime = runtime
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://cue.test")


@pytest.fixture
async def browser(runtime: Runtime) -> AsyncIterator[httpx.AsyncClient]:
    async with _browser(runtime) as http:
        yield http


async def _sign_in(browser: httpx.AsyncClient, key: str) -> httpx.Response:
    return await browser.post("/console/login", data={"key": key})


def _csrf(page: httpx.Response) -> str:
    found = re.search(r'name="csrf" value="([0-9a-f]+)"', page.text)
    assert found, page.text
    return found.group(1)


async def _story(client: httpx.AsyncClient, runtime: Runtime) -> dict[str, str]:
    """One person who unsubscribed from marketing, and a rule that tried to reach them."""
    await create_template(client)
    await create_recipient(client, "ann")
    await client.put(
        "/v1/recipients/ann/preferences", json={"unsubscribed_categories": ["marketing"]}
    )
    await create_rule(client, category="marketing", channels=["push"])
    event = await client.post(
        "/v1/events", json={"name": "order.shipped", "recipient": "ann", "data": {"order_id": "7"}}
    )
    await drain(runtime)
    [message] = (await client.get("/v1/messages", params={"recipient": "ann"})).json()["items"]
    return {"event": event.json()["id"], "message": message["id"]}


async def test_signing_in_needs_an_active_admin_key(
    client: httpx.AsyncClient, browser: httpx.AsyncClient, admin_key: str
) -> None:
    page = await browser.get("/console")
    assert page.status_code == 303
    assert page.headers["location"] == "/console/login"
    assert (await _sign_in(browser, "ck_nope_nope")).status_code == 401
    reader = await client.post("/v1/api-keys", json={"name": "ro", "scopes": ["messages:read"]})
    assert (await _sign_in(browser, reader.json()["key"])).status_code == 401

    signed_in = await _sign_in(browser, admin_key)
    assert signed_in.status_code == 303
    cookie = signed_in.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/console" in cookie
    overview = await browser.get("/console")
    assert overview.status_code == 200
    assert "What did not go out" in overview.text
    assert overview.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in overview.headers["content-security-policy"]


async def test_it_explains_why_a_message_did_not_go_out(
    client: httpx.AsyncClient, browser: httpx.AsyncClient, runtime: Runtime, admin_key: str
) -> None:
    ids = await _story(client, runtime)
    await _sign_in(browser, admin_key)

    overview = (await browser.get("/console")).text
    assert "The person unsubscribed from this category." in overview
    assert f"/console/messages/{ids['message']}" in overview

    person = (await browser.get("/console/recipients/ann")).text
    assert "marketing" in person  # unsubscribed categories
    assert "token-1" in person  # addresses
    assert "1 of 1 rules matched" in person
    assert "self_service" in person or "api" in person  # consent ledger entry

    message = (await browser.get(f"/console/messages/{ids['message']}")).text
    assert "suppressed" in message
    assert "The person unsubscribed from this category." in message

    event = (await browser.get(f"/console/events/{ids['event']}")).text
    assert "notify-shipped" in event
    assert f"/console/messages/{ids['message']}" in event

    found = await browser.get("/console/recipients", params={"id": " ann "})
    assert found.status_code == 200
    assert "<h1>ann</h1>" in found.text
    missing = await browser.get("/console/recipients/nobody")
    assert missing.status_code == 404


async def test_the_dry_run_needs_its_form_token_and_changes_nothing(
    client: httpx.AsyncClient, browser: httpx.AsyncClient, runtime: Runtime, admin_key: str
) -> None:
    await create_template(client)
    await create_recipient(client, "bo")
    await create_rule(client, condition={"==": [{"var": "event.data.vip"}, True]})
    await _sign_in(browser, admin_key)
    form = {"name": "order.shipped", "recipient": "bo", "data": '{"vip": false}'}

    forged = await browser.post("/console/simulate", data=form)
    assert forged.status_code == 403
    csrf = _csrf(await browser.get("/console/simulate"))
    ran = await browser.post("/console/simulate", data={**form, "csrf": csrf})
    assert ran.status_code == 200
    assert "The rule&#39;s condition did not match" in ran.text
    bad = await browser.post("/console/simulate", data={**form, "data": "[", "csrf": csrf})
    assert bad.status_code == 422
    assert (await client.get("/v1/messages")).json()["items"] == []


async def test_revoking_the_key_ends_the_session(
    client: httpx.AsyncClient, browser: httpx.AsyncClient
) -> None:
    key = (await client.post("/v1/api-keys", json={"name": "ops", "scopes": ["admin"]})).json()
    await _sign_in(browser, key["key"])
    assert (await browser.get("/console")).status_code == 200
    assert (await client.post(f"/v1/api-keys/{key['id']}/revoke")).status_code == 200
    assert (await browser.get("/console")).status_code == 303


async def test_signing_out_needs_the_form_token(browser: httpx.AsyncClient, admin_key: str) -> None:
    await _sign_in(browser, admin_key)
    csrf = _csrf(await browser.get("/console"))
    await browser.post("/console/logout", data={"csrf": "nope"})
    assert (await browser.get("/console")).status_code == 200  # still signed in
    await browser.post("/console/logout", data={"csrf": csrf})
    assert (await browser.get("/console")).status_code == 303


async def test_untrusted_values_are_escaped(
    client: httpx.AsyncClient, browser: httpx.AsyncClient, admin_key: str
) -> None:
    await create_recipient(client, "<img src=x onerror=alert(1)>")
    await _sign_in(browser, admin_key)
    page = await browser.get("/console/recipients/%3Cimg%20src%3Dx%20onerror%3Dalert(1)%3E")
    assert page.status_code == 200
    assert "<img src=x" not in page.text
    assert "&lt;img src=x onerror=alert(1)&gt;" in page.text


async def test_without_a_secret_key_the_console_is_off(
    settings: Settings, runtime: Runtime, admin_key: str
) -> None:
    keyless = settings.model_copy(update={"api": ApiSettings()})
    rt = Runtime.create(keyless, channels=dict(runtime.channels.items()))
    try:
        async with _browser(rt) as browser:
            page = await browser.get("/console")
            assert page.status_code == 404
            assert "api.secret_key" in page.text
            assert (await _sign_in(browser, admin_key)).status_code == 404
    finally:
        await rt.aclose()
