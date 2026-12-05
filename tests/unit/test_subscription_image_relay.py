import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from app.core.subscription_image import SUBSCRIPTION_IMAGE_MODELS, SubscriptionImageError
from scripts import claude_relay_server as relay
from scripts import subscription_image_relay as images


def _write_image(path, *, size=(24, 24), color="red"):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return path.read_bytes()


@pytest.mark.parametrize("model_id,workspace_output", [
    ("codex-gpt-image-2", False),
    ("codex-gpt-image-2", True),
    ("agy-nano-banana-2", False),
])
async def test_native_artifacts_are_isolated_by_invocation(model_id, workspace_output, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    for key in ("OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_RELAY_SHARED_SECRET"):
        monkeypatch.setenv(key, "fixture-secret")
    provider = SUBSCRIPTION_IMAGE_MODELS[model_id]
    entered = asyncio.Event()
    expected = {}
    workspaces = set()

    async def run(argv, env, workspace, prompt, lease, selected_model, connected):
        assert selected_model == model_id
        assert "fixture-secret" not in env.values()
        assert "red" not in argv and "blue" not in argv
        assert workspace not in workspaces
        workspaces.add(workspace)
        identity = str(uuid.uuid4())
        color = "red" if b'"red"' in prompt else "blue"
        if provider == "codex":
            assert argv[argv.index("--sandbox") + 1] == "read-only"
            assert "--ignore-user-config" in argv and 'forced_login_method="chatgpt"' in argv
            assert "shell_tool" in argv and "--json" in argv
            folder = (
                workspace / "generated_images" if workspace_output
                else Path(env["CODEX_HOME"]) / "generated_images" / identity
            )
            expected[color] = _write_image(folder / "result.png", color=color)
            events = [{"type": "thread.started", "thread_id": identity}, {"type": "turn.completed"}]
            stdout = "\n".join(map(json.dumps, events))
        else:
            assert argv[argv.index("--mode") + 1] == "accept-edits" and "--sandbox" in argv
            assert argv[argv.index("--output-format") + 1] == "json"
            assert json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"][:2] == [
                "command(*)", "mcp(*)",
            ]
            agent = next((workspace / ".agents" / "agents").glob("*.md")).read_text()
            assert "tools: [generate_image]" in agent and "inheritMcp: false" in agent
            folder = tmp_path / ".gemini" / "antigravity-cli" / "brain" / identity
            expected[color] = _write_image(folder / "result.jpg", color=color)
            stdout = json.dumps({
                "status": "SUCCESS", "conversation_id": identity,
                "denied_actions": ["command/Bash"], "response": "/tmp/untrusted-path.jpg",
            })
        if len(workspaces) == 2:
            entered.set()
        await asyncio.wait_for(entered.wait(), timeout=2)
        return stdout.encode(), "", 0

    monkeypatch.setattr(images, "_run_cli", run)
    results = await asyncio.gather(*(
        images.generate(model_id, provider, color, True, None, lambda: True)
        for color in ("red", "blue")
    ))
    mime = "image/png" if provider == "codex" else "image/jpeg"
    assert results == [(expected[color], mime, 24, 24) for color in ("red", "blue")]
    assert all(not directory.exists() for directory in workspaces)


