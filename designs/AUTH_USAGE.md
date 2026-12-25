# Auth & Usage Tracking

> Google OAuth SSO via flyfun-common, chatbot gating, per-user rate limiting, and cost tracking.

## Intent

All map/airport/filter/rules features are **public**. Only the chatbot (LLM agent) requires authentication. This gates the expensive LLM calls behind login, enables per-user rate limiting, and feeds usage data into the shared flyfun cost ledger for cross-service visibility.

## Quick Reference

| File | Purpose |
|------|---------|
| `web/server/main.py` | Auth router mount, `/auth/me` override, shared DB init |
| `web/server/api/aviation_agent_chat.py` | `current_user_id` dependency on chat endpoints |
| `web/server/api/chat_usage.py` | Rate limiting, usage logging, cost recording |
| `web/server/db/models.py` | `ChatUsageRow` (app-specific table) |
| `ts/store/types.ts` | `AuthState`, `AuthUser`, `ChatUsageInfo` |
| `ts/store/store.ts` | `auth` state slice, `setAuth()` action |
| `ts/main.ts` | `checkAuth()`, `renderAuthButton()` |
| `ts/managers/chatbot-manager.ts` | Auth overlay, 401/429 handling |

**External dependency:** `flyfun-common` library (auth, db, costs modules).

---

## Architecture

```
flyfun-common (shared)                 flyfun-apps (this project)
─────────────────────                  ──────────────────────────
UserRow, ApiTokenRow, CostLedgerRow    ChatUsageRow
create_auth_router()                   /auth/me override (adds chat_usage)
current_user_id dependency             chat endpoints: Depends(current_user_id)
record_cost()                          LLMBudgetCallback → record_cost() (per LLM call)
init_shared_db(), ensure_dev_user()    Called in lifespan
```

### SSO Mechanism

Three things make cross-subdomain SSO work:
1. **Same cookie** (`flyfun_auth`) across all services
2. **Same JWT secret** — all apps decode each other's tokens
3. **Cookie domain** `.flyfun.aero` — browser sends cookie to all subdomains

A user logged in at `weather.flyfun.aero` is automatically authenticated at `maps.flyfun.aero`.

### Auth Priority (from flyfun-common)

1. Dev mode → `dev-user-001` (no validation)
2. `flyfun_auth` cookie → decode JWT
3. `Authorization: Bearer <token>` → JWT or API token (`ff_` prefix)
4. None → 401

---

## Backend

### Protected vs Public Endpoints

| Endpoint | Auth Required | Why |
|----------|--------------|-----|
| `/api/airports/*` | No | Public data |
| `/api/procedures/*` | No | Public data |
| `/api/filters/*` | No | Public data |
| `/api/rules/*` | No | Public data |
| `/api/ga/*` | No | Public data |
| `/api/notifications/*` | No | Public data |
| `/api/aviation-agent/chat` | **Yes** | LLM cost |
| `/api/aviation-agent/chat/stream` | **Yes** | LLM cost |
| `/api/aviation-agent/feedback` | **Yes** | User attribution |
| `/api/aviation-agent/quick-actions` | No | Static data |

### Chat limits and LLM spend cap (abuse protection)

The chat is public (anonymous trial), so every limit is server-side and global, sized against the
2026-12-08 scanner (throwaway accounts on a catch-all domain, paired concurrent "burst" requests,
oversized and injected inputs; see the digitalocean repo `designs/security/incident-2026-12-08-weather-scan.md`).
There is one chat endpoint, `POST /api/aviation-agent/chat/stream` (the non-streaming `/chat` was removed).

Per request, in order:
1. **Spend cap** (`shared/aviation_agent/budget.py`): `check_budget()` returns 503 when today's or this
   month's `flyfun-maps` spend in `cost_ledger` has reached `LLM_DAILY_BUDGET_USD` / `LLM_MONTHLY_BUDGET_USD`
   (always on with `ENVIRONMENT=production`: defaults $1/day, $10/month).
2. **Reservation** (`api/chat_usage.py: reserve_chat`): under a lock, checks and then records the chat
   *before* the agent runs, so concurrent requests can't all pass a count:
   20/day per signed-in user, 3/day per anonymous cookie (403 `trial_exhausted`), `CHAT_ANON_GLOBAL_DAILY_LIMIT`
   (20) for all anonymous chats, `CHAT_PER_IP_DAILY_LIMIT` (20, in memory) per trusted client IP, and
   `CHAT_GLOBAL_DAILY_LIMIT` (60) for everything. Client IP comes from `api/client_ip.py` (`X-Real-IP`,
   never the spoofable leftmost `X-Forwarded-For`).
3. **Concurrency**: at most `CHAT_MAX_CONCURRENT` (3) agent runs in flight; extra requests get an SSE error.
4. **Input bounds** (`adapters/fastapi_io.py`): user message ≤ 2,000 chars, ≤ 30 messages, only the newest
   history within 24,000 chars reaches the LLM, client `system` messages are dropped.
