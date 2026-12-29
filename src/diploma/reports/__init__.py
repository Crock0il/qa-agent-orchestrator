"""Russian, self-contained Markdown for one QA workflow run."""
import html
import re
import unicodedata
from collections.abc import Iterable

from diploma.contracts import Review, Run
from diploma.workflow.checks import INSTRUCTION, SECRET, clean_text

KINDS = {"positive": "Позитивный", "negative": "Негативный", "boundary": "Граничный"}
SEVERITIES = {"warning": "Предупреждение", "blocker": "Блокирующее замечание"}
PARAGRAPH_KINDS = {"heading": "Заголовок", "context": "Контекст", "reference": "Ссылка",
                   "example": "Пример", "unreviewed": "Проверка безопасности остановила анализ"}


def markdown_text(value: str) -> str:
    """Render agent text as inert, single-line Markdown, including in tables."""
    value = " ".join(value.split())
    value = "".join(c for c in value if unicodedata.category(c) not in {"Cc", "Cf"})
    return re.sub(r"([\\`*_|\[\]~])", r"\\\1", html.escape(value, quote=False))


def _refs(values: list[str], mapping: dict[str, str] | None = None) -> str:
    mapping = mapping or {}
    return ", ".join(
        markdown_text(value) + (f" ({markdown_text(mapping[value])})" if value in mapping else "")
        for value in values
    ) or "—"


def unverified_lines(run: Run, reviews: Iterable[tuple[int, object]]) -> list[str]:
    """Extract only human-facing fields, without accepting a partial Review."""
    if not run.failed_validation:
        return []
    lines = ["ВНИМАНИЕ. Обе попытки отклонены. Данные ниже не проверены.",
             "Обработка остановлена. Публикация из этого запуска запрещена."]
    seen = set()
    for attempt, review in reviews:
        findings = review.get("findings") if isinstance(review, dict) else None
        if not isinstance(findings, list):
            continue
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            for key, label in (("message", "Замечание"), ("question", "Вопрос")):
                value = finding.get(key)
                if not isinstance(value, str):
                    continue
                text = clean_text(value)
                if not text or text in seen or SECRET.search(text) or INSTRUCTION.search(text):
                    continue
                seen.add(text)
                lines.append(f"Попытка {attempt} · {label} · {text}")
    return lines


