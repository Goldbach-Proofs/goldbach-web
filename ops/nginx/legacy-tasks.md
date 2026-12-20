# Retired task-list gateway

Old `goldbach-cli tasks` versions print only the HTTP status line. Keep the
410 JSON contract, pass the application's fixed ASCII reason phrase through
HTTP/1.1, and cache one public notice per virtual server. The body contains
the stable error code, the migration URL and both English and Chinese hints.
A proxy or HTTP/2 conversion can discard the phrase. Keep the JSON and
`X-Goldbach-Hint` for other callers. No request here needs a contributor
identity, task data or a redirect.

## Installation

These are host Nginx files. Application deployment alone does not install
them. Use the staging host first. Preserve the staging origin allowlist and
its existing public-read authentication map.

1. Verify that the intended Web revision returns 410 with the new reason
   on `/api/tasks`. Do not prime the cache with an older Web revision.
2. Install `legacy-tasks-http.conf` once under `/etc/nginx/conf.d/` in
   the HTTP context. Ensure the Nginx worker can use the dedicated cache
   directory. Install `legacy-tasks.inc` and the selected server include
   under `/etc/nginx/goldbach/`.
3. On the staging origin only, add
   `include /etc/nginx/goldbach/legacy-tasks-staging.inc;` before the
   frontend include in the HTTPS server that uses `goldbach_staging_compose`.
   Keep `$goldbach_page_auth` on the host. The public edge already proxies
   staging over HTTP/1.1.
4. For a later production rollout, replace the two direct `return 410`
   task-list locations on the main and legacy domains with
   `include /etc/nginx/goldbach/legacy-tasks-production.inc;` in each
   server. Preserve the gzip exemption for this path and keep the rule
   ahead of other regex locations. Leave the v1 locations unchanged.
5. Run `nginx -t`, reload gracefully, then check the public hostname.
   A future change to the fixed notice needs a cache key version bump
   or expiry of the existing one-hour entry. Never share this cache with
   authenticated APIs or vary the notice by caller.

## Verification and rollback

Run `python3 -m unittest tests.operations.test_legacy_tasks_nginx` with
Nginx on PATH or set `NGINX_BIN`. It starts a separate loopback server,
tests the staging and production snippets, checks cache hits, strips
private headers, and leaves v1 routes alone.

With a v2.10.0 CLI in an isolated environment, run:

```sh
export GOLDBACH_SITE=https://staging.goldbach.tech
goldbach-cli tasks --limit 1
goldbach-cli tasks --problem legendre --compact --limit 1
curl --http1.1 --compressed -i "$GOLDBACH_SITE/api/tasks?limit=1"
```

Both CLI calls must exit 1, emit no tasks on stdout and include the
latest-release URL on stderr. Check the GET body for `endpoint_retired`
and `upgrade_url`, then repeat to exercise the cache. HEAD returns no
body. Check the old `/goldbach/` base on the legacy domain at rollout.

To roll back, restore the previous server locations and remove the
standalone HTTP cache include if unused. Check the configuration and
reload. Reverting the gateway never requires re-enabling public listings.
