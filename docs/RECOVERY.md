# Back up SQLite and rehearse a restore

The Gateway stores authorization, reservations, payment state, delivery claims and the Audit chain in the same SQLite database. A copy of the main file alone can miss commits in the write-ahead log (WAL). The [backup command](../src/backup.py) reads a consistent snapshot through SQLite while the Gateway can continue accepting writes.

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
