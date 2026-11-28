import base64
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import psutil

from . import account_broker
from .config import data_dir
from .text import (
    IMAGE_SCHEMA,
    SCHEMA,
    explanation_prompt,
    prompt,
    question_prompt,
    translation_prompt,
    validate_answer,
    validate_explanation,
    validate_result,
    validate_translation,
)

log = logging.getLogger(__name__)
CLAUDE_COOLDOWN_SECONDS = 300
CLAUDE_ACCOUNT_ERROR = re.compile(
    r"usage_limit_reached|usage limit|rate[ _]limit|hit your (?:\d+-hour |session |weekly )?limit|"
    r"credit balance|too many requests|\b429\b|quota|not logged in|please run /login|"
    r"auth login|authentication_error|invalid api key|oauth token|unauthorized|\b401\b",
    re.IGNORECASE,
)
claude_cooldowns: dict[str, float] = {}


CLAUDE_ARGS = [
    "-p",
    "--tools",
    "",
    "--safe-mode",
    "--no-session-persistence",
    "--strict-mcp-config",
    "--mcp-config",
    '{"mcpServers":{}}',
    "--permission-mode",
    "dontAsk",
    "--permission-prompts",
    "none",
    "--no-chrome",
]
CODEX_ARGS = [
    "--ephemeral",
    "--skip-git-repo-check",
    "--ignore-user-config",
    "--ignore-rules",
    "--sandbox",
    "read-only",
    "--json",
    "-c",
    'approval_policy="never"',
    "-c",
    'web_search="disabled"',
    "--disable",
    "shell_tool",
    "--disable",
    "hooks",
    "--disable",
    "plugins",
    "--disable",
    "multi_agent",
    "--disable",
    "apps",
    "--disable",
    "unified_exec",
    "--disable",
    "multi_agent_v2",
    "--disable",
    "browser_use",
    "--disable",
    "browser_use_external",
    "--disable",
    "in_app_browser",
    "--disable",
    "image_generation",
    "--disable",
    "view_image",
    "--disable",
    "skill_search",
]


class Cancelled(Exception):
    pass


def command(name):
    executable = shutil.which(name + ".exe")
    if executable:
        return [executable]
    if name == "codex":
        launcher = shutil.which("codex.cmd")
        node = shutil.which("node.exe")
        if launcher and node:
            entry = Path(launcher).parent / "node_modules/@openai/codex/bin/codex.js"
            if entry.is_file():
                return [node, str(entry)]
    raise RuntimeError(f"{name} CLI was not found. Install its official CLI and sign in.")


def terminate(process):
    try:
        parent = psutil.Process(process.pid)
        children = parent.children(recursive=True)
        for child in children:
            with contextlib.suppress(psutil.NoSuchProcess):
                child.kill()
        parent.kill()
        psutil.wait_procs(children + [parent], timeout=3)
    except psutil.NoSuchProcess:
        pass


def run_process(args, cancel, cwd=None, env=None, input_text="", timeout=90, shell=False):
    process = subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW,
        shell=shell,
    )
    started = time.monotonic()
    first = True
    try:
        while True:
            if cancel.is_set():
                raise Cancelled("Cancelled")
            if time.monotonic() - started > timeout:
                raise TimeoutError("The operation timed out")
            try:
                out, err = process.communicate(input_text if first else None, timeout=0.15)
                if process.returncode:
                    # Claude CLI prints structured auth/limit failures to stdout even on
                    # non-zero exit.
                    detail = err.strip()
                    if not detail or (out.strip().startswith("{") and "is_error" in out):
                        detail = out.strip() or detail
                    raise RuntimeError(
                        f"Process exited with code {process.returncode}: {detail[-1200:]}"
                    )
                if len(out) > 2_000_000:
                    raise ValueError("Provider output is too large")
                return out
            except subprocess.TimeoutExpired:
                first = False
    finally:
        if process.poll() is None:
            terminate(process)
        process.communicate()


