# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Host-side Plane operations. Installed independently of the release being tested."""

import datetime
import fcntl
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path("/opt/plane-vps")
STATE = Path("/var/lib/plane-vps")
PROD = STATE / "prod"
STAGE = STATE / "stage"
REPO = "ghcr.io/alpaca-purpura/plane-"
IMAGES = ("backend", "live", "space", "admin", "web", "proxy")
DATA = ["plane-db", "plane-redis", "plane-mq", "plane-minio"]
APP = ["api", "live", "worker", "beat-worker", "web", "admin", "space", "proxy"]


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def read(path):
    return dict(
        line.split("=", 1)
        for line in path.read_text().splitlines()
        if line and not line.startswith("#")
    )


def write(path, text):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def compose(env, *args, release="active.env", **kwargs):
    cmd = [
        "docker",
        "compose",
        "-p",
        "plane-" + env.name,
        "--env-file",
        env / "plane.env",
        "--env-file",
        env / release,
        "-f",
        ROOT / "community.yml",
        "-f",
        ROOT / "compose.yml",
    ]
    if env.name.startswith("drill-"):
        cmd.extend(["-f", ROOT / "drill.yml"])
    if env == PROD:
        cmd.extend(["-f", ROOT / "production.yml"])
        if (env / "public").exists():
            cmd.extend(["-f", ROOT / "public.yml"])
    return run(*cmd, *args, **kwargs)


def ensure_space():
    if shutil.disk_usage(STATE).free < 12 * 1024**3:
        raise RuntimeError("Less than 12 GiB free")


def resolve(sha, token):
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("Invalid commit")
    entries = [f"RELEASE={sha}"]
    with tempfile.TemporaryDirectory(dir="/run") as auth:
        docker = ["docker", "--config", auth]
        run(
            *docker,
            "login",
            "ghcr.io",
            "-u",
            "alpacapurpura",
            "--password-stdin",
            input=token,
        )
        for image in IMAGES:
            name = REPO + image
            tag = f"{name}:{sha}"
            run(*docker, "pull", "--quiet", tag)
            obj = json.loads(
                run(*docker, "image", "inspect", tag, capture_output=True).stdout
            )[0]
            if obj["Config"]["Labels"]["org.opencontainers.image.revision"] != sha:
                raise ValueError("Image revision mismatch")
            digest = next(
                d for d in obj["RepoDigests"] if d.startswith(name + "@sha256:")
            )
            entries.append(f"{image.upper()}_IMAGE={digest}")
    return "\n".join(entries) + "\n"


def health(env, release="active.env"):
    url = "http://127.0.0.1:" + read(env / "plane.env")["PLANE_PORT"]
    for _ in range(90):
        try:
            with urllib.request.urlopen(url + "/api/instances/", timeout=5) as result:
                assert_instance = json.load(result)["instance"]["id"]
            with urllib.request.urlopen(url + "/live/health/", timeout=5) as result:
                live_ready = json.load(result).get("status") == "OK"
            with urllib.request.urlopen(url + "/", timeout=5) as result:
                if result.status == 200 and assert_instance and live_ready:
                    break
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(2)
    else:
        raise RuntimeError("Plane web or API not ready")
    running = (
        compose(
            env,
            "ps",
            "--status",
            "running",
            "--services",
            release=release,
            capture_output=True,
        )
        .stdout.decode()
        .split()
    )
    if set(DATA + APP) - set(running):
        raise RuntimeError("Missing Plane services")


def infrastructure(env, release):
    compose(
        env,
        "up",
        "-d",
        "--wait",
        "--wait-timeout",
        "180",
        "--no-recreate",
        *DATA,
        release=release,
    )


def stop_writers(env):
    compose(env, "stop", "proxy", "beat-worker")
    compose(env, "stop", "live")
    live = (
        compose(env, "ps", "-aq", "live", capture_output=True).stdout.strip().decode()
    )
    exit_code = run(
        "docker", "inspect", "-f", "{{.State.ExitCode}}", live, capture_output=True
    ).stdout.strip()
    if exit_code != b"0":
        raise RuntimeError("Live did not flush successfully")
    compose(env, "stop", "worker", "api")


def start(env, release="active.env"):
    compose(env, "up", "-d", "--no-deps", "--pull", "never", *APP, release=release)
    health(env, release)


def migrate(env, release):
    compose(env, "run", "--rm", "-T", "--no-deps", "migrator", release=release)


def stage(sha, token):
    ensure_space()
    available = int(
        re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]
    )
    if available < 4 * 1024**2:
        raise RuntimeError("Insufficient memory to start staging")
    write(STAGE / "candidate.env", resolve(sha, token))
    write(STAGE / "expires", str(int(time.time()) + 7200))
    (STAGE / "passed").unlink(missing_ok=True)
    if (STAGE / "active.env").exists():
        compose(STAGE, "stop", *APP)
    infrastructure(STAGE, "candidate.env")
    migrate(STAGE, "candidate.env")
    start(STAGE, "candidate.env")
    (STAGE / "candidate.env").replace(STAGE / "active.env")
    write(STAGE / "passed", sha)


