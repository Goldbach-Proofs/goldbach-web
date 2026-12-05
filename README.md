# Goldbach Web

Goldbach's web runtime is released from this repository. The proof catalogue and Lean sources are read from the upstream proof repository. Runtime claims, verdicts and points stay in the environment's databases.

## Data

The independent data timer fetches branch refs into a bare Git store. It publishes the catalogue, roadmap and verified import index under an atomic `current` link and retains four snapshots by default. Historical Lean files stay in Git. The index is generated upstream by CI and is absent from the upstream Git tree. The synchronizer checks its SHA-256 entries against merged Lean blobs before publishing them. An incomplete sync leaves the previous snapshot active.

`/versions` compares two branches or full commit IDs. Its API exposes paginated file and line statistics, per-file Lean patches and versioned catalogue or source content. Claims, verdicts, points and presence belong to the database and are excluded from snapshots.

## Development and release

Install Python 3.13, Git, Node and the packages in `requirements.txt`. Run `ops/check.sh` for the independent checks. The large-catalogue integration suite uses `GOLDBACH_TEST_DATA` pointing to a data snapshot. Cross-project proof tests additionally require `GOLDBACH_TEST_CI_TREE` pointing to a separate upstream checkout.

Configure the data service with `DATA_ROOT` and run `ops/content.py` before starting a site. Each site needs its own database, credentials and publisher directories. The credentials directory contains a random webhook secret and, for staging, a `staging-basic` file with a unique username and password separated by a colon. Use restrictive permissions. The gateway listens on loopback. A remote deployment needs its own TLS endpoint in front.

`ops/release.py` checks the environment's branch with `git ls-remote` every 60 seconds. Staging follows `dev`; production follows `main`. A separate listener tests the candidate's health and exact release SHA before switching new requests. Active requests drain through the old process. Failure keeps the last healthy release serving and records the rejected SHA in the status and event journal. Each environment retains four release directories. Data synchronization and application release use separate stores and locks.

Send changes to `dev`, verify staging, and merge a reviewed `dev` → `main` PR. Example Linux units and settings are under `ops/`. The web service user needs read-only access to data and write access only to its own state. For a remote installation give each environment a separate host, account, secrets and database.

Upstream runtime baseline: `5434804ef9bec40816ca6d4a1642182a5bdf5615` in CGandGameEngineLearner/goldbach-proofs.

### Public images and frontend releases

The CDN is `https://static.goldbach.tech` and the private OSS bucket is `goldbach-web` in Beijing. Users submit logos through their signed-in session. SQLite retains the normalized PNG and its revision. Public pages select the currently approved revision.

Enable `GOLDBACH_UPLOADS_CDN=1` in production to manage logo objects. A background worker uploads the public PNG to `uploads/sponsors/<id>-<revision>.png`, verifies its bytes through the CDN, then makes the CDN URL available to the page. Until then the origin serves the public image. Editing, moving or withdrawing a revision retires the old object. The worker deletes it from OSS and submits a file-level CDN purge. SQLite records progress across restarts. Blue and green serialize their cloud writes without locking the moderation database during network calls. The worker reconciles each migrated revision against records present in the moderation database, including records restored later. New submissions reserve IDs already present in the public migration receipt. A database from `goldbach-proofs` can resume its `goldbach-web` Beijing publication ledger, including a CDN purge that was pending after an OSS deletion. Purges propagate asynchronously and browser copies expire according to their cache headers.

`GOLDBACH_IMAGE_CDN` defaults to `1` in production and staging, and to `0` locally. On staging, mirrored public logos use the CDN when their revision has a publication record. Logos submitted to the staging database use the staging origin. The reader can still serve previously published images when the worker is disabled. For a display rollback, leave the worker running to clean up withdrawals and set both `GOLDBACH_IMAGE_CDN=0` and `GOLDBACH_STATIC_CDN=0`. Staging and local website processes use read-only image delivery. In production, turning uploads off stops new publications while tracked withdrawals and outstanding purges finish. To explicitly remove all managed public logo copies, keep the original media credentials, set `GOLDBACH_UPLOADS_CDN=0`, `GOLDBACH_IMAGE_CDN=0` and `GOLDBACH_DRAIN_UPLOADS=1`. After `SELECT count(*) FROM logo_publications` returns zero, reset the drain flag to `0`. Approved originals remain in the moderation database.

**Local build and upload.** Run `bash deploy/upload-assets.sh --dry-run` to inspect the object list, then `bash deploy/upload-assets.sh` to build and publish. The equivalent Python command is `python tools/build_assets.py --upload`. Set `GOLDBACH_PUBLISH_ASSETS=1` to publish on normal builds in an already configured local publisher environment. Copy [deploy/.env.example](deploy/.env.example) to the Git-ignored `deploy/.env`. Enter `OSS_ACCESS_KEY_ID` and `OSS_ACCESS_KEY_SECRET` alongside the bucket, endpoint, CDN and preview settings. Restrict the file to the publishing user. `GOLDBACH_CDN_CONFIG` can select another settings file. Existing installs can use `deploy/.env.publisher` if the common settings contain no credential fields, or select a credential file with `GOLDBACH_PUBLISHER_CONFIG`. `--check` and `--dry-run` run offline.

