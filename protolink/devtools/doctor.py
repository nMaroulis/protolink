"""Readiness checks for the ``protolink doctor`` command."""

from __future__ import annotations

import importlib.util
import inspect
import json
import sqlite3
import sys
from contextlib import closing, redirect_stdout
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from protolink.__version__ import __version__
from protolink.devtools.models import CheckResult, DoctorReport


def build_doctor_report(
    *,
    tools: str | None = None,
    agent_url: str | None = None,
    registry_url: str | None = None,
    store_path: str | Path | None = None,
    timeout: float = 3.0,
) -> DoctorReport:
    """Build a local development readiness report.

    Args:
        tools: "builtins" or a trusted module:agent or module:factory.
        agent_url: Optional agent URL to probe through ``/.well-known/agent.json``.
        registry_url: Optional registry URL to probe through ``/agents/``.
        store_path: Optional SQLite run-store path to inspect.
        timeout: Network probe timeout in seconds.

    Returns:
        A structured ``DoctorReport`` suitable for text or JSON rendering.
    """
    checks: list[CheckResult] = [
        CheckResult("protolink", "ok", f"version {__version__}"),
        *_optional_dependency_checks(),
    ]

    if tools is not None:
        checks.extend(_tool_checks(tools))
    if store_path is not None:
        checks.append(_check_run_store(Path(store_path)))
    if agent_url:
        checks.append(_probe_json_endpoint("agent", agent_url.rstrip("/") + "/.well-known/agent.json", timeout))
    if registry_url:
        checks.append(_probe_json_endpoint("registry", registry_url.rstrip("/") + "/agents/", timeout))

    return DoctorReport(tuple(checks))


def _tool_checks(reference: str) -> list[CheckResult]:
    """Inspect registered declarations without dispatch, discovery or provider calls."""
    from protolink.agents import Agent
    from protolink.tools.builtins import _BUILTIN_FACTORIES
    from protolink.tools.schema import check_output_schema

    if reference == "builtins":
        tools = [factory() for factory in _BUILTIN_FACTORIES.values()]
    else:
        module, _, name = reference.partition(":")
        if not module or not name.isidentifier():
            return [CheckResult("tools", "error", "Expected a trusted module:agent or module:factory")]
        # A console-script entry point has bin/ on sys.path, unlike python -m.
        # Resolve explicitly requested local projects after installed modules.
        project = str(Path.cwd())
        local = not sys.flags.safe_path and project not in sys.path
        if local:
            sys.path.append(project)
        try:
            with redirect_stdout(sys.stderr):
                app = importlib.import_module(module)
                source = getattr(app, name)
                if not isinstance(source, Agent) and any(
                    getattr(tool, "func", None) is source or tool is source
                    for candidate in vars(app).values()
                    if isinstance(candidate, Agent)
                    for tool in candidate.tools.values()
                ):
                    return [CheckResult("tools", "error", "Select the agent that owns this tool")]
                agent = source if isinstance(source, Agent) else source()
                if inspect.iscoroutine(agent):
                    agent.close()
        except Exception as exc:
            return [CheckResult("tools", "error", f"Cannot load agent ({type(exc).__name__})")]
        finally:
            if local and project in sys.path:
                sys.path.remove(project)
        if not isinstance(agent, Agent):
            return [CheckResult("tools", "error", "Expected an Agent or a synchronous Agent factory")]
        tools = list(agent.tools.values())
    checks = []
    for tool in tools:
        issues = []
        if not (tool.description or "").strip() or tool.description == f"Call {tool.name}.":
            issues.append("missing description")
        inputs = tool.input_schema or {}
        if not isinstance(inputs, dict) or inputs.get("type") != "object":
            issues.append("input schema must describe an object")
        properties = inputs.get("properties", {}) if isinstance(inputs, dict) else {}
        if not isinstance(properties, dict):
            issues.append("input schema properties must be an object")
            properties = {}
        for name, prop in properties.items():
            if not isinstance(prop, dict) or not prop.keys() & {"type", "enum", "const", "oneOf", "anyOf", "allOf"}:
                issues.append(f"ambiguous or unsupported annotation for {name}")
        signature = getattr(tool, "_signature", None)
        if isinstance(signature, inspect.Signature):
            for param in signature.parameters.values():
                if param.kind in {param.POSITIONAL_ONLY, param.VAR_POSITIONAL, param.VAR_KEYWORD}:
                    issues.append(f"unsupported parameter shape for {param.name}")
        try:
            check_output_schema(tool.output_schema)
        except ValueError as exc:
            issues.append(str(exc))
        checks.append(
            CheckResult(
                f"tool {tool.name}",
                "warn" if issues else "ok",
                ", ".join(issues) or "contract declared",
                metadata={"issues": issues, "validate_output": getattr(tool, "validate_output", False)},
            )
        )
    return checks or [CheckResult("tools", "warn", "Agent has no registered tools")]


def _optional_dependency_checks() -> list[CheckResult]:
    """Return optional dependency availability checks."""
    groups = {
        "http extra": ("httpx2", "starlette", "websockets"),
        "llm api extras": ("openai", "anthropic"),
        "metrics extra": ("tiktoken",),
        "telemetry extras": ("langfuse", "langsmith"),
    }
    checks: list[CheckResult] = []
    for group, modules in groups.items():
        missing = [module for module in modules if importlib.util.find_spec(module) is None]
        if missing:
            checks.append(
                CheckResult(
                    group,
                    "warn",
                    "missing optional modules: " + ", ".join(missing),
                    metadata={"missing": missing},
                )
            )
        else:
            checks.append(CheckResult(group, "ok", "available", metadata={"modules": list(modules)}))
    return checks


def _check_run_store(path: Path) -> CheckResult:
    """Inspect whether a SQLite run store is readable and has expected tables."""
    if not path.exists():
        return CheckResult("run store", "warn", f"{path} does not exist yet")

    try:
        with closing(sqlite3.connect(str(path))) as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND (name LIKE '%run%' OR name LIKE '%task%')"
            ).fetchall()
    except sqlite3.Error as exc:
        return CheckResult("run store", "error", f"failed to read {path}: {exc}")

    tables = sorted(str(row[0]) for row in rows)
    if not tables:
        return CheckResult("run store", "warn", f"{path} is readable but no Protolink tables were found")
    return CheckResult("run store", "ok", f"{path} contains {len(tables)} candidate table(s)", {"tables": tables})


def _probe_json_endpoint(name: str, url: str, timeout: float) -> CheckResult:
    """Probe an HTTP JSON endpoint without adding optional client dependencies."""
    if not url.startswith(("http://", "https://")):
        return CheckResult(name, "warn", f"skipped non-HTTP URL: {url}")

    try:
        request = Request(url, headers={"Accept": "application/json"})
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
            status_code = getattr(response, "status", 200)
        payload: Any = json.loads(raw.decode("utf-8"))
    except (OSError, URLError, json.JSONDecodeError) as exc:
        if isinstance(exc, HTTPError):
            exc.close()
        return CheckResult(name, "error", f"failed to probe {url}: {exc}")

    detail = f"HTTP {status_code}, JSON {type(payload).__name__}"
    metadata = {"url": url, "status_code": status_code}
    if isinstance(payload, list):
        metadata["items"] = len(payload)
    elif isinstance(payload, dict):
        metadata["keys"] = sorted(str(key) for key in payload)
    return CheckResult(name, "ok", detail, metadata)
