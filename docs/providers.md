# Providers

| Provider | Source | Notes |
| --- | --- | --- |
| `anthropic` | Anthropic OAuth usage API | One bounded read maps session/weekly windows, model-scoped weekly limits such as **Fable week**, and extra usage. Additional Claude logins can be shown side by side — see [Claude accounts](claude-accounts.md) |
| `openai-codex` | local OAuth | Also parses `additional_rate_limits` to surface **per-model Spark limits** (`5.3 Codex Spark · 5h`, `· Weekly`) that stay hidden elsewhere |
| `copilot` | local OAuth | Plan badge + windows |
| `nous` | Nous Portal `/api/oauth/account` | Works on free accounts. Credit balance (absolute USD) plus the plan's own usage-window allowances (`usage_window.gauges`: Today / This week / This month, `top_tier` as Large models) with provider-reported resets; a paused renewal or auto top-up state is shown in details. Without a usage window the card keeps its balance + free-quota rows |
| `gemini` | local CLI / OAuth | Detects the tier via `loadCodeAssist` |
| `google-ai-ultra` | Hermes `google` plugin (`GoogleAccountStore`) | Pooled monthly allowance and per-model share from `generativelanguage.googleapis.com/v1alpha:getUsagePerUserQuota` (bearer only, no DPoP, no redirects) |
| `antigravity` | Reads `gemini:antigravity` from Windows Credential Manager; the `gemini` / `antigravity` item from macOS Keychain; or `~/.gemini/antigravity-cli/antigravity-oauth-token` on Linux | **Opt-in, disabled by default.** Google AI Pro pools — Gemini and Claude/GPT each with a 5-hour and a weekly window; plan from `loadCodeAssist` (`paidTier` wins over `currentTier`). When enabled, refreshes with Antigravity's installed-app OAuth client identity and impersonates its `User-Agent: antigravity/2.8.0 windows/amd64`. Credential stores are read-only. |
| `kimi` | Hermes `kimi-coding` auth (dotenv/pool) or `~/kimi_session.json` | Session (5h), Monthly, and rate windows from `api.kimi.com/coding/v1/usages` |
| `openrouter` | Hermes native API key + saved credential pool | FREE daily request counts, progress and reset; see below |
| `deepseek` | Native DeepSeek API key | Account balances in USD/CNY and API-call availability, no fabricated percentage |
| `opencode-go` | API key | See the OpenCode note below |
| `zai` | Z.ai API key | GLM Coding Plan Session, Weekly and web-tools windows |
| `commandcode` | Command Code CLI `~/.commandcode/auth.json`, then Hermes `commandcode` API-key auth | 5h, Weekly, and a known-plan Cycle window |
| `cursor` | `cursor-agent` login (macOS keychain or `auth.json`) | Read-only credential use; Included and API billing-cycle percents; personal on-demand cap as a window, personal/team pools as details. If the session expires, run `cursor-agent login`; the plugin never exchanges refresh tokens or writes to Cursor's credential store. |
| `minimax` | Subscription Key **or** OAuth (`minimax-oauth`) | Token Plan 5h + Weekly windows per model; pay-as-you-go keys show `no-subscription`. Subscription Keys from both MiniMax platforms work: the CN hosts (`minimaxi.com`) are tried after the international ones when a host rejects the key as "invalid api key". The `video` model bucket is **opt-in** (default off — low tiers don't include video, so the entry reports a meaningless 100%). Enable with `hermes config set plugins.entries.quota.settings.minimaxVideoEnabled true` or `HERMES_QUOTA_MINIMAX_VIDEO_ENABLED=1`. |
| `ollama` | `OLLAMA_API_KEY` (`sk-…`, from ollama.com/settings) | Ollama Cloud, from `GET /api/balance` (included allowance + balance, the reset period, purchased credit) and `GET /api/usage?range=30d` (spend, requests, tokens); `POST /api/me` supplies the plan label. The **Included credits** bar is the share drawn from the plan allowance, and the reset is the provider's own `period.until`. **Account balance** is the purchased wallet, which is separate money. See below. |
| `grok` | Saved Hermes `xai-oauth` accounts | Independent billing windows per account. The existing browser fallback is opt-in and is not used after an OAuth billing failure. |

Each fetcher is **fail-open**: a broken provider shows `unavailable (<reason>)`
and never blocks the rest.

### Burn-rate forecasts

Quota and Agent Monitor use the same readings from `$HERMES_HOME/quota_history.jsonl`.
Refreshes retain up to 30 days or 20,000 readings; cached reads make no provider
requests and do not write history. The file stores window readings and account
IDs, not tokens or account display names. `→ N% (pace)` estimates the percentage **left
at the actual reset** if the observed pace continues. Pace is the change in used
percentage points divided by the elapsed time between the two endpoints:

- Short windows (such as Today or 5h): use observations in the last three
  hours, or since the window started if it is newer. Display pace per hour.
- Long windows (such as weekly or monthly): use the full retained segment in
  the current reset epoch. Display the pace per day. When the label and provider
  metadata do not specify a duration, an epoch with a reading more than 48 hours
  before reset still counts as long near reset.

The selected endpoints must be at least 30 minutes apart. The latest reading
must match the current cache observation and be at most 30 minutes old. History
is separate for each provider, stable account and canonical window. Live counters
such as `· 49 / 50 left` stay visible but do not change the window's identity.
Each reading's reset must be within two minutes of the current reset. A drop of
more than two percentage points starts a new segment; smaller dips stay in the
segment, and pace never goes below zero. Missing resets, ambiguous accounts,
stale observations and insufficient history leave the plain gauge visible without
a projection. Legacy Codex readings without account IDs
cannot seed forecasts for current accounts.

Green means more than 10% remains; yellow means some quota remains but no more
than 10% (a fraction below 1% displays as `<1%`); red means the quota reaches
zero by reset. Hover to see the measured interval, safe pace, last observation,
and approximate time to exhaustion when applicable. This is a straight-line
estimate, not a provider guarantee.

### Ollama

Ollama Cloud quota is read from three endpoints, all documented since
[ollama/ollama#18829](https://github.com/ollama/ollama/pull/18829) merged:

- `GET /api/balance` — the plan allowance (`included.allowance_usd`), what is
  left of it (`included.balance_usd`), the reset (`included.period.until`) and
  purchased credit (`purchased.balance_usd`).
- `GET /api/usage?range=30d` — spend, request count and token counts across a
  `24h` / `7d` / `30d` window (`totals` plus daily or hourly `buckets`).
- `POST /api/me` — the plan label. `GET` is a 405, so this stays a POST.

Set `OLLAMA_API_KEY` to the `sk-…` key from
[ollama.com/settings](https://ollama.com/settings).

**Two pools, and they are separate money.** `ollama.com/settings` shows
"Free usage credits" as a percentage of a small monthly allowance, and "Usage
credits / Current balance" for purchased credit underneath it. `/api/balance`
reports both, so the card does too:

- **Included credits** — the window, the percentage
  (`(allowance − balance) / allowance`) and the reset, all from one response.
  Both sides of the division are real dollars, so the percent is arithmetic
  rather than inference.
- **Account balance** — the purchased wallet, which is the figure the dashboard
  calls "Current balance". It does not refill at the reset.

**Total spend is neither of those.** `totals.usage_usd` covers both pools, so
it is not the percentage's base — on the account this was captured from it read
`$0.06348` against `$0.06107` drawn from the allowance, the difference being the
two paid-model requests billed to purchased credit. The card labels the line
"Total spend" for that reason; the two figures are expected to differ, and
**Total spend is not the percentage's denominator.**

**Money is rounded to cents for display.** The endpoint's own precision
(`balance_usd: 2.43893`) is per-token rounding, not resolution; a nonzero
sub-cent balance keeps extra digits so it cannot read as `$0.00`.

**Legacy pre-credits plans** return `included.session` / `included.weekly` with
Ollama's own `remaining_percent` and `resets_at` instead of dollar fields. Valid
0–100 remaining percentages are converted to used percentages. Invalid
percentages and resets are omitted independently; a window with neither is
not data. A missing profile plan remains unknown, never inferred from the pool.

Both endpoints allow 10 requests per minute per user, shared across API keys and
devices, and answer a breach with `429` and a `Retry-After` header — reported as
`http-429`. The card makes three calls per refresh, well inside that.

Related upstream discussions:

- [ollama/ollama#12532 — Cloud usage stats](https://github.com/ollama/ollama/issues/12532)
- [ollama/ollama#18653 — Cloud API: expose credit balance & true spend](https://github.com/ollama/ollama/issues/18653)



### Antigravity

Antigravity quota collection is disabled unless you opt in:

```sh
hermes config set plugins.entries.quota.settings.antigravityEnabled true
```

Alternatively, set `HERMES_QUOTA_ANTIGRAVITY_ENABLED=1`. If enabled, the plugin
reads Antigravity's token from Windows Credential Manager (`gemini:antigravity`),
macOS Keychain (service `gemini`, account `antigravity`; `agy`'s `go-keyring-base64:`
wrapper is unwrapped before parse), or Linux's
`~/.gemini/antigravity-cli/antigravity-oauth-token` file. It refreshes the token
with Antigravity's installed-app OAuth client identity, then calls Google's
quota service using the spoofed `User-Agent: antigravity/2.8.0 windows/amd64`.
Credential stores are read-only; refreshed tokens stay in memory.

### DeepSeek

Reads the documented [`GET /user/balance`](https://api-docs.deepseek.com/api/get-user-balance)
endpoint at `https://api.deepseek.com`. Credentials come from Hermes' native
`resolve_api_key_provider_credentials("deepseek")` helper, including its dotenv
and `key_env` precedence. Configure `DEEPSEEK_API_KEY` through Hermes as usual.
The plugin does not enumerate, rotate, or write credential pools.

This is the direct DeepSeek account balance, not usage of DeepSeek models through
OpenRouter. Each returned USD/CNY balance stays separate, with total, granted and
topped-up amounts preserved as decimal strings in the cache. No account balances
are added together, no per-key spending limit is inferred, and no plan or quota
percentage is invented. Zero balances and `is_available: false` are valid data.

The pane shows a balance headline and API-call availability in both clean and
dense modes. Dense mode and `/quota deepseek` also show the detailed breakdown.
The status-bar chip displays money instead of an empty percentage; worst-only
mode uses balance chips only when no percentage windows are available.
Missing credentials and failed requests remain explicit unavailable states.
Requests have a timeout, bounded response size, and no redirects; error details
and credentials are never written into the display cache.
### OpenRouter

Reads only `GET https://openrouter.ai/api/v1/key` with native Hermes credentials
and its saved pool. Resolution is read-only, pinned to the canonical endpoint;
secrets are deduplicated privately, never selected, rotated or persisted.
No `/credits`, management endpoints or inference requests are made.

The card shows **FREE · remaining / limit left**, remaining progress
and the next UTC-midnight reset in clean and dense modes. The status-bar chip
shows remaining percent; its tooltip includes counts and reset. The CLI uses the
same window. Successful records contain no explanatory detail lines, spending,
wallet, key source or static policy. Only essential failure lines remain.

Counts require complete, consistent non-negative JSON integers in
`data.free_model_daily_requests.{used,limit,remaining}`. Missing/corrupt counters
remain unavailable; no tier, USD field or policy table supplies a replacement.
A zero ceiling preserves exact counts and reset without inventing a percentage.
Multiple credentials appear as FREE 1, FREE 2, etc., never summed: the endpoint
does not establish account identity. Reads share a bounded 10-second deadline.
Keys, account identifiers, hashes and raw responses never enter display data.

The reset boundary follows the documented UTC-day policy, not an upstream
`reset_at` field. The API does not provide a live per-minute counter here.
Documentation: https://openrouter.ai/docs/api/reference/limits and
https://openrouter.ai/docs/api/api-reference/api-keys/get-current-key

### CommandCode

CommandCode prefers the API key from `~/.commandcode/auth.json`. When that
file has no usable key, it uses Hermes' `commandcode` API-key resolver (including
Hermes dotenv and credential-pool sources). It follows the billing calls used
by the official Command Code CLI 1.53.0. It first requests
`/alpha/whoami?limits=1`, then scopes billing and usage calls with the returned
organization ID; `currentPeriodStart` is passed as the usage-summary `since`
value when the subscription response provides it. These alpha routes are not a
public API, so the fetcher fails open on unknown response shapes and shows only
known plan labels/denominators. It accepts both observed locations for
`windowLimits` (`credits.windowLimits` and the older top-level form), shows
rolling **5h** and **Weekly** windows, and shows a **Cycle** percentage only for
a known plan. Unknown plans retain a balance-only detail instead of an invented
label or percentage. The provider's request group has its own 10-second
wall-clock deadline, below the cache sweep budget.

### OpenAI Codex saved accounts

The cache keeps saved accounts nested under `providers["openai-codex"].accounts`; the pane and CLI render each separately, and the status bar selects one representative account rather than summing percentages. This is display-only and does not change inference routing. Polling is read-only: it does not refresh tokens, rotate credentials, modify auth files or redeem resets. Expired tokens require normal Hermes sign-in. Unknown or stale account data is not treated as exhaustion. See the Codex sections in the upstream history for provider-specific handling; labels are local display text, so choose screenshot-safe names.

Account names: a saved alias is shown as-is. A generic login-method label such as `device_code` is replaced by the account email stored in the token's OpenAI profile claim. That email is decoded locally from the token already in your `auth.json`; it is not sent anywhere else, but it will appear on screen, so use an alias if you capture screenshots. A row with no label at all shows as `Account N`.

Plan names follow OpenAI's public tiers: the API value `prolite` is shown as **Pro 100** and `pro` as **Pro 200**. A **Pro 500** tier is not mapped yet because its raw API value has not been confirmed; unknown values are shown title-cased.

### OpenCode (Go)

Reads `GET https://opencode.ai/zen/go/v1/usage`. The key is resolved from
`OPENCODE_API_KEY`, then `OPENCODE_GO_API_KEY` (the name Hermes' own `opencode-go`
chat provider uses in `~/.hermes/.env`), then OpenCode's CLI auth file
`~/.local/share/opencode/auth.json`. That endpoint intermittently answers
`503 Go usage is unavailable` for a large share of calls regardless of credential
or User-Agent, so the fetcher retries before reporting the provider unavailable.

With one key, the windows are labelled plainly (`5-hour`, `Weekly`, `Monthly`). With several keys, each window carries its slot as `key N` so the rows stay distinguishable; environment variables are not treated as account identities.


### Grok (Hermes xai-oauth; browser fallback is opt-in)

Grok first uses the existing Hermes `xai-oauth` grant through the core's
profile/root/credential-pool resolver. It reads subscription billing with
`GET https://cli-chat-proxy.grok.com/v1/billing?format=credits`, independently
of the browser-cookie switch. The cache/UI key remains `grok` (not `groq`).
No inference request, OAuth refresh, token copy or model change is performed.
A 401 reports `auth-failed`; normal Hermes authentication owns token refresh.
An OAuth billing failure does not fall through to a different browser account.
The server's weekly/monthly window and reset are retained; absent percentages
remain unknown, never an invented zero or a percentage of prepaid balance.

Only when no Hermes OAuth grant is available does the legacy browser path
apply. Browser-cookie access is **disabled by default**:

```bash
hermes config set plugins.entries.quota.settings.grokEnabled true
hermes quota refresh
```

When no OAuth grant is available and browser opt-in is off, Grok reports
`opt-in-disabled`: no cookies are read, no files written.
The inherited opt-in collector tries these sources in order:

1. Hermes `xai-oauth` Bearer token
2. `~/grok_session.json` if you created one yourself
3. Firefox `grok.com` cookies
4. Chromium / Google Chrome / Brave `grok.com` cookies

Browser notes:

- Sign into <https://grok.com> in the browser at least once when using the
  cookie fallback.
- Windows reads Chromium's DPAPI-protected Local State AES key and decrypts
  `v10`/`v11` cookies with AES-256-GCM. App-Bound `v20` cookies are reported as
  unsupported (`chrome-app-bound`), never bypassed.
- macOS reads the `Chrome Safe Storage` Keychain item (prompted on first
  refresh) and derives the AES key with 1003 PBKDF2 rounds.
- Linux reads the login keyring with
  `secret-tool lookup application chromium` (or `chrome` / `brave`, matching the
  profile that owns the cookie DB) and derives with a single PBKDF2 round —
  profiles created with `--password-store=basic` fall back to the well-known
  `peanuts` password.
- If refresh returns `chrome-tcc-denied`, grant Full Disk Access to
  **Hermes.app** (Desktop) and/or the Terminal you use for `hermes quota refresh`,
  then retry.
- Chromium 127+ cookies prefix a SHA256(`host_key`) digest before the value; that
  prefix is stripped after decryption.
- Safari is not supported.
