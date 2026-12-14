"""Local-only Docker invocation helpers."""

import os
import subprocess


def docker(*args: str, password: str | None = None, variable: str = "MSSQL_SA_PASSWORD") -> str:
    """Keep the generated password out of command arguments and diagnostic output."""
    env = os.environ.copy()
    if password:
        env[variable] = password
    result = subprocess.run(["docker", *args], capture_output=True, text=True, env=env)
    if result.returncode:
        raise ValueError(f"Docker {args[0]} failed. Check the local Linux engine and image.")
    return result.stdout.strip()