def stop_stage():
    for filename in ("candidate.env", "active.env"):
        if (STAGE / filename).exists():
            compose(STAGE, "down", release=filename)
            break
    (STAGE / "expires").unlink(missing_ok=True)


def restic(*args, remote=False, **kwargs):
    env = dict(
        os.environ,
        RESTIC_PASSWORD_FILE=str(STATE / "restic.key"),
        RESTIC_REPOSITORY="/var/backups/plane-vps",
    )
    if remote:
        env.update(read(STATE / "offsite.env"))
        if not env["RESTIC_REPOSITORY"].startswith("s3:https://"):
            raise ValueError("Expected an HTTPS S3 repository")
    return run("restic", *args, env=env, **kwargs)


def db(env, *args, **kwargs):
    return compose(
        env,
        "exec",
        "-T",
        "-e",
        "PGHOST=/var/run/postgresql",
        "plane-db",
        *args,
        **kwargs,
    )


def query(env, sql):
    return db(
        env,
        "psql",
        "-XAt",
        "-U",
        "plane",
        "-d",
        "plane",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        sql,
        capture_output=True,
    ).stdout


def objects(env, direction, **kwargs):
    compose(
        env,
        "run",
        "--rm",
        "-T",
        "--no-deps",
        "-v",
        f"{ROOT}/objects.py:/objects.py:ro",
        "api",
        "python",
        "/objects.py",
        direction,
        **kwargs,
    )


def capture(folder):
    folder.mkdir(exist_ok=False)
    with (folder / "plane.dump").open("wb") as dump:
        db(PROD, "pg_dump", "-Fc", "-U", "plane", "plane", stdout=dump)
    with (folder / "plane.dump").open("rb") as dump:
        db(PROD, "pg_restore", "--list", stdin=dump, stdout=subprocess.DEVNULL)
    with (folder / "uploads.tar").open("wb") as stream:
        objects(PROD, "export", stdout=stream)
    shutil.copytree(
        ROOT, folder / "operations", ignore=shutil.ignore_patterns("__pycache__")
    )
    shutil.copytree(PROD, folder / "production")
    (folder / "counts").write_bytes(query(PROD, COUNTS))


COUNTS = "SELECT (SELECT count(*) FROM workspaces), (SELECT count(*) FROM pages), (SELECT count(*) FROM users)"


def store_snapshot(folder, tag):
    for offsite in [False, True] if (STATE / "offsite.env").exists() else [False]:
        restic("backup", "--host", "plane-prod", "--tag", tag, folder, remote=offsite)
        result = restic(
            "snapshots",
            "--host",
            "plane-prod",
            "--latest",
            "1",
            "--json",
            remote=offsite,
            capture_output=True,
        )
        latest = json.loads(result.stdout)[0]
        if str(folder) not in latest["paths"] or tag not in latest["tags"]:
            raise RuntimeError("Snapshot verification failed")
        print(
            "Verified snapshot", latest["short_id"], "offsite" if offsite else "local"
        )
    write(STATE / "last-backup", str(int(time.time())))


def backup(tag="daily"):
    ensure_space()
    if (PROD / "migration-pending").exists():
        raise RuntimeError("Inspect pending migration before running the backup")
    health(PROD)
    folder = STATE / "snapshot"
    try:
        try:
            stop_writers(PROD)
            capture(folder)
        finally:
            start(PROD)
        store_snapshot(folder, tag)
    finally:
        if folder.is_dir():
            shutil.rmtree(folder)


def schema():
    return query(PROD, "SELECT app,name FROM django_migrations ORDER BY app,name")


def promote(sha, rollback=False):
    ensure_space()
    active = PROD / "active.env"
    candidate = PROD / "candidate.env"
    if (PROD / "migration-pending").exists():
        raise RuntimeError("Inspect the previous migration before releasing again")
    if rollback:
        if schema() != (PROD / "previous.schema").read_bytes():
            raise RuntimeError("Blocked rollback across a database migration")
        source = PROD / "previous.env"
    else:
        source = STAGE / "active.env"
        if (STAGE / "passed").read_text() != sha or read(source)["RELEASE"] != sha:
            raise ValueError("Only the exact successful staged release can be promoted")
    if active.exists() and active.read_bytes() == source.read_bytes():
        health(PROD)
        return
    shutil.copyfile(source, candidate)
    for key, ref in read(candidate).items():
        if key.endswith("_IMAGE"):
            run("docker", "image", "inspect", ref, stdout=subprocess.DEVNULL)
    infrastructure(PROD, "candidate.env")
    pending = PROD / "migration-pending"
    if active.exists():
        health(PROD)
        folder = STATE / "snapshot"
        try:
            stop_writers(PROD)
            capture(folder)
            store_snapshot(folder, "pre-release")
            old_schema = schema()
        except Exception:
            start(PROD)
            raise
        finally:
            if folder.is_dir():
                shutil.rmtree(folder)
        write(pending, read(candidate)["RELEASE"])
    migrate(PROD, "candidate.env")
    start(PROD, "candidate.env")
    if active.exists():
        shutil.copyfile(active, PROD / "previous.env")
        (PROD / "previous.schema").write_bytes(old_schema)
    candidate.replace(active)
    pending.unlink(missing_ok=True)
    stop_stage()