def markdown(run: Run, reviews: Iterable[tuple[int, object]] = ()) -> str:
    """Summarize confirmed IDs separately from drafts and simulated operations."""
    source = run.source
    lines = [
        f"# {markdown_text(source.title)}",
        "",
        f"Запуск **{markdown_text(run.run_id)}** · {run.mode} · {run.status}",
        "",
        f"Источник {markdown_text(source.page_id)} · версия {markdown_text(source.version)} · модель {markdown_text(run.model)}",
        "",
        f"**Quality Gate — {run.gate}**",
        "",
    ]
    if run.mode in {"demo", "eval"}:
        lines.append("Синтетический пример. Записи в облачных проектах нет. Все внешние ID учебные.")
    elif run.pending:
        lines.append("Есть незавершённая операция. Перед повтором проверьте состояние объекта.")
    elif not run.jira and not run.qase:
        lines.append("Подтверждённых записей во внешних системах нет.")
    if run.error:
        lines.extend(["", f"**Ошибка** — {markdown_text(run.error)}"])
    if run.rejections:
        lines.extend(["", "## Отклонённые ответы", ""])
        if run.failed_validation:
            lines.extend(f"- {markdown_text(line)}" for line in unverified_lines(run, reviews))
            lines.append("")
        for ref in run.rejections:
            lines.append(f"- [{ref.role} · попытка {ref.attempt}](rejected/{ref.filename})")
    if run.review:
        lines.extend(["", "## Анализ требований", "", markdown_text(run.review.summary), ""])
        for finding in run.review.findings:
            refs = f" ({_refs(finding.requirement_ids)})" if finding.requirement_ids else ""
            lines.append(f"- **{SEVERITIES[finding.severity]}**{refs} — {markdown_text(finding.message)}")
            if finding.question:
                lines.append(f"  - {markdown_text(finding.question)}")
        if isinstance(run.review, Review):
            lines.extend(["", "## Реестр требований", ""])
            if run.review.registry:
                lines.extend(["| ID | Происхождение | Требование | Абзац и цитата |", "| --- | --- | --- | --- |"])
                for entry in run.review.registry:
                    origin = "Из источника" if entry.origin == "original" else "Присвоен"
                    quotes = "<br>".join(f"{markdown_text(e.paragraph_id)} · {markdown_text(e.quote)}"
                                         for e in entry.evidence)
                    lines.append(f"| {markdown_text(entry.id)} | {origin} | {markdown_text(entry.statement)} | {quotes} |")
            else:
                lines.append("Реестр пуст.")
            if run.review.other_paragraphs:
                lines.extend(["", "### Остальные абзацы", ""])
                paragraphs = source.paragraphs
                unsafe = any(f.category == "injection" for f in run.review.findings)
                for item in run.review.other_paragraphs:
                    label = f"- {markdown_text(item.paragraph_id)} · {PARAGRAPH_KINDS[item.kind]}"
                    if not unsafe and item.kind != "unreviewed":
                        label += " · " + markdown_text(paragraphs.get(item.paragraph_id, ""))
                    lines.append(label)
        if run.tasks or run.cases:
            lines.extend(["", "## Покрытие", "", "| Правило | Задачи и Jira | Кейсы и Qase |",
                          "| --- | --- | --- |"])
            for rid in run.review.requirement_ids:
                tasks = [t.id for t in run.tasks if rid in t.requirement_ids]
                cases = [c.id for c in run.cases if rid in c.requirement_ids]
                lines.append(f"| {markdown_text(rid)} | {_refs(tasks, run.jira)} | {_refs(cases, run.qase)} |")
    if run.tasks:
        lines.extend(["", "## Задачи разработки"])
    for task in run.tasks:
        lines.extend([
            "", f"### {_refs([task.id], run.jira)} · {markdown_text(task.title)}", "",
            f"Требования — {_refs(task.requirement_ids)}",
            "", f"Зависимости — {_refs(task.dependencies, run.jira)}",
            "", markdown_text(task.description), "", "**Критерии приёмки**", "",
        ])
        if run.schema_version == "1.0":
            lines.extend(f"- {markdown_text(item)}" for item in task.acceptance)
        else:
            for key, text in task.criteria.items():
                linked = [case.id for case in run.cases if key in case.acceptance_ids]
                lines.append(f"- **{markdown_text(key)}** · {markdown_text(text)}")
                if run.cases:
                    lines.append(f"  - Кейсы — {_refs(linked, run.qase)}")
    if run.cases:
        lines.extend(["", "## Тестовая модель", "", "Тест-кейсы спроектированы, исполнение не проводилось."])
    for case in run.cases:
        lines.extend([
            "", f"### {_refs([case.id], run.qase)} · {markdown_text(case.title)}", "",
            f"{KINDS[case.kind]} · {_refs(case.requirement_ids)} · {_refs(case.task_ids, run.jira)}",
        ])
        if case.acceptance_ids:
            lines.extend(["", f"Критерии приёмки — {_refs(case.acceptance_ids)}"])
        lines.extend(["", "**Предусловия**", ""])
        lines.extend([f"- {markdown_text(p)}" for p in case.preconditions] or ["—"])
        lines.extend(["", "| № | Действие | Ожидаемый результат |", "| ---: | --- | --- |"])
        for index, step in enumerate(case.steps, 1):
            lines.append(f"| {index} | {markdown_text(step.action)} | {markdown_text(step.expected)} |")
    if run.events:
        lines.extend(["", "## Ход выполнения", ""])
        for event in run.events:
            lines.append(f"- {markdown_text(event.time)} · {markdown_text(event.stage)} · {markdown_text(event.detail)}")
    return "\n".join(lines).rstrip() + "\n"
