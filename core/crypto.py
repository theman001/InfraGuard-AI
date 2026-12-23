"""
core/crypto.py — API 키 암호화/복호화

Fernet 대칭 암호화 (AES-128-CBC + HMAC-SHA256).
마스터 키: .env의 ENCRYPTION_KEY (필수 — 없으면 시작하지 않는다)

사용:
  from core.crypto import encrypt_key, decrypt_key

  encrypted = encrypt_key("sk-ant-api03-...")   # str (암호문, DB 저장용)
  original  = decrypt_key(encrypted)             # str (원문)
"""

import os

from cryptography.fernet import Fernet

_fernet: Fernet | None = None

_GENERATE = 'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'


def _get_fernet() -> Fernet:
    global _fernet
    if _fernet is None:
        key = os.environ.get("ENCRYPTION_KEY", "").strip()
        if not key:
            raise RuntimeError(f"ENCRYPTION_KEY가 설정되지 않았습니다. 생성해서 .env에 넣으세요: {_GENERATE}")
        try:
            _fernet = Fernet(key.encode())
        except Exception as e:
            raise RuntimeError(f"ENCRYPTION_KEY가 유효하지 않습니다: {e}") from e
    return _fernet


def require_key() -> None:
    """기동 시 확인용."""
    _get_fernet()


def encrypt_key(plaintext: str) -> str:
    """평문 API 키 → 암호문 (str). DB에 저장할 값."""
    if not plaintext or not plaintext.strip():
        return ""
    return _get_fernet().encrypt(plaintext.strip().encode()).decode()


def decrypt_key(ciphertext: str) -> str:
    """암호문 → 평문 API 키. 복호화 실패 시 빈 문자열 반환."""
    if not ciphertext or not ciphertext.strip():
        return ""
    fernet = _get_fernet()  # 키 누락은 삼키지 않는다
    try:
        return fernet.decrypt(ciphertext.strip().encode()).decode()
    except Exception:
        return ""


def is_encrypted(value: str) -> bool:
    """값이 Fernet 암호문 형식인지 간단 체크 (gAAAAA로 시작)."""
    return bool(value and value.startswith("gAAAAA"))