Each release includes public JS, CSS, images and invitation QR codes under `assets/site/<content-hash>/`. The publisher verifies MIME type and exact bytes over HTTPS before recording success. A repeated release checks the public copies and repairs missing objects. A local upload also writes `index.html` and `index-<content-hash>.html` in `.local/preview/`. Override this location with `--preview-dir` or `GOLDBACH_PREVIEW_DIR`. Previews use the signed-out homepage renderer and temporary state. Set `GOLDBACH_PREVIEW_BASE_URL` for site navigation and `GOLDBACH_PREVIEW_DATA` for an optional catalogue containing `gaps.json` and `problems.json`. Account forms, private previews and API calls stay on the website origin. The original `python tools/publish_image_assets.py` command still verifies the migrated image bundle. Its `--upload` option updates that bundle and its tracked receipt.

**Staging.** For a frontend change going to `dev`, run `bash deploy/upload-assets.sh --staging` with the local settings above. After CDN verification, commit the updated `deploy/web/staging-frontend.sha256` with the matching frontend. The offline slot checks that digest before rendering full-release CDN URLs. See the [staging release and verification steps](ops/compose/README.md#verify-cdn-delivery-on-staging).

**Production.** Rebuild the runtime image with the updated `requirements.txt` and install the reviewed Compose file. Set `GOLDBACH_PUBLISH_ASSETS=1` for frontend publication and `GOLDBACH_UPLOADS_CDN=1` for moderated logos. Both cloud writers default to off. Compose runs the static publisher before the candidate web service starts and keeps its manifest in the slot's writable `.static-cdn/` directory. The asset job records the verified stylesheet URL against the candidate Git SHA. For a build already published elsewhere, set `GOLDBACH_STATIC_CDN=1` and `GOLDBACH_PUBLISH_ASSETS=0` to verify all public files with read-only CDN requests. To preupload while serving origin URLs, use the opposite settings.

The Compose runner checks both the main and mirror Host headers over the candidate socket before exposing it. The branch watcher performs the same checks over loopback. With full CDN delivery enabled, `/health` reports the actual `static_stylesheet_url` and returns HTTP 503 if it differs from the commit receipt. A failed candidate leaves the serving slot available. Each release renders its three community QR codes from [its invite file](deploy/web/qr-invites.json), so rotating an invitation changes the frontend bundle.

In production Compose, put `OSS_ACCESS_KEY_ID` and `OSS_ACCESS_KEY_SECRET` next to the CDN settings in `/etc/goldbach-web-compose/prod.env`. The asset job and moderated-logo worker both read this pair. The same file accepts `OSS_SESSION_TOKEN` for STS or `GOLDBACH_OSS_ECS_ROLE` for an attached ECS role. Restrict access to this file to the deployment operator. To use separate identities, existing installations can still mount `oss-publisher.json` in the asset job's credentials directory and `oss-media.json` in the website's credentials directory. A mounted file takes precedence for that process. The host branch watcher also accepts these variables in its service environment or a publisher credential file in its credentials directory.

Grant the static identity `oss:PutObject` on `goldbach-web/assets/site/*`. The media identity needs `oss:PutObject` and `oss:DeleteObject` on `goldbach-web/uploads/sponsors/*`, plus `cdn:RefreshObjectCaches` on `acs:cdn:*:<account-id>:domain/static.goldbach.tech`. Verification reads through the public CDN URL. [Alibaba Cloud file refresh permissions](https://help.aliyun.com/zh/cdn/developer-reference/api-cdn-2018-05-10-refreshobjectcaches)

### Internal governance access

The internal governance page is `/internal/governance`. It accepts only an active Zhihu session on `PUBLIC_ORIGIN`; browser writes require the session CSRF token and same-origin `Origin`. The governance roles are separate from `site_admins`, contributor passes and dynamic-task publisher authorization.

The credentials directory may contain `governance.json` with this shape:

```json
{"administrators":["123"],"data_stewards":["456"],"sources":{"mcp:approved-feed":{"scope":"read-only approved feed","approved_by":"source-owner","expires":1800000000}}}
```

`administrators` are the governance access managers designated by the project owner. They can grant `viewer` or `operator`; an operator is entitled to view, assign and close cases when those workflows are implemented. `data_stewards` must be verified by the project owner as holding merge permission in the project repository. Do not infer this from the ability to open PRs. Update the protected credentials file when either authority changes. Changes to roles or source pause status record the actor, reason and time in `community-governance.sqlite3`; this file does not reuse the earlier prototype database. If no governance administrators are configured, ordinary governance grants are inactive.

Sources must be explicitly approved with a scope, approving owner and future expiry (Unix seconds). A source can be paused by a governance administrator and remains paused across restarts. Removing or expiring its deployment approval marks it disabled in the governance registry. No MCP collector uses this registry yet. The permission layer does not ingest or store case content. Future case storage must retain leads and evidence by default, and audit exceptional deletion or anonymization separately from account deletion.

Staging runs the unit and static checks before activating a new commit. Set `PUBLISH_GITHUB_STATUS=1` to publish `web/checks` using an authorized GitHub CLI on the release host. The optional Actions equivalent is under `ops/examples/`.

For protected promotion, run `ops/staging_status.py` with the staging release directory and a GitHub identity allowed to post commit statuses. Require both `web/checks` and `staging/health` on main. A failed health check posts a failing status even when unit tests passed.
