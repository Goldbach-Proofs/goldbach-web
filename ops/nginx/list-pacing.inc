# Only in the exact /api/v1/tasks and /goldbach/api/v1/tasks locations.
# Absorb short pagination bursts, then pace the last two full reads or
# four summary reads instead of forcing a simultaneous wave of retries.
limit_req zone=goldbach_v1_tasks burst=24 delay=20;
limit_req zone=goldbach_v1_tasks_full burst=8 delay=6;
limit_req zone=goldbach_v1_tasks_raw burst=1 nodelay;
