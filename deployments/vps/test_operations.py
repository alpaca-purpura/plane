# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import manage


class OperationsTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.state = Path(scratch.name)
        self.prod = self.state / "prod"
        self.stage = self.state / "stage"
        self.prod.mkdir()
        self.stage.mkdir()
        override = patch.multiple(
            manage, STATE=self.state, PROD=self.prod, STAGE=self.stage
        )
        override.start()
        self.addCleanup(override.stop)

    def test_first_health_check_uses_candidate_and_checks_live(self):
        (self.stage / "plane.env").write_text("PLANE_PORT=18080")
        responses = [
            io.BytesIO(b'{"instance":{"id":"ready"}}'),
            io.BytesIO(b'{"status":"OK"}'),
            io.BytesIO(),
        ]
        responses[-1].status = 200
        with (
            patch.object(
                manage.urllib.request, "urlopen", side_effect=responses
            ) as request,
            patch.object(manage, "compose") as compose,
        ):
            compose.return_value.stdout = " ".join(manage.APP + manage.DATA).encode()
            manage.health(self.stage, "candidate.env")
            self.assertEqual(compose.call_args.kwargs["release"], "candidate.env")
            self.assertEqual(
                request.call_args_list[1].args[0], "http://127.0.0.1:18080/live/health/"
            )

    def test_production_never_uses_staging_storage(self):
        with patch.object(manage, "run") as run:
            manage.compose(self.stage, "config")
            self.assertNotIn(manage.ROOT / "production.yml", run.call_args.args)
            manage.compose(self.prod, "config")
            self.assertIn(manage.ROOT / "production.yml", run.call_args.args)
            self.assertNotIn(manage.ROOT / "public.yml", run.call_args.args)
            self.assertNotIn(self.stage / "plane.env", run.call_args.args)

    def test_wrong_sha_does_not_touch_production(self):
        (self.stage / "passed").write_text("1" * 40)
        with (
            patch.object(manage, "ensure_space"),
            patch.object(manage, "compose") as launch,
        ):
            with self.assertRaises(ValueError):
                manage.promote("2" * 40)
            launch.assert_not_called()

    def test_failed_backup_prevents_migration_and_restarts_original(self):
        (self.prod / "active.env").write_text("RELEASE=original")
        (self.stage / "passed").write_text("new")
        (self.stage / "active.env").write_text("RELEASE=new")
        mocks = {
            k: Mock()
            for k in (
                "ensure_space",
                "health",
                "infrastructure",
                "stop_writers",
                "capture",
                "start",
                "migrate",
                "store_snapshot",
            )
        }
        mocks["store_snapshot"].side_effect = OSError("unreachable")
        with patch.multiple(manage, **mocks), self.assertRaises(OSError):
            manage.promote("new")
        mocks["start"].assert_called_once_with(self.prod)
        mocks["migrate"].assert_not_called()
        self.assertEqual(manage.read(self.prod / "active.env")["RELEASE"], "original")

    def test_migration_blocks_rollback(self):
        (self.prod / "previous.schema").write_bytes(b"older")
        with (
            patch.object(manage, "ensure_space"),
            patch.object(manage, "schema", return_value=b"new"),
            self.assertRaisesRegex(RuntimeError, "Blocked rollback"),
        ):
            manage.promote("", rollback=True)

    def test_failed_daily_capture_resumes_service(self):
        with (
            patch.object(manage, "ensure_space"),
            patch.object(manage, "health"),
            patch.object(manage, "stop_writers"),
            patch.object(manage, "capture", side_effect=ValueError),
            patch.object(manage, "start") as resume,
        ):
            with self.assertRaises(ValueError):
                manage.backup()
            resume.assert_called_once_with(self.prod)

    def test_cleanup_preserves_active_release_and_other_projects(self):
        keep = "1" * 40
        old = "2" * 40
        selected = manage.REPO + "web:" + old
        tags = [
            selected,
            manage.REPO + "web:" + keep,
            manage.REPO + "admin:latest",
            "other:" + old,
            manage.REPO + "unrelated:" + old,
        ]
        self.assertEqual(list(manage.unused_tags(tags, {keep})), [selected])

    def test_ssh_command_rejects_invalid_input_before_launch(self):
        for request in ["promote\n../../bad\n\n", "shell\n\n\n", "backup\nextra\n\n"]:
            result = subprocess.run(
                [Path(__file__).with_name("dispatch").resolve()],
                input=request,
                check=False,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)

    def test_object_roundtrip_and_nonempty_guard(self):
        with patch.dict(sys.modules, {"boto3": Mock(), "botocore.config": Mock()}):
            import objects
        client = Mock()
        name = "workspace/images/ü.png"
        client.get_paginator.return_value.paginate.return_value = [
            {"Contents": [{"Key": name, "ETag": "123"}]}
        ]
        client.get_object.return_value = {
            "Body": io.BytesIO(b"test"),
            "ContentLength": 4,
            "ContentType": "image/png",
        }
        archive = io.BytesIO()
        objects.export_bucket(client, "uploads", archive)
        archive.seek(0)
        client.list_objects_v2.return_value = {"KeyCount": 1}
        with self.assertRaises(ValueError):
            objects.import_bucket(client, "recovered", archive)
        client.list_objects_v2.return_value = {"KeyCount": 0}
        received = []
        client.upload_fileobj.side_effect = lambda f, b, k, ExtraArgs: received.append(
            (k, f.read(), ExtraArgs)
        )
        objects.import_bucket(client, "recovered", archive)
        self.assertEqual(received, [(name, b"test", {"ContentType": "image/png"})])


if __name__ == "__main__":
    unittest.main()
