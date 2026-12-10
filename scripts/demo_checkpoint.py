"""시연 영상 촬영용 체크포인트: 지금 DB 상태를 저장해 두고, 촬영 한 번이 끝날 때마다 그 상태로 되돌린다.

사용법:
  py scripts/demo_checkpoint.py save      # 지금 DB -> data/banner_guard.demo_checkpoint.db
  py scripts/demo_checkpoint.py restore   # 체크포인트 -> 지금 DB (앱을 켜 둔 채로 해도 된다)

파일을 그냥 복사하지 않고 SQLite 백업 API(Connection.backup)를 쓰는 이유:
앱이 DB를 열어 둔 상태에서 파일을 덮어쓰면 쓰는 도중의 페이지가 섞여 DB가 깨질 수 있다.
백업 API는 SQLite가 잠금을 잡고 페이지 단위로 통째로 옮기므로 앱을 끄지 않아도 안전하다.
(사진 분석이 진행 중일 때는 끝난 뒤에 restore 할 것. 신고 사진 파일(data/uploads)은 지우지 않는다.)
"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import config  # noqa: E402

CHECKPOINT = config.DATA_DIR / "banner_guard.demo_checkpoint.db"


def copy_db(src: Path, dst: Path) -> None:
    with sqlite3.connect(src) as s, sqlite3.connect(dst) as d:
        s.backup(d)


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "save":
        copy_db(config.DB_PATH, CHECKPOINT)
        print(f"체크포인트 저장: {config.DB_PATH} -> {CHECKPOINT}")
    elif cmd == "restore":
        if not CHECKPOINT.exists():
            sys.exit("체크포인트가 없습니다. 먼저 save 를 실행하세요.")
        copy_db(CHECKPOINT, config.DB_PATH)
        print(f"체크포인트로 복원: {CHECKPOINT} -> {config.DB_PATH}")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
