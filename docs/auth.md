# Authentication

The `http.auth` package ships credential types, authentication
policies, and a pluggable token cache.

## Credentials

| Class                    | Use                                                                |
|--------------------------|--------------------------------------------------------------------|
| `KeyCredential`          | Simple API key. `update(key)` rotates without rebuilding the client. |
| `NamedKeyCredential`     | Name + key pair (HMAC-SAS style).                                  |
| `BasicAuthCredential`    | Username + password, base64-encoded once at construction.          |
| `TokenCredential`        | Sync Protocol for OAuth-style providers (`get_token_info`).        |
| `AsyncTokenCredential`   | Async Protocol for OAuth-style providers.                          |

All concrete credentials redact secrets in their `__repr__` and reject
empty inputs at construction, so a blank secret fails fast rather than at
first use.

## Policies

| Policy                       | Purpose                                                   |
|------------------------------|-----------------------------------------------------------|
| `KeyCredentialPolicy`        | Stamp a `KeyCredential` into a configurable header.       |
| `BasicAuthPolicy`            | Stamp `Authorization: Basic <…>`.                         |
| `BearerTokenPolicy`          | Acquire + cache + apply OAuth bearer tokens (sync).       |
| `AsyncBearerTokenPolicy`     | Async twin.                                               |

Every credentialed policy enforces HTTPS on its stamping path by default:
the credential is never fetched, read, or written onto a plaintext-HTTP
request. Opt out per call with `ctx.options["enforce_https"] = False`. The
guard runs only while the request stays on its original origin — a redirect
to a foreign origin drops the credential entirely instead.

`BearerTokenPolicy`:

- Enforces HTTPS by default (opt out per call with
  `ctx.options["enforce_https"] = False`).
- Caches the most recent `AccessTokenInfo` in a `TokenCache` (default:
  `InMemoryTokenCache`), keyed by `(scopes, audience)`.
- Calls that pass per-call token options (`tenant_id`, `claims`, or
  `auth_flows` in `ctx.options`) bypass the shared `(scopes, audience)` cache
  and single-flight coordinator: each such call acquires and validates a token
  directly from the credential without reading from or writing to `TokenCache`,
  and a 401 on an option-scoped call leaves any cached default token untouched.
  Callers that want per-tenant token caching should give each tenant its own
  policy and `TokenCache`.
- Calls `AccessTokenInfo.needs_refresh()` before each request; refreshes
  proactively when `refresh_on` has passed or `expires_on - leeway`
  (default 300 s) has been reached.
- On a 401 response, invalidates the cached token — but only when the call
  used the shared cache and that token still matches the `Authorization`
  header this request carried, so neither an option-scoped call nor a stale
  rejection can discard an unrelated or concurrently replaced token. A 401
  without a `WWW-Authenticate` header is then surfaced unchanged. When the
  header is present, `on_challenge(request, response)` is consulted; override
  it in a subclass to handle CAE / claims-challenge flows. If it authorizes a
  retry, the request is re-issued at most once with a refreshed token — but a
  single-use (non-replayable) body is surfaced un-replayed rather than
  corrupting a half-consumed stream. The replayed response is returned
  regardless of its status; there is no challenge loop. Both the sync and
  async policies enforce this identically.

## Token cache

Implementations satisfy the `TokenCache` Protocol:

```python
class TokenCache(Protocol):
    def get(self, scopes, audience=None) -> AccessTokenInfo | None: ...
    def set(self, scopes, token, audience=None) -> None: ...
    def clear(self) -> None: ...
```

`InMemoryTokenCache` is a thread-safe dict-backed implementation,
keyed by the sorted scope list plus optional audience. Pass an instance
to `BearerTokenPolicy(cache=…)` to share tokens across multiple
credentials or policies. Because the cache key does not include per-call
`tenant_id`, `claims`, or `auth_flows`, option-scoped calls always bypass
`TokenCache`; give each tenant its own policy (and cache) if you want
per-tenant caching.
