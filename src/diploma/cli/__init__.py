"""Russian terminal interface. Business decisions belong to the workflow engine."""
from __future__ import annotations

import json
import re
import sys
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Literal

import questionary
import typer
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table
from rich.text import Text

from diploma.contracts import Action, Review, Run
from diploma.evaluation import demo_sources, evaluate
from diploma.reports import SEVERITIES, markdown, unverified_lines
from diploma.storage import Store


class _RussianHelp:
    def get_help(self, ctx):
        text = super().get_help(ctx)
        for label, translation in (
            ("Usage:", "Запуск"), ("[OPTIONS]", "[ПАРАМЕТРЫ]"),
            ("COMMAND [ARGS]...", "КОМАНДА [АРГУМЕНТЫ]..."),
            ("Options:", "Параметры"), ("Arguments:", "Аргументы"),
            ("Commands:", "Команды"), ("[required]", "[обязательно]"),
            ("Show this message and exit.", "Показать справку и выйти."),
        ):
            text = text.replace(label, translation)
        return text


class _Group(_RussianHelp, typer.core.TyperGroup):
    pass


class _Command(_RussianHelp, typer.core.TyperCommand):
    pass


app = typer.Typer(
    cls=_Group,
    help="Анализ требований, задачи Jira и тест-кейсы Qase.",
    invoke_without_command=True,
    add_completion=False,
    pretty_exceptions_enable=False,
    rich_markup_mode=None,
)
console = Console(markup=False, highlight=False, emoji=False, force_terminal=sys.stdout.isatty())


def _plain(value: str) -> str:
    """Expose invisible control / direction overrides without interpreting markup."""
    return "".join(
        c if c == "\n" or unicodedata.category(c) not in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        else json.dumps(c, ensure_ascii=True)[1:-1]
        for c in value
    )


def _emit(message: str) -> None:
    console.print(Text(_plain(message)), soft_wrap=True)


def _terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _clear_screen() -> None:
    # Keep normal scrollback for long reports until the user leaves this screen.
    if _terminal():
        sys.stdout.write("\x1b[2J\x1b[3J\x1b[H")
        sys.stdout.flush()


def _menu_screen(title: str) -> None:
    _clear_screen()
    console.rule(title)


def _wait_for_menu() -> None:
    input("\nНажмите Enter, чтобы вернуться в меню… ")


@contextmanager
def _busy(message: str):
    """Keep long operations visible without animating redirected output."""
    if not _terminal() or not console.is_interactive:
        _emit(message)
        yield
        return
    progress = Progress(
        SpinnerColumn(style="cyan"), TextColumn("{task.description}", markup=False),
        TimeElapsedColumn(), console=console, transient=True,
        redirect_stdout=False, redirect_stderr=False,
    )
    progress.add_task(_plain(message), total=None)
    with progress:
        yield


@contextmanager
def _engine():
    from diploma.workflow import Engine

    engine = Engine(Path.cwd(), emit=_emit, busy=_busy)
    try:
        yield engine
    finally:
        engine.close()


def _summary(run: Run, store: Store) -> None:
    console.rule(Text(_plain(run.source.title)))
    _emit(f"{run.run_id} · {run.status} · Quality Gate — {run.gate}")
    if run.mode in {"demo", "eval"}:
        _emit("Учебный запуск без записи в облачные проекты.")
    if run.review:
        _emit(run.review.summary)
        if isinstance(run.review, Review):
            generated = sum(rule.origin == "generated" for rule in run.review.registry)
            _emit(f"Требований в реестре — {len(run.review.registry)} · Присвоено ID — {generated}")
        for finding in run.review.findings:
            refs = (" · " + ", ".join(finding.requirement_ids)) if finding.requirement_ids else ""
            _emit(f"• {SEVERITIES[finding.severity]}{refs} — {finding.message}")
            if finding.question:
                _emit(f"  {finding.question}")
    if run.error:
        _emit("Ошибка — " + run.error)
    if run.failed_validation:
        for line in unverified_lines(run, store.rejected_reviews(run)):
            _emit(line)
        _emit(f"Отклонённые ответы — runs/{run.run_id}/rejected/")
    _emit(f"Задач — {len(run.tasks)} · Тест-кейсов — {len(run.cases)}")
    _emit(f"Отчёт — runs/{run.run_id}/report.md")


def _select(message: str, choices: list[str]) -> str | None:
    return questionary.select(
        message, choices=choices, instruction="Стрелки для выбора, Enter для подтверждения"
    ).ask(kbi_msg="Действие отменено.")


def _confirm(actions: list[Action]) -> bool:
    if not actions:
        return False
    console.rule("Предварительный просмотр")
    _emit("Проверьте назначение и полный состав каждого вызова. Вложения не добавляются.")
    data = [action.model_dump(mode="json") for action in actions]
    _emit(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))
    if not _terminal():
        _emit("Для подтверждения нужен интерактивный терминал. Отправка отменена.")
        return False
    return _select(
        f"Отправить все показанные объекты ({len(actions)}) в {actions[0].target.upper()}?",
        ["Отменить", "Отправить"],
    ) == "Отправить"


def _check_status(run: Run) -> None:
    if run.status in {"ERROR", "UNCERTAIN"}:
        raise typer.Exit(1)
    if run.status == "BLOCKED":
        raise typer.Exit(2)


@app.command(cls=_Command)
def doctor(
    local: Annotated[bool, typer.Option("--local", help="Проверить только Codex и роли.")] = False,
) -> None:
    """Проверить подключения без записи данных."""
    with _engine() as engine:
        with _busy("Проверяю Codex…" if local else "Проверяю Codex, Confluence, Jira и Qase…"):
            messages = engine.model.doctor() if local else engine.doctor()
        for message in messages:
            _emit(message)


