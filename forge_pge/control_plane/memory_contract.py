"""Wire selection of explicit project preference revisions (never values)."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Key = Literal["export_format", "answer_length", "code_style", "language"]


class RecallReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: Key
    revision: int = Field(ge=1, le=2_147_483_647, strict=True)


class MemorySelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    preferences: list[RecallReference] = Field(min_length=1, max_length=4)

    def references(self) -> list[str]:
        if len({ref.key for ref in self.preferences}) != len(self.preferences):
            raise ValueError("Select each preference at most once")
        return sorted(f"{ref.key}:{ref.revision}" for ref in self.preferences)
