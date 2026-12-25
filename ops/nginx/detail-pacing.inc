# Same 1/s client and 2/s subnet budgets; allow at most three queued
# requests beyond the existing ten-request immediate burst.
limit_req zone=goldbach_detail burst=13 delay=10;
limit_req zone=goldbach_detail_subnet burst=13 delay=10;
