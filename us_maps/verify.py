"""Bounded verification of caller-held US assignments against the loaded release."""
from collections import Counter
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, SkipValidation, ValidationError

from .assignment import Pin

CallerID = Annotated[str, Field(strict=True, min_length=1, max_length=64)]
StateID = Annotated[str, Field(pattern=r"^us-state-[0-9]{2}$")]
PlaceID = Annotated[str, Field(pattern=r"^us-place-[0-9]{7}$")]


class VerifyPoint(Pin):
    id: CallerID
    state: StateID | None
    place: PlaceID | None


class VerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Validate rows individually so one bad point cannot discard the other answers.
    points: Annotated[list[SkipValidation[VerifyPoint]], Field(min_length=1, max_length=100)]


class Assigned(BaseModel):
    id: CallerID
    state: StateID
    place: PlaceID | None


class Unresolved(BaseModel):
    id: CallerID
    unresolved: Literal["outside_pilot_coverage", "uncertain_place_geometry", "ambiguous_state"]


class Invalid(BaseModel):
    index: int
    id: CallerID | None = None
    reason: Literal["invalid_id", "duplicate_id", "invalid_point"]


class VerifyResult(BaseModel):
    dataset_version: str
    checked: int
    changed: list[Assigned | Unresolved]
    invalid: list[Invalid]


def caller_id(row):
    value = row.get("id") if isinstance(row, dict) else None
    if isinstance(value, str) and 1 <= len(value) <= 64:
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return None
        return value
    return None


def verify_points(data, points):
    if not data.verify_slot.acquire(blocking=False):
        raise HTTPException(429, "Another US verification is in progress.", headers={"Retry-After": "1"})
    try:
        ids = [caller_id(row) for row in points]
        counts = Counter(ids)
        changed, invalid = [], []
        with data.assignment_reader() as assign:
            for index, (row, uid) in enumerate(zip(points, ids, strict=True)):
                if uid is None:
                    invalid.append({"index": index, "reason": "invalid_id"})
                    continue
                if counts[uid] > 1:
                    invalid.append({"index": index, "id": uid, "reason": "duplicate_id"})
                    continue
                try:
                    pin = VerifyPoint.model_validate(row)
                except ValidationError:
                    invalid.append({"index": index, "id": uid, "reason": "invalid_point"})
                    continue
                answer = assign(pin.longitude, pin.latitude)
                if (answer.get("state"), answer.get("place")) != (pin.state, pin.place):
                    changed.append({"id": uid, **answer})
        return {"dataset_version": data.version, "checked": len(points) - len(invalid),
                "changed": changed, "invalid": invalid}
    finally:
        data.verify_slot.release()
