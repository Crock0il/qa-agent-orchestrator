"""Cloud adapters, isolated from the model. The workflow owns approvals and replay."""

import hashlib
import json
import os
import re
import tomllib
from pathlib import Path

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from diploma.contracts import Action, Review, Run, Source
from .transport import Transport, TOOLS


class _Atlassian(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    site: str = Field(pattern=r"^https://[a-z0-9][a-z0-9-]*\.atlassian\.net$")
    space: str = Field(pattern=r"^~?[a-zA-Z0-9_-]+$")
    page_id: str = Field(pattern=r"^[1-9][0-9]*$")
    project: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$")
    issue_type: str = Field(min_length=1, max_length=100)


class _Qase(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    project: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$")
    suite_id: int = Field(gt=0)


class LiveServices:
    def __init__(self, root: Path):
        try:
            config = tomllib.loads((root / "config.local.toml").read_text(encoding="utf-8"))
            self.at = _Atlassian.model_validate(config["atlassian"])
            self.qa = _Qase.model_validate(config["qase"])
        except (OSError, KeyError, ValueError, ValidationError):
            raise RuntimeError("Проверьте config.local.toml по образцу config.example.toml") from None
        path = root / ".env"
        if "DIPLOMA_ENV" in os.environ:
            path = Path(os.environ["DIPLOMA_ENV"]).expanduser()
        elif not path.exists():
            path = Path.home() / ".config" / "diploma" / ".env"
        if not path.is_file():
            raise RuntimeError("Не найден файл с учебными токенами. Проверьте .env или DIPLOMA_ENV.")
        values = dotenv_values(path, interpolate=False)
        if not all(values.get(k) for k in ("ATLASSIAN_EMAIL", "ATLASSIAN_API_TOKEN", "QASE_API_TOKEN")):
            raise RuntimeError("Не все учётные данные заданы в выбранном файле. Сверьтесь с .env.example.")
        atlassian = {
            "JIRA_URL": self.at.site, "CONFLUENCE_URL": self.at.site + "/wiki",
            "CONFLUENCE_SPACES_FILTER": self.at.space, "JIRA_PROJECTS_FILTER": self.at.project,
        }
        for prefix in ("CONFLUENCE", "JIRA"):
            atlassian[prefix + "_USERNAME"] = values["ATLASSIAN_EMAIL"]
            atlassian[prefix + "_API_TOKEN"] = values["ATLASSIAN_API_TOKEN"]
        self.mcp = Transport(root, {"atlassian": atlassian, "qase": {"QASE_API_TOKEN": values["QASE_API_TOKEN"]}})

    def destination_fingerprint(self, page_id: str) -> str:
        # Keep the original fingerprint format, binding the actual source, not the doctor probe.
        scope = [self.at.model_dump() | {"page_id": page_id}, self.qa.model_dump()]
        return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()

    def close(self):
        self.mcp.close()

    def doctor(self) -> list[str]:
        for service, tools in TOOLS.items():
            for tool in sorted(tools):
                self.mcp.schema(service, tool)
        page = self.read(self.at.page_id)
        types = self.mcp.call("jira_get_project_issue_types", project_key=self.at.project)
        kind = next((t for t in types if t["name"] == self.at.issue_type and not t.get("subtask")), None)
        if not kind:
            raise RuntimeError("Тип задачи недоступен в учебном проекте Jira")
        fields = self.mcp.call("jira_get_create_fields", project_key=self.at.project,
                               issue_type_id=str(kind["id"]))
        if not {"summary", "description"} <= {f["field_id"] for f in fields}:
            raise RuntimeError("Для задач Jira недоступны заголовок или описание")
        suite = self.mcp.call("qase_get", entity="suite", code=self.qa.project, id=self.qa.suite_id)
        if suite.get("id") != self.qa.suite_id:
            raise RuntimeError("Не удалось проверить учебный набор Qase")
        if "steps" not in self.mcp.schema("qase", "qase_case_create").get("properties", {}):
            raise RuntimeError("Инструмент Qase не поддерживает шаги")
        return [f"Confluence — проверочная страница {page.page_id}, версия {page.version}",
                f"Jira — {self.at.project}, тип {self.at.issue_type}",
                f"Qase — {self.qa.project}, набор {self.qa.suite_id}. Права записи не проверялись."]

    def read(self, page_id: str) -> Source:
        if not re.fullmatch(r"[1-9][0-9]*", page_id):
            raise ValueError("Нужен цифровой ID страницы Confluence без ведущих нулей.")
        response = self.mcp.call("confluence_get_page", page_id=page_id, include_metadata=True,
                                 convert_to_markdown=True)
        try:
            page = response["metadata"]
            if page["space"]["key"] != self.at.space:
                raise RuntimeError("Страница находится вне настроенного пространства Confluence.")
            if str(page["id"]) != page_id or not str(page["version"]).isdigit():
                raise ValueError
            return Source(page_id=page_id, version=str(page["version"]),
                          title=page["title"], text=page["content"]["value"])
        except (TypeError, KeyError, ValueError):
            raise RuntimeError("Проверьте пространство, версию и содержимое страницы Confluence") from None

    def _destination(self, target):
        if target == "jira":
            return f"{self.at.site} · Jira {self.at.project}"
        if target == "qase":
            return f"https://app.qase.io · {self.qa.project} · набор {self.qa.suite_id}"
        raise ValueError("Неизвестный получатель")

    def prepare(self, target: str, run: Run) -> list[Action]:
        dest = self._destination(target)
        if (run.failed_validation or run.mode not in ("preview", "staged") or run.gate != "PASS"
                or run.destination_fingerprint != self.destination_fingerprint(run.source.page_id)):
            raise ValueError("Источник или состояние запуска не разрешает подготовку записи")
        actions = []
        source = f"{self.at.site}/wiki/pages/viewpage.action?pageId={run.source.page_id}"
        if not isinstance(run.review, Review):
            raise ValueError("Для подготовки пакета нужен новый анализ с реестром требований.")
        registry = {rule.id: rule for rule in run.review.registry}
        for item in (run.tasks if target == "jira" else run.cases):
            # External marker survives CLI restarts. A changed revision is a new proposal.
            identity = [source, run.source.version, dest, item.id]
            marker = "DPL" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:20]
            title = f"[{marker}] {item.title}"
            if len(title) > 255:
                raise ValueError("Заголовок с идентификатором превышает 255 символов")
            refs = f"Источник — {source} (версия {run.source.version})\nТребования — {', '.join(item.requirement_ids)}"
            for key in item.requirement_ids:
                rule = registry[key]
                if rule.origin == "generated":
                    paragraphs = ", ".join(dict.fromkeys(e.paragraph_id for e in rule.evidence))
                    refs += f"\n{key} (присвоен, {paragraphs}) — {rule.statement}"
            if target == "jira":
                tool = "jira_create_issue"
                body = [item.description, "", "Критерии приёмки",
                        *(f"- {key} — {text}" for key, text in item.criteria.items())]
                if item.dependencies:
                    body.append("Зависимости — " + ", ".join(item.dependencies))
                args = dict(project_key=self.at.project, issue_type=self.at.issue_type,
                            summary=title, description="\n".join([*body, "", refs]))
            else:
                tool = "qase_case_create"
                keys = [run.jira.get(key, "") for key in item.task_ids]
                if not all(re.fullmatch(self.at.project + r"-[1-9][0-9]*", key) for key in keys):
                    raise ValueError("Отсутствуют подтверждённые ключи учебных задач Jira")
                args = dict(code=self.qa.project, suite_id=self.qa.suite_id, title=title,
                            description=refs + "\nJira — " + ", ".join(keys)
                            + "\nКритерии приёмки — " + ", ".join(item.acceptance_ids),
                            preconditions="\n".join(item.preconditions), steps_type="classic",
                            steps=[{"action": s.action, "expected_result": s.expected} for s in item.steps])
            actions.append(Action(target=target, local_id=item.id, destination=dest, arguments=args,
                                  marker=marker, tool=tool))
        return actions

    def _check(self, action):
        args = action.arguments
        if action.target == "jira":
            valid = (action.tool == "jira_create_issue" and args.get("project_key") == self.at.project
                     and args.get("issue_type") == self.at.issue_type
                     and set(args) == {"project_key", "issue_type", "summary", "description"})
            title = args.get("summary", "")
        else:
            valid = (action.tool == "qase_case_create" and args.get("code") == self.qa.project
                     and args.get("suite_id") == self.qa.suite_id
                     and set(args) == {"code", "suite_id", "title", "description", "preconditions", "steps_type", "steps"})
            title = args.get("title", "")
        if (not valid or action.destination != self._destination(action.target)
                or not re.fullmatch("DPL[a-f0-9]{20}", action.marker)
                or not title.startswith(f"[{action.marker}] ")):
            raise ValueError("Инструмент, назначение или параметры не соответствуют настройкам")

    def lookup(self, action: Action) -> str | None:
        self._check(action)
        if action.target == "jira":
            page = self.mcp.call("jira_search", jql=f'project = "{self.at.project}" AND summary ~ "{action.marker}"',
                                 fields="summary", limit=2)
            records = page["issues"]
            if page.get("next_page_token") or page.get("total", 0) > len(records):
                raise RuntimeError("Неполный ответ поиска Jira")
        else:
            page = self.mcp.call("qase_list", code=self.qa.project, entity="case", limit=2,
                                 filters={"suite_id": self.qa.suite_id, "search": action.marker},
                                 fields=["id", "title", "suite_id"])
            records = page["items"]
            if page.get("truncated") or page.get("next_offset") is not None:
                raise RuntimeError("Неполный ответ поиска Qase")
        if not records:
            return None
        if len(records) != 1:
            raise RuntimeError("Несколько объектов с одним маркером. Проверьте проект вручную.")
        return self._verify(action, records[0])

    def _verify(self, action, record):
        if action.target == "jira":
            key = record.get("key", "")
            if re.fullmatch(self.at.project + r"-[1-9][0-9]*", key) and record.get("summary") == action.arguments["summary"]:
                return key
        elif (record.get("title") == action.arguments["title"] and record.get("suite_id") == self.qa.suite_id
              and str(record.get("id")).isdigit()):
            return str(record["id"])
        raise RuntimeError("Найденный объект отличается от ожидаемого. Проверьте проект вручную.")

    def create(self, action: Action) -> str:
        # The orchestrator calls this only after exact human confirmation and lookup.
        self._check(action)
        result = self.mcp.call(action.tool, **action.arguments)
        if action.target == "jira":
            key = result["issue"]["key"]
            if not re.fullmatch(self.at.project + r"-[1-9][0-9]*", key):
                raise RuntimeError("Не удалось подтвердить ключ созданной задачи")
            record = self.mcp.call("jira_get_issue", issue_key=key, fields="summary",
                                   comment_limit=0, update_history=False)
        else:
            key = str(result["id"])
            if not key.isdigit():
                raise RuntimeError("Не удалось подтвердить ID созданного кейса")
            record = self.mcp.call("qase_get", entity="case", code=self.qa.project,
                                   id=int(key), fields=["id", "title", "suite_id"])
        if self._verify(action, record) != key:
            raise RuntimeError("После записи получен другой идентификатор")
        return key
