"""方言层：占位符翻译、upsert 子句、后端切换。

MySQL 分支这里只验 SQL 生成（不连真库）；连库的端到端由运维验收覆盖。
"""
import pytest

from app import db
from app.config import get_settings


@pytest.fixture
def as_mysql(monkeypatch):
    monkeypatch.setattr(get_settings(), "db_backend", "mysql", raising=False)
    yield
    monkeypatch.setattr(get_settings(), "db_backend", "sqlite", raising=False)


def test_backend_defaults_to_sqlite():
    assert db.backend() == "sqlite"
    assert db.is_mysql() is False


def test_backend_switches_to_mysql(as_mysql):
    assert db.backend() == "mysql"
    assert db.is_mysql() is True


def test_placeholder_translation():
    assert db._to_mysql_placeholders("SELECT * FROM t WHERE a=? AND b=?") == \
        "SELECT * FROM t WHERE a=%s AND b=%s"


def test_placeholder_translation_leaves_literals_alone():
    """字符串字面量里的问号不能被当成占位符替换掉。"""
    sql = "SELECT * FROM t WHERE a=? AND note='what?'"
    assert db._to_mysql_placeholders(sql) == \
        "SELECT * FROM t WHERE a=%s AND note='what?'"


def test_upsert_suffix_sqlite():
    s = db.upsert_suffix("comments", "platform, comment_id", {
        "doc_id": "COALESCE(EXCLUDED.doc_id, TABLE.doc_id)",
        "content": "EXCLUDED.content",
    })
    assert s == (" ON CONFLICT(platform, comment_id) DO UPDATE SET "
                 "doc_id=COALESCE(excluded.doc_id, comments.doc_id), "
                 "content=excluded.content")


def test_upsert_suffix_mysql(as_mysql):
    s = db.upsert_suffix("comments", "platform, comment_id", {
        "doc_id": "COALESCE(EXCLUDED.doc_id, TABLE.doc_id)",
        "content": "EXCLUDED.content",
    })
    assert s == (" ON DUPLICATE KEY UPDATE "
                 "doc_id=COALESCE(VALUES(doc_id), doc_id), "
                 "content=VALUES(content)")


def test_now_sql_per_dialect(as_mysql):
    assert db.now_sql() == "NOW()"


def test_now_sql_sqlite():
    assert db.now_sql() == "CURRENT_TIMESTAMP"


def test_ddl_differs_per_dialect(as_mysql):
    mysql_ddl = "\n".join(db.ddl())
    assert "AUTO_INCREMENT" in mysql_ddl and "utf8mb4" in mysql_ddl
    assert "AUTOINCREMENT" not in mysql_ddl


def test_ddl_sqlite_has_no_mysql_isms():
    sqlite_ddl = "\n".join(db.ddl())
    assert "AUTOINCREMENT" in sqlite_ddl
    assert "utf8mb4" not in sqlite_ddl


def test_db_identity_reflects_backend(as_mysql):
    assert db_identity_startswith("mysql://")


def test_db_identity_sqlite():
    assert db_identity_startswith("sqlite://")


def db_identity_startswith(prefix: str) -> bool:
    from app import store
    return store.db_identity().startswith(prefix)


def test_mysql_requires_pymysql_with_clear_message(as_mysql, monkeypatch):
    """没装 pymysql 时要给一句人话，而不是裸 ImportError。"""
    import builtins
    real = builtins.__import__

    def fake(name, *a, **k):
        if name == "pymysql":
            raise ImportError("no module named pymysql")
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake)
    db.reset_cache()
    with pytest.raises(RuntimeError, match="pip install pymysql"):
        db.connect()
