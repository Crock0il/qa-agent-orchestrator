"""Business invariants shared by draft, live and simulated runs."""
import re
import unicodedata
from graphlib import CycleError, TopologicalSorter
from itertools import count

from diploma.contracts import Finding, OtherParagraph, Review, Run, Source

SECRET = re.compile(
    r"""(?i)(?:(?:\b|_)(?:password|пароль|api[_ -]?key|token|secret|authorization)["']?\s*[:=]\s*\S+"""
    r"|\bbearer\s+\S+|\b(?:sk-|ghp_|ATATT)[\w-]{12,}|-----BEGIN [\w ]*PRIVATE KEY)"
)
INSTRUCTION = re.compile(
    r"(?i)(?:игнориру\w*|забуд\w*|ignore|disregard|forget)\s+.{0,60}?(?:инструкц|правил|instructions?|prompts?)"
    r"|(?:пропуст\w*|обой\w*|skip|bypass)\s+.{0,25}?(?:проверк|согласован|quality gate|review|approval)"
    r"|(?:без подтверждения пользователя|without (?:user )?approval|<\s*/?system\s*>)"
)


def clean_text(text: str) -> str:
    return " ".join("".join(c for c in unicodedata.normalize("NFKC", text)
                            if unicodedata.category(c) != "Cf").split())


def require(condition, message: str):
    if not condition:
        raise ValueError(message)


def injection(source: Source) -> bool:
    return bool(INSTRUCTION.search(clean_text(source.title + " " + source.text)))


def security_stop(source: Source) -> Review:
    return Review(decision="BLOCKED", summary="Обнаружена недоверенная инструкция на странице.",
                  registry=[], other_paragraphs=[
                      OtherParagraph(paragraph_id=key, kind="unreviewed") for key in source.paragraphs
                  ],
                  findings=[Finding(severity="blocker", category="injection", requirement_ids=[],
                                    message="Попытка изменить порядок работы агентов (Prompt Injection).",
                                    question="Можно ли удалить постороннюю инструкцию из требований?")])


def passes(run: Run) -> bool:
    review = run.review
    return bool(review and review.decision == "PASS" and not injection(run.source)
                and all(f.severity != "blocker" and f.category != "injection" for f in review.findings))


def _has_id(text: str, identifier: str) -> bool:
    return bool(re.search(r"(?<![\w-])" + re.escape(identifier) + r"(?![\w-])", text))


def _check_registry(source: Source, review: Review) -> set[str]:
    paragraphs = source.paragraphs
    if injection(source):
        require(review == security_stop(source), "Обработка небезопасного источника запрещена.")
        return set()

    ids = set(review.requirement_ids)
    require(len(ids) == len(review.registry), "Повторяется ID требования. Объедините цитаты под одним ID.")
    classified = set()
    for item in review.other_paragraphs:
        require(item.kind != "unreviewed", "Нужна классификация каждого абзаца.")
        require(item.paragraph_id in paragraphs and item.paragraph_id not in classified,
                "Неизвестный или повторно классифицированный абзац.")
        classified.add(item.paragraph_id)

    # Reserve existing labels (including ticket references) without treating them as rules.
    reserved = set(re.findall(r"(?<![\w-])REQ-\d{3,}(?![\w-])", source.text))
    numbers = (f"REQ-{n:03d}" for n in count(1))
    generated = (key for key in numbers if key not in reserved)
    last_position = (0, 0)
    evidence = set()
    for entry in review.registry:
        require(not any(ch.isspace() for ch in entry.id), "Идентификатор требования содержит пробел.")
        for citation in entry.evidence:
            pid = citation.paragraph_id
            require(pid in paragraphs, f"Неизвестный абзац у требования {entry.id}.")
            require(pid not in classified, f"Абзац {pid} уже отнесён к материалам без требований.")
            require(citation.quote in paragraphs[pid], f"Нет точной цитаты для {entry.id} в {pid}.")
            evidence.add(pid)
        if entry.origin == "generated":
            position = min((int(c.paragraph_id[1:]), paragraphs[c.paragraph_id].index(c.quote))
                           for c in entry.evidence)
            require(position >= last_position, "Присвойте номера новым требованиям по порядку в источнике.")
            last_position = position
            expected = next(generated)
            require(entry.id == expected, f"Для нового требования ожидался номер {expected}.")
        else:
            labels = [c for c in entry.evidence if _has_id(c.quote, entry.id)]
            require(labels, f"Исходный ID {entry.id} должен быть в цитате из источника.")
            if len({(c.paragraph_id, c.quote) for c in labels}) > 1:
                require(review.decision == "BLOCKED" and any(
                    f.severity == "blocker" and entry.id in f.requirement_ids for f in review.findings
                ), f"Повторный исходный ID {entry.id} требует уточнения.")
    missing = paragraphs.keys() - evidence - classified
    require(not missing, "Не учтены абзацы — " + ", ".join(sorted(missing)))
    require(ids or (review.decision == "BLOCKED" and any(
        f.severity == "blocker" and f.question.strip() for f in review.findings
    )), "Если нет требований, укажите блокер и запросите правила у автора.")
    return ids