def provider_env(name):
    env = dict(os.environ)
    for key in list(env):
        if key in (
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_BASE_URL",
            "CLAUDECODE",
            "CLAUDE_CODE_OAUTH_TOKEN",
        ) or key.startswith(("CODEX_", "CLAUDE_CODE_", "JAMAT_")):
            env.pop(key)
    if name == "codex":
        home = data_dir() / "codex"
        home.mkdir(exist_ok=True)
        env["CODEX_HOME"] = str(home)
    return env


def claude_account_dir(account_id, config_dir="", create=False):
    trimmed = config_dir.strip()
    if trimmed:
        path = Path(trimmed)
        if not path.is_absolute():
            raise ValueError("Claude account folder must be an absolute path")
    else:
        if not account_id or account_id == "default":
            return None
        path = data_dir() / "claude-accounts" / account_id
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def claude_account_env(account=None, isolate_default=False, create=False):
    env = provider_env("claude")
    if account is None:
        if isolate_default:
            env.pop("CLAUDE_CONFIG_DIR", None)
        return env
    folder = claude_account_dir(account["id"], account.get("configDir", ""), create=create)
    env["CLAUDE_CONFIG_DIR"] = str(folder)
    return env


def clear_claude_cooldowns():
    claude_cooldowns.clear()


def claude_candidates(config):
    accounts = config.get("claudeAccounts") or []
    if not accounts:
        return [None]
    active = config.get("claudeAccount", "")
    ordered = [None, *accounts]
    if active:
        chosen = next((a for a in accounts if a["id"] == active), None)
        if chosen is not None:
            ordered = [chosen] + [x for x in ordered if x is not chosen]
    now = time.monotonic()
    ready = [x for x in ordered if claude_cooldowns.get("" if x is None else x["id"], 0) <= now]
    cooling = sorted(
        [x for x in ordered if claude_cooldowns.get("" if x is None else x["id"], 0) > now],
        key=lambda x: claude_cooldowns["" if x is None else x["id"]],
    )
    return ready + cooling


def is_claude_account_error(error):
    return bool(CLAUDE_ACCOUNT_ERROR.search(str(error)))


def run_claude_once(args, cancel, folder, env, stdin, timeout, image, report_command):
    output = run_process(args, cancel, folder, env, stdin, timeout)
    if image is None:
        envelope = json.loads(output)
    else:
        events = [json.loads(line) for line in output.splitlines() if line.strip()]
        envelope = next((x for x in reversed(events) if x.get("type") == "result"), None)
        if envelope is None:
            raise RuntimeError("Claude returned no result")
    # An unsuccessful result spent tokens too, so its usage is reported before the check.
    if report_command and isinstance(envelope.get("modelUsage"), dict) and envelope["modelUsage"]:
        account_broker.report_later(report_command, json.dumps(envelope))
    if envelope.get("is_error") or envelope.get("subtype") != "success":
        raise RuntimeError(
            "Claude did not complete successfully: " + str(envelope.get("result", ""))[:500]
        )
    result = envelope.get("structured_output")
    return json.loads(envelope["result"]) if result is None else result


