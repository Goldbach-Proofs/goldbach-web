# Frontend Document Auth-Request Fast-Path

When the standalone static frontend serves public HTML routes (`/`, `/problems/`,
`/problems/<slug>/`, `/community/`, `/ratings/`, `/research-changes`), Nginx runs
an internal `auth_request /_gb_frontend_document` subrequest against `goldbach-web`
to check route status, resolve `Content-Language`, renew Zhihu sessions via
`Set-Cookie`, and record page views, then **discards the response body** and
serves the static `index.html` from disk.

Without `X-Goldbach-Frontend-Gate: 1`, `goldbach-web` still reads the legacy
145 KB HTML template and queries sponsors/donations/routes before Nginx drops
the body. Passing `X-Goldbach-Frontend-Gate: 1` from loopback (`127.0.0.1` /
Unix socket proxy) returns an empty `200` `text/html` response with the exact
same validation, `Content-Language`, `Cross-Origin-Opener-Policy`, `Cache-Control`,
`Set-Cookie` renewal, `X-Request-Id`, and PV/analytics side effects.

## Host Nginx configuration

1. **Strip untrusted client headers** in normal proxied locations (or at server
   level) so external callers cannot trigger empty HTML responses on fallback
   legacy routes:

   ```nginx
   proxy_set_header X-Goldbach-Frontend-Gate "";
   ```

2. **Enable the gate header** inside the internal `auth_request` subrequest
   location (`/_gb_frontend_document`, and `/_gb_movan_check` if it gates public
   HTML routes):

   ```nginx
   location = /_gb_frontend_document {
       internal;
       proxy_pass http://unix:/opt/goldbach-web-compose/active.sock:$request_uri;
       proxy_pass_request_body off;
       proxy_set_header Content-Length "";
       proxy_set_header X-Goldbach-Frontend-Gate 1;
       # keep existing Host / X-Goldbach-Client-IP / Cookie / Accept-Language headers
   }
   ```

3. Validate and reload gracefully:

   ```sh
   sudo nginx -t && sudo systemctl reload nginx
   ```

## Verification and rollback

Verify directly against the active backend Unix socket (loopback trust):

```sh
# Gate mode: 200 OK, Content-Length: 0, COOP + Cache-Control + Content-Language preserved
curl --unix-socket /opt/goldbach-web-compose/active.sock -sS -D - -o /dev/null \
  -H 'Host: www.goldbach.tech' -H 'X-Goldbach-Frontend-Gate: 1' 'http://localhost/'

# Normal fallback mode: full legacy HTML rendered
curl --unix-socket /opt/goldbach-web-compose/active.sock -sS -D - -o /dev/null \
  -H 'Host: www.goldbach.tech' 'http://localhost/'
```

To roll back, remove `proxy_set_header X-Goldbach-Frontend-Gate 1;` from
`/_gb_frontend_document` and reload Nginx; `goldbach-web` immediately falls back
to full HTML rendering with zero downtime.