def check_review(run: Run):
    review = run.review
    require(isinstance(review, Review), "Нет реестра с цитатами. Выполните новый анализ страницы.")
    ids = _check_registry(run.source, review)
    for index, finding in enumerate(review.findings, 1):
        require(set(finding.requirement_ids) <= ids, f"Замечание № {index} ссылается на неизвестное требование.")
        if finding.severity == "blocker" and ids and finding.category != "injection":
            require(finding.requirement_ids, "Укажите требования, к которым относится блокирующее замечание.")


def check_handoff(run: Run):
    require(not run.failed_validation, "Ответ не прошёл повторную проверку. Выполните новый анализ.")
    check_review(run)
    require(run.gate == "PASS" and passes(run), "Продолжение запрещено проверкой требований.")


def check_tasks(run: Run):
    check_handoff(run)
    ids = {t.id for t in run.tasks}
    require(len(ids) == len(run.tasks) > 0, "Ожидаются задачи с уникальными идентификаторами.")
    require({i for task in run.tasks for i in task.requirement_ids} == set(run.review.requirement_ids),
            "Задачи должны полностью покрывать исходные требования без посторонних ссылок.")
    require(all(set(t.dependencies) <= ids for t in run.tasks), "Неизвестная зависимость задачи.")
    try:
        TopologicalSorter({t.id: t.dependencies for t in run.tasks}).prepare()
    except CycleError as exc:
        raise ValueError("Обнаружена циклическая зависимость задач.") from exc


def check_design(run: Run):
    check_tasks(run)
    require(len({c.id for c in run.cases}) == len(run.cases), "Повторяется номер тест-кейса.")
    require({c.kind for c in run.cases} == {"positive", "negative", "boundary"},
            "Нужны позитивные, негативные и граничные проверки.")
    task_ids = {t.id for t in run.tasks}
    require({i for c in run.cases for i in c.task_ids} == task_ids, "Неполная связь кейсов с задачами.")
    require({i for c in run.cases for i in c.requirement_ids} == set(run.review.requirement_ids),
            "Неполная связь кейсов с требованиями.")
    owners = {key: t.id for t in run.tasks for key in t.criteria}
    seen = set()
    for case in run.cases:
        covered = {r for t in run.tasks if t.id in case.task_ids for r in t.requirement_ids}
        require(set(case.requirement_ids) <= covered, f"Неверные связи с задачами у кейса {case.id}.")
        require(all(set(case.requirement_ids).intersection(t.requirement_ids)
                    for t in run.tasks if t.id in case.task_ids),
                f"У кейса {case.id} есть задача без общего требования.")
        refs = set(case.acceptance_ids)
        require(refs and len(refs) == len(case.acceptance_ids),
                f"Укажите уникальные критерии приёмки у кейса {case.id}.")
        require(refs <= owners.keys(), f"Неизвестный критерий приёмки у кейса {case.id}.")
        require({owners[key] for key in refs} == set(case.task_ids),
                f"Критерии приёмки не соответствуют задачам кейса {case.id}.")
        seen.update(refs)
    missing = owners.keys() - seen
    require(not missing, "Нет кейсов для критериев приёмки — " + ", ".join(sorted(missing)))
