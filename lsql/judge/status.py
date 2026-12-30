"""
Copyright Enrique Martín <emartinm@ucm.es> 2026

Checks that Oracle and DES are working, to show their status in the statistics page
"""

import os
import subprocess  # nosec B404
import time
from dataclasses import dataclass, field
from pathlib import Path

import oracledb
from logzero import logger

from .des_driver import DesExecutor
from .exceptions import DESException, ExecutorException
from .oracle_driver import OracleExecutor

# Script that runs DES in a sandbox, and accepts --check
DES_SANDBOX = "des_sandbox.sh"
# Seconds. The script has its own timeout for DES, so this one is only a safeguard
DES_CHECK_TIMEOUT = 20


@dataclass
class ExecutorStatus:
    """Result of checking an executor. Its texts do not contain paths, users or addresses of the server"""

    available: bool = False
    version: str = ""
    sandboxed: bool | None = None  # None if it does not apply
    failures: list[str] = field(default_factory=list)  # Failed checks of the sandbox
    milliseconds: int = 0


def oracle_status():
    """Status of Oracle, executing a minimal query"""
    status = ExecutorStatus()
    try:
        status.version = OracleExecutor.get().check()
        status.available = True
    except (ExecutorException, oracledb.Error) as excp:
        logger.error("Oracle is not available: %s", excp)
    return status


def des_status():
    """Status of DES, analyzing a query. If DES runs in a sandbox, also checks that it is isolated"""
    if Path(os.environ["DES_BIN"]).name == DES_SANDBOX:
        return _des_sandbox_status()
    status = ExecutorStatus(sandboxed=False)
    try:
        messages = DesExecutor.get().get_des_messages_select("CREATE TABLE t (n INT)", "", "SELECT n FROM t WHERE 1=1")
        status.available = any("Tautological" in text for _, msgs in messages for _, text, _ in msgs)
    except DESException as excp:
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
