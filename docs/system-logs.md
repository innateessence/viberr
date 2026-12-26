# System logs

**System → Logs** opens the System Logs category.

System Logs records application events at Info, Warning, Error, and Critical
levels. It includes issue synchronization results, discovery settings changes,
credential creation/update/revocation, and Django request/security warnings and
errors. It does not collect independent runner output, model transcripts, Docker
logs, or HTTP access logs.

Search messages or exception details, combine level and source filters, and use
Newer/Older to browse 50 entries per page. Refresh reloads the current filters.
Times are UTC. Empty and filtered-empty results explain what to do next.

Records live in PostgreSQL and survive application restarts. The view hides
entries after seven days. Each captured write removes expired rows and trims
storage to the latest 10,000 entries by insertion order. A short database
transaction serializes these writes across application processes, including
during scheduler outages. An idle installation removes expired rows on the
next captured write. System logs are included in the ordinary database
backup/restore.

Routine issue import and credential events use a fixed event catalogue.
The collector accepts only database IDs and counters as variable fields for
these events. It withholds malformed events. For free text, the collector
removes configured application/database secrets, current and retained
credential versions, and common token/password patterns before saving. This
covers revoked credentials and retained material from deleted credentials.
The collector withholds the entire message if credential material cannot be
decrypted safely. Request logs store the HTTP status and matched route pattern.
Exception details contain the exception class and stack frame locations. The
view escapes log content and disables response caching. Log access follows
the same operator UI boundary as Settings and Connections.

The collector preserves console logging. It prepares the redacted event
during the caller's transaction and stores it after commit. Storage failures
cannot fail the caller. A database outage, missing migrations, or a caller
transaction rollback can result in a missing record. Historical console
output is not imported.

## Measure routine logging

Build the `tools` image for the baseline and candidate revisions. Use a
disposable PostgreSQL 17 instance on a private Docker network with a named volume.
Create an empty database named `viberr_check_i07`, run
`python manage.py migrate --noinput` from the baseline image, and stop other
workloads on the benchmark database. Set the `VIBERR_POSTGRES_*` connection
variables and a fixture-only `VIBERR_CREDENTIAL_KEY` in a temporary Docker env
file. Run this command for each image with the same database and environment.

```sh
docker run --rm -i --network "$network" --env-file "$fixture_env" \
  --read-only --cap-drop ALL --security-opt no-new-privileges:true \
  --memory 512m --pids-limit 50 --cpus 1 --tmpfs /tmp:size=32m \
  "$image" python manage.py shell < system_logs/benchmark.py
```

The benchmark uses synthetic credentials and removes its fixtures before the next
run. It compares one and 500 retained versions with an empty and a full log
table. Each scenario warms up with ten events, counts SQL statements and
decryptions for one event, and measures 100 more events with the counting instrumentation
disabled. SQL counts include transaction statements. Median and 95th percentile
latency are reported in milliseconds.

One run on a shared Docker host with PostgreSQL 17 produced these results.
Host workload varied during the run. The SQL and decryption counts are
independent of that variation.

| Retained versions | Initial logs | SQL before → after | Decryptions before → after | Median ms before → after | p95 ms before → after |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 0 | 7 → 5 | 2 → 0 | 13.900 → 4.336 | 323.434 → 53.542 |
| 500 | 0 | 7 → 5 | 501 → 0 | 319.154 → 11.471 | 833.281 → 84.577 |
| 1 | 10,000 | 8 → 5 | 2 → 0 | 19.307 → 12.368 | 217.785 → 156.488 |
| 500 | 10,000 | 8 → 5 | 501 → 0 | 327.739 → 9.561 | 631.942 → 285.077 |
