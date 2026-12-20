# Traffic collector rollout

The web app reads a snapshot produced by a separate host timer. Deploy the
compatible web reader first. Installing the web release alone leaves the
independently installed collector unchanged.

## Replay and activation

Use the host's existing default service paths and pricing. Run the following
from a root-owned staging directory containing a verified copy of the released
ops package. Match the collector and rollout script digests against the tested
revision before running either file. Keep the working files private on the
collector host. They contain the same client data as the original snapshot.

1. Choose a new work directory immediately below the collector state
   directory. Use a completed Beijing date with retained logs and verified
   archive receipts from that date through yesterday. For the first upgrade
   include the first day of CDN redirection and any double-counted days.
2. Extract just the ordered pairs of version activation epoch seconds and
   compressed byte counts from the verified-imports sync history into a JSON
   array. Include the last version preceding the replay boundary if present.
   Refresh this input for catch-up if new versions arrived during preparation.
3. Prepare with the timer running. Verify the returned request and body byte
   totals. In the staged snapshot, check redirect counts and sizes, hourly
   network counters and the first and last replay hours.

~~~sh
python3 -B -m ops.rollout_traffic_billing prepare "$work" --since "$first_day" --vi-history "$sizes"
python3 -B -m ops.rollout_traffic_billing activate "$work" --vi-history "$sizes"
systemctl start goldbach-traffic-billing.service
systemctl is-active goldbach-traffic-billing.timer
~~~

Activation takes a second backup, copies the latest NIC samples and baseline,
catches up the log tail and checks receipts again. It temporarily pauses the
timer and uses the collector lock. Each replacement is atomic. A write error
restores the pre-switch copies. The program, state and snapshot are separate
files, so retain both backups until verification is complete.

Check the service result and observe the next scheduled tick. The snapshot
timestamp and byte cursor should advance. Compare at least one completed day
with its receipt again and check that network counters stayed monotonic. A
GET redirect estimates a full download of that version. HEAD and 304 carry
no such estimate. Replaying the affected hours is necessary to incorporate
late size history.

## Immediate rollback

For the first 30 minutes the rollback command can restore the matching
program, counter state and snapshot even if the timer failed to start. It
verifies the pre-switch checksums. Run the service again to catch up from the
saved cursor. A later rollback needs reconciliation against fresh counters
and logs to avoid losing intervening network samples.

~~~sh
python3 -B -m ops.rollout_traffic_billing rollback "$work"
systemctl start goldbach-traffic-billing.service
systemctl is-active goldbach-traffic-billing.timer
~~~
