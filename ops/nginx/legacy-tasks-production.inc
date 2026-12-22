# Include in each public server {} before generic regex locations.
# The prefix is used only by the old www.movan.tech CLI base URL.
location ~ ^/(?:goldbach/)?(?:problems/[a-z0-9-]+/)?api/tasks$ {
    include /etc/nginx/goldbach/legacy-tasks.inc;
    proxy_set_header Host www.goldbach.tech;
    proxy_pass http://goldbach_prod_compose;
}