def invoke(config, request, schema, cancel, image=None, timeout=90):
    provider = config["provider"]
    jobs = data_dir() / "jobs"
    jobs.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="job-", dir=jobs, ignore_cleanup_errors=True) as folder:
        args, stdin = command(provider), request
        if provider == "claude":
            args += CLAUDE_ARGS + ["--json-schema", json.dumps(schema)]
            if image is None:
                args += ["--output-format", "json"]
            else:
                # The CLI takes images only as stream-json content blocks, and that input
                # requires stream-json output.
                args += [
                    "--input-format",
                    "stream-json",
                    "--output-format",
                    "stream-json",
                    "--verbose",
                ]
                stdin = (
                    json.dumps(
                        {
                            "type": "user",
                            "message": {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "image",
                                        "source": {
                                            "type": "base64",
                                            "media_type": "image/png",
                                            "data": base64.b64encode(image).decode(),
                                        },
                                    },
                                    {"type": "text", "text": request},
                                ],
                            },
                        }
                    )
                    + "\n"
                )
        elif provider == "codex":
            schema_file = Path(folder) / "schema.json"
            schema_file.write_text(json.dumps(schema), "utf-8")
            args += ["exec"]
            if image is not None:
                png = Path(folder) / "source.png"
                png.write_bytes(image)
                # -i takes several values, so an option must follow it, never the "-" prompt marker.
                args += ["-i", str(png)]
            args += CODEX_ARGS + ["--output-schema", str(schema_file)]
        else:
            raise ValueError("Unknown provider")
        if config["models"][provider]:
            args += ["--model", config["models"][provider]]
        if provider == "codex":
            args += ["-"]
        if provider == "claude":
            broker_value = account_broker.answer(
                config.get("accountBroker", ""), "AiAssistant", "interactive", cancel
            )
            if broker_value is not None:
                env, report_command = account_broker.apply(provider_env("claude"), broker_value)
                return run_claude_once(
                    args, cancel, folder, env, stdin, timeout, image, report_command
                )
            candidates = claude_candidates(config)
            has_multiple = len(candidates) > 1
            for index, account in enumerate(candidates):
                key = "" if account is None else account["id"]
                label = "Default" if account is None else account["name"]
                env = claude_account_env(account, isolate_default=has_multiple, create=True)
                try:
                    result = run_claude_once(args, cancel, folder, env, stdin, timeout, image, None)
                    claude_cooldowns.pop(key, None)
                    return result
                except RuntimeError as error:
                    if has_multiple and is_claude_account_error(error):
                        claude_cooldowns[key] = time.monotonic() + CLAUDE_COOLDOWN_SECONDS
                        if index + 1 < len(candidates):
                            next_account = candidates[index + 1]
                            next_label = "Default" if next_account is None else next_account["name"]
                            log.warning(
                                "claude account %s unavailable, trying %s", label, next_label
                            )
                            continue
                    raise
        elif provider == "codex":
            output = run_process(args, cancel, folder, provider_env("codex"), stdin, timeout)
            events = [json.loads(line) for line in output.splitlines() if line.strip()]
            if not any(x.get("type") == "turn.completed" for x in events) or any(
                x.get("type") in ("error", "turn.failed") for x in events
            ):
                raise RuntimeError("Codex did not complete successfully")
            messages = [
                x["item"]["text"]
                for x in events
                if x.get("type") == "item.completed"
                and x.get("item", {}).get("type") == "agent_message"
            ]
            if not messages:
                raise ValueError("Codex returned no final text")
            return json.loads(messages[-1])
        else:
            raise ValueError("Unknown provider")


def transform(config, action, text, cancel):
    request = prompt(
        action, text, config["nativeLanguage"], config["socialLowercase"], config["rules"][action]
    )
    return validate_result(text, invoke(config, request, SCHEMA, cancel))


def translate(config, source, cancel):
    request = translation_prompt(
        config["nativeLanguage"], source["format"], source["text"], config["rules"]["translate"]
    )
    schema = IMAGE_SCHEMA if source["format"] == "image" else SCHEMA
    return validate_translation(
        source, invoke(config, request, schema, cancel, source["image"], timeout=180)
    )


def explain(config, source, cancel):
    request = explanation_prompt(
        config["nativeLanguage"], source["format"], source["text"], config["rules"]["explain"]
    )
    schema = IMAGE_SCHEMA if source["format"] == "image" else SCHEMA
    return validate_explanation(
        source, invoke(config, request, schema, cancel, source["image"], timeout=180)
    )


def answer(config, source, translation, conversation, question, cancel):
    request = question_prompt(config["nativeLanguage"], source, translation, conversation, question)
    return validate_answer(invoke(config, request, SCHEMA, cancel, timeout=180))


def clean_jobs():
    # Called at start under the single-instance lock, so no job folder is in use; a crash can
    # leave a region PNG behind.
    for folder in (data_dir() / "jobs").glob("job-*"):
        shutil.rmtree(folder, ignore_errors=True)
