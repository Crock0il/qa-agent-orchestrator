"""The application service. Only this layer can ask the live client to write."""
from __future__ import annotations

import re
import tomllib
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

from pydantic import ValidationError

from diploma.codex import Codex
from diploma.contracts import Action, Design, Event, Review, Run, Source, Tasks
from diploma.storage import Store, new_evaluation_id, new_id, now
from .checks import (SECRET, check_design, check_review, check_tasks, clean_text,
                     injection, passes, require, security_stop)


def safe_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "Не удалось проверить структуру данных."
    if isinstance(exc, (ValueError, RuntimeError)) and not SECRET.search(str(exc)):
        return str(exc)[:500]
    return f"Ошибка обработки ({type(exc).__name__}). Проверьте конфигурацию и доступ."


class Engine:
    def __init__(self, root: Path, emit: Callable[[str], None] = print, *,
                 busy: Callable[[str], AbstractContextManager] = nullcontext):
        self.root = Path(root).resolve()
        self.store = Store(self.root)
        self.emit = emit
        self.busy = busy
        self._live = None
        config = self.root / "config.local.toml"
        settings = tomllib.loads(config.read_text(encoding="utf-8")).get("codex", {}) if config.exists() else {}
        timeout = settings.get("timeout", 180)
        model = settings.get("model")
        require(isinstance(timeout, int) and 1 <= timeout <= 1800, "Некорректный тайм-аут Codex.")
        require(model is None or (isinstance(model, str) and re.fullmatch(r"[\w.-]+", model)),
                "Неверное имя модели Codex.")
        self.model = Codex(self.root, model=model, timeout=timeout)

    def services(self):
        if self._live is None:
            from diploma.integrations import LiveServices
            self._live = LiveServices(self.root)
        return self._live

    def close(self):
        if self._live is not None:
            self._live.close()
            self._live = None

    def doctor(self) -> list[str]:
        return self.model.doctor() + self.services().doctor()

    def _record(self, run: Run, stage: str, message: str):
        run.events.append(Event(stage=stage, detail=message, time=now()))
        self.store.save(run)
        self.emit(message)

    def _failure(self, run: Run, exc: Exception):
        run.status = "UNCERTAIN" if run.pending else "ERROR"
        run.error = safe_error(exc)
        self._record(run, "error", run.error)
        return run

    def _generate(self, role, data, schema):
        labels = {
            "review": "Codex анализирует требования…",
            "tasks": "Codex готовит черновики задач для Jira…",
            "design": "Codex готовит тест-кейсы для Qase и матрицу покрытия…",
        }
        with self.busy(labels[role]):
            result = self.model.generate(role, data, schema)
        require(not SECRET.search(clean_text(result.model_dump_json())), "Ответ содержит секрет. Обработка остановлена.")
        return result

    def _design(self, run: Run):
        check_tasks(run)
        self._record(run, "design", "Проектирование тестов и матрицы покрытия")
        data = run.model_dump(mode="json", include={"source", "review", "tasks", "jira"})
        run.cases = self._generate("design", data, Design).cases
        check_design(run)

    def _simulate(self, run: Run, target: str):
        """Deterministic local responses. This route never instantiates a live client."""
        require(run.mode == "eval", "Имитация доступна только в режиме оценки.")
        check_tasks(run)
        if target == "qase":
            check_design(run)
        items, keys, prefix = ((run.tasks, run.jira, "SIM-") if target == "jira"
                               else (run.cases, run.qase, "SIM-Q-"))
        for index, item in enumerate(items, start=1):
            keys[item.id] = f"{prefix}{index}"
            self._record(run, target, f"Имитация {target} · {item.id} → {keys[item.id]}")

    def live(self, page_id: str, staged: bool = False) -> Run:
        require(bool(re.fullmatch(r"[0-9]+", page_id)), "Нужен цифровой ID страницы Confluence.")
        with self.busy("Читаю требования из Confluence…"):
            source = self.services().read(page_id)
        require(source.page_id == page_id, "Получена другая страница Confluence.")
        return self.analyze(source, mode="staged" if staged else "preview")

    def analyze(self, source: Source, mode: str = "demo", *, evaluation_id: str | None = None) -> Run:
        if SECRET.search(clean_text(source.model_dump_json())):
            raise ValueError("В исходных данных обнаружен секрет. Удалите его перед обработкой.")
        run = Run(run_id=new_id(), mode=mode, source=source,
                  model=self.model.model or "по умолчанию в Codex CLI")
        if mode == "eval":
            run.evaluation_id = evaluation_id or new_evaluation_id()
        if mode in {"preview", "staged"}:
            run.destination_fingerprint = self.services().destination_fingerprint()
        self._record(run, "source", f"{run.run_id} · Источник {source.page_id}, версия {source.version}")
        try:
            self._record(run, "review", "Проверка безопасности и анализ требований")
            if injection(source):
                run.review = security_stop(source)
            else:
                run.review = self._generate("review", {"source": source.model_dump()}, Review)
            if not passes(run):
                run.status = run.gate = "BLOCKED"
                self._record(run, "gate", "Quality Gate · BLOCKED. Проектирование остановлено.")
                return run
            check_review(run)
            run.gate = "PASS"
            self._record(run, "gate", "Quality Gate · PASS")
            self._record(run, "tasks", "Проектирование задач разработки")
            data = run.model_dump(mode="json", include={"source", "review"})
            run.tasks = self._generate("tasks", data, Tasks).tasks
            check_tasks(run)
            if mode == "eval":
                self._simulate(run, "jira")
            if mode != "staged":
                self._design(run)
            if mode == "eval":
                self._simulate(run, "qase")
                run.status = "DONE"
            else:
                run.status = "JIRA_READY" if mode == "staged" else "DRAFT"
            self._record(run, "done", "Обработка завершена без записи во внешние системы.")
        except Exception as exc:
            self._failure(run, exc)
        return run

    def _plan(self, run: Run, target: str) -> list[Action]:
        live = self.services()
        require(run.destination_fingerprint == live.destination_fingerprint(),
                "Настройки учебных проектов изменены. Восстановите их или выполните новый анализ.")
        require(live.read(run.source.page_id) == run.source,
                "Страница изменена. Повторите анализ перед отправкой.")
        actions = live.prepare(target, run)
        items = run.tasks if target == "jira" else run.cases
        saved = run.jira if target == "jira" else run.qase
        expected = {item.id for item in items} - saved.keys()
        todo = [a for a in actions if a.local_id not in saved]
        require(len(todo) == len(expected) and {a.local_id for a in todo} == expected
                and all(a.target == target for a in todo), "Состав пакета не соответствует черновикам.")
        require(len({a.marker for a in todo}) == len(todo), "В пакете обнаружены дубликаты.")
        require(not any(SECRET.search(clean_text(a.model_dump_json())) for a in todo),
                "В содержимом пакета обнаружен секрет.")
        return todo

    def review(self, run_id: str, target: str, confirm: Callable[[list[Action]], bool]) -> Run:
        """Only the human-facing CLI supplies confirm. Never accept a cached approval."""
        require(target in {"jira", "qase"}, "Неизвестный адресат.")
        with self.store.exclusive():
            run = self.store.load(run_id)
            require(run.mode in {"preview", "staged"}, "Учебный запуск не допускает отправку.")
            check_tasks(run)
            if target == "jira":
                require(not run.qase and not any(e.stage == "qase" for e in run.events),
                        "Этап Jira завершён. Продолжите проверку кейсов Qase.")
                require(run.status in {"DRAFT", "JIRA_READY", "UNCERTAIN", "ERROR"},
                        "Этап Jira уже завершён или недоступен.")
                if run.mode == "preview" and not run.jira:
                    check_design(run)
                saved = run.jira
            else:
                require(run.status in {"QASE_READY", "UNCERTAIN", "ERROR"}
                        and set(run.jira) == {t.id for t in run.tasks},
                        "Сначала нужны подтверждённые ключи всех задач Jira.")
                check_design(run)
                saved = run.qase
            require(not run.pending or run.pending.target == target,
                    "Сначала проверьте результат незавершённой операции.")
            try:
                service = "Jira" if target == "jira" else "Qase"
                with self.busy(f"Сверяю страницу Confluence и готовлю черновики для {service}…"):
                    live = self.services()
                    todo = self._plan(run, target)
                if run.pending:
                    require(run.pending in todo, "Параметры незавершённой операции изменились.")
                    with self.busy(f"Проверяю результат предыдущей записи в {service}…"):
                        found = live.lookup(run.pending)
                    require(found, "Результат записи неизвестен. Проверьте проект вручную. Повтор исключён.")
                    require(found not in saved.values(), "Номер уже относится к другому объекту.")
                    saved[run.pending.local_id] = found
                    run.pending = None
                    run.error = ""
                    run.status = "JIRA_READY" if target == "jira" else "QASE_READY"
                    self._record(run, target, f"Найден результат предыдущей операции · {found}")
                    with self.busy(f"Обновляю список черновиков для {service}…"):
                        todo = self._plan(run, target)
                for index, action in enumerate(todo, 1):
                    with self.busy(f"Ищу дубликаты в {service} · {index} из {len(todo)}"):
                        require(not live.lookup(action),
                                f"Найден дубликат {action.local_id}. Проверьте проект вручную.")
                if todo:
                    if confirm([action.model_copy(deep=True) for action in todo]) is not True:
                        self.emit("Отправка отменена.")
                        return run
                    with self.busy(f"Сверяю данные перед отправкой в {service}…"):
                        require(self.store.load(run_id) == run and self._plan(run, target) == todo,
                                "Изменились материалы или параметры отправки. Повторите просмотр.")
                run.error = ""
                for index, action in enumerate(todo, 1):
                    count = f"{index} из {len(todo)}"
                    with self.busy(f"Проверяю данные для {service} · {count}"):
                        require(live.read(run.source.page_id) == run.source,
                                "Версия страницы изменилась во время отправки.")
                        require(not live.lookup(action), "Выявлен дубликат. Запись остановлена.")
                    run.pending = action
                    self._record(run, target, f"Начата запись {action.local_id} · {action.destination}")
                    with self.busy(f"Отправляю в {service} и проверяю результат · {count}"):
                        key = live.create(action)
                    require(key and key not in saved.values(), "Ответ сервиса требует проверки.")
                    saved[action.local_id] = key
                    run.pending = None
                    self._record(run, target, f"Подтверждена запись {action.local_id} → {key}")
                if target == "jira":
                    run.cases = []
                    run.status = "JIRA_READY"
                    self._design(run)
                    run.status = "QASE_READY"
                    self._record(run, "done", "Итоговые кейсы подготовлены для проверки.")
                else:
                    run.status = "DONE"
                    self._record(run, "done", "Создание тест-кейсов подтверждено.")
            except Exception as exc:
                self._failure(run, exc)
            return run
