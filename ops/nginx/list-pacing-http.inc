# http context, after the existing task and catalogue key maps. The full
# list is also charged to the shared read budget. Keep raw and write rules.
limit_req_zone $gb_rl_v1_tasks zone=goldbach_v1_tasks:4m rate=30r/m;
limit_req_zone $gb_rl_v1_tasks_full zone=goldbach_v1_tasks_full:4m rate=8r/m;

# Retry-After is an integer number of seconds. Keep the legacy response for
# unrelated routes and for requests without compression. An unconditional
# catalogue read costs a 60-second token even when gzip is negotiated.
map $gb_rl_cat_raw $gb_catalogue_wait {
    default 60;
    "" $gb_rl_retry_after;
}
map $gb_rl_v1_tasks_full $gb_compressed_list_wait {
    default 8;
    "" 2;
}
map $gb_rl_v1_tasks_raw $gb_list_wait {
    default 60;
    "" $gb_compressed_list_wait;
}
map $gb_rl_v1_tasks $gb_read_wait {
    default $gb_list_wait;
    "" $gb_catalogue_wait;
}
map $gb_rl_cat_raw $gb_catalogue_error {
    default '{"error":"rate_limited","reason":"too_many_requests","retry_after":60,"hint":"Reuse the cached catalogue and send known_manifest or If-None-Match. Wait before retrying."}';
    "" $gb_rl_429_body;
}
map $gb_rl_v1_tasks $gb_read_error {
    default '{"error":"rate_limited","reason":"too_many_requests","retry_after":$gb_read_wait,"hint":"Wait before retrying. Use summary=1 for browsing and reuse list results across workers."}';
    "" $gb_catalogue_error;
}
map $gb_rl_v1_tasks_raw $gb_paced_error {
    default $gb_rl_429_body;
    "" $gb_read_error;
}
