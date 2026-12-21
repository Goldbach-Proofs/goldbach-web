# Staging origin only. Inherit the existing edge allowlist from server {}.
location ~ ^/(?:problems/[a-z0-9-]+/)?api/tasks$ {
    include /etc/nginx/goldbach/legacy-tasks.inc;
    proxy_set_header Host staging.goldbach.tech;
    proxy_set_header X-Goldbach-Staging-Auth $goldbach_page_auth;
    proxy_pass http://goldbach_staging_compose;
}
