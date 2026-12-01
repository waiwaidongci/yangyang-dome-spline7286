"""HTTP 层测试：鉴权、幂等键、请求契约与端到端连排流程。"""
import pytest
from fastapi.testclient import TestClient

from src.app import app
from tests.factories import insert_approved_run


@pytest.fixture()
def client(db):
    # 复用 conftest 中已初始化的连接池与 fakeredis；不进入 with 上下文以跳过
    # lifespan（否则其退出钩子会关闭测试共享的连接池）。
    return TestClient(app, raise_server_exceptions=True)


def _acts():
    return [
        {"sequence": 0, "target_cd_m2": 40.0, "step_limit_deg": 30.0},
        {"sequence": 1, "target_cd_m2": 50.0, "step_limit_deg": 30.0},
        {"sequence": 2, "target_cd_m2": 60.0, "step_limit_deg": 30.0},
    ]


def test_requires_authentication(client, actor):
    response = client.get("/api/sequences")
    assert response.status_code == 401


def test_reader_cannot_create_sequence(client, actor, auth):
    analyst = actor["analyst"][0]
    run_id, _ = insert_approved_run(analyst)
    response = client.post(
        "/api/sequences",
        headers=auth("reader"),
        json={"name": "http-seq-1", "curve_run_id": str(run_id), "start_angle": 0.0, "acts": _acts()},
    )
    assert response.status_code == 403


def test_end_to_end_create_fix_switch_and_replan(client, actor, auth):
    analyst = actor["analyst"][0]
    old_id, _ = insert_approved_run(analyst, knots=7, seed=3)
    new_id, _ = insert_approved_run(analyst, knots=9, seed=4)
    headers = auth("analyst")

    created = client.post(
        "/api/sequences",
        headers=headers,
        json={"name": "http-seq-e2e", "curve_run_id": str(old_id),
              "start_angle": 2.0, "acts": _acts()},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    seq_id = body["id"]
    assert len(body["plan"]) == 3
    assert all(row["curve_run_id"] == str(old_id) for row in body["plan"])

    # 缺幂等键的定角请求被拒。
    no_key = client.put(
        f"/api/sequences/{seq_id}/acts/1/fix",
        headers=headers,
        json={"angle_deg": 20.0, "curve_run_id": str(old_id)},
    )
    assert no_key.status_code == 422

    # 正常定角。
    fixed = client.put(
        f"/api/sequences/{seq_id}/acts/1/fix",
        headers={**headers, "Idempotency-Key": "claim-http-1"},
        json={"angle_deg": 20.0, "curve_run_id": str(old_id)},
    )
    assert fixed.status_code == 200, fixed.text
    row1 = next(row for row in fixed.json()["plan"] if row["sequence"] == 1)
    assert row1["status"] == "fixed" and row1["angle"] == 20.0

    # 同键重试不重复定幕。
    retry = client.put(
        f"/api/sequences/{seq_id}/acts/1/fix",
        headers={**headers, "Idempotency-Key": "claim-http-1"},
        json={"angle_deg": 21.0, "curve_run_id": str(old_id)},
    )
    assert retry.status_code == 200
    row1 = next(row for row in retry.json()["plan"] if row["sequence"] == 1)
    assert row1["angle"] == 20.0

    # 换曲线：定角保留旧曲线，其余用新曲线。
    switched = client.put(
        f"/api/sequences/{seq_id}/curve",
        headers=headers,
        json={"curve_run_id": str(new_id)},
    )
    assert switched.status_code == 200, switched.text
    plan = switched.json()["plan"]
    by_seq = {row["sequence"]: row for row in plan}
    assert by_seq[1]["curve_run_id"] == str(old_id)
    assert by_seq[0]["curve_run_id"] == str(new_id)

    # 手动重排结果稳定。
    replanned = client.post(f"/api/sequences/{seq_id}/replan", headers=headers)
    assert replanned.status_code == 200
    assert replanned.json()["plan"] == switched.json()["plan"]

    # 列表与详情可回读。
    listed = client.get("/api/sequences", headers=auth("reader"))
    assert listed.status_code == 200
    assert any(item["id"] == seq_id for item in listed.json())
    detail = client.get(f"/api/sequences/{seq_id}", headers=headers)
    assert detail.status_code == 200
    assert len(detail.json()["plan"]) == 3


def test_create_with_unapproved_curve_rejected(client, actor, auth):
    analyst = actor["analyst"][0]
    run_id, _ = insert_approved_run(analyst, approved=False)
    response = client.post(
        "/api/sequences",
        headers=auth("analyst"),
        json={"name": "http-seq-bad", "curve_run_id": str(run_id),
              "start_angle": 0.0, "acts": _acts()},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "curve_not_approved"


def test_unknown_sequence_returns_404(client, actor, auth):
    from uuid import uuid4
    response = client.get(f"/api/sequences/{uuid4()}", headers=auth("reader"))
    assert response.status_code == 404
