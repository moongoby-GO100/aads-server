"""OpenSSH connection reuse with a direct retry on mux setup errors."""

import asyncio
import os
import re
from collections.abc import Sequence
from subprocess import CompletedProcess

_MUX_OPTIONS = (
    "-o", "ControlMaster=auto",
    "-o", "ControlPath=/tmp/aads-ssh-cm-%C",
    "-o", "ControlPersist=120",
)
_DIRECT_OPTIONS = ("-o", "ControlMaster=no", "-o", "ControlPath=none")
_MUX_ERROR = re.compile(
    rb"^(?:(?:debug[123]|ssh): )?(?:mux_client_request_session|ControlSocket|Control socket connect)\b",
    re.IGNORECASE | re.MULTILINE,
)


def ssh_mux_opts() -> list[str]:
    return [] if os.getenv("AADS_SSH_MUX") == "0" else list(_MUX_OPTIONS)


async def run_ssh(
    args: Sequence[str], *, timeout: float, multiplex: bool = True,
) -> CompletedProcess[bytes]:
    """Run SSH without stdin, sharing one time budget across both attempts."""
    options = ssh_mux_opts() if multiplex else []

    async def run(ssh_options: Sequence[str]) -> CompletedProcess[bytes]:
        argv = ["ssh", "-n", *ssh_options, *args]
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await proc.communicate()
        except asyncio.CancelledError:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.communicate()
            raise
        return CompletedProcess(argv, proc.returncode, stdout, stderr)

    async with asyncio.timeout(timeout):
        result = await run(options)
        if options and result.returncode == 255 and _MUX_ERROR.search(result.stderr):
            return await run(_DIRECT_OPTIONS)
        return result
