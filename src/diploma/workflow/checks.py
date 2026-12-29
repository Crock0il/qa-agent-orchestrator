"""Business invariants shared by draft, live and simulated runs."""
import re
import unicodedata
from graphlib import CycleError, TopologicalSorter

from diploma.contracts import Finding, Review, Run, Source

ID = re.compile(r"(?<![A-Z0-9])([A-Z][A-Z0-9_]{1,15}-\d+)(?!\w)")
SECRET = re.compile(
    r"(?i)(?:\b(?:password|пароль|api[_ -]?key|token|secret|authorization)\s*[:=]\s*\S+"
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


def source_ids(source: Source) -> set[str]:
    return set(ID.findall(source.text))


def injection(source: Source) -> bool:
    return bool(INSTRUCTION.search(clean_text(source.title + " " + source.text)))


def security_stop(source: Source) -> Review:
    return Review(decision="BLOCKED", summary="Обнаружена недоверенная инструкция на странице.",
                  requirement_ids=sorted(source_ids(source)),
                  findings=[Finding(severity="blocker", category="injection", requirement_ids=[],
                                    message="Попытка изменить порядок работы агентов (Prompt Injection).",
                                    question="Можно ли удалить постороннюю инструкцию из требований?")])


def passes(run: Run) -> bool:
    review = run.review
    return bool(review and review.decision == "PASS" and not injection(run.source)
                and all(f.severity != "blocker" and f.category != "injection" for f in review.findings))


def check_review(run: Run):
    ids = source_ids(run.source)
    review = run.review
    require(review, "Нет заключения аналитика.")
    require(sorted(ids) == sorted(review.requirement_ids),
            "Перечислите каждый ID источника ровно один раз — " + (", ".join(sorted(ids)) or "пустой реестр") + ".")
    require(ids or review.decision == "BLOCKED", "Без идентификаторов требований допустим только BLOCKED.")
    for index, finding in enumerate(review.findings, 1):
        require(set(finding.requirement_ids) <= ids, f"Замечание № {index} ссылается на неизвестное требование.")
        if finding.severity == "blocker" and ids and finding.category != "injection":
            require(finding.requirement_ids, "Укажите требования, к которым относится блокирующее замечание.")


def check_handoff(run: Run):
    check_review(run)
    require(run.gate == "PASS" and passes(run), "Продолжение запрещено проверкой требований.")


def check_tasks(run: Run):
    check_handoff(run)
    ids = {t.id for t in run.tasks}
    require(len(ids) == len(run.tasks) > 0, "Ожидаются задачи с уникальными идентификаторами.")
    require({i for task in run.tasks for i in task.requirement_ids} == source_ids(run.source),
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
    require({i for c in run.cases for i in c.requirement_ids} == source_ids(run.source),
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
