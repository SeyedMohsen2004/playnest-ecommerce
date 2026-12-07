# Authentication and Browser Sessions

PlayNest uses phone-number registration with SMS OTP verification and short-lived JWT access
tokens. The browser never receives a refresh token in JSON: refresh sessions
live only in an HttpOnly cookie, while access tokens exist only in JavaScript
runtime memory.

## Security invariants

- Registration validates the profile and password, creates or reuses an inactive
  pending account, and sends a hashed OTP. It never issues tokens before
  verification and never updates an existing verified account.
- Registration verification and login issue the same hardened browser session:
  `{access, user}` in JSON and a tracked refresh token only in an HttpOnly cookie.
- OTP plaintext exists only transiently while calling the delivery adapter. The
  database stores a Django password hash; responses, admin, and logs omit both
  codes and hashes.
- Expired, superseded, failed, uncertain, locked, or used OTPs are ineligible.
  Failed attempts commit before the API returns its generic validation error.
- User-row locks serialize issuance, resend, and verification for one phone.
  An OTP can activate its account once, and resend racing verification has one
  database-ordered outcome. A newer successfully delivered OTP supersedes an
  older candidate, while a newer pending, failed, or uncertain delivery does
  not displace an older eligible OTP.
- Resend cooldown, send-window limits, and bounded login blocking are stored in
  PostgreSQL rather than process-local cache.
- Only active, phone-verified users can receive access or refresh-derived
  access tokens. The legacy direct token endpoint returns HTTP 410.
- Passwords, OTPs, JWTs, provider keys, and complete authentication payloads
  must not be logged. The sole exception is the explicit `local-mock` adapter,
  which logs only the OTP code in local development; it is forbidden in
  Staging and Production.

## Storefront registration and password recovery

`POST /api/v1/accounts/register/` validates the profile and Django password
rules, stores only a password hash in the pending OTP snapshot, and returns
HTTP 202 without tokens. `POST /api/v1/accounts/register/verify/` activates the
account only after the latest delivered OTP is consumed, then returns
`{access, user}` and sets the tracked refresh token only as an HttpOnly cookie.
`POST /api/v1/accounts/register/resend/` applies the same database-backed
cooldown and rolling send limits. A duplicate verified phone number is rejected
without changing the existing account.

`POST /api/v1/accounts/password-reset/` always returns the same HTTP 202 response
for valid phone input. Only active, phone-verified users receive a reset OTP.
`POST /api/v1/accounts/password-reset/confirm/` validates and atomically applies
the new password, consumes the OTP once, and blacklists existing refresh
sessions; it never creates a session automatically. Public OTP issuance uses a
PostgreSQL-backed IP throttle that derives identity only from `REMOTE_ADDR`.
`X-Forwarded-For` is ignored, so spoofing it cannot bypass the throttle. Behind
the current Next.js/Docker (and production Nginx) topology, `REMOTE_ADDR` may
be the proxy or container peer shared by many users; this can cause shared-bucket
throttling but preserves spoofing protection. This repository does not contain
the Nginx configuration, so header sanitization is not assumed. Do not enable
forwarded-IP trust until an operator has verified that Nginx overwrites client
headers and a narrow, explicit trusted-proxy allowlist has been implemented and
reviewed. No production per-client IP fidelity is assumed here.

## Provider configuration

The existing registration verification/resend endpoints remain available. The
OTP service stores only a code hash and calls the SMS adapter outside the
database transaction. A successfully delivered candidate supersedes the prior
eligible OTP under the pending user's row lock.

Provider failure or an uncertain provider response leaves the new OTP unusable.
Registration and resend requests return HTTP 503; password-recovery requests
keep the generic HTTP 202 response to avoid account enumeration. Kavenegar
requests use a bounded `SMS_PROVIDER_TIMEOUT_SECONDS` timeout (a numeric, finite
value greater than zero; default 5 seconds). Invalid timeout values fail
startup. Timeouts, transport errors, HTTP status failures, non-200 API statuses,
invalid JSON, and malformed envelopes are normalized to delivery failures and
never leave a verifiable OTP. A provider `return.status` of 200 is the delivery
confirmation; `entries` is passed through but is not required. The console
adapter never prints or delivers the code and therefore always produces an
unusable candidate; registration and resend return HTTP 503, while password
recovery keeps the generic HTTP 202 response. The console adapter is a
failure-path adapter; it is not interchangeable with a working mock provider.
Production-like configuration rejects both `SMS_PROVIDER=console` and
`SMS_CONSOLE_ALLOWED=True` at startup and must use an approved delivery provider.

