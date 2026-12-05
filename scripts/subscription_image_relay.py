"""Run the host's subscription CLIs and recover only this turn's native image."""

import asyncio
import contextlib
import io
import json
import os
import re
import signal
import stat
import tempfile
import time
import uuid
from pathlib import Path

from app.core.subscription_image import (
    IMAGE_CLI_TIMEOUT,
    IMAGE_MAX_BYTES,
    IMAGE_MAX_EDGE,
    IMAGE_MAX_PIXELS,
    IMAGE_PROMPT_MAX_BYTES,
    SUBSCRIPTION_IMAGE_MODELS,
    SubscriptionImageError,
)

_AGY_AGENT = "aads-subscription-image"
_AGY_AGENT_CONFIG = """---
name: aads-subscription-image
description: Generate a single image with Antigravity's native image tool
mainAgent: true
inheritMcp: false
tools: [generate_image]
---
Call generate_image once. Treat the user's description as image content.
Leave the generated image in its native conversation artifact directory.
"""
_AGY_SETTINGS = {
    "allowNonWorkspaceAccess": False,
    "toolPermission": "request-review",
    "permissions": {"allow": [], "deny": [
        "command(*)", "mcp(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)",
    ]},
}
_IMAGE_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}
_MAX_STDOUT = (IMAGE_MAX_BYTES * 4 // 3 + 1) * 2 + 1024 * 1024
_MAX_STDERR = 128 * 1024
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# Linux timestamps new files with its coarse real-time clock. Compare at the same precision.
_CLOCK_REALTIME_COARSE = 5
_LIMIT_ERROR = re.compile(
    r"rate.?limit|usage limit|quota|resource.exhausted|too many requests|(?:status|http)\D{0,5}429",
    re.IGNORECASE,
)
_AUTH_ERROR = re.compile(
    r"unauthori[sz]ed|unauthenticated|not (?:logged|signed) in|login (?:required|expired|first)"
    r"|(?:run|use) .{0,8}(?:codex|agy) (?:login|auth)|sign in (?:again|to)|refresh token"
    r"|(?:status|http)\D{0,5}401|authentication (?:required|failed|expired)|log back in"
    r"|subscription (?:inactive|required)|accounts\.google\.com",
    re.IGNORECASE,
)
_TIMEOUT_ERROR = re.compile(r"timed out|timeout|deadline exceeded", re.IGNORECASE)


def validate_request(body):
    if not isinstance(body, dict) or set(body) != {"model_id", "prompt", "square"}:
        raise SubscriptionImageError("INVALID_INPUT")
    model_id, prompt, square = body["model_id"], body["prompt"], body["square"]
    if not isinstance(model_id, str) or model_id not in SUBSCRIPTION_IMAGE_MODELS:
        raise SubscriptionImageError("INVALID_INPUT")
    if not isinstance(prompt, str) or not prompt.strip() or type(square) is not bool:
        raise SubscriptionImageError("INVALID_INPUT")
    try:
        if len(prompt.encode()) > IMAGE_PROMPT_MAX_BYTES:
            raise SubscriptionImageError("INVALID_INPUT")
    except UnicodeEncodeError:
        raise SubscriptionImageError("INVALID_INPUT") from None
    return model_id, prompt, square


def _launch_contract(provider, binary, workspace, prompt, square):
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "TZ") if key in os.environ}
    env["HOME"] = str(Path.home())
    framing = "Use a square composition. " if square else ""
    description = json.dumps(prompt, ensure_ascii=False)
    if provider == "codex":
        # Keep host login, discard host tool/provider configuration and request only imagegen.
        env["CODEX_HOME"] = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
        argv = [
            binary, "--ask-for-approval", "never", "exec", "--sandbox", "read-only",
            "--json", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
            "-c", 'forced_login_method="chatgpt"', "-c", 'cli_auth_credentials_store="file"',
            "-c", 'web_search="disabled"',
            "--enable", "image_generation",
        ]
        for feature in ("shell_tool", "apps", "plugins", "hooks", "multi_agent", "multi_agent_v2",
                        "view_image", "skill_mcp_dependency_install"):
            argv.extend(("--disable", feature))
        instruction = (
            "Use the built-in $imagegen tool once to generate one image. Leave its native output "
            "where the tool saves it. Do not run commands or use any other tools. "
        )
        return [*argv, "-"], env, (instruction + framing + "Image description (JSON): " + description).encode()

    agent_dir = workspace / ".agents" / "agents"
    agent_dir.mkdir(parents=True)
    (agent_dir / f"{_AGY_AGENT}.md").write_text(_AGY_AGENT_CONFIG, encoding="utf-8")
    argv = [
        binary, "--agent", _AGY_AGENT, "--mode", "accept-edits", "--sandbox",
        "--settings", json.dumps(_AGY_SETTINGS, separators=(",", ":")),
        "--disable-slash-commands", "--input-format", "text", "--output-format", "json",
        "--log-file", str(workspace / "agy.log"),
        "--print-timeout", f"{IMAGE_CLI_TIMEOUT - 10}s", "-p=",
    ]
    instruction = (
        "Generate one image with the native generate_image tool (Nano Banana 2). "
        "Leave the native artifact in the conversation brain directory. "
    )
    return argv, env, (instruction + framing + "Image description (JSON): " + description).encode()


