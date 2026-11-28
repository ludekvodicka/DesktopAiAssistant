import json
import logging
import re
import threading
import time

from . import providers

TIMEOUT = 10
log = logging.getLogger(__name__)
cache = {}
last_line = None


def ask(command, caller, purpose, cancel):
    """One broker call without the reuse cache; returns (answer, None) or (None, cause)."""
    line = command.replace("{caller}", caller).replace("{purpose}", purpose)
    unknown = re.search(r"\{\w+\}", line)
    if unknown:
        return None, f"unknown placeholder {unknown.group()}"
    try:
        output = providers.run_process(line, cancel, timeout=TIMEOUT, shell=True)
    except TimeoutError:
        return None, f"no reply within {TIMEOUT} s"
    except OSError as error:
        return None, str(error)[:200]
    except RuntimeError as error:
        return None, str(error).split(":", 1)[0]
    try:
        doc = json.loads(output)
    except ValueError:
        return None, "unreadable answer"
    value = doc.get("value") if isinstance(doc, dict) and doc.get("ok") is True else None
    if not isinstance(value, dict) or value.get("brokerVersion") != 1:
        return None, "unreadable answer"
    env, account, reuse = value.get("env"), value.get("account"), value.get("reuseSeconds")
    if (
        not isinstance(env, dict)
        or not isinstance(env.get("set"), dict)
        or not isinstance(env.get("unset"), list)
        or any(not isinstance(k, str) or not isinstance(v, str) for k, v in env["set"].items())
        or any(not isinstance(x, str) for x in env["unset"])
        or not isinstance(account, dict)
        or not isinstance(account.get("label"), str)
        or isinstance(reuse, bool)
        or not isinstance(reuse, (int, float))
        or reuse < 0
    ):
        return None, "unreadable answer"
    return value, None


def answer(command, caller, purpose, cancel):
    """The broker contract of Jamat docs/architecture/account-broker.md.

    None means run unchanged.
    """
    global last_line
    if not command.strip():
        return None
    key = (command, caller, purpose)
    kept = cache.get(key)
    if kept and time.monotonic() < kept[1]:
        return kept[0]
    value, cause = ask(command, caller, purpose, cancel)
    if value:
        cache[key] = (value, time.monotonic() + value["reuseSeconds"])
    line = (
        f"account broker: {value['account']['label']}"
        if value
        else f"account broker: no answer ({cause})"
    )
    if line != last_line:
        # The app configures no logging handler, so only a warning reaches the console.
        log.warning(line)
        last_line = line
    return value


def apply(env, value):
    """Applies a broker answer's env overlay and returns (env, report_command)."""
    result = {k: v for k, v in env.items() if k not in value["env"]["unset"]}
    result.update(value["env"]["set"])
    report_command = value.get("reportCommand")
    return result, report_command if isinstance(report_command, str) and report_command else None


def prepare(env, command, caller, purpose, cancel):
    """The Claude child environment and the answer's report command (None without one)."""
    value = answer(command, caller, purpose, cancel)
    if value is None:
        return env, None
    return apply(env, value)


def report(report_command, result_json):
    """Hands one run's result JSON to the report command on stdin.

    Never raises; logs a failure once.
    """
    global last_line
    try:
        output = providers.run_process(
            report_command, threading.Event(), input_text=result_json, timeout=TIMEOUT, shell=True
        )
        doc = json.loads(output)
        value = doc.get("value") if isinstance(doc, dict) and doc.get("ok") is True else None
        cause = (
            None
            if isinstance(value, dict) and value.get("recorded") is True
            else (
                f"not recorded ({value.get('reason')})"
                if isinstance(value, dict)
                else "unreadable answer"
            )
        )
    except TimeoutError:
        cause = f"no reply within {TIMEOUT} s"
    except ValueError:
        cause = "unreadable answer"
    except (OSError, RuntimeError) as error:
        cause = str(error).split(":", 1)[0][:200]
    if cause is None:
        return
    line = f"usage report: {cause}"
    if line != last_line:
        log.warning(line)
        last_line = line


def report_later(report_command, result_json):
    """`report` on a daemon thread, so an interactive action never waits for the report."""
    thread = threading.Thread(target=report, args=(report_command, result_json), daemon=True)
    thread.start()
    return thread