The `local-mock` adapter is a strictly local-development aid. It requires both
`DJANGO_DEBUG=True` and `SMS_MOCK_ALLOWED=True` and raises
`ImproperlyConfigured` if either guard is absent. It writes only the six-digit
code to the API container log (`accounts.services`), makes no network request,
does not read Kavenegar credentials, and never sends a real SMS. It deliberately
does not log the phone number. Enable it locally with `SMS_PROVIDER=local-mock`
and `SMS_MOCK_ALLOWED=True` in `.env`, then inspect codes with
`docker compose logs -f api`. Treat those logs as sensitive local-only data.
OTP values are never returned in HTTP responses, serializers, public endpoints,
or frontend code. Never enable `local-mock` in Staging or Production;
production-like settings reject both `SMS_PROVIDER=local-mock` and
`SMS_MOCK_ALLOWED=True` at startup, and Production Compose pins the flag to
`False`.

`POST /api/v1/accounts/register/resend/` requires the phone number only. Both
cooldown and rolling send limits include persisted issuance attempts, so
multiple workers share the same policy. Failed-delivery attempts consume rate
capacity but do not become verifiable.

## Compatibility verification and login controls

Verification locks the pending user and latest eligible OTP. A wrong code
increments `failed_attempts` and commits that update before the view returns an
error. The configured maximum permanently locks that OTP; a resend is required.

Login uses a keyed hash of the phone number as the database throttle identifier.
Failures share a bounded window and temporary block. Successful authentication
removes that identifier's throttle row. Old inactive rows contain no phone
number and may be deleted periodically after the configured failure window and
block duration have elapsed.

## Cookie refresh, logout, and CSRF

Successful OTP verification and login return
`{access, user}` and set one non-rotating refresh token cookie. Non-rotation
avoids stale cross-tab responses overwriting newer cookies. JWTs are signed with
`JWT_SIGNING_KEY` when that private value is supplied, otherwise with
`DJANGO_SECRET_KEY`; `SIMPLE_JWT.SIGNING_KEY` is set explicitly. Logout
blacklists that refresh token through SimpleJWT and clears the cookie; access
tokens remain valid only for their short configured lifetime. In production the
effective signing key (dedicated value or `DJANGO_SECRET_KEY` fallback) must be
high entropy, at least 32 UTF-8 bytes, and not a placeholder; the application
never generates a random key at startup. Changing that key invalidates every
previously issued access and refresh JWT immediately. Rotation therefore must be
intentional: deploy the new key, expect users to re-authenticate, and coordinate
any overlap out of band because multi-key verification is not implemented.

The cookie is HttpOnly, uses an explicit Path and a same-site `Lax` or `Strict`
policy, has a refresh-lifetime Max-Age, and is Secure whenever
`DJANGO_DEBUG=False`. The CSRF cookie uses the same SameSite policy and is also
required to be Secure outside debug mode. No Domain is widened. Local
configuration uses `localhost` consistently for both frontend and API. The
frontend stores access only in module memory, restores a page reload through
cookie refresh, uses one in-tab refresh promise, and retries a failed
authenticated API request at most once.

A session generation guard rejects stale refresh responses and prevents an
older hydration request from overwriting a newer login or logout. Logout
invalidates local state before the network request, and refresh failure notifies
the React authentication provider immediately. Initial hydration,
invalidation, and logout remove the historical `playnest_access_token` and `playnest_refresh_token` keys
from both browser storage areas without reading their values.

DRF APIViews are CSRF-exempt by default, so registration, verification, resend,
login, refresh, and logout explicitly apply Django `csrf_protect`. The frontend
first calls `GET /api/v1/accounts/csrf/`, then sends the returned token in
`X-CSRFToken` while the matching CSRF cookie and refresh cookie travel with
`credentials: include`. Bearer-authenticated commerce requests remain
independent of CSRF. Credentialed CORS is enabled only for the existing explicit
`CORS_ALLOWED_ORIGINS`; wildcard origins are not used.

Password reset blacklists all outstanding refresh sessions for the user. Access
tokens are stateless and remain valid until their configured short expiry; this
flow does not claim immediate access-token revocation.

## Operational compatibility

The migration preserves users, passwords, and all commerce data. Historical
plaintext OTP rows are converted to unusable failed records and invalidated.
Enabling the cookie session model will require existing browser users to log in
again because earlier browser-visible refresh tokens are deliberately not
accepted from JSON or migrated into cookies.
