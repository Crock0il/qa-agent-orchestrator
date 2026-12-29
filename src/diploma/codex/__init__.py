"""One isolated non-interactive Codex invocation per structured QA task."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from typing import TypeVar

from pydantic import BaseModel

Result = TypeVar("Result", bound=BaseModel)
_ROLES = {
    "review": "requirement-review",
    "tasks": "task-design",
    "design": "test-design",
    "judge": "judge",
}
_DISABLED = (
    "apps", "plugins", "hooks", "shell_tool", "unified_exec", "view_image",
    "computer_use", "image_generation", "multi_agent_v2", "code_mode", "code_mode_host",
)
_REQUIRED = (
    "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
    "--no-read-memories", "--no-subagents", "--web-search", "--output-schema",
)


class CodexError(RuntimeError):
    """A message safe to display and persist without raw CLI or model output."""


def _environment() -> dict[str, str]:
    # Preserve the local CLI login. Never forward provider keys or MCP tokens.
    keys = ("HOME", "PATH", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT",
            "CODEX_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    return {key: os.environ[key] for key in keys if key in os.environ} | {"LANG": "C.UTF-8"}


def _invoke(args: list[str], cwd: Path, timeout: int, prompt: str = "") -> str:
    try:
        proc = subprocess.run(
            ["codex", *args], input=prompt, text=True, encoding="utf-8", errors="replace",
            capture_output=True, timeout=timeout, env=_environment(), cwd=cwd,
        )
    except subprocess.TimeoutExpired:
        raise CodexError(f"Codex не ответил за {timeout} с.") from None
    except OSError:
        raise CodexError("Не удалось запустить Codex CLI. Проверьте установку и PATH.") from None
    if proc.returncode:
        if args[0] == "login":
            raise CodexError("Нет авторизации Codex. Выполните codex login.")
        if "read-only file system" in proc.stderr.lower():
            raise CodexError("Codex не может открыть каталог состояния для записи.")
        if "usage limit" in (proc.stdout + proc.stderr).lower():
            raise CodexError("Исчерпан лимит Codex. Повторите запуск позже.")
        raise CodexError(f"Сбой Codex CLI (код {proc.returncode}). Проверьте доступ к модели и сеть.")
    return proc.stdout


def _decode(events: str, schema: type[Result]) -> Result:
    final = None
    complete = False
    try:
        for line in events.splitlines():
            event = json.loads(line)
            kind = event["type"]
            if kind in {"error", "turn.failed"}:
                raise CodexError("Codex сообщил об ошибке во время генерации.")
            if kind == "turn.completed":
                complete = True
            if kind.startswith("item."):
                item = event["item"]
                if item["type"] == "error" and item.get("severity") == "warning":
                    continue
                if item["type"] not in {"agent_message", "reasoning"}:
                    raise CodexError("Недопустимое действие в изолированном сеансе Codex.")
                if (kind == "item.completed" and item["type"] == "agent_message"
                        and item.get("phase") in (None, "final_answer")):
                    final = item["text"]
        if not complete or not final:
            raise CodexError("Сеанс Codex завершился без итогового ответа.")
    except (TypeError, KeyError, AttributeError, json.JSONDecodeError):
        raise CodexError("Нарушен формат событий Codex.") from None
    # Only the role's final output can be corrected. Transport errors are terminal.
    return schema.model_validate_json(final, strict=True)


class Codex:
    def __init__(self, root: Path, model: str | None = None, timeout: int = 180):
        self.root = Path(root).resolve()
        self.model = model
        self.timeout = timeout
        self._checked = False

    def _instructions(self, role: str) -> str:
        if role not in _ROLES:
            raise CodexError("Неизвестная роль агента.")
        name = _ROLES[role]
        paths = (self.root / "agents/common.md", self.root / "agents" / f"{name}.md",
                 self.root / "skills" / name / "SKILL.md")
        try:
            return "\n\n".join(path.read_text(encoding="utf-8") for path in paths)
        except (OSError, UnicodeError):
            raise CodexError(f"Не удалось прочитать инструкции {name}.") from None

    def doctor(self) -> list[str]:
        with TemporaryDirectory() as path:
            cwd = Path(path)
            help_text = _invoke(["exec", "--help"], cwd, 15)
            if any(flag not in help_text for flag in _REQUIRED):
                raise CodexError("Обновите Codex CLI для изолированных сеансов.")
            _invoke(["login", "status"], cwd, 15)
        for role in _ROLES:
            self._instructions(role)
        self._checked = True
        return ["Codex CLI: вход выполнен, параметры изоляции доступны, инструкции найдены."]

    def generate(self, role: str, payload: dict, schema: type[Result]) -> Result:
        if not self._checked:
            self.doctor()
        instructions = self._instructions(role)
        with TemporaryDirectory() as path:
            cwd = Path(path)
            spec = cwd / "schema.json"
            spec.write_text(json.dumps(schema.model_json_schema()), encoding="utf-8")
            args = [
                "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
                "--sandbox", "read-only", "--web-search", "disabled",
                "--no-read-memories", "--no-subagents", "--json",
                "--output-schema", str(spec), "-c", "skills.include_instructions=false",
                "-c", "skills.bundled.enabled=false", "-c", "project_doc_max_bytes=0",
                "-c", "developer_instructions=" + json.dumps(instructions, ensure_ascii=False),
            ]
            for name in _DISABLED:
                args.extend(["--disable", name])
            if self.model:
                args.extend(["--model", self.model])
            prompt = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            events = _invoke([*args, "-"], cwd, self.timeout, prompt)
        return _decode(events, schema)
