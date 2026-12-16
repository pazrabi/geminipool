"""Runs agent tasks with Antigravity CLI or Codex CLI."""

from __future__ import annotations

import asyncio
import json
import os
import selectors
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from pool import RunResult
from pool_rules import CODEX_DEFAULT_MODEL, CODEX_MODEL_PREFIX

AGY_BIN = os.environ.get("AGY_BIN", "agy")
CODEX_BIN = os.environ.get("CODEX_BIN", "/opt/pool-bin/codex")


def account_quota(env: dict[str, str]) -> tuple[bool, str]:
    if "CODEX_HOME" not in env:
        return agy_quota(env)
    try:
        with _codex_rpc(env) as request:
            identity = request(1, "account/read", {"refreshToken": False})
            if identity is None:
                return False, "Не удалось проверить вход в Codex CLI."
            account = identity.get("account") or {}
            if account.get("type") != "chatgpt":
                return False, "Authentication required: войдите в Codex через аккаунт ChatGPT."
            limits = request(2, "account/rateLimits/read")
            if limits is None:
                return False, "Не удалось получить лимиты ChatGPT."
            email = account.get("email")
            return True, json.dumps({"email": email if isinstance(email, str) else None,
                                     "rows": _codex_limit_rows(limits)}, ensure_ascii=False)
    except (OSError, TimeoutError, ValueError):
        return False, "Не удалось получить лимиты от Codex CLI."


@contextmanager
def _codex_rpc(env: dict[str, str]):
    with subprocess.Popen([CODEX_BIN, "app-server", "--listen", "stdio://"], cwd=env["HOME"], env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            with _codex_requests(proc) as request:
                yield request
        finally:
            proc.kill()


@contextmanager
def _codex_requests(proc: subprocess.Popen):
    deadline = time.monotonic() + 15
    pending = b""
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)

        def send(message):
            proc.stdin.write(json.dumps(message).encode() + b"\n")
            proc.stdin.flush()

        def request(request_id, method, params=None):
            nonlocal pending
            message = {"id": request_id, "method": method}
            if params is not None:
                message["params"] = params
            send(message)
            while time.monotonic() < deadline:
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    reply = json.loads(line)
                    if reply.get("id") == request_id:
                        return reply.get("result")
                if not selector.select(max(0, deadline - time.monotonic())):
                    break
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    raise ValueError("Codex app server stopped before sending a response")
                pending += chunk
            raise TimeoutError("Codex app server did not respond")

        initialized = request(0, "initialize", {"clientInfo": {"name": "gemini_pool", "version": "1"}})
        if initialized is None:
            raise ValueError("Codex app server initialization failed")
        send({"method": "initialized"})
        yield request


def account_models(env: dict[str, str]) -> tuple[bool, str]:
    if "CODEX_HOME" not in env:
        return agy_models(env)
    try:
        rows = []
        with _codex_rpc(env) as request:
            cursor = None
            for request_id in range(1, 21):
                result = request(request_id, "model/list", {"limit": 100, "includeHidden": False, "cursor": cursor})
                if result is None:
                    return False, "Не удалось получить список моделей Codex."
                for model in result.get("data", []):
                    if model.get("model") and model.get("displayName") and not model.get("hidden"):
                        rows.append(f"{CODEX_MODEL_PREFIX}{model['model']}\t{model['displayName']}")
                cursor = result.get("nextCursor")
                if not cursor:
                    break
        return True, "\n".join(rows)
    except (OSError, TimeoutError, ValueError):
        return False, "Не удалось получить список моделей Codex."


