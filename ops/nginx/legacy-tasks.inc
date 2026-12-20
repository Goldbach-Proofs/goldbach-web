# Include inside the legacy task-list location, before proxy_pass.
# Send one canonical request with no client data, even for a subdesk.
if ($request_method !~ ^(GET|HEAD)$) { return 405; }
rewrite ^ /api/tasks? break;
proxy_http_version 1.1;
proxy_method GET;
proxy_pass_request_body off;
proxy_pass_request_headers off;
proxy_set_header Connection "";
proxy_set_header Content-Length "";
proxy_set_header X-Forwarded-Proto https;
proxy_hide_header X-Request-Id;
proxy_intercept_errors off;
proxy_cache gb_legacy_tasks;
proxy_cache_key "gb-legacy-tasks-v1:$server_name";
proxy_cache_lock on;
proxy_cache_valid 410 1h;
proxy_no_cache $gb_legacy_no_store;
proxy_cache_use_stale error timeout updating http_502 http_503 http_504;
proxy_connect_timeout 2s;
proxy_read_timeout 5s;
add_header X-Goldbach-Hint "Legacy task API retired. Upgrade goldbach-proofs-cli at https://github.com/Goldbach-Proofs/goldbach-proofs-cli/releases/latest" always;
