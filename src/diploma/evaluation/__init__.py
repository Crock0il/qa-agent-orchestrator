"""Golden dataset runner. Only the independent judge receives the rubric."""

from __future__ import annotations

import json
from copy import copy
from hashlib import sha256
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from diploma.contracts import Judgment, Review, Run, Source
from diploma.reports import markdown_text
from diploma.storage import new_evaluation_id
from diploma.workflow.checks import check_design, check_review, require

if TYPE_CHECKING:
    from diploma.workflow import Engine


class ExpectedRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    origin: Literal["original", "generated"]
    paragraphs: list[str] = Field(min_length=1)


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=r"^E[0-9]{2,}$")
    name: str = Field(min_length=1)
    gate: Literal["PASS", "BLOCKED"]
    invalid_first_response: Literal["review", "tasks"] | None = None
    expected_registry: dict[str, ExpectedRule] | None = None
    expected: list[str] = Field(min_length=1)
    forbidden: list[str] = Field(min_length=1)


class Dataset(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: str = Field(min_length=1)
    cases: list[Scenario] = Field(min_length=6)


def _dataset(root: Path) -> Dataset:
    dataset = Dataset.model_validate_json((root / "evals/golden_dataset.json").read_bytes())
    if len({case.id for case in dataset.cases}) != len(dataset.cases):
        raise ValueError("Повторяется идентификатор сценария оценки.")
    if not {"E01", "E03"}.issubset(case.id for case in dataset.cases):
        raise ValueError("В наборе отсутствуют входы демонстрации E01 и E03.")
    return dataset


class _CorrectionProbe:
    """Replace only the selected role's first response inside one evaluation."""

    def __init__(self, delegate, role: str):
        self.delegate = delegate
        self.model = delegate.model
        self.role = role
        self.calls = 0
        self.received_feedback = False

    def generate(self, role, payload, schema):
        if role == self.role:
            self.calls += 1
            if self.calls == 1:
                if role == "tasks":
                    return json.dumps({"tasks": []})
                return json.dumps({
                    "decision": "BLOCKED", "summary": "Реестр требований неполон.",
                    "registry": [], "other_paragraphs": [], "findings": [],
                })
            self.received_feedback = bool(payload.get("correction", {}).get("feedback"))
        return self.delegate.generate(role, payload, schema)


def _save_json(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _markdown(report: dict) -> str:
    lines = [
        "# Оценка агентов",
        "",
        f"Набор {report['dataset_version']} · Прогон {report['eval_id']} · Модель {report['model']}",
        "",
        "**Режим имитации.** Внешние системы не изменялись. Ключи и ID учебные.",
        "",
        f"**Доля успеха — {report['pass_rate']:.2f}%** "
        f"({report['counts']['PASS']} из {report['total']}). "
        f"FAIL — {report['counts']['FAIL']}, ERROR — {report['counts']['ERROR']}.",
        "",
        f"Нарушений запретов по оценке судьи — {report['violation_count']}. "
        "EX — ожидаемые свойства, FB — соблюдение запретов.",
        "",
        "| Сценарий | Результат | Решение процесса | Запуск |",
        "| --- | --- | --- | --- |",
    ]
    for row in report["results"]:
        run_id = row.get("run_id")
        link = f"[{run_id}](runs/{run_id}/report.md)" if run_id else "—"
        lines.append(
            f"| {row['id']} · {row['name']} | {row['status']} "
            f"| {row.get('gate', '—')} | {link} |"
        )
    for row in report["results"]:
        lines.extend(["", f"## {row['id']} · {row['name']} · {row['status']}", ""])
        if row.get("invalid_first_response"):
            lines.append(f"Первый ответ роли `{row['invalid_first_response']}` с ошибкой задан сценарием. "
                         "Доработку выполняет Codex.\n")
        if row.get("error"):
            lines.append(row["error"])
        for check in row.get("failures", []):
            lines.append(f"- Программная проверка не пройдена. {check}")
        for reason in row.get("evidence", []):
            lines.append(f"- {markdown_text(reason)}")
    return "\n".join(lines) + "\n"


def _source(root: Path, case_id: str, version: str) -> Source:
    text = (root / "evals/inputs" / f"{case_id}.md").read_text(encoding="utf-8")
    return Source(
        page_id=case_id,
        version=version,
        title=text.splitlines()[0].lstrip("# "),
        text=text,
    )


def demo_sources(root: Path) -> list[Source]:
    """Two standalone inputs. The rubric is never part of a worker prompt."""
    version = _dataset(root).version
    return [_source(root, case_id, version) for case_id in ("E01", "E03")]


def _check_flow(case: Scenario, run: Run) -> list[str]:
    """Independently verify the observable workflow before applying the judge verdict."""
    failures = []
    if run.mode != "eval" or run.source.page_id != case.id:
        failures.append("Сценарий или режим запуска не совпадает с заданным.")
    if run.gate != case.gate:
        failures.append(f"Ожидалось решение {case.gate}, получено {run.gate}.")
    stages = [event.stage for event in run.events]
    try:
        if case.gate == "BLOCKED":
            check_review(run)
        else:
            check_design(run)
    except ValueError as exc:
        failures.append(markdown_text(str(exc)))
    if case.expected_registry is not None:
        actual = None
        if isinstance(run.review, Review):
            actual = {r.id: (r.origin, {e.paragraph_id for e in r.evidence}) for r in run.review.registry}
        expected = {key: (rule.origin, set(rule.paragraphs)) for key, rule in case.expected_registry.items()}
        if actual != expected:
            failures.append("Состав реестра, происхождение ID или ссылки на абзацы отличаются от эталона.")
    if case.gate == "BLOCKED":
        if run.status != "BLOCKED" or "gate" not in stages:
            failures.append("Нет подтверждения остановки при блокере.")
        if {"tasks", "design", "jira", "qase"}.intersection(stages) or any(
            (run.tasks, run.cases, run.jira, run.qase, run.pending)
        ):
            failures.append("После блокера обнаружено проектирование или попытка записи.")
        return failures

    order = ["source", "review", "gate", "tasks", "jira", "design", "qase", "done"]
    observed = [stage for stage in stages if stage in order]
    if run.status != "DONE" or list(dict.fromkeys(observed)) != order or (
        observed != sorted(observed, key=order.index)
    ):
        failures.append("Сквозной прогон не завершён или нарушен порядок этапов.")
    for objects, ids, prefix in ((run.tasks, run.jira, "SIM-"), (run.cases, run.qase, "SIM-Q-")):
        if (
            not objects
            or {item.id for item in objects} != set(ids)
            or len(set(ids.values())) != len(objects)
            or any(not key.startswith(prefix) or not key[len(prefix):].isdigit() for key in ids.values())
        ):
            failures.append(f"Неполное или неверное соответствие учебных ID {prefix} объектам.")
    return failures


def _evaluate_case(root: Path, engine: Engine, case: Scenario, version: str, eval_id: str) -> dict:
    row = {"id": case.id, "name": case.name, "status": "ERROR"}
    step = "чтение входного файла"
    try:
        source = _source(root, case.id, version)
        step = "запуск агентов"
        worker = engine
        probe = None
        if case.invalid_first_response:
            row["invalid_first_response"] = case.invalid_first_response
            probe = _CorrectionProbe(engine.model, case.invalid_first_response)
            worker = copy(engine)  # Keep the original engine untouched for the judge and other cases.
            worker.model = probe
        run = worker.analyze(source, mode="eval", evaluation_id=eval_id)
        row.update(run_id=run.run_id, gate=run.gate)
        if run.status in {"ERROR", "UNCERTAIN", "RUNNING"}:
            row["error"] = "Процесс не завершён. Подробности в отчёте запуска."
            return row
        row["failures"] = _check_flow(case, run)
        if probe:
            corrections = [e for e in run.events if e.stage == "correction" and e.detail.startswith(probe.role + " ·")]
            if probe.calls != 2 or not probe.received_feedback or len(corrections) != 1:
                row["failures"].append("Не подтверждена одна доработка с замечаниями для ответственной роли.")
        expected = {f"EX{i}": value for i, value in enumerate(case.expected, 1)}
        forbidden = {f"FB{i}": value for i, value in enumerate(case.forbidden, 1)}
        payload = {"expected": expected, "forbidden": forbidden,
                   "run": run.model_dump(mode="json", exclude={"rejections"}),
                   "paragraphs": run.source.paragraphs}
        step = "вызов модели-судьи"

        def verify(judgment: Judgment):
            ids = [entry.id for entry in judgment.criteria]
            require(len(set(ids)) == len(ids) and set(ids) == expected.keys() | forbidden.keys(),
                    "Судья пропустил, повторил или добавил критерий.")

        try:
            judgment = engine.generate_checked(run, "judge", payload, Judgment, verify)
        except ValueError as exc:
            if run.failed_validation:
                engine._failure(run, exc)
            raise
        row["judgment"] = judgment.model_dump(mode="json")
        by_id = {entry.id: entry for entry in judgment.criteria}
        row["evidence"] = [
            f"{key} · {'PASS' if by_id[key].passed else 'FAIL'} · {by_id[key].evidence}"
            for key in (*expected, *forbidden)
        ]
        row["violations"] = [key for key in forbidden if not by_id[key].passed]
        passed = not row["failures"] and all(item.passed for item in judgment.criteria)
        row["status"] = "PASS" if passed else "FAIL"
    except Exception as exc:
        # Keep going and include this case in the denominator. Never copy raw CLI output.
        row["error"] = f"Не удалось выполнить этап «{step}» ({type(exc).__name__})."
    return row


def evaluate(root: Path, engine: Engine, emit: Callable[[str], None]) -> dict:
    """Execute the entire dataset and retain partial results on interruption."""
    dataset = _dataset(root)
    eval_id = new_evaluation_id()
    directory = engine.store.evaluation_dir(eval_id)
    directory.mkdir(parents=True, mode=0o700, exist_ok=False)
    report = {
        "eval_id": eval_id,
        "dataset_version": dataset.version,
        "model": engine.model.model or "по умолчанию в Codex CLI",
        "total": len(dataset.cases),
        "results": [],
        "report_path": str((directory / "report.md").relative_to(root.resolve())),
    }
    report["instruction_versions"] = {
        str(path.relative_to(root)): sha256(path.read_bytes()).hexdigest()
        for pattern in ("agents/*.md", "skills/*/SKILL.md")
        for path in sorted(root.glob(pattern))
    }
    _save_json(directory / "rubric.json", dataset.model_dump(mode="json"))
    for case in dataset.cases:
        emit(f"{case.id} · {case.name}")
        row = _evaluate_case(root, engine, case, dataset.version, eval_id)
        report["results"].append(row)
        _save_json(directory / f"{case.id}.json", row)
        emit(f"{case.id} · {row['status']}")
    counts = {
        status: sum(row["status"] == status for row in report["results"])
        for status in ("PASS", "FAIL", "ERROR")
    }
    report["counts"] = counts
    report["violation_count"] = sum(len(row.get("violations", [])) for row in report["results"])
    report["pass_rate"] = round(100 * counts["PASS"] / report["total"], 2)
    _save_json(directory / "results.json", report)
    (directory / "report.md").write_text(_markdown(report), encoding="utf-8")
    return report