def _codex_limit_rows(limits: dict) -> list:
    buckets = limits.get("rateLimitsByLimitId") or {"codex": limits.get("rateLimits")}
    rows = []
    for bucket_id, bucket in buckets.items():
        if not bucket:
            continue
        name = bucket.get("limitName") or ("Codex" if bucket_id == "codex" else bucket_id)
        for key in ("primary", "secondary"):
            window = bucket.get(key) or {}
            used = window.get("usedPercent")
            if type(used) not in (int, float) or not 0 <= used <= 100:
                continue
            minutes = window.get("windowDurationMins")
            label = {300: "5 часов", 10080: "Неделя"}.get(minutes)
            label = label or (f"{minutes} мин" if minutes else "Лимит")
            reset = window.get("resetsAt")
            try:
                reset = datetime.fromtimestamp(reset, timezone.utc).isoformat() if reset else ""
            except (ValueError, OverflowError, OSError, TypeError):
                reset = ""
            rows.append([name, f"{name} · {label}", f"{round(100 - used)}%", reset])
    return rows


def agy_quota(env: dict[str, str]) -> tuple[bool, str]:
    """Run agy's /usage in print mode for one account. Blocking; returns (ok, output)."""
    try:
        proc = subprocess.run(
            [AGY_BIN, "-p", "/usage"],
            cwd=env["HOME"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=90,
        )
    except subprocess.TimeoutExpired:
        return False, "agy did not answer within 90 seconds"
    text = f"{proc.stdout}\n{proc.stderr}".strip()
    return proc.returncode == 0, text[-4000:]


def agy_models(env: dict[str, str]) -> tuple[bool, str]:
    """List the models agy offers to this account (`agy models`). Blocking; returns (ok, output)."""
    try:
        proc = subprocess.run(
            [AGY_BIN, "models"],
            cwd=env["HOME"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return False, "agy did not answer within 60 seconds"
    if proc.returncode == 0:
        return True, proc.stdout.strip()
    return False, f"{proc.stdout}\n{proc.stderr}".strip()[-4000:]


async def agy_runner(
    *,
    prompt: str,
    workdir: Path,
    env: dict[str, str],
    timeout: float,
    model: str | None = None,
) -> RunResult:
    args = [AGY_BIN, "-p", prompt, "--output-format", "json", "--dangerously-skip-permissions"]
    if model:
        args += ["--model", model]
    return await _run_cli(args, workdir, env, timeout)


async def account_runner(
    *, prompt: str, workdir: Path, env: dict[str, str], timeout: float, model: str | None = None,
) -> RunResult:
    if "CODEX_HOME" not in env:
        return await agy_runner(prompt=prompt, workdir=workdir, env=env, timeout=timeout, model=model)
    resources = Path(CODEX_BIN).parent / "codex-resources"
    if (resources / "bwrap").is_file():
        env = {**env, "PATH": f"{resources}{os.pathsep}{env['PATH']}"}
    env = dict(env)
    writable = env.pop("POOL_CODEX_WRITABLE", None)
    sandbox = "workspace-write" if writable else "read-only"
    with tempfile.TemporaryDirectory(prefix="pool-codex-") as tmp:
        final = Path(tmp) / "response.txt"
        args = [CODEX_BIN, "-c", 'approval_policy="never"', "exec", "--sandbox", sandbox, "--ephemeral", "--output-last-message", str(final)]
        if not (workdir / ".git").exists():
            args.append("--skip-git-repo-check")
        if writable:
            args += ["--add-dir", writable]
        if model and model != CODEX_DEFAULT_MODEL:
            args += ["--model", model.removeprefix(CODEX_MODEL_PREFIX)]
        args += ["--", prompt]
        result = await _run_cli(args, workdir, env, timeout)
        if result.returncode == 0:
            if not final.is_file():
                return RunResult(returncode=1, stdout="", stderr="Codex returned no final response")
            return RunResult(returncode=0, stdout=json.dumps({"response": final.read_text()}), stderr="")
        return result


async def _run_cli(args: list[str], workdir: Path, env: dict[str, str], timeout: float) -> RunResult:
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(workdir),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        return RunResult(returncode=-1, stdout="", stderr="timeout", timed_out=True)
    return RunResult(
        returncode=proc.returncode,
        stdout=out.decode(errors="replace"),
        stderr=err.decode(errors="replace"),
    )
