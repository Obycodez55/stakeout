import json
import re
from pathlib import Path
from typing import Annotated, Any

from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from stakeout_shared.settings import LATE_S

FORMAT_VERSION = 1
LABELS_NAME = "labels.json"
DEFAULT_MOMENT_TOLERANCE_S = 20.0
DEFAULT_PEAK_TOLERANCE_S = 30.0
DEFAULT_EARLY_S = 5.0
RECAP_POINT_S = 30.0

_CLOCK = re.compile(r"(\d+):([0-5]\d):([0-5]\d)")


class UnsupportedLabelsVersionError(ValueError):
    pass


def parse_clock(text: str) -> float:
    match = _CLOCK.fullmatch(text)
    if match is None:
        raise ValueError(f"{text!r} isn't a time of the form HH:MM:SS")
    hours, minutes, seconds = (int(part) for part in match.groups())
    return float(hours * 3600 + minutes * 60 + seconds)


def _clock(value: Any) -> Any:
    return parse_clock(value) if isinstance(value, str) else value


Clock = Annotated[float, BeforeValidator(_clock)]


class MomentLabel(BaseModel):
    id: str
    at: Clock
    tolerance_s: float = DEFAULT_MOMENT_TOLERANCE_S
    description: str = ""
    keywords: list[str] = Field(default_factory=list)


class HypePeakLabel(BaseModel):
    at: Clock
    tolerance_s: float = DEFAULT_PEAK_TOLERANCE_S
    size: str | None = None


class QuietRange(BaseModel):
    start: Clock = Field(validation_alias=AliasChoices("start", "from"))
    end: Clock = Field(validation_alias=AliasChoices("end", "to"))


class Occurrence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    at: Clock
    early_s: float = DEFAULT_EARLY_S
    late_s: float = LATE_S


class Recap(BaseModel):
    model_config = ConfigDict(extra="forbid")

    at: Clock | None = None
    start: Clock | None = None
    end: Clock | None = None

    @model_validator(mode="after")
    def _one_form(self) -> "Recap":
        segment = self.start is not None and self.end is not None
        if (self.at is not None) == segment:
            raise ValueError("a recap is either {at} or {start, end}")
        return self

    def covers(self, t: float) -> bool:
        if self.at is not None:
            return abs(t - self.at) <= RECAP_POINT_S
        assert self.start is not None and self.end is not None
        return self.start <= t <= self.end


class TriggerLabel(BaseModel):
    id: str
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
    # required, so a negative case is written as [] and a forgotten list isn't read as one
    occurrences: list[Occurrence]
    recaps: list[Recap] = Field(default_factory=list)


class Labels(BaseModel):
    format_version: int
    exhaustive: bool = False
    moments: list[MomentLabel] = Field(default_factory=list)
    hype_peaks: list[HypePeakLabel] = Field(default_factory=list)
    quiet: list[QuietRange] = Field(default_factory=list)
    triggers: list[TriggerLabel] = Field(default_factory=list)

    @field_validator("triggers")
    @classmethod
    def _unique_ids(cls, triggers: list[TriggerLabel]) -> list[TriggerLabel]:
        ids = [t.id for t in triggers]
        if len(ids) != len(set(ids)):
            raise ValueError("trigger ids must be unique")
        return triggers


def read_labels(set_dir: Path) -> Labels:
    path = set_dir / LABELS_NAME
    if not path.is_file():
        raise FileNotFoundError(f"{path}: no labels file for this replay set")
    raw = json.loads(path.read_text(encoding="utf-8"))
    version = raw.get("format_version") if isinstance(raw, dict) else None
    if not isinstance(version, int):
        raise ValueError(f"{path}: missing integer format_version")
    if version > FORMAT_VERSION:
        raise UnsupportedLabelsVersionError(
            f"{path} has format_version {version}, but this code reads up to "
            f"{FORMAT_VERSION}; upgrade Stakeout to read it"
        )
    try:
        return Labels.model_validate(raw)
    except ValidationError as exc:
        raise ValueError(f"{path}: {exc}") from exc
