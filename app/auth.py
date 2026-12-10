"""담당 공무원 로그인.

외부 라이브러리 없이 파이썬 표준 라이브러리만 쓴다.
- 비밀번호: PBKDF2-HMAC-SHA256 (솔트 + 반복 20만 회). 원문은 저장하지 않는다.
- 세션: 무작위 토큰을 HttpOnly 쿠키로 주고, DB에는 토큰의 SHA-256 해시만 저장한다.
  (DB가 유출돼도 세션을 그대로 쓸 수 없게)
계정은 scripts/create_officer.py 로 만든다. 코드에 비밀번호를 넣지 않는다.
"""
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

SESSION_COOKIE = "bg_session"
SESSION_HOURS = 8
_ITERATIONS = 200_000


def _now() -> datetime:
    return datetime.now()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), _ITERATIONS).hex()
    return f"pbkdf2_sha256${_ITERATIONS}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iterations, salt, digest = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations)).hex()
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(calc, digest)   # 비교 시간으로 정보가 새지 않도록


def create_officer(conn, username: str, password: str, display_name: str = "") -> int:
    if len(password) < 8:
        raise ValueError("비밀번호는 8자 이상이어야 합니다.")
    with conn:
        return conn.execute(
            "INSERT INTO officers(username, password_hash, display_name, created_at) VALUES (?,?,?,?)",
            (username, hash_password(password), display_name, _now().isoformat(timespec="seconds"))).lastrowid


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def login(conn, username: str, password: str) -> str | None:
    """성공하면 세션 토큰(쿠키 값)을, 실패하면 None 을 돌려준다."""
    row = conn.execute("SELECT * FROM officers WHERE username=?", (username,)).fetchone()
    if row is None or not verify_password(password, row["password_hash"]):
        return None
    token = secrets.token_urlsafe(32)
    with conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (_now().isoformat(),))  # 만료 세션 정리
        conn.execute("INSERT INTO sessions(token_hash, officer_id, expires_at) VALUES (?,?,?)",
                     (_token_hash(token), row["id"], (_now() + timedelta(hours=SESSION_HOURS)).isoformat()))
    return token


def officer_for_token(conn, token: str | None):
    if not token:
        return None
    return conn.execute("""SELECT o.id, o.username, o.display_name FROM sessions s JOIN officers o ON o.id=s.officer_id
                           WHERE s.token_hash=? AND s.expires_at > ?""",
                        (_token_hash(token), _now().isoformat())).fetchone()


def logout(conn, token: str | None) -> None:
    if token:
        with conn:
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
