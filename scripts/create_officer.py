"""담당 공무원 계정 생성. 비밀번호는 화면에 보이지 않게 입력받는다 (코드·명령 기록에 남지 않도록).

사용법:  python scripts/create_officer.py 아이디 [--name 표시이름] [--db data/banner_guard.db]
"""
import argparse
import getpass
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import auth, db  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("username")
    ap.add_argument("--name", default="")
    ap.add_argument("--db", default=None)
    args = ap.parse_args()
    pw = getpass.getpass("비밀번호 (8자 이상): ")
    if pw != getpass.getpass("비밀번호 확인: "):
        sys.exit("비밀번호가 일치하지 않습니다.")
    conn = db.connect(args.db)
    try:
        auth.create_officer(conn, args.username, pw, args.name)
    except (ValueError, sqlite3.IntegrityError) as e:
        sys.exit(f"계정을 만들지 못했습니다: {e}")
    print(f"담당자 계정 '{args.username}' 생성 완료")


if __name__ == "__main__":
    main()
