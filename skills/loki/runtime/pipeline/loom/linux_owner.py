"""Fixed private sockets for the Docker provider and its isolated browser."""

from __future__ import annotations

import os

from pathlib import Path

import sys

ROLE_ENV = "CHZZ_LINUX_AUTOMATION_OWNER"

DATA = Path("/cva-data")

SOURCE = Path("/cva/source")

def is_linux_owner(root=None):
    """Only a deliberately initialized product installation may run local workers."""
    if os.environ.get(ROLE_ENV) != "owner":
        return False
    from ..local_install import installation
    if (sys.platform != "linux" or os.geteuid() != 1000 or os.environ.get("LOOM_APP_MODE")
            or os.environ.get("CHZZ_LOOM_HOST_PROVIDER_BRIDGE", "0") != "0"
            or os.environ.get("CHZZ_CVA_LOCAL_ROOT") != str(DATA)
            or os.environ.get("CHZZ_RUNTIME_DATA_ROOT") != str(DATA)
            or Path(__file__).resolve().parents[2] != SOURCE
            or root is not None and Path(root) != DATA):
        raise ValueError("linux_automation_owner_identity_invalid")
    installation(DATA, code_root=SOURCE)
    return True
