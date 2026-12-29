# Back up and recover Gateway data

The Gateway stores authorization, reservations, payment state, delivery claims and the Audit chain together. For a PostgreSQL deployment, follow [PostgreSQL backup and recovery](#postgresql-backup-and-recovery).

For SQLite, a copy of the main file alone can miss commits in the write-ahead log (WAL). The [backup command](../src/backup.py) reads a consistent snapshot through SQLite while the Gateway can continue accepting writes.

## Try the disaster recovery drill

From the repository root, run the following command. It requires no provider credentials.

```sh
uv run --locked python -m src.recovery_drill
```

The [drill](../src/recovery_drill.py) captures one simulated payment and loses a second order response. It backs up the running Gateway, removes the disposable live directory including the WAL, rejects a truncated copy and restores to a fresh file. The simulated provider survives. The restarted Gateway checks the original Audit export and payment state, ignores a duplicate delivery, refuses a second dispatch, reconciles the pending order and applies its signed event once.

A successful run prints one JSON record. Expect three Audit events at backup, six after recovery, two order creations before the loss and two provider reads after it. The simulated timeout and early event produce expected warning and retry logs. Both pytest and [Docker CI](../.github/workflows/test.yml) run this exercise. Docker runs it with networking disabled and only temporary writable storage.

| Measurement | Interval |
| --- | --- |
| `backup_ms` | Read the live snapshot, validate it and publish the sealed file |
| `restore_ms` | Copy, compare with the retained digest, validate and publish the replacement |
| `recovery_ms` | From the start of the valid restore through opening the Gateway, reconciliation, redelivery and final Audit verification |

These timings use a small local database. They exclude outage detection, retrieving off-host files, operator investigation and provider latency. Run against representative disposable data to estimate an operational recovery time.

## Create and schedule backups

Use the initialized database file and an existing private backup directory. Use a local filesystem that supports hard links and atomic file creation. Set restrictive permissions on the directories. Keep them outside the repository. The CLI uses explicit file paths and reads no Gateway credentials.

```sh
uv run --locked python -m src.backup create data/acit.db /mnt/acit-backups
```

The command prints a JSON receipt with a UTC timestamp in the filename, SHA-256, byte size, Audit count and elapsed milliseconds. Each successful run creates a new standalone database. Save the receipt independently, in protected storage. Keep snapshots private and transfer verified copies off-host. A checksum stored with a replaceable database cannot establish its origin. Snapshots contain sensitive application data and have no built-in encryption. Back up configuration and the Catalog separately using the Merchant's normal controls for secrets.

For hourly Linux backups, adapt the [user crontab example](../scripts/backup.crontab) to the service account and its initialized virtual environment. Create the two private output directories first. Run the command once under that account, verify the receipt, then add the entries to its existing crontab. The example uses `flock` to prevent overlapping copies. The Gateway starts no background scheduler. Deploy the job where it can access the actual database, including its WAL. Compose stores it in the named volume at `/app/data/acit.db`, which can differ from the host's `data/acit.db`.

Alert on nonzero exits, missed receipts, incomplete off-host transfers and low space. Budget room for a full staging file and WAL growth during the copy. Define retention for the deployment. The tool never prunes earlier backups. An hourly schedule can lose up to an hour of activity under ideal conditions. A missed run or transfer increases that window. Measure the gap from the last independently verified recovery point.

## Restore in isolation

1. Pause scheduled backups and block checkout and webhook traffic. Stop every writer and preserve the failed database, WAL and journal files together for investigation. Use a new, private directory for the restore.
2. Retrieve a trusted sealed snapshot and the original receipt. Set `SNAPSHOT` to its full path and `SHA256` to the receipt's digest. Do not compute the expected digest from a potentially damaged file.

```sh
uv run --locked python -m src.backup verify "$SNAPSHOT" --sha256 "$SHA256"
uv run --locked python -m src.backup restore "$SNAPSHOT" /srv/acit-recovery/restored.db --sha256 "$SHA256"
```

3. The commands check the digest, SQLite integrity, foreign keys, required tables, columns, primary keys, checkout constraints and the entire Audit chain in append order. Restore checks the staged bytes again before publication. A missing source, invalid snapshot, existing destination or stale SQLite sidecar fails closed. Use a supported local filesystem and a new filename without a query string, SQLite sidecar suffix or the reserved name `:memory:`. Never overwrite a running database.
4. Check that the restored file exists before startup. The Gateway can initialize an empty database if the path is mistyped. Use `DATABASE_URL=sqlite:////srv/acit-recovery/restored.db` for this absolute path and start an isolated Gateway with the same application version and Catalog. Verify the Audit export against the retained count and any independent checkpoints. A valid chain cannot prove that more recent events never occurred.
5. **Account for every change since the snapshot before reopening traffic.** Reapply revocations and denylist changes. Compare provider receipts, pending reservations, captures and delivery IDs with independent records. [Reconcile](TROUBLESHOOTING.md#process-exit-or-storage-failure) surviving reservations and redeliver authenticated events after their order mappings are available. A missing reservation cannot be recovered by that endpoint. Keep affected Mandates blocked for manual investigation. Never replay checkout to discover whether an order was created.
6. Stop the isolated Gateway. Point the service and the backup schedule at the verified replacement and resume traffic only after the gap is resolved. Preserve the original files for rollback. The tool never redirects a running Gateway or automatically promotes an old snapshot.

## PostgreSQL backup and recovery

The Gateway writes a portable SQLite snapshot of its seven application tables and schema revision. PostgreSQL stays online. A read-only, repeatable-read transaction gives all batches the same view, even while writes commit. The exporter copies 500 rows at a time, preserves Audit insertion sequence, checks row counts and rejects a partial view caused by row-level security. It validates the closed file and the Audit chain before publishing with owner-only access.

### Back up the Gateway

Use a private, existing directory on a filesystem that supports hard links. Export the **source** PostgreSQL `DATABASE_URL` through your service environment. The CLI does not load `.env` or need Razorpay keys. Give the backup role read access to the schema and all application rows. Never put the URL on the command line.

```sh
umask 077
uv run --locked python -m src.backup create-postgres /mnt/acit-backups
```

Keep the JSON receipt on separate trusted storage. The file contains public keys, authorization and payment records. Protect it as sensitive data, encrypt off-host copies and monitor backup age. For hourly runs use the [scheduler example](../scripts/backup.crontab) with the PostgreSQL command and inject the source URL through a protected job environment. A long-running snapshot can delay cleanup of old row versions.

### Restore to PostgreSQL

1. Pause all writers and retain payment notifications for redelivery. Retrieve a trusted snapshot and its independently retained SHA-256. Set `SNAPSHOT` to the local file and `SHA256` to the retained digest.
2. Switch the exported `DATABASE_URL` to a **fresh, isolated PostgreSQL database**. Verify the destination host and database separately. Use a migration role with permission to create the schema.
3. Run the verification and import commands. The flag names the snapshot format. PostgreSQL is the destination.

```sh
uv run --locked python -m src.backup verify "$SNAPSHOT" --sha256 "$SHA256"
uv run --locked python -m src.migrate --from-sqlite "$SNAPSHOT" --sha256 "$SHA256"
```

The importer verifies a private copy, locks the destination tables and refuses a populated target. It checks row counts and the restored Audit chain before commit. Recheck the Audit export, pending reservations, payment state, revocations and denials against independent records before directing traffic to the replacement. Reconcile provider activity since the snapshot and redeliver missed events with their original IDs. A missing reservation can otherwise lead to a duplicate order.

This protects Gateway state as of the snapshot. It excludes PostgreSQL roles, grants, extensions and unrelated tables. Use server backups and archived WAL for cluster recovery and point-in-time recovery. No new service automatically schedules backups on an operator's machine.

### Rehearse database loss

Set up a [disposable PostgreSQL server](DATABASES.md#compare-both-engines-without-provider-keys) with `ACIT_TEST_POSTGRES_URL`. The drill ignores the application's `DATABASE_URL`. It creates a uniquely named source, takes a backup, drops that source and restores into a second temporary database. It repeats the signed payment and lost-response scenarios above. The two disposable databases are removed on normal exit. The reported recovery time excludes creating the replacement database.

```sh
uv run --locked python -m src.recovery_drill --postgres
```

The [PostgreSQL workflow](../.github/workflows/postgres.yml) verifies `backend=postgresql`, rejection of the truncated file, the call counts and Audit totals in Docker. The `database-comparison` artifact includes `postgres-recovery.json` with timings and counts. It contains no snapshot or credentials.