@app.command(cls=_Command)
def demo() -> None:
    """Проанализировать два встроенных примера через Codex."""
    with _engine() as engine:
        ok = True
        for source, expected in zip(demo_sources(Path.cwd()), (("PASS", "DRAFT"), ("BLOCKED", "BLOCKED")), strict=True):
            run = engine.analyze(source, mode="demo")
            _summary(run, engine.store)
            ok &= (run.gate, run.status) == expected
        if not ok:
            raise typer.Exit(1)


@app.command(cls=_Command)
def analyze(
    page_id: Annotated[str, typer.Argument(help="Идентификатор страницы Confluence.")],
    staged: Annotated[bool, typer.Option("--staged", help="Отложить тест-дизайн до создания задач Jira.")] = False,
) -> None:
    """Подготовить черновики по странице Confluence."""
    with _engine() as engine:
        run = engine.live(page_id, staged=staged)
        _summary(run, engine.store)
        _check_status(run)


@app.command(cls=_Command)
def history() -> None:
    """Показать локальную историю запусков."""
    with _engine() as engine:
        table = Table("Запуск", "Режим", "Статус", "Решение")
        for run_id in engine.store.ids():
            try:
                run = engine.store.load(run_id)
            except (ValueError, OSError):
                table.add_row(Text(_plain(run_id)), "—", "Ошибка чтения", "—")
            else:
                table.add_row(Text(_plain(run.run_id)), run.mode, run.status, run.gate)
        if table.row_count:
            console.print(table)
        else:
            _emit("В истории пока нет запусков.")


@app.command(cls=_Command)
def show(run_id: Annotated[str, typer.Argument(help="Номер запуска из истории.")]) -> None:
    """Открыть сохранённый результат без вызова модели."""
    with _engine() as engine:
        run = engine.store.load_for_display(run_id)
        _emit(markdown(run, engine.store.rejected_reviews(run)))


@app.command(cls=_Command)
def review(
    run_id: Annotated[str, typer.Argument(help="Номер запуска из истории.")],
    target: Annotated[Literal["jira", "qase"], typer.Argument(help="Система для отправки.")],
) -> None:
    """Просмотреть данные и решить, отправлять ли их."""
    with _engine() as engine:
        run = engine.review(run_id, target, _confirm)
        _summary(run, engine.store)
        _check_status(run)


@app.command("eval", cls=_Command)
def run_evaluation() -> None:
    """Оценить весь контрольный набор с моделью-судьёй."""
    with _engine() as engine:
        report = evaluate(Path.cwd(), engine, _emit)
        table = Table("ID", "Сценарий", "Решение", "Оценка")
        for row in report["results"]:
            table.add_row(row["id"], Text(_plain(row["name"])), row.get("gate", "—"), row["status"])
        console.print(table)
        counts = report["counts"]
        _emit(f"Доля успеха — {report['pass_rate']:.2f}% · PASS {counts['PASS']} · "
              f"FAIL {counts['FAIL']} · ERROR {counts['ERROR']}")
        _emit(f"Отчёт — {report['report_path']}")
        if counts["FAIL"] or counts["ERROR"]:
            raise typer.Exit(1)


def _pick_run() -> str | None:
    with _engine() as engine:
        choices = [item for item in engine.store.ids() if re.fullmatch(r"RUN-[0-9a-f-]+", item)]
    if not choices:
        _emit("В истории пока нет запусков.")
        _wait_for_menu()
        return None
    return _select("Выберите запуск", choices)


def _menu_action(choice: str) -> bool:
    """Return whether there is a result to read before redrawing the menu."""
    _menu_screen(choice)
    if choice == "Проверить подключения":
        doctor()
    elif choice == "Демонстрация":
        demo()
    elif choice == "Анализ требований":
        page = questionary.text("ID страницы Confluence").ask(kbi_msg="Ввод отменён.")
        if not page or not page.strip():
            return False
        _menu_screen(choice)
        staged = _select("Отложить тест-дизайн до создания задач Jira?", ["Нет", "Да"])
        if staged is None:
            return False
        _menu_screen(choice)
        analyze(page.strip(), staged == "Да")
    elif choice in {"История запусков", "Проверить черновики"}:
        run_id = _pick_run()
        if not run_id:
            return False
        _menu_screen(choice)
        if choice == "История запусков":
            show(run_id)
        else:
            target = _select("Система", ["Jira", "Qase", "Назад"])
            if target not in {"Jira", "Qase"}:
                return False
            _menu_screen(choice)
            review(run_id, target.lower())
    elif choice == "Оценка агентов":
        run_evaluation()
    return True


@app.callback()
def interface(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand:
        return
    if not _terminal():
        typer.echo(ctx.get_help())
        return
    options = [
        "Анализ требований", "История запусков", "Проверить черновики",
        "Демонстрация", "Оценка агентов", "Проверить подключения", "Выход",
    ]
    try:
        while True:
            _menu_screen("QA Agent — Анализ требований и проектирование тестов")
            choice = _select("Выберите действие", options)
            if choice is None or choice == "Выход":
                return
            try:
                if not _menu_action(choice):
                    continue
            except typer.Exit:
                pass  # The command already displayed its result.
            except EOFError:
                return
            except Exception as exc:
                _error(exc)
            _wait_for_menu()
    except (EOFError, KeyboardInterrupt):
        return
    finally:
        _clear_screen()


def _error(exc: Exception) -> None:
    from diploma.workflow import safe_error

    _emit(f"Ошибка — {safe_error(exc)}")


def main() -> None:
    try:
        app(prog_name="diploma")
    except Exception as exc:
        _error(exc)
        raise SystemExit(1) from None
