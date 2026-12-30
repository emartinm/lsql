"""
Copyright Enrique Martín <emartinm@ucm.es> 2026

Unit tests for the status of the executors
"""

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import oracledb
from django.test import Client, TestCase
from django.urls import reverse

from judge import status
from judge.oracle_driver import gestor_timeout_ms
from judge.tests.test_common import create_superuser, create_user


class StatusTest(TestCase):
    """Tests for the status of Oracle and DES"""

    def fake_des(self, script, name=status.DES_SANDBOX):
        """Uses a shell script instead of DES during the test"""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / name
        path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf8")
        path.chmod(0o700)
        environ = patch.dict(os.environ, {"DES_BIN": str(path)})
        environ.start()
        self.addCleanup(environ.stop)

    def test_oracle(self):
        """Oracle is available, and its connections have a time limit"""
        oracle = status.executor_status("oracle")
        self.assertTrue(oracle.available)
        self.assertRegex(oracle.version, r"^Oracle \d+\.")
        self.assertEqual(oracle.mode, "thin")
        self.assertIsNone(oracle.sandboxed)
        pool = status.OracleExecutor.get().connection_pool
        self.assertEqual(pool.busy, 0)
        with pool.acquire() as connection:
            self.assertEqual(connection.call_timeout, gestor_timeout_ms())

    def test_oracle_not_available(self):
        """Errors when connecting to Oracle"""
        with patch.object(status.OracleExecutor, "get", side_effect=oracledb.DatabaseError("ORA-12541")):
            self.assertFalse(status.executor_status("oracle").available)

    def test_des(self):
        """DES without sandbox"""
        self.fake_des(f'exec "{os.environ["DES_BIN"]}"', name="des_start")
        des = status.executor_status("des")
        self.assertTrue(des.available)
        self.assertRegex(des.version, r"^DES \S+")
        self.assertIs(des.sandboxed, False)
        self.assertGreater(des.milliseconds, 0)

    def test_des_not_available(self):
        """DES without sandbox that does not work"""
        self.fake_des("exit 1", name="des_start")
        self.assertFalse(status.executor_status("des").available)

    def test_des_sandbox(self):
        """All the checks of the sandbox are correct"""
        version = "DES version 6.10 2026/11/02 9:01:03."
        self.fake_des(f'[ "$1" = --check ] && echo "OK     DES analiza una consulta: {version}"')
        des = status.executor_status("des")
        self.assertTrue(des.available)
        self.assertEqual(des.version, "DES 6.10 2026/11/02")
        self.assertTrue(des.sandboxed)
        self.assertEqual(des.failures, [])

    def test_des_sandbox_failure(self):
        """Shows the failed checks without the details of the server"""
        self.fake_des('echo "OK     Uno"; echo "FALLO  Sin red: interfaces lo eth0"; echo "FALLO  Dos"; exit 1')
        des = status.executor_status("des")
        self.assertFalse(des.available)
        self.assertEqual(des.failures, ["Sin red", "Dos"])
        self.assertEqual(des.version, "")

    def test_des_sandbox_not_executable(self):
        """The script of the sandbox does not exist"""
        with patch.dict(os.environ, {"DES_BIN": f"/no/existe/{status.DES_SANDBOX}"}):
            self.assertFalse(status.executor_status("des").available)

    def test_view(self):
        """Only staff can see the status"""
        client = Client()
        create_superuser("0000", username="staff")
        create_user("5555", "pepe")
        url = reverse("judge:statistics_executor", args=["des"])
        client.login(username="pepe", password="5555")  # nosec B106
        self.assertEqual(client.get(url).status_code, 302)
        client.login(username="staff", password="0000")  # nosec B106
        self.assertContains(client.get(reverse("judge:statistics_submissions")), f'data-status="{url}"')
        self.assertEqual(client.get(reverse("judge:statistics_executor", args=["otro"])).status_code, 404)
        self.fake_des("exit 0")
        response = client.get(url)
        self.assertContains(response, "Disponible")
        self.assertContains(response, "aislado con bubblewrap")
        self.fake_des('echo "FALLO  Sin red: interfaces eth0"; exit 1')
        response = client.get(url)
        self.assertContains(response, "No disponible")
        self.assertContains(response, "«Sin red»")
        self.assertNotContains(response, "eth0")
