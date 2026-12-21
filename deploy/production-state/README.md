# Production state

This directory records the non-secret Kubernetes state required to recreate the
JCode V2 runtime in the `watcher` namespace. It is intentionally separate from
the controller overlay so updating a controller does not silently replace shared
storage or application configuration.

## Required secrets

Create these Secrets through the cluster secret manager before applying this
directory. Never commit their values.

- `jcode-backend-secret`: Backend database, JWT, Redis and Generator credentials
- `jcode-generator-secret`: Generator service token verification key
- `jcode-router-secret`: Router JWT keys and `REDIS_PASSWORD`
- `jcode-redis-secret`: `REDIS_PASSWORD`
- `watcher-harbor-registry-secret`: Harbor pull credentials
- `cnpg-s3`: `ACCESS_KEY_ID`, `ACCESS_SECRET_KEY` and `REGION` for the `cnpg`
  bucket on the backup VM (10.0.0.130)
- `mariadb-backup-s3`: `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `ENDPOINT`,
  `REGION` and `BUCKET` for the `mariadb` bucket on the backup VM

`jcode-redis-secret/REDIS_PASSWORD` and the Backend/Router Redis password must
contain the same value.

## High availability

- CloudNativePG runs two asynchronous PostgreSQL instances on different worker
  nodes. Both data volumes use two Longhorn replicas. Applications always use
  the `watcher-postgres-rw` Service.
- Redis runs one primary and one replica in `redis-ha`. Three persistent
  Sentinels provide quorum-based primary discovery and failover. Backend and
  Router must both be built from revisions that support the
  `REDIS_SENTINEL_MASTER` and `REDIS_SENTINEL_NODES` settings.
- Do not recreate the legacy `redis` Deployment or `redis-data` PVC after the
  HA cutover. The `redis-data` volume was deleted on 2026-12-15; its Longhorn
  backup `retire-20261215-cc22652a` is kept until 2027-01-15.

## Restore order

1. Restore Longhorn volumes and bind the retained PVs to the PVC names in
   `storage.yaml` and the Redis StatefulSet claim names. Applying an empty PVC
   does not restore its data.
   The `longhorn-worker1-r1` class also requires a Longhorn disk tagged
   `worker1-storage`.
2. Apply the non-secret state:

   ```bash
   kubectl apply -k deploy/production-state
   ```

3. Refresh the dynamic Longhorn RWX share-manager addresses:

   ```bash
   JCODE_NAMESPACE=watcher \
   GENERATOR_CONFIGMAP_NAME=jcode-generator-configmap \
     generator/k8s/configure-workspace-storage.sh
   ```

4. Deploy the immutable image digests recorded in
   `deploy/releases/production-current.json`, then restart Backend, Frontend,
   Generator, Bootstrap and Router so ConfigMap values are reloaded.

The NFS server addresses in `configmaps.yaml` document the captured live state.
The refresh command is mandatory after a volume or share-manager recreation.
CloudNativePG (1.30 or later), cert-manager and the Barman Cloud plugin
(`barman-cloud.cloudnative-pg.io`) must be installed before applying
`watcher-postgres.yaml` and `watcher-postgres-backup.yaml`. The plugin archives
WAL continuously and takes a base backup daily at 04:00 KST into `s3://cnpg/`,
keeping 2 days. On a fresh cluster, restore the Watcher database from that
backup instead of treating the empty `initdb` database as recovered data.

The JCode main database (MariaDB at 10.0.0.234, schema `jcode`) lives outside
the cluster. `mariadb-backup.yaml` dumps it hourly with `mariadb-dump
--single-transaction` into `s3://mariadb/hourly/` (kept 7 days; the 03:20 dump
is also kept 35 days under `daily/`). The dump does not include MariaDB users
and grants. To restore, create the application user, then load the newest dump:
`zcat jcode-<time>.sql.gz | mariadb -u root -p`.

After restoration, verify both PostgreSQL instances are ready, all three
Sentinels report the same primary, and each Sentinel reports one replica and two
other Sentinels before restarting Backend or Router.
