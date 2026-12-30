"""
Copyright Enrique Martín <emartinm@ucm.es> 2026

Checks that Oracle and DES are working, to show their status in the statistics page
"""

import os
import re
import subprocess  # nosec B404
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import oracledb
from logzero import logger

from .des_driver import execute_des_script
from .exceptions import DESException, ExecutorException
from .oracle_driver import OracleExecutor

# Script that runs DES in a sandbox, and accepts --check
DES_SANDBOX = "des_sandbox.sh"
# Seconds. The script has its own timeout for DES, so this one is only a safeguard
DES_CHECK_TIMEOUT = 20
# Input of DES to check it without the sandbox: shows its version and analyzes a query with a warning
DES_CHECK_SCRIPT = """/tapi /version
/tapi CREATE TABLE t (n INT)
/tapi /mparse
SELECT n FROM t WHERE 1=1
$eot
"""


@dataclass
class ExecutorStatus:
    """Result of checking an executor. Its texts do not contain paths, users or addresses of the server"""

    available: bool = False
    version: str = ""
    mode: str = ""  # Mode of oracledb: thin (without the Oracle Client libraries) or thick
    sandboxed: bool | None = None  # None if it does not apply
    failures: list[str] = field(default_factory=list)  # Failed checks of the sandbox
    milliseconds: int = 0


def oracle_status():
    """Status of Oracle, executing a minimal query"""
    status = ExecutorStatus()
    try:
        status.version = OracleExecutor.get().check()
        status.mode = "thin" if oracledb.is_thin_mode() else "thick"
        status.available = True
    except (ExecutorException, oracledb.Error) as excp:
        logger.error("Oracle is not available: %s", excp)
    return status


def des_version(output):
    """Version of DES in its output, like 'DES Devel 2026/03/10', without the time. Empty if it does not appear"""
    match = re.search(r"DES version (.+?)( \d+:\d+:\d+)?\.?$", output, re.MULTILINE)
    return f"DES {match[1]}" if match else ""


def des_status():
    """Status of DES, analyzing a query. If DES runs in a sandbox, also checks that it is isolated"""
    if Path(os.environ["DES_BIN"]).name == DES_SANDBOX:
        return _des_sandbox_status()
    status = ExecutorStatus(sandboxed=False)
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf8", prefix="des_checker_") as script:
            script.write(DES_CHECK_SCRIPT)
            script.flush()
            output = execute_des_script(script.name)
        status.version = des_version(output)
        status.available = "Tautological condition" in output
    except (DESException, OSError) as excp:
        logger.error("DES is not available: %s", excp)
    return status


def _des_sandbox_status():
    """Status of DES according to the check of the sandbox script, which prints a line OK or FALLO for each check"""
    status = ExecutorStatus(sandboxed=True)
    try:
        check = subprocess.run(  # nosec B603
            [os.environ["DES_BIN"], "--check"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=DES_CHECK_TIMEOUT,
            check=False,
            encoding="utf8",
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired) as excp:
        logger.error("The DES sandbox cannot be checked: %s", excp)
        return status
    status.version = des_version(check.stdout)
    status.available = check.returncode == 0
    if not status.available:
        logger.error("The check of the DES sandbox failed:\n%s", check.stdout)
        # The details after ":" are only for the log
        lines = [line.removeprefix("FALLO") for line in check.stdout.splitlines() if line.startswith("FALLO")]
        status.failures = [line.split(":")[0].strip() for line in lines]
    return status


CHECKS = {"oracle": oracle_status, "des": des_status}


def executor_status(name):
    """Status of the executor 'name' (a key of CHECKS), with the time needed to check it"""
    start = time.monotonic()
    status = CHECKS[name]()
    status.milliseconds = round((time.monotonic() - start) * 1000)
    return status
