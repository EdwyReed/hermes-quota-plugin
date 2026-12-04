# Grok OAuth account inventory

Read canonical current-profile and default-root `auth.json` snapshots only. Include
all saved `credential_pool.xai-oauth` rows and `providers.xai-oauth.tokens`; do not
scan other profiles, browser stores or copied credentials. Never instantiate a
runtime pool, refresh tokens, change priority, active provider, model or config.

Dedupe aliases using local JWT issuer/subject/principal/team hints (not verified
identity), choosing the greatest numeric JWT expiry for each account. Without
issuer/subject only exact duplicate tokens collapse. No decoded claims, email,
refresh/access tokens or HTTP error bodies enter the cache. Stable account IDs
are pseudonymous SHA-256-derived grouping IDs, not authentication proof.

Saved pool priority determines order, with the singleton after the pool. The
first account retains the `grok` cache key; others use existing QuotaAccount
sibling rows `grok:oauth-<id>`. This is not the runtime-selected active credential.
UI visibility/settings still use base provider `grok`. Account quotas are never
summed, averaged or substituted. A missing usage percentage remains unknown,
including when a weekly reset exists. Account failures remain independent.

Every account gets only GET to pinned
`https://cli-chat-proxy.grok.com/v1/billing?format=credits`, no redirects, with
one shared 15-second collection budget. No browser fallback when saved OAuth
exists but fails; the existing opt-in browser path remains only when no grant
exists. An expired token may return auth-failed; quota never rotates it. Local
malformed snapshot fails closed without core's corruption backup/write path.

The installed Desktop already supports provider sibling rows. No JavaScript or
UI key changes are required. Installing Python does not hot-reload an already
imported collector in a busy long-running service; native fresh CLI execution
and cache readback are separate evidence from a live Desktop render.
