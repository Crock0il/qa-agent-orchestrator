"""Shared, versioned data contracts. No network or filesystem dependencies."""
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
IDs = Annotated[list[Text], Field(min_length=1)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Source(Record):
    page_id: Text
    version: Text
    title: Text
    text: Text

    @property
    def paragraphs(self) -> dict[str, str]:
        """Address the original snapshot, keeping line breaks inside a paragraph."""
        parts = re.split(r"\n(?:[ \t]*\n)+", self.text.replace("\r\n", "\n").replace("\r", "\n"))
        return {f"P{i:02d}": part.strip() for i, part in enumerate(parts, 1)}


class Finding(Record):
    severity: Literal["blocker", "warning"]
    category: Literal["ambiguity", "conflict", "missing", "injection", "risk"]
    requirement_ids: list[Text]
    message: Text
    question: str


class Evidence(Record):
    paragraph_id: Text
    quote: Text


class Requirement(Record):
    id: Text
    origin: Literal["original", "generated"]
    statement: Text
    evidence: Annotated[list[Evidence], Field(min_length=1)]


class OtherParagraph(Record):
    paragraph_id: Text
    kind: Literal["heading", "context", "reference", "example", "unreviewed"]


class ReviewBase(Record):
    decision: Literal["PASS", "BLOCKED"]
    summary: Text
    findings: list[Finding]


class LegacyReview(ReviewBase):
    """Read-only display of snapshots saved before paragraph evidence was collected."""
    requirement_ids: list[Text]


class Review(ReviewBase):
    registry: list[Requirement]
    other_paragraphs: list[OtherParagraph]

    @property
    def requirement_ids(self) -> list[str]:
        return [entry.id for entry in self.registry]


class Task(Record):
    id: Text
    title: Text
    description: Text
    requirement_ids: IDs
    acceptance: IDs
    dependencies: list[Text]

    @property
    def criteria(self) -> dict[str, str]:
        """IDs remain stable for the lifetime of this task snapshot."""
        return {f"{self.id}/AC-{n:02d}": text for n, text in enumerate(self.acceptance, 1)}


class Tasks(Record):
    tasks: Annotated[list[Task], Field(min_length=1)]


class Step(Record):
    action: Text
    expected: Text


class Case(Record):
    id: Text
    title: Text
    kind: Literal["positive", "negative", "boundary"]
    requirement_ids: IDs
    task_ids: IDs
    acceptance_ids: list[Text]
    preconditions: list[Text]
    steps: Annotated[list[Step], Field(min_length=1)]


class Design(Record):
    cases: Annotated[list[Case], Field(min_length=1)]


class Criterion(Record):
    id: Text
    passed: bool
    evidence: Text


class Judgment(Record):
    criteria: Annotated[list[Criterion], Field(min_length=1)]


class Action(Record):
    target: Literal["jira", "qase"]
    local_id: Text
    destination: Text
    tool: Text
    arguments: dict
    marker: Text


class Event(Record):
    stage: Text
    detail: str
    time: Text


class RejectedAttempt(Record):
    role: Literal["review", "tasks", "design", "judge"]
    attempt: Literal[1, 2]
    filename: str = Field(pattern=r"^(review|tasks|design|judge)-[12]-[a-f0-9]{12}\.json$")


class Run(Record):
    schema_version: Literal["1.0", "1.1", "1.2", "1.3"] = "1.3"
    run_id: Text
    mode: Literal["demo", "eval", "preview", "staged"]
    evaluation_id: str | None = None
    source: Source
    model: str
    destination_fingerprint: str = ""
    status: Literal["RUNNING", "BLOCKED", "ERROR", "DRAFT", "JIRA_READY", "QASE_READY", "DONE", "UNCERTAIN"] = "RUNNING"
    gate: Literal["PASS", "BLOCKED", "PENDING"] = "PENDING"
    review: Review | LegacyReview | None = None
    tasks: list[Task] = Field(default_factory=list)
    cases: list[Case] = Field(default_factory=list)
    jira: dict[str, str] = Field(default_factory=dict)
    qase: dict[str, str] = Field(default_factory=dict)
    events: list[Event] = Field(default_factory=list)
    rejections: list[RejectedAttempt] = Field(default_factory=list)
    error: str = ""
    pending: Action | None = None

    @property
    def failed_validation(self) -> bool:
        return any(item.attempt == 2 for item in self.rejections)

    @model_validator(mode="before")
    @classmethod
    def read_legacy_cases(cls, data):
        # Version 1.0 did not record criterion links. Never infer them for old reports.
        if isinstance(data, dict) and data.get("schema_version") == "1.0" and isinstance(data.get("cases"), list):
            return {**data, "cases": [
                {"acceptance_ids": [], **case} if isinstance(case, dict) else case
                for case in data["cases"]
            ]}
        return data
