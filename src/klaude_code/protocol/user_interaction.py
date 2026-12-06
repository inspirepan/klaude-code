from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from klaude_code.protocol.llm_param import EffortLevel
from klaude_code.protocol.model_catalog import ModelCatalogEntry


class StaleUserInteractionError(ValueError):
    """The interaction is no longer pending; another client may have answered."""


type UserInteractionSource = Literal[
    "tool",
    "operation_model",
    "operation_sub_agent_model",
]


class AskUserQuestionOption(BaseModel):
    id: str
    label: str
    description: str
    markdown: str | None = None


class AskUserQuestionQuestion(BaseModel):
    id: str
    header: str
    question: str
    options: list[AskUserQuestionOption]
    multi_select: bool = False
    input_placeholder: str | None = None


class AskUserQuestionRequestPayload(BaseModel):
    kind: Literal["ask_user_question"] = "ask_user_question"
    questions: list[AskUserQuestionQuestion]


class OperationSelectOption(BaseModel):
    id: str
    label: str
    description: str
    model: ModelCatalogEntry | None = None


class OperationSelectRequestPayload(BaseModel):
    kind: Literal["operation_select"] = "operation_select"
    header: str
    question: str
    options: list[OperationSelectOption]
    input_placeholder: str | None = None
    initial_search_text: str | None = None
    initial_value: str | None = None
    initial_effort: str | None = None
    initial_speed: str | None = None
    query_effort: str | None = None
    model_efforts: dict[str, EffortLevel] = Field(default_factory=dict)
    allow_save_default: bool = False


type UserInteractionRequestPayload = AskUserQuestionRequestPayload | OperationSelectRequestPayload


class AskUserQuestionAnswer(BaseModel):
    class Annotation(BaseModel):
        markdown: str | None = None

    question_id: str
    selected_option_ids: list[str]
    other_text: str | None = None
    note: str | None = None
    annotation: Annotation | None = None


class AskUserQuestionResponsePayload(BaseModel):
    kind: Literal["ask_user_question"] = "ask_user_question"
    answers: list[AskUserQuestionAnswer]


class OperationSelectResponsePayload(BaseModel):
    kind: Literal["operation_select"] = "operation_select"
    selected_option_id: str
    save_as_default: bool | None = None
    model_efforts: dict[str, EffortLevel] | None = None


type UserInteractionResponsePayload = AskUserQuestionResponsePayload | OperationSelectResponsePayload


class UserInteractionResponse(BaseModel):
    status: Literal["submitted", "cancelled"]
    payload: UserInteractionResponsePayload | None = None


@dataclass(frozen=True)
class PendingUserInteractionRequest:
    request_id: str
    session_id: str
    source: UserInteractionSource
    tool_call_id: str | None
    payload: UserInteractionRequestPayload