@pytest.mark.parametrize("case", [
    "missing", "multiple", "directory_symlink", "ancestor_symlink", "file_symlink",
    "open_time_symlink", "hardlink", "stale", "corrupt", "wrong_format", "oversize",
    "too_wide", "non_square", "outside_scope", "invalid_uuid", "nested_id",
])
async def test_agy_success_requires_one_fresh_decodable_in_scope_image(case, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    brain = tmp_path / ".gemini" / "antigravity-cli" / "brain"
    conversation = str(uuid.uuid4())
    folder = brain / conversation
    artifact = folder / "result.jpg"

    async def run(*args):
        if case == "outside_scope":
            _write_image(brain / str(uuid.uuid4()) / "result.jpg")
        elif case == "ancestor_symlink":
            target = tmp_path / "other-brain"
            _write_image(target / conversation / "result.jpg")
            brain.parent.mkdir(parents=True)
            brain.symlink_to(target, target_is_directory=True)
        elif case == "directory_symlink":
            _write_image(tmp_path / "elsewhere" / "result.jpg")
            brain.mkdir(parents=True)
            folder.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
        elif case in {"file_symlink", "hardlink", "open_time_symlink"}:
            target = tmp_path / "elsewhere.jpg"
            _write_image(target)
            if case == "open_time_symlink":
                _write_image(artifact)
                real_open = os.open

                def swap_at_open(name, *args, **kwargs):
                    if name == "result.jpg":
                        artifact.unlink()
                        artifact.symlink_to(target)
                    return real_open(name, *args, **kwargs)

                monkeypatch.setattr(images.os, "open", swap_at_open)
            else:
                folder.mkdir(parents=True)
                if case == "hardlink":
                    os.link(target, artifact)
                else:
                    artifact.symlink_to(target)
        elif case not in {"invalid_uuid", "nested_id", "missing"}:
            size = {"too_wide": (4097, 16), "non_square": (24, 32)}.get(case, (24, 24))
            _write_image(artifact, size=size)
            if case == "multiple":
                _write_image(folder / "second.png")
            elif case == "stale":
                old = time.time_ns() - 10_000_000_000
                os.utime(artifact, ns=(old, old))
            elif case == "corrupt":
                artifact.write_bytes(b"\xff\xd8\xffbroken")
            elif case == "wrong_format":
                Image.new("RGB", (24, 24)).save(artifact, format="PNG")
            elif case == "oversize":
                with artifact.open("wb") as file:
                    file.truncate(images.IMAGE_MAX_BYTES + 1)
        result = {"status": "SUCCESS", "response": str(artifact)}
        if case == "nested_id":
            result["result"] = {"conversation_id": conversation}
        else:
            result["conversation_id"] = "../escape" if case == "invalid_uuid" else conversation
        return json.dumps(result).encode(), "", 0

    monkeypatch.setattr(images, "_run_cli", run)
    with pytest.raises(SubscriptionImageError) as caught:
        await images.generate("agy-nano-banana-2", "agy", "text", True, None, lambda: True)
    assert caught.value.code == "SUBSCRIPTION_ARTIFACT_INVALID"


@pytest.mark.parametrize("detail,code", [
    ("not logged in", "SUBSCRIPTION_AUTH_REQUIRED"),
    ("RESOURCE_EXHAUSTED", "SUBSCRIPTION_LIMIT"),
    ("deadline exceeded", "SUBSCRIPTION_TIMEOUT"),
])
@pytest.mark.parametrize("provider", ["codex", "antigravity"])
def test_cli_failures_return_safe_error_codes(detail, code, provider):
    if provider == "codex":
        parse = images._codex_thread
        result = {"type": "turn.failed", "error": {"message": detail}}
    else:
        parse = images._agy_conversation
        result = {"status": "ERROR", "error": detail}
    with pytest.raises(SubscriptionImageError) as caught:
        parse(json.dumps(result).encode(), "/home/sensitive/path", 1)
    assert caught.value.code == code
    assert "/home" not in str(caught.value)


@pytest.mark.parametrize("condition", ["unauthenticated", "draining", "invalid_fields", "ok"])
async def test_host_endpoint_auth_drain_and_existing_lease(condition, monkeypatch):
    calls = []
    monkeypatch.setattr(relay, "_load_relay_secret", lambda: "fixture")
    monkeypatch.setattr(relay, "_DRAINING", condition == "draining")
    monkeypatch.setattr(relay, "_semaphore", asyncio.Semaphore(3))
    monkeypatch.setattr(relay, "_RELAY_MIN_AVAILABLE_BY_RELAY", {"claude": 1, "antigravity": 1})
    monkeypatch.setattr(relay, "_ACTIVE_LEASES", dict.fromkeys(("claude", "codex", "antigravity"), 0))
    monkeypatch.setattr(relay, "_LEASE_REGISTRY", {})
    monkeypatch.setattr(relay, "_LEASE_ID_COUNTER", 0)
    monkeypatch.setattr(relay, "_RELAY_ACQUIRE_METRICS", {})
    body = {"model_id": "codex-gpt-image-2", "prompt": "fixture", "square": True}
    if condition == "invalid_fields":
        body["conversation_id"] = str(uuid.uuid4())

    async def generate(model, binary, prompt, square, lease, is_connected):
        assert relay._ACTIVE_LEASES["codex"] == 1 and lease._lease_id in relay._LEASE_REGISTRY
        calls.append(model)
        return b"image-fixture", "image/png", 24, 24

    async def request_json():
        return body

    monkeypatch.setattr(images, "generate", generate)
    request = SimpleNamespace(
        path="/subscription-image", content_length=100, json=request_json,
        transport=SimpleNamespace(is_closing=lambda: False),
        headers={"X-Claude-Relay-Secret": "wrong" if condition == "unauthenticated" else "fixture"},
    )
    if condition == "draining":
        with pytest.raises(relay.web.HTTPServiceUnavailable):
            await relay.relay_secret_middleware(request, relay.handle_subscription_image)
    else:
        response = await relay.relay_secret_middleware(request, relay.handle_subscription_image)
        assert response.status == {"unauthenticated": 403, "invalid_fields": 400, "ok": 200}[condition]
        if condition == "ok":
            assert response.body == b"image-fixture" and response.headers["X-Image-Width"] == "24"
    assert calls == (["codex-gpt-image-2"] if condition == "ok" else [])
    assert relay._ACTIVE_LEASES["codex"] == 0 and not relay._LEASE_REGISTRY
    assert relay._semaphore._value == 3


async def test_cancelling_image_lease_wait_does_not_consume_shared_slot(monkeypatch):
    sem = asyncio.Semaphore(0)
    monkeypatch.setattr(relay, "_semaphore", sem)
    monkeypatch.setattr(relay, "_DRAINING", False)
    monkeypatch.setattr(relay, "_RELAY_ACQUIRE_METRICS", {})
    waiting = asyncio.create_task(relay._SemaphoreLease(sem, 20, "codex", "").__aenter__())
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    sem.release()
    await asyncio.sleep(0)
    assert sem._value == 1


@pytest.mark.parametrize("condition", ["timeout", "disconnected", "oversized_stdout"])
async def test_cli_group_is_reaped_after_interruption(condition, monkeypatch, tmp_path):
    stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
    exited = asyncio.Event()
    group_stops = []
    attachments = []

    async def wait():
        await exited.wait()
        return -9

    async def drain():
        pass

    proc = SimpleNamespace(
        pid=123, stdout=stdout, stderr=stderr, wait=wait,
        stdin=SimpleNamespace(write=lambda data: None, drain=drain, close=lambda: None),
    )

    async def spawn(*args, **kwargs):
        assert kwargs["start_new_session"] is True
        if condition == "oversized_stdout":
            stdout.feed_data(b"x" * 33)
        return proc

    def stop_group(pid, signal):
        group_stops.append(pid)
        stdout.feed_eof()
        stderr.feed_eof()
        exited.set()

    monkeypatch.setattr(images.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(images.os, "killpg", stop_group)
    monkeypatch.setattr(images, "_MAX_STDOUT", 32)
    monkeypatch.setattr(images, "IMAGE_CLI_TIMEOUT", 0.05)
    expected = ConnectionResetError if condition == "disconnected" else SubscriptionImageError
    with pytest.raises(expected) as caught:
        await images._run_cli(
            ["agy"], {}, tmp_path, b"prompt",
            SimpleNamespace(attach_proc=lambda pid, model: attachments.append((pid, model))),
            "agy-nano-banana-2", lambda: condition != "disconnected",
        )
    if condition != "disconnected":
        assert caught.value.code == {
            "timeout": "SUBSCRIPTION_TIMEOUT", "oversized_stdout": "PROVIDER_UNAVAILABLE",
        }[condition]
    assert group_stops == [123] and attachments == [(123, "agy-nano-banana-2")]
