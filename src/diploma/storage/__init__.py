"""One private directory per execution, with append-only numbered snapshots."""
import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from diploma.contracts import RejectedAttempt, Run


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    return datetime.now(timezone.utc).strftime("RUN-%Y%m%d-%H%M%S-") + uuid4().hex[:10]


def new_evaluation_id() -> str:
    return datetime.now(timezone.utc).strftime("eval-%Y%m%dT%H%M%SZ-") + uuid4().hex[:8]


def atomic(path: Path, text: str):
    temp = path.with_name(f".{path.name}.{uuid4().hex}")
    temp.write_text(text + "\n", encoding="utf-8")
    temp.replace(path)


class Store:
    def __init__(self, root: Path):
        self.base = root / "runs"

    def evaluation_dir(self, evaluation_id: str) -> Path:
        if not re.fullmatch(r"eval-\d{8}T\d{6}Z-[a-f0-9]{8}", evaluation_id):
            raise ValueError("Неверный номер оценки.")
        directory = self.base / "evaluations" / evaluation_id
        if any(p.is_symlink() for p in (self.base, directory.parent, directory)):
            raise ValueError("Недопустимый путь к материалам оценки.")
        return directory

    def path(self, run_id: str) -> Path:
        if not re.fullmatch(r"RUN-\d{8}-\d{6}-[a-f0-9]{10}", run_id):
            raise ValueError("Неверный номер запуска.")
        folder = self.base / run_id
        if folder.is_symlink() or self.base.is_symlink():
            raise ValueError("Недопустимый путь к материалам запуска.")
        return folder

    def ids(self) -> list[str]:
        return sorted((p.parent.name for p in self.base.glob("RUN-*/run.json")), reverse=True)

    def load(self, run_id: str) -> Run:
        path = self.path(run_id) / "run.json"
        if not path.is_file():
            raise ValueError("Запуск не найден.")
        run = Run.model_validate_json(path.read_bytes())
        if run.run_id != run_id:
            raise ValueError("Номер запуска не соответствует каталогу.")
        return run

    def load_for_display(self, run_id: str) -> Run:
        """Only explicit read-only lookups may search across evaluations."""
        if (self.path(run_id) / "run.json").is_file():
            return self.load(run_id)
        for folder in (self.base / "evaluations").glob(f"eval-*/runs/{run_id}"):
            directory = self.evaluation_dir(folder.parent.parent.name)
            run = Store(directory).load(run_id)
            if run.mode != "eval" or run.evaluation_id not in (None, directory.name):
                raise ValueError("Запуск не соответствует каталогу оценки.")
            return run
        raise ValueError("Запуск не найден.")

    def run_dir(self, run: Run) -> Path:
        if run.mode == "eval":
            directory = self.evaluation_dir(run.evaluation_id or "")
            return Store(directory).path(run.run_id)
        return self.path(run.run_id)

    def reject(self, run: Run, role: str, attempt: int, feedback: str, response: str):
        folder = self.run_dir(run) / "rejected"
        if folder.is_symlink():
            raise ValueError("Недопустимый путь к отклонённым ответам.")
        folder.mkdir(mode=0o700, exist_ok=True)
        ref = RejectedAttempt(role=role, attempt=attempt,
                              filename=f"{role}-{attempt}-{uuid4().hex[:12]}.json")
        artifact = {"validated": False, "run_id": run.run_id, "role": role, "attempt": attempt,
                    "feedback": feedback, "response": response}
        atomic(folder / ref.filename, json.dumps(artifact, ensure_ascii=False, indent=2))
        run.rejections.append(ref)

    def rejected_reviews(self, run: Run):
        """Only for display. A missing diagnostic must never hide the original error."""
        if not any(r.role == "review" and r.attempt == 2 for r in run.rejections):
            return
        for ref in run.rejections:
            if ref.role != "review":
                continue
            path = self.run_dir(run) / "rejected" / ref.filename
            try:
                if path.parent.is_symlink() or path.is_symlink():
                    continue
                data = json.loads(path.read_bytes())
                if (data["run_id"] == run.run_id and data["role"] == ref.role
                        and data["attempt"] == ref.attempt and data["validated"] is False):
                    yield ref.attempt, json.loads(data["response"])
            except (OSError, KeyError, ValueError, TypeError, RecursionError):
                continue

    def save(self, run: Run):
        folder = self.run_dir(run)
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        history = folder / "history"
        history.mkdir(exist_ok=True)
        data = run.model_dump_json(indent=2)
        atomic(history / f"{len(run.events):04d}-{uuid4().hex[:8]}.json", data)
        atomic(folder / "run.json", data)
        from diploma.reports import markdown
        atomic(folder / "report.md", markdown(run, self.rejected_reviews(run)))

    @contextmanager
    def exclusive(self):
        # The OS releases the lock even after a crash. Only one publisher per project.
        import fcntl
        self.base.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.base / ".write-lock").open("a") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Уже выполняется запись. Дождитесь завершения.") from exc
            yield