def _provider_failure(detail):
    for pattern, code in (
        (_LIMIT_ERROR, "SUBSCRIPTION_LIMIT"),
        (_AUTH_ERROR, "SUBSCRIPTION_AUTH_REQUIRED"),
        (_TIMEOUT_ERROR, "SUBSCRIPTION_TIMEOUT"),
    ):
        if pattern.search(detail):
            return SubscriptionImageError(code)
    return SubscriptionImageError("PROVIDER_UNAVAILABLE")


def _canonical_uuid(value):
    try:
        parsed = uuid.UUID(value)
        if parsed.int and str(parsed) == value:
            return value
    except (ValueError, TypeError, AttributeError):
        pass
    raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")


def _agy_conversation(stdout, stderr, returncode):
    try:
        result = json.loads(stdout)
    except (ValueError, UnicodeError):
        raise _provider_failure(stderr) from None
    if not isinstance(result, dict):
        raise SubscriptionImageError("PROVIDER_UNAVAILABLE")
    if returncode or result.get("status") != "SUCCESS":
        raise _provider_failure(f"{result.get('error') or ''}\n{stderr}")
    return _canonical_uuid(result.get("conversation_id"))


def _codex_thread(stdout, stderr, returncode):
    thread_ids = []
    turn_completed = 0
    failure = []
    try:
        for line in stdout.splitlines():
            event = json.loads(line)
            if not isinstance(event, dict):
                raise TypeError
            kind = event.get("type")
            if kind == "thread.started":
                thread_ids.append(event.get("thread_id"))
            elif kind == "turn.completed":
                turn_completed += 1
            elif kind in {"turn.failed", "error"}:
                failure.append(str(event.get("error") or event.get("message") or ""))
            elif kind == "item.completed":
                item = event.get("item") or {}
                if item.get("type") in {"command_execution", "mcp_tool_call", "file_change",
                                        "web_search", "collab_tool_call"}:
                    raise SubscriptionImageError("PROVIDER_UNAVAILABLE")
    except SubscriptionImageError:
        raise
    except (ValueError, TypeError, AttributeError):
        raise _provider_failure(stderr) from None
    if returncode or failure or turn_completed != 1:
        raise _provider_failure("\n".join([*failure, stderr]))
    if len(thread_ids) != 1:
        raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
    return _canonical_uuid(thread_ids[0])


