# Decision explorer

"Why didn't she get it?" is the question every notification system is eventually asked.
Cue records every decision it makes, and the decision explorer at `/console` shows them
in a browser, in plain words, without writing a query.

![The overview: messages from the last 24 hours that did not go out, grouped by reason, and the latest ones with the reason for each.](../assets/console-overview.png)

## Turn it on

The console is part of the API server. It needs `api.secret_key`, which signs the
session, and an `admin` API key to sign in:

```bash
export CUE_API__SECRET_KEY=$(python -c 'import secrets; print(secrets.token_urlsafe(32))')
cuectl serve
cuectl keys create console          # an admin key; paste it on the sign-in page
```

Open `http://localhost:8000/console`. Set `api.console = false` to turn it off.

## What it shows

**Overview.** Messages created in the last 24 hours by status, the most common reasons
the ones that did not go out were held back, and the latest of them with the reason for
each, such as "The person unsubscribed from this category" or "The category's frequency
cap was reached: 3 per 1 day".

**A person.** Look someone up by their external id to see, on one page:

- their time zone, muted channels, unsubscribes and quiet hours;
- every address, and why a disabled one stopped working (a bounce, an unregistered
  device, soft bounces in a row);
- their latest messages with the decision for each, in UTC and in their own time zone;
- their latest events and how many rules each one matched;
- the consent ledger: every change to their preferences, and who made it.

![One person: addresses with the bounce that disabled one, each message with its decision, the events that caused them and the consent ledger.](../assets/console-person.png)

**A message.** The decision in words, the planned channels and the one used, when it
was due, sent, delivered and opened, where it came from (an event, a broadcast, a direct
send, an agent), who reviewed it, the screening verdict and the rendered content.

**An event.** Every rule that listens for it, whether it matched, and what became of the
message it created, so a rule whose condition did not match is as visible as a message
that was suppressed.

**Dry run.** Enter an event name, a person and event data to see which rules would fire
and what each would decide now. Nothing is sent or stored; it is the same evaluation as
`POST /v1/rules/evaluate`.

## Security

- Only active `admin` keys can sign in, and only keys not bound to an agent. The key is
  checked once; the session is a cookie (8 hours, `HttpOnly`, `SameSite=Strict`, and
  `Secure` behind HTTPS) signed with `api.secret_key` that names the key. Revoking the
  key, or taking `admin` away from it, ends every session made with it.
- Sign-in attempts share the rate limit of the hosted preference pages.
- Every page is read-only. The only forms (sign-out and the dry run) carry a CSRF token.
- Pages are rendered on the server without JavaScript, never cached, indexed or framed,
  and send no referrer.
- The console shows what an admin key can already read through the API: message content,
  event data and addresses. Expose `/console` only where your operators are, as you would
  `/docs`; the Helm chart's ingress does not route it unless you add it to
  `ingress.paths`.
