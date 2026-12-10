"""분석 작업자: 시민 신고의 사진 분석(판독 → 중복 묶음 → 업체 연결)을 접수 응답과 분리해 뒤에서 처리한다.

왜 따로 두나
  판독 서버 판독은 장당 수십 초다. 신고 요청 안에서 기다리면 시민 화면이 그동안 멈춘다.
  그래서 신고는 '분석 대기'로 저장하고 접수번호를 바로 돌려준 뒤, 이 작업자가 한 건씩 분석한다.

설계
  - 스레드 1개 + 대기열(queue.Queue): GPU가 1장이라 어차피 한 번에 한 장씩이고,
    한 건씩 처리하면 '동시에 들어온 같은 현수막 신고가 서로 못 보고 따로 정비 대상이 되는' 일이 없다.
  - 앱이 꺼지면 처리 중이던 신고의 트랜잭션은 저장되지 않아 '분석 대기'로 남는다.
    다음에 앱이 켜질 때 resume_pending() 이 다시 대기열에 넣는다 -> 신고가 사라지지 않는다.
  - 분석이 오류로 실패하면(버그 등) 판독 없이 다시 분석해 정비 대상을 만든다. 번호가 없으니
    '업체 미확인'으로 확인 대기열에 올라가, 담당자가 사진을 보고 처리할 수 있다 (신고가 숨지 않게).
  다른 방법(Celery·Redis 같은 작업 대기열 서버)은 여러 PC로 나눌 때 필요하다. 지금 규모에는 과하다.
"""
import logging
import queue
import threading
from pathlib import Path

from . import db, pipeline
from .ocr import OcrResult

log = logging.getLogger("banner_guard.worker")


class AnalysisWorker:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._queue: queue.Queue[int] = queue.Queue()
        threading.Thread(target=self._run, name="analysis-worker", daemon=True).start()

    def submit(self, report_id: int) -> None:
        self._queue.put(report_id)

    def resume_pending(self, conn) -> int:
        """앱 시작 시: 지난번에 분석하지 못한 신고를 다시 대기열에 넣는다."""
        ids = [r["id"] for r in conn.execute("SELECT id FROM reports WHERE analysis_status='pending' ORDER BY id")]
        for rid in ids:
            self.submit(rid)
        return len(ids)

    def wait_idle(self) -> None:
        """대기열이 빌 때까지 기다린다 (테스트용)."""
        self._queue.join()

    def _run(self) -> None:
        while True:
            rid = self._queue.get()
            try:
                self._process(rid)
            except Exception:  # noqa: BLE001 - 작업자 스레드가 죽으면 이후 신고가 모두 멈춘다
                log.exception("신고 %s 분석 실패", rid)
            finally:
                self._queue.task_done()

    def _process(self, rid: int) -> None:
        conn = db.connect(self.db_path)   # SQLite 연결은 스레드마다 따로
        try:
            try:
                pipeline.analyze_report(conn, rid)
            except pipeline.ReportNotPending:
                return                     # 이미 분석됨 (같은 신고가 두 번 들어온 경우)
            except Exception:  # noqa: BLE001
                log.exception("신고 %s 분석 오류 -> 판독 없이 등록해 확인 대기열로 보냄", rid)
                pipeline.analyze_report(conn, rid, ocr_result=OcrResult())
        finally:
            conn.close()
