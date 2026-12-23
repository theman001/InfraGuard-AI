"""
core/db.py — SQLite 연결 및 테이블 초기화

- DB 파일: db/app.db
- 앱 시작 시 init_db() 한 번 호출 → 테이블 없으면 생성
- law_registry는 laws_registry.json 시드 데이터로 최초 1회 삽입 (RAG '다시 만들기'가 이 값으로 초기화)
"""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import os

_DEFAULT_DB = Path(__file__).parent.parent / "db" / "app.db"
DB_PATH = Path(os.environ.get("DB_PATH", str(_DEFAULT_DB)))
SEED_PATH = Path(__file__).parent.parent / "data" / "laws_registry.json"

DB_PATH.parent.mkdir(parents=True, exist_ok=True)


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")  # SQLite는 연결마다 켜야 한다
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_schema() -> None:
    """테이블 생성·시드·마이그레이션. admin 계정은 만들지 않는다 (API 프로세스용)."""
    from core.crypto import require_key
    require_key()
    with get_conn() as conn:
        _create_tables(conn)
        _seed_law_registry(conn)
        _migrate_data(conn)


def init_db() -> None:
    from core.auth import ensure_admin_exists
    init_schema()
    ensure_admin_exists()


def _create_tables(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS law_registry (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            law_name            TEXT    NOT NULL,
            mst_id              TEXT    NOT NULL UNIQUE,
            law_type            TEXT,
            category            TEXT,
            sector              TEXT,
            cert                TEXT,
            articles            TEXT,
            is_active           INTEGER NOT NULL DEFAULT 1,
            last_effective_date TEXT,
            created_at          TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            updated_at          TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS users (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            username        TEXT    NOT NULL UNIQUE,
            role            TEXT    NOT NULL DEFAULT 'user',
            status          TEXT    NOT NULL DEFAULT 'active',
            totp_secret     TEXT,
            totp_enabled    INTEGER NOT NULL DEFAULT 0,
            law_api_key     TEXT,
            llm_api_key     TEXT,
            last_otp_step   INTEGER,
            enrol_code_hash TEXT,
            enrol_expires   INTEGER,
            created_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS login_attempts (
            username        TEXT    PRIMARY KEY,
            failures        INTEGER NOT NULL,
            locked_until    INTEGER NOT NULL,
            last_at         INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS templates (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id         INTEGER NOT NULL REFERENCES users(id),
            template_name   TEXT    NOT NULL,
            items           TEXT    NOT NULL DEFAULT '{}',
            created_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            updated_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS reports (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id             INTEGER NOT NULL REFERENCES users(id),
            template_id         INTEGER REFERENCES templates(id) ON DELETE SET NULL,
            template_snapshot   TEXT,
            summary             TEXT,
            prompt              TEXT,
            result              TEXT,
            created_at          TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS sessions (
            token       TEXT    PRIMARY KEY,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            expires_at  TEXT    NOT NULL,
            created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        );
    """)
    conn.execute("BEGIN IMMEDIATE")  # 두 프로세스가 동시에 떠도 마이그레이션·시드가 겹치지 않게
    # 기존 DB 마이그레이션 — 컬럼 없으면 추가 (idempotent)
    _migrate_users_api_keys(conn)
    if "articles" not in {row[1] for row in conn.execute("PRAGMA table_info(law_registry)")}:
        conn.execute("ALTER TABLE law_registry ADD COLUMN articles TEXT")


def _migrate_users_api_keys(conn: sqlite3.Connection) -> None:
    """users 테이블에 뒤에 추가된 컬럼이 없으면 추가."""
    existing = {
        row[1]
        for row in conn.execute("PRAGMA table_info(users)").fetchall()
    }
    if "law_api_key" not in existing:
        conn.execute("ALTER TABLE users ADD COLUMN law_api_key TEXT")
    if "llm_api_key" not in existing:
        conn.execute("ALTER TABLE users ADD COLUMN llm_api_key TEXT")
    for column, kind in (("last_otp_step", "INTEGER"), ("enrol_code_hash", "TEXT"), ("enrol_expires", "INTEGER")):
        if column not in existing:
            conn.execute(f"ALTER TABLE users ADD COLUMN {column} {kind}")


def _migrate_data(conn: sqlite3.Connection) -> None:
    """옛 DB 정리: 평문 OTP 시크릿 암호화, 외래키를 켜기 전에 생긴 고아 행 제거 (idempotent)."""
    from core.crypto import encrypt_key, is_encrypted
    rows = conn.execute("SELECT id, totp_secret FROM users WHERE totp_secret IS NOT NULL").fetchall()
    conn.executemany(
        "UPDATE users SET totp_secret = ? WHERE id = ?",
        [(encrypt_key(r["totp_secret"]), r["id"]) for r in rows if not is_encrypted(r["totp_secret"])],
    )
    conn.execute("DELETE FROM sessions WHERE user_id NOT IN (SELECT id FROM users)")
    conn.execute("UPDATE reports SET template_id = NULL WHERE template_id NOT IN (SELECT id FROM templates)")


def reset_law_registry() -> int:
    """법령 목록을 기본값으로 되돌린다 (관리 화면에서 추가·수정한 항목은 사라진다). 반환값: 법령 수."""
    with get_conn() as conn:
        conn.execute("DELETE FROM law_registry")
        _seed_law_registry(conn)  # 시드를 못 읽으면 삭제도 함께 취소된다
        return conn.execute("SELECT COUNT(*) FROM law_registry").fetchone()[0]


def _seed_law_registry(conn: sqlite3.Connection) -> None:
    """DB에 law_registry 데이터가 없을 때만 JSON 시드 삽입"""
    count = conn.execute("SELECT COUNT(*) FROM law_registry").fetchone()[0]
    if count > 0:
        return

    with open(SEED_PATH, encoding="utf-8") as f:
        laws = json.load(f)

    conn.executemany(
        """
        INSERT INTO law_registry (law_name, mst_id, law_type, category, sector, cert, articles)
        VALUES (:law_name, :mst_id, :law_type, :category, :sector, :cert, :articles)
        """,
        [{**law, "articles": ",".join(law.get("articles", [])) or None} for law in laws],
    )
    print(f"[db] law_registry 시드 데이터 {len(laws)}건 삽입 완료")
