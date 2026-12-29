# SQLite and PostgreSQL

SQLite is the default. It initializes a local WAL file and queues writers within each Gateway process. PostgreSQL lets independent operations use up to five pooled connections per process. Both backends enforce one reservation per Mandate and one claim per payment event. Select one database for the entire Gateway deployment. Never send the same traffic to two independent stores.

## Compare both engines without provider keys

Use a disposable PostgreSQL 16 server. The test role needs `CREATEDB` on that server. Each test, worker count and stress run creates a random `acit_test_<uuid>` database and drops only that database on exit. An interrupted process can leave one behind. The following example uses an isolated container in a subshell. Pick a free loopback port if 55432 is taken.

```sh
(
  set -eu
  password=$(python -c 'import secrets; print(secrets.token_hex(24))')
  export POSTGRES_PASSWORD="$password"
  pg=$(docker run -d --rm -e POSTGRES_PASSWORD -e POSTGRES_USER=acit -e POSTGRES_DB=postgres \
    -p 127.0.0.1:55432:5432 postgres:16-alpine)
  trap 'docker stop "$pg" >/dev/null' EXIT
  for attempt in $(seq 1 30); do
    docker exec "$pg" pg_isready -q -h 127.0.0.1 -U acit -d postgres && break
    sleep 1
  done
  docker exec "$pg" pg_isready -h 127.0.0.1 -U acit -d postgres
  export ACIT_TEST_POSTGRES_URL="postgresql://acit:$password@127.0.0.1:55432/postgres"
  uv run --locked --extra dev python -m pytest -q tests/integration/test_migrations.py tests/integration/test_postgres.py
  uv run --locked python -m src.benchmark --compare-postgres --requests 100 --concurrency 1 8 32 64 --burst 64
  uv run --locked python -m src.instances --instances 4 --copies 16
)
```

The comparison uses the [same workloads](BENCHMARKS.md) for both engines. It ignores operator `DATABASE_URL`, replaces payment credentials with generated test values and intercepts the Razorpay SDK's HTTP calls. Keep `ACIT_TEST_POSTGRES_URL` separate from the application configuration. Test URLs accept no query overrides. The default test suite skips the live PostgreSQL cases when this variable is absent. The [PostgreSQL workflow](../.github/workflows/postgres.yml) runs them on every PR and push to main.

The [multi-instance test](BENCHMARKS.md#multi-instance-concurrency) in the same example races four independent Gateway processes against a shared database and checks for duplicate orders and payments after a restart.

## Install or upgrade a schema

Use an empty, dedicated PostgreSQL database with a trusted default schema. Export `DATABASE_URL` from your private configuration. The supported forms are `postgresql://user:password@host:5432/database` and `postgresql+asyncpg://user:password@host:5432/database`. URL-encode reserved characters in credentials. Never commit the URL. An existing SQLite file uses `sqlite:////absolute/path/to/acit.db`.

```sh
uv run --locked python -m src.migrate
```

The command reads the exported URL directly, without loading `.env` or requiring provider keys. It prints the installed revision. Run it before starting PostgreSQL workers and after schema changes. Repeating it checks the current installation. Use a database owner for migrations. Runtime workers need table reads and writes and access to the Audit identity sequence. They do not need to create databases. Compose passes through `DATABASE_URL` and defaults to its existing SQLite volume. The PostgreSQL host must be reachable from inside the application container.

The [migrations](../src/db/schema.py) install the original tables at revision 1 and add the reservation attempt table at revision 2. SQLite upgrades unversioned files automatically. Old pending reservations keep their missing attempt marker and still need [operator confirmation](../README.md#recover-a-lost-order-response). PostgreSQL startup rejects a missing migration or incompatible constraints. Both backends reject unknown revisions. Schema updates are forward-only. Back up before upgrading.

## Move an existing SQLite installation

1. Pause new checkout requests and writes, drain in-flight work, and retain incoming signed deliveries for redelivery. Keep every Gateway worker stopped through verification.
2. Create a [sealed backup](RECOVERY.md#create-and-schedule-backups) from the latest SQLite database. Record its SHA-256 receipt separately. Keep the original database and its WAL intact.
3. Export the **destination** PostgreSQL `DATABASE_URL`. Set `SNAPSHOT` to the backup path and `SNAPSHOT_SHA256` to the retained digest. Run the import once.

   ```sh
   uv run --locked python -m src.migrate --from-sqlite "$SNAPSHOT" --sha256 "$SNAPSHOT_SHA256"
   ```

4. Compare the verified Audit export, captured payments and pending reservations with the source before reopening traffic. Configure all workers for the same PostgreSQL database. Reconcile uncertain provider responses and redeliver outstanding signed events using their original event IDs.

The importer stages and verifies a private SQLite copy, takes exclusive locks on the target tables, rejects a populated target and copies in batches of 500. It preserves Audit insertion sequence and compares row counts and the resulting hash chain before committing. An error rolls back the import. If the process loses the commit response, inspect the target before retrying.

Before accepting new writes, rollback means pointing every worker back to the untouched SQLite database. Once PostgreSQL accepts writes, that copy is stale. Do not switch back without recovering and reconciling the intervening state. This is an offline transfer without continuous replication. For later backups, use [PostgreSQL backup and recovery](RECOVERY.md#postgresql-backup-and-recovery) to create a portable snapshot and rehearse a restore.