def unused_tags(tags, kept):
    for tag in tags:
        for name in IMAGES:
            prefix = REPO + name + ":"
            if tag.startswith(prefix):
                sha = tag[len(prefix) :]
                if re.fullmatch("[0-9a-f]{40}", sha) and sha not in kept:
                    yield tag


def clean_images():
    kept = {
        read(path)["RELEASE"]
        for env in (STAGE, PROD)
        for path in env.glob("*.env")
        if path.name in {"active.env", "previous.env", "candidate.env"}
    }
    if not (PROD / "active.env").exists():
        return
    tags = (
        run(
            "docker",
            "image",
            "ls",
            "--format",
            "{{.Repository}}:{{.Tag}}",
            capture_output=True,
        )
        .stdout.decode()
        .splitlines()
    )
    for tag in unused_tags(tags, kept):
        run("docker", "image", "rm", tag)


def maintain():
    ensure_space()
    for remote in [False, True] if (STATE / "offsite.env").exists() else [False]:
        restic("check", remote=remote)
        restic(
            "forget",
            "--host",
            "plane-prod",
            "--keep-daily",
            "7",
            "--keep-weekly",
            "4",
            "--keep-monthly",
            "3",
            "--keep-within",
            "24h",
            "--prune",
            remote=remote,
        )


def drill():
    """Restore the last local snapshot without starting users, workers or public services."""
    ensure_space()
    restic("check", "--read-data")
    with tempfile.TemporaryDirectory(dir=STATE) as scratch:
        base = Path(scratch)
        restic("restore", "latest", "--host", "plane-prod", "--target", base)
        data = base / "var/lib/plane-vps/snapshot"
        env = base / ("drill-" + secrets.token_hex(5))
        env.mkdir()
        shutil.copyfile(data / "production/active.env", env / "active.env")
        values = read(data / "production/plane.env")
        values.update(
            PLANE_PORT="18082",
            WEB_URL="http://localhost:18082",
            CORS_ALLOWED_ORIGINS="http://localhost:18082",
            APP_DOMAIN="localhost",
        )
        for key in (
            "POSTGRES_PASSWORD",
            "AWS_SECRET_ACCESS_KEY",
            "RABBITMQ_PASSWORD",
            "LIVE_SERVER_SECRET_KEY",
        ):
            values[key] = secrets.token_hex(32)
        write(env / "plane.env", "".join(f"{k}={v}\n" for k, v in values.items()))
        try:
            compose(
                env,
                "up",
                "-d",
                "--wait",
                "--wait-timeout",
                "120",
                "plane-db",
                "plane-minio",
            )
            with (data / "plane.dump").open("rb") as dump:
                db(
                    env,
                    "pg_restore",
                    "--exit-on-error",
                    "-U",
                    "plane",
                    "-d",
                    "plane",
                    stdin=dump,
                )
            if query(env, COUNTS) != (data / "counts").read_bytes():
                raise RuntimeError("Restored workspace, user or page counts differ")
            compose(
                env,
                "run",
                "--rm",
                "-T",
                "--no-deps",
                "api",
                "python",
                "manage.py",
                "create_bucket",
            )
            with (data / "uploads.tar").open("rb") as archive:
                objects(env, "restore", stdin=archive)
            with (base / "roundtrip.tar").open("wb") as stream:
                objects(env, "export", stdout=stream)
            if not same_objects(data / "uploads.tar", base / "roundtrip.tar"):
                raise RuntimeError("Restored attachment content differs")
            print("Database and object restore verified")
        finally:
            if not re.fullmatch("drill-[0-9a-f]{10}", env.name):
                raise RuntimeError("Unsafe restore project")
            compose(env, "down", "--volumes")


def same_objects(original, restored):
    import hashlib
    import tarfile

    def manifest(path):
        result = {}
        with tarfile.open(path) as archive:
            for item in archive:
                digest = hashlib.sha256()
                with archive.extractfile(item) as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                result[item.pax_headers["plane.object"]] = digest.hexdigest()
        return result

    return manifest(original) == manifest(restored)


def main(action, sha="", request=None):
    os.umask(0o077)
    with (STATE / "operation.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if action == "stage":
            stage(sha, Path(request).read_bytes())
        elif action == "stop-stage":
            stop_stage()
        elif action == "expire":
            expiry = STAGE / "expires"
            if expiry.exists() and int(expiry.read_text()) <= time.time():
                stop_stage()
        elif action == "drill":
            drill()
        elif action == "status":
            health(PROD)
            if time.time() - int((STATE / "last-backup").read_text()) > 26 * 3600:
                raise RuntimeError("No verified production backup in 26 hours")
        elif action in ("promote", "rollback"):
            promote(sha, action == "rollback")
        elif action == "backup":
            backup()
            if datetime.date.today().weekday() == 6:
                maintain()
                if datetime.date.today().day <= 7:
                    drill()
                clean_images()
        else:
            raise ValueError("Unsupported operation")


if __name__ == "__main__":
    main(*sys.argv[1:])
