"""集成测试夹具：临时 PostgreSQL + fakeredis，隔离全部外部状态。"""
import os
from uuid import uuid4

import fakeredis
import pytest

# 必须在导入 src.* 之前定好环境变量。
_TEST_DSN = os.environ.setdefault(
    "TEST_DATABASE_URL", "postgresql://lab@127.0.0.1:15432/lab",
)
os.environ.setdefault("DATABASE_URL", _TEST_DSN)
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("JWT_SECRET", "test-secret-" + "x" * 40)
os.environ.setdefault("SEED_DEMO", "false")

from src import cache  # noqa: E402
from src.database import migrate, pool  # noqa: E402
from src.enums import Role  # noqa: E402
from src.security import issue_token, password_digest  # noqa: E402


TABLES = (
    "sequence_acts", "sequence_curves", "sequences",
    "reviews", "runs", "datasets", "audit_events", "users",
)


@pytest.fixture(scope="session")
def _database():
    pool.open(wait=True)
    try:
        migrate()
        yield
    finally:
        pool.close()


@pytest.fixture()
def db(_database):
    with pool.connection() as conn:
        for table in reversed(TABLES):
            conn.execute(f"TRUNCATE TABLE {table} RESTART IDENTITY CASCADE")
    yield pool
    with pool.connection() as conn:
        for table in reversed(TABLES):
            conn.execute(f"TRUNCATE TABLE {table} RESTART IDENTITY CASCADE")


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch):
    server = fakeredis.FakeRedis(decode_responses=False)
    monkeypatch.setattr(cache, "client", server)
    return server

@pytest.fixture()
def actor(db):
    """每个角色建一个账号并返回 {role: (user_id, token)}。"""
    tokens = {}
    with pool.connection() as conn:
        for role in Role:
            user_id = uuid4()
            conn.execute(
                "INSERT INTO users(id, username, role, password_hash) VALUES (%s,%s,%s,%s)",
                (user_id, f"user-{role.value}", role.value, password_digest("pw-1234567890")),
            )
            tokens[role.value] = (user_id, issue_token(str(user_id)))
    return tokens


@pytest.fixture()
def auth(actor):
    def _headers(role):
        _, token = actor[role]
        return {"Authorization": f"Bearer {token}"}
    return _headers
