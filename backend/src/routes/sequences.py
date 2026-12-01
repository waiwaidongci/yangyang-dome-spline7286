from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Query

from src.cache import write_allowed
from src.enums import Role
from src.errors import Problem
from src.principal import current_user, require
from src.schemas.sequences import (
    FixInput,
    SequenceDetail,
    SequenceInput,
    SequenceItem,
    SwitchCurveInput,
)
from src.services import sequences


router = APIRouter(prefix="/sequences", tags=["Show sequences"])


@router.post("", response_model=SequenceDetail, status_code=201)
def create(
    data: SequenceInput,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"sequence:{user['id']}", 20):
        raise Problem(429, "sequence_limited", "Sequence quota reached.")
    # 节目单名称唯一已承担去重，定角幂等由各幕的 Idempotency-Key 保证。
    return sequences.create(data, user["id"])


@router.get("", response_model=list[SequenceItem])
def list_sequences(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return sequences.list_sequences(limit, offset)


@router.get("/{sequence_id}", response_model=SequenceDetail)
def detail(sequence_id: UUID, _user=Depends(current_user)):
    return sequences.detail(sequence_id)


@router.post("/{sequence_id}/replan", response_model=SequenceDetail)
def replan(sequence_id: UUID, user=Depends(require(Role.ANALYST))):
    # 重试只重排，不改动定角账。
    return sequences.replan(sequence_id, user["id"])


@router.put("/{sequence_id}/curve", response_model=SequenceDetail)
def switch_curve(
    sequence_id: UUID,
    data: SwitchCurveInput,
    user=Depends(require(Role.ANALYST)),
):
    return sequences.switch_curve(sequence_id, data, user["id"])


@router.put("/{sequence_id}/acts/{act_sequence}/fix", response_model=SequenceDetail)
def fix_act(
    sequence_id: UUID,
    act_sequence: Annotated[int, Path(ge=0, le=999)],
    data: FixInput,
    key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=96)],
    user=Depends(require(Role.ANALYST)),
):
    # 定角是控制台事实，不走 Redis 配额：断网（仅 Redis 不可用）时仍可凭已领角度定幕。
    return sequences.fix_act(sequence_id, act_sequence, data, key, user["id"])