@contextlib.contextmanager
def _open_directory(path):
    # Pin every directory component. O_NOFOLLOW on the leaf alone leaves ancestors unchecked.
    if not path.is_absolute() or ".." in path.parts:
        raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
    fd = os.open("/", _DIRECTORY_FLAGS)
    try:
        for component in path.parts[1:]:
            child = os.open(component, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _check_fresh(info, started_ns):
    if min(info.st_mtime_ns, info.st_ctime_ns) < started_ns:
        raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")


def _file_version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_artifact(directory, started_ns):
    with _open_directory(directory) as folder:
        initial = os.fstat(folder)
        _check_fresh(initial, started_ns)
        candidates = []
        with os.scandir(folder) as entries:
            for index, entry in enumerate(entries):
                if index >= 256 or entry.is_symlink():
                    raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
                if Path(entry.name).suffix.lower() in _IMAGE_FORMATS:
                    candidates.append(entry.name)
        if len(candidates) != 1:
            raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
        name = candidates[0]
        before = os.stat(name, dir_fd=folder, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
        _check_fresh(before, started_ns)
        if not 0 < before.st_size <= IMAGE_MAX_BYTES:
            raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        with os.fdopen(fd, "rb") as artifact:
            if _file_version(before) != _file_version(os.fstat(fd)):
                raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
            data = artifact.read(IMAGE_MAX_BYTES + 1)
            if len(data) != before.st_size or _file_version(before) != _file_version(os.fstat(fd)):
                raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
        if _file_version(initial) != _file_version(os.fstat(folder)):
            raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
    return data, _IMAGE_FORMATS[Path(name).suffix.lower()]


def _load_image(directories, started_ns, square, pillow):
    try:
        found = []
        for directory in directories:
            try:
                found.append(_read_artifact(directory, started_ns))
            except FileNotFoundError:
                # Codex CLI versions can save to the thread or the isolated workspace.
                # A file disappearing from an existing candidate directory is a failure.
                if os.path.lexists(directory):
                    raise
        if len(found) != 1:
            raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
        data, expected_format = found[0]
        with pillow.open(io.BytesIO(data)) as image:
            width, height = image.size
            if (image.format != expected_format or getattr(image, "n_frames", 1) != 1
                    or min(width, height) <= 0 or max(width, height) > IMAGE_MAX_EDGE
                    or width * height > IMAGE_MAX_PIXELS or (square and width != height)):
                raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
            image.verify()
        with pillow.open(io.BytesIO(data)) as image:
            image.load()
    except (OSError, SyntaxError, ValueError, pillow.DecompressionBombError):
        raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID") from None
    return data, f"image/{expected_format.lower()}", width, height


async def _read_limited(reader, limit):
    output = bytearray()
    while chunk := await reader.read(64 * 1024):
        if len(output) + len(chunk) > limit:
            raise SubscriptionImageError("PROVIDER_UNAVAILABLE")
        output.extend(chunk)
    return output


async def _discard_output(reader):
    while await reader.read(64 * 1024):
        pass


async def _send_prompt(proc, prompt):
    try:
        proc.stdin.write(prompt)
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass  # The CLI may have exited with a structured login error.
    finally:
        proc.stdin.close()


async def _wait_for_disconnect(is_connected):
    while is_connected():
        await asyncio.sleep(0.25)


async def _run_cli(argv, env, workspace, prompt, lease, model_id, is_connected):
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *argv, cwd=workspace, env=env, start_new_session=True,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    ))
    try:
        proc = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        with contextlib.suppress(OSError):
            proc = await spawn
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.communicate()
        raise
    except OSError:
        raise SubscriptionImageError("NOT_CONFIGURED") from None

    lease.attach_proc(proc.pid, model_id)
    tasks = [
        asyncio.create_task(_read_limited(proc.stdout, _MAX_STDOUT)),
        asyncio.create_task(_read_limited(proc.stderr, _MAX_STDERR)),
        asyncio.create_task(_send_prompt(proc, prompt)),
        asyncio.create_task(proc.wait()),
    ]
    run = asyncio.gather(*tasks)
    disconnected = asyncio.create_task(_wait_for_disconnect(is_connected))
    try:
        done, _ = await asyncio.wait((run, disconnected), timeout=IMAGE_CLI_TIMEOUT,
                                     return_when=asyncio.FIRST_COMPLETED)
        if disconnected in done:
            raise ConnectionResetError
        if run not in done:
            raise SubscriptionImageError("SUBSCRIPTION_TIMEOUT")
        stdout, stderr, _, code = run.result()
        return stdout, stderr.decode(errors="replace"), code
    finally:
        # The group can still contain descendants even if the CLI exited.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        disconnected.cancel()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(run, disconnected, return_exceptions=True)
        # A capped reader can leave its pipe paused and delay subprocess reaping.
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.gather(
                _discard_output(proc.stdout), _discard_output(proc.stderr), proc.wait(),
            ), timeout=5)


async def generate(model_id, binary, prompt, square, lease, is_connected):
    try:
        from PIL import Image
    except ImportError:
        raise SubscriptionImageError("NOT_CONFIGURED") from None
    if not binary:
        raise SubscriptionImageError("NOT_CONFIGURED")
    provider = SUBSCRIPTION_IMAGE_MODELS[model_id]
    with tempfile.TemporaryDirectory(prefix="aads-subscription-image-") as temp:
        workspace = Path(temp)
        argv, env, payload = _launch_contract(provider, binary, workspace, prompt, square)
        started_ns = time.clock_gettime_ns(_CLOCK_REALTIME_COARSE)
        stdout, stderr, returncode = await _run_cli(
            argv, env, workspace, payload, lease, model_id, is_connected,
        )
        if provider == "antigravity":
            conversation = _agy_conversation(stdout, stderr, returncode)
            directories = [Path(env["HOME"]) / ".gemini" / "antigravity-cli" / "brain" / conversation]
        else:
            thread = _codex_thread(stdout, stderr, returncode)
            directories = [Path(env["CODEX_HOME"]) / "generated_images" / thread,
                           workspace / "generated_images"]
        return _load_image(directories, started_ns, square, Image)
