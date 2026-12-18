# Plane VPS operations

These scripts run the Community Edition on one Linux server with Docker Compose. A separate, logged-in workstation maintains the SSH tunnel and an encrypted copy of the server's Restic repository. Staging and production each have their own database, object store, cache, queue, credentials and network.

## Release a change

1. Send application changes to `preview`. The image workflow builds six images on GitHub-hosted runners for Linux amd64. Changes confined to the deployment scripts require a separate host update. CI cannot edit its own privileged controller.
2. Wait for **Plane VPS images** and its subsequent **Deploy Plane VPS** staging run. The build commit is the full 40-character SHA shown in the deploy summary. To retry an earlier successful build, manually run **Deploy Plane VPS** on `preview` with `stage` and the SHA.
3. Through the SSH tunnel, test [staging](http://127.0.0.1:18080) with the separate staging login. Open a Page, edit it, reload it and check an attachment. Use synthetic data. Staging stops after two hours, or on promotion. Stopping staging preserves its test data.
4. The owner runs **Deploy Plane VPS** on `preview`, selects `promote` and supplies the same SHA. An older staging result cannot promote a newer candidate. The runner has no interactive shell. The server checks the staged digest list, takes a backup of an existing installation, migrates once, starts the app, checks web, API and Live, and records the release. Allow a maintenance window.
5. Open [production](http://localhost:18081) and verify your existing data. Production never imports staging data. The choice of two different loopback hosts keeps their login cookies separate.

Other owner operations include `backup`, `status`, `stop-stage` and `rollback`. Leave the SHA empty for these. Rollback requires the previous local images and matching migration history. If a migration fails, inspect the journal and the pending release marker before intervening. Never overwrite a live database to roll back code.

## What runs where

| Location                                | Purpose                                                                         |
| --------------------------------------- | ------------------------------------------------------------------------------- |
| `/opt/plane-vps`                        | Root-owned copy of this directory and the Community template as `community.yml` |
| `/var/lib/plane-vps/{prod,stage}`       | Private `plane.env`, image manifests and release state                          |
| `/var/backups/plane-vps`                | Encrypted server Restic repository                                              |
| `/var/lib/plane-vps/restic.key`         | Repository password file, excluded from snapshots                               |
| `~/.local/share/plane-recovery/current` | Last verified encrypted copy on the workstation                                 |
| `~/.config/plane-recovery`              | Private workstation configuration and separate recovery key                     |

Use `systemctl --user status plane-tunnel.service plane-copy.timer` on the workstation. If SSH authentication changes, update the private SSH configuration and restart the tunnel. The VPS exposes neither Plane port publicly. A public domain requires verified DNS, the production web URL and CORS origin, trusted forwarding settings and a reviewed Traefik route. The optional `public.yml` is inactive unless a root operator enables it.

For a release failure, read the unit name from the GitHub job and use `journalctl -u plane-job-UNIT` over administrative SSH. Keep logs and rendered Compose configuration private. Check `systemctl list-timers plane-backup.timer plane-expire.timer` and `journalctl -u plane-backup.service` on the server. A cancelled Actions job can leave a transient server unit finishing safely. Check the unit before retrying.

## Backups and recovery

The 03:00 Lima job pauses writes, drains collaboration, dumps PostgreSQL and exports objects with their metadata. It resumes the app and encrypts the capture with Restic. Pre-release backups keep writes paused through deployment. Cache and pending job state are excluded. External storage can be enabled with a separately initialized repository and a private `offsite.env` containing the Restic S3 URL and credentials.

Sunday maintenance checks the repository, retains 7 daily, 4 weekly and 3 monthly points plus the last 24 hours, and removes unused image tags only from this fork's six repositories. The first Sunday of each month also tests restoring the local backup on an isolated network. A daily GitHub status check fails if the most recent verified backup is older than 26 hours.

The workstation checks every two hours while logged in and connected. It copies encrypted changes and verifies the new repository before replacing its previous copy. It refuses a repository above 5 GiB or a copy leaving less than 10 GiB free. Watch `journalctl --user -u plane-copy.service` and increase the budget or add object storage before reaching it. The age of the last successful copy determines exposure to a total VPS failure. Store a separate copy of the Restic password in a password manager.

### Check the workstation copy

```bash
cd ~/.local/share/plane-recovery
export RESTIC_REPOSITORY="$PWD/current"
export RESTIC_PASSWORD_FILE="$HOME/.config/plane-recovery/restic.key"
./restic snapshots
./restic check --read-data
```

Run an isolated database and object restoration on the VPS with `python3 /opt/plane-vps/manage.py drill`. This creates a random test project and removes only that project after checking record counts and attachment hashes.

### Move to a replacement server

1. Rehearse an isolated restore. For a planned move, stop incoming writes on the old host, take a final backup, fetch the new copy and keep the old instance offline.
2. Install Docker Compose, Restic, rsync and Python 3 on the replacement Linux host. Restore a known-good snapshot into a new private directory with `restic restore SNAPSHOT_ID --target /path/to/private-directory`. The recovered files are under `var/lib/plane-vps/snapshot` inside that directory.
3. Review the restored `operations` scripts and Compose files. Recreate the dedicated SSH user with a new key, empty external volumes and root-only permissions. Restore the saved production configuration and exact image manifests. Preserve the original app secrets. Use a new empty repository for future backups or reconnect to the existing repository with its matching password.
4. Authenticate to the registry with pull access and fetch the recorded image digests. Start only database, S3, cache and queue. On empty storage restore `plane.dump` with `pg_restore --exit-on-error` and import `uploads.tar` with the supplied `objects.py restore` inside a backend container. The `drill()` function demonstrates this sequence. Recreate the bucket before importing it.
5. Verify the counts and object hashes, start the saved app version privately, sign in and check recent Pages and uploads. Enable only one writable installation. Update the tunnel, pinned host key and GitHub environment after verifying the new host fingerprint.

Never run volume cleanup on production or share its volumes with a recovery drill. If the server or SSH credentials were compromised, rotate access credentials and review the snapshot on a trusted host first.