5. **Per call**: every LLM (built by `llm_factory`) carries `LLMBudgetCallback`, which re-checks the cap before
   the call (fails closed if the ledger can't be read) and writes the call's cost to `cost_ledger`
   right after it (`action=llm:<role>`, user = signed-in id, `anonymous`, or `unattributed` for calls outside a
   chat such as MCP rules tools). `max_tokens` in the agent config bounds each call's output. This layer also
   covers the MCP server, which shares the config and database.

The provider-side spend limit on the API key is the final backstop.

### Usage Logging

When the stream ends, `finalize_chat_usage()` fills the reserved `ChatUsageRow` (models, tokens, cost_usd)
from the SSE `done` event and logs one `Chat usage: ... cost_usd=...` line; the same usage dict goes into the
conversation log JSON. Only input/output/total tokens are sent to the browser.
Total chat LLM spend: `SELECT DATE(created_at), SUM(cost) FROM cost_ledger WHERE service='flyfun-maps' GROUP BY 1`.

### Security Headers

`security_config.py` controls CORS and CSP:
- CORS `allow_headers` restricted to `["Content-Type", "Authorization", "Accept"]` (not `["*"]`)
- CSP policy set via `Content-Security-Policy` header
- `/auth/logout` requires POST (matches flyfun-common router)

### Custom `/auth/me`

Registered **before** the common auth router to take priority. Returns app-specific `chat_usage`:

```json
{
  "id": "user-uuid",
  "email": "user@example.com",
  "name": "User Name",
  "approved": true,
  "chat_usage": { "used": 5, "limit": 20 }
}
```

---

## Frontend

### Auth State in Store

```typescript
interface AuthState {
  isAuthenticated: boolean;
  isLoading: boolean;       // true until /auth/me resolves
  user: AuthUser | null;
  chatUsage: ChatUsageInfo | null;  // { used, limit }
}
```

### Auth Check Flow

```
App init → fetch /auth/me (credentials: include)
    ↓ 200                    ↓ 401/error
setAuth(user, chatUsage)     setAuth(null)
    ↓                            ↓
renderAuthButton()           renderAuthButton()
chatbot: show UI             chatbot: show sign-in overlay
```

### Chatbot Auth Gating

`ChatbotManager` subscribes to auth state:
- **Not authenticated**: Shows lock icon + "Sign in to use the Aviation Assistant" + Google button. Input/send disabled.
- **Authenticated**: Normal chat UI (event listeners, quick actions, welcome message attached once).
- **401 from stream**: Resets auth state, shows sign-in overlay.
- **429 from stream**: Shows rate limit error message.

### Header Auth Button

`#auth-button-container` in the header renders:
- **Signed out**: "Sign in with Google" link
- **Signed in**: User name + logout button

---

## Database

### Shared Tables (from flyfun-common)

- `users` — one row per person across all flyfun apps
- `api_tokens` — programmatic access tokens
- `cost_ledger` — cross-service cost tracking

### App-Specific Table

```sql
chat_usage (
    id           INTEGER PRIMARY KEY,
    user_id      VARCHAR(64) FK → users.id,
    timestamp    DATETIME,
    model        VARCHAR(100),
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd     FLOAT,
    thread_id    VARCHAR(64),
    persona_id   VARCHAR(64)
)
```

Created automatically by `init_shared_db()` in dev mode (because `ChatUsageRow` is registered on flyfun-common's `Base.metadata`). In production, requires migration.

---

## Deployment

### Required Environment Variables

| Variable | Required | Purpose |
|----------|----------|---------|
| `JWT_SECRET` | Production | Must match across all flyfun services |
| `GOOGLE_CLIENT_ID` | Production | Google OAuth |
| `GOOGLE_CLIENT_SECRET` | Production | Google OAuth |
| `DATABASE_URL` | Production | Shared MySQL (same DB as flyfun-weather) |
| `ENVIRONMENT` | Yes | `production`, or `development` for a local setup without login. `docker compose` refuses to start without it |

### Dev Mode

- Auth auto-bypassed: `current_user_id` returns `dev-user-001`
- SQLite at `data/flyfun.db` (auto-created)
- No Google credentials needed

---

## Key Choices

- **SessionMiddleware required**: OAuth state must survive the Google redirect roundtrip.
- **`ChatUsageRow` on shared `Base`**: Uses `ForeignKey("users.id")` and is created by the same `create_all()`. Follows flyfun-weather pattern.
- **Rate limit before streaming**: The `check_chat_rate_limit()` runs in a separate DB session before the generator starts, so 429 is returned immediately.
- **Usage logged in `finally` block**: Ensures logging even if streaming is interrupted.
- **`authInitialized` flag in ChatbotManager**: Prevents duplicate event listener attachment when auth state changes multiple times.

## References

- flyfun-common auth design: `~/Developer/public/flyfun-common` → `get_design_doc("flyfun-common", "auth")`
- flyfun-common DB design: `get_design_doc("flyfun-common", "db")`
- flyfun-weather reference: `~/Developer/public/flyfun-weather/main/src/weatherbrief/api/app.py`
