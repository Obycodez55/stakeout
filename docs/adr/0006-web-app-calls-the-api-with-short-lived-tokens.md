# ADR-0006: The web app calls the API directly with short-lived tokens minted from its session

**Status:** accepted
**Date:** 2026-12-16

## Context

The web app signs people in with Auth.js, which keeps its own session in an encrypted cookie on the web app's origin. The API verifies its own HS256 JWTs (`aud = "stakeout-api"`), which the Telegram bot and the eval runner already mint ([RFC 0003](../rfcs/0003-m4-triggers-alerts.md) §1). The browser needs the API for ordinary requests and for a long-lived server-sent event stream per open stream page. The web app may be hosted apart from the API (Vercel or the same VPS; not decided).

## Decision

The web app's server mints API JWTs from the Auth.js session, signed with the shared `AUTH__JWT_SECRET` and lasting 10 minutes. Server Components use them for their own calls. The browser gets one from a same-origin route (`/api/token`), keeps it in memory, refreshes it before expiry, and calls the API directly: requests with a bearer header, live events through a fetch-based SSE client that sends the same header. The API allows the web origin through CORS. No token is put in a URL or in storage.

## Alternatives

- **A backend-for-frontend proxy.** The browser talks only to Next.js, which attaches the token server-side. There's no CORS and no token in the browser, but every request takes an extra hop, and the SSE stream has to be proxied through Next.js, which ties hosting to a long-running Node server (Vercel caps function duration).
- **A cookie shared across a parent domain.** The API reads a cookie the web app sets, so a native `EventSource` works without a header. It needs CSRF protection on every mutating route and ties development and production to one domain layout.
- **A token in the query string** for the event stream. Native `EventSource` would work, but tokens would land in access and proxy logs.
- **RS256 with a JWKS endpoint.** Needed only when something we don't run verifies our tokens.

## Consequences

- One auth mechanism, the bearer JWT, for the bot, the eval runner, the web app and (in M6) the extension.
- The API carries a CORS allow-list, and the browser holds a token for up to 10 minutes. Sign-out takes effect within that window.
- The SSE client is a small dependency instead of the browser's built-in `EventSource`, and we own its reconnect logic.
- The web app and API must share `AUTH__JWT_SECRET`.
- Revisit if a third party needs to verify our tokens (move to RS256), or if the web app and API end up on one origin and a cookie becomes simpler.
