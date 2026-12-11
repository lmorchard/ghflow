"""Local project gate execution for the ghflow CLI.

This module runs one gate command or an ordered list and compacts its output, so
a failing gate is reported without dumping thousands of lines into an agent's
context. It prints nothing and parses no arguments.
"""

import re
import subprocess
import time
from pathlib import Path


def run_gate(command="make check", cwd=None, timeout=300, shell=None):
    """Run local project test gates with compact, bounded output.

    ``command`` is one command or a list. A list runs in order and stops at the
    first failure; the remaining commands are named as not run. One command
    returns the earlier result fields unchanged. Parses test counts and failure
    summaries to protect agent context windows from multi-thousand-line dumps.
    """
    commands = [command] if isinstance(command, str) else list(command)
    if not commands:
        commands = ["make check"]
    shell = shell or (lambda cmd, where, t: subprocess.run(cmd, shell=True, cwd=where,
                                                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                           text=True, timeout=t))
    target = Path.cwd() if cwd is None else Path(cwd)
    result = {"command": " && ".join(commands), "commands": [], "path": str(target), "errors": []}
    start = time.time()
    failed = None
    timed_out = False
    for name in commands:
        entry = {"command": name}
        if failed is not None:
            entry.update(skipped=True,
                         summary=f"{name} not run after {failed.get('command')} failed")
            result["commands"].append(entry)
            continue
        try:
            proc = shell(name, target, timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            entry.update(success=False, exit_code=124, summary=f"{name} timed out after {timeout}s")
            failed = entry
            result["commands"].append(entry)
            continue
        except OSError as error:
            result["errors"].append({"part": "gate", "error": str(error)})
            entry.update(success=False, exit_code=1, summary=f"{name} failed to execute: {error}")
            failed = entry
            result["commands"].append(entry)
            continue

        output = proc.stdout or ""
        exit_code = proc.returncode
        test_match = re.search(r"(\d+\s+passed(?:,\s+\d+\s+skipped)?(?:,\s+\d+\s+failed)?)", output)
        test_info = f", {test_match.group(1)}" if test_match else ""
        lines = output.splitlines()
        failures = [line.strip() for line in lines if re.search(r"\b(FAILED|ERROR|FAIL)\b", line)][:10]
        tail = "\n".join(lines[-25:])
        success = exit_code == 0
        entry.update(
            success=success,
            exit_code=exit_code,
            summary=f"{name} {'passed' if success else 'failed'} (exit {exit_code}{test_info})",
            test_counts=test_match.group(1) if test_match else None,
            failures=failures if not success else [],
            output_tail=tail if not success else "",
        )
        result["commands"].append(entry)
        if not success:
            failed = entry

    executed = [entry for entry in result["commands"] if not entry.get("skipped")]
    result["success"] = bool(executed) and all(entry.get("success") for entry in executed)
    result["exit_code"] = next((entry["exit_code"] for entry in executed if entry.get("exit_code")), 0)
    result["summary"] = "; ".join(entry.get("summary", "") for entry in result["commands"])
    result["duration_seconds"] = round(time.time() - start, 2)
    if failed is not None:
        result["failures"] = failed.get("failures") or []
        result["output_tail"] = failed.get("output_tail") or ""
    if len(commands) == 1:
        entry = result["commands"][0]
        result.update(test_counts=entry.get("test_counts"),
                      failures=entry.get("failures") or [],
                      output_tail=entry.get("output_tail") or "")
    status = 0 if result["success"] else (2 if timed_out else 1)
    return result, status
