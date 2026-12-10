"""FastAPI 웹 서버.

사용자 구분:
  - 시민(신고자): 로그인 없음. 신고 등록과 '자기 신고'의 처리 상태 조회만 할 수 있다.
      화면 /            API /api/public/...
  - 담당 공무원: 로그인 필요. 대시보드·지도·확인 대기열·위반 주체·정비 대상.
      화면 /admin.html  API /api/... (로그인 세션 쿠키가 없으면 401)
화면(HTML/JS) 파일 자체는 공개지만, 데이터는 모두 API에서 권한을 확인한 뒤에만 내준다.

실행:  python -m uvicorn app.main:app --reload   (banner_guard 폴더에서)
"""
import secrets
import shutil
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel

from . import auth, config, db, photo_meta, pipeline, queries, settings
from .worker import AnalysisWorker

ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".webp"}
# 접수번호: 헷갈리는 글자(0/O, 1/I/L)를 뺀 32자 x 12자리 ≈ 10^18 가지 -> 남의 번호를 추측할 수 없다.
RECEIPT_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def _new_receipt_code() -> str:
    code = "".join(secrets.choice(RECEIPT_ALPHABET) for _ in range(12))
    return f"{code[:4]}-{code[4:8]}-{code[8:]}"


def create_app(db_path: Path | None = None, upload_dir: Path | None = None) -> FastAPI:
    app = FastAPI(title="불법 광고물 반복 위반 탐지·행정지원 시스템")
    app.state.db_path = Path(db_path or config.DB_PATH)
    app.state.upload_dir = Path(upload_dir or config.UPLOAD_DIR)
    app.state.upload_dir.mkdir(parents=True, exist_ok=True)
    # 시민 신고의 사진 분석은 접수 응답과 분리해 뒤에서 한 건씩 처리한다 (app/worker.py)
    app.state.worker = AnalysisWorker(app.state.db_path)
    startup_conn = db.connect(app.state.db_path)
    try:
        settings.load(startup_conn)                     # 담당자가 '설정' 탭에서 바꾼 값 반영
        app.state.worker.resume_pending(startup_conn)   # 지난번에 분석 못 하고 꺼진 신고 이어서
    finally:
        startup_conn.close()

    @app.middleware("http")
    async def no_store_api(request: Request, call_next):
        # API 응답(신고 사진·업체 정보 등)을 브라우저 캐시에 남기지 않는다.
        # 남기면 로그아웃 뒤에도 같은 PC에서 캐시로 다시 보인다 (브라우저 검증에서 실제로 확인됨).
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def get_conn(request: Request):
        # 요청마다 연결을 열고 닫는다. SQLite 연결을 스레드 간에 공유하지 않기 위함.
        conn = db.connect(request.app.state.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def require_officer(request: Request, conn=Depends(get_conn)):
        officer = auth.officer_for_token(conn, request.cookies.get(auth.SESSION_COOKIE))
        if officer is None:
            raise HTTPException(401, "담당자 로그인이 필요합니다.")
        return officer

    def save_upload(image: UploadFile) -> Path:
        ext = Path(image.filename or "").suffix.lower()
        if ext not in ALLOWED_EXT:
            raise HTTPException(400, f"지원하지 않는 이미지 형식입니다: {ext}")
        # 업로드 파일명은 신뢰하지 않고 서버가 새 이름을 붙인다 (경로 조작 방지).
        dest = app.state.upload_dir / f"{uuid.uuid4().hex}{ext}"
        with dest.open("wb") as f:
            shutil.copyfileobj(image.file, f)
        # 확장자만 맞고 사진이 아닌 파일은 지금 거절한다. 분석은 뒤에서 하므로, 여기서 안 막으면
        # 분석할 수 없는 신고가 '분석 대기'로 영영 남는다.
        try:
            with Image.open(dest) as im:
                im.verify()
        except (UnidentifiedImageError, OSError, SyntaxError):
            dest.unlink(missing_ok=True)
            raise HTTPException(400, "사진 파일을 읽을 수 없습니다.")
        return dest

    def check_scope(lat: float, lon: float) -> None:
        try:
            pipeline.check_scope(lat, lon, "banner")  # 서비스 범위(대전) 확인 (시민 신고는 현수막 고정)
        except ValueError as e:
            raise HTTPException(400, str(e))

    # ================================================================ 시민(공개)
    public = APIRouter(prefix="/api/public")

    @public.post("/reports")
    def public_report(image: UploadFile = File(...), reporter_name: str = Form(...),
                      reporter_contact: str = Form(...), lat: float | None = Form(None), lon: float | None = Form(None),
                      conn=Depends(get_conn)):
        """시민 신고. OCR 결과를 직접 넣을 수 없고(서버가 판독), 종류는 현수막으로 고정.
        일시 = 접수 시각 (신고자가 입력하지 않음 = 발견 일시).
        위치 = 신고 화면 지도의 핀 (휴대폰 현재 위치로 자동, 신고자가 옮길 수 있음). 보내지 않았으면 사진 GPS.
        저장 즉시 접수번호를 돌려주고, 사진 분석은 분석 작업자가 뒤에서 한다."""
        name, contact = reporter_name.strip(), reporter_contact.strip()
        if not (1 <= len(name) <= 50 and 5 <= len(contact) <= 100):
            raise HTTPException(400, "신고자 이름과 연락처를 확인해 주세요.")
        dest = save_upload(image)
        reported_at = datetime.now().isoformat(timespec="seconds")
        pos = (lat, lon) if lat is not None and lon is not None else photo_meta.read_gps(dest)
        try:
            if pos is None:
                raise HTTPException(400, "위치를 알 수 없습니다. 지도에서 광고물 위치를 눌러 주세요.")
            check_scope(*pos)
        except HTTPException:
            dest.unlink(missing_ok=True)   # 접수하지 않은 사진은 남기지 않는다
            raise
        report_id = pipeline.register_report(conn, str(dest), *pos, reported_at, "banner")
        code = _new_receipt_code()
        with conn:
            conn.execute("""INSERT INTO report_receipts(report_id, receipt_code, reporter_name, reporter_contact, created_at)
                            VALUES (?,?,?,?,?)""",
                         (report_id, code, name, contact, datetime.now().isoformat(timespec="seconds")))
        app.state.worker.submit(report_id)
        return queries.receipt_status(conn, code)

    @public.get("/receipts/{code}")
    def public_receipt(code: str, conn=Depends(get_conn)):
        status = queries.receipt_status(conn, code.strip().upper())
        if status is None:
            raise HTTPException(404, "접수번호를 찾을 수 없습니다.")
        return status

    class LoginBody(BaseModel):
        username: str
        password: str

    @public.post("/login")
    def login(body: LoginBody, response: Response, conn=Depends(get_conn)):
        token = auth.login(conn, body.username, body.password)
        if token is None:
            raise HTTPException(401, "아이디 또는 비밀번호가 올바르지 않습니다.")
        # HttpOnly: 자바스크립트가 쿠키를 읽지 못함(XSS로 세션 탈취 방지)
        # SameSite=Strict: 다른 사이트에서 보낸 요청엔 쿠키가 붙지 않음(CSRF 방지)
        response.set_cookie(auth.SESSION_COOKIE, token, max_age=auth.SESSION_HOURS * 3600,
                            httponly=True, samesite="strict", secure=config.COOKIE_SECURE)
        return {"ok": True}

    @public.post("/logout")
    def logout(request: Request, response: Response, conn=Depends(get_conn)):
        auth.logout(conn, request.cookies.get(auth.SESSION_COOKIE))
        response.delete_cookie(auth.SESSION_COOKIE)
        return {"ok": True}

    # ================================================================ 담당 공무원 (로그인 필요)
    officer = APIRouter(prefix="/api", dependencies=[Depends(require_officer)])

    @officer.get("/me")
    def me(me=Depends(require_officer)):
        return {"username": me["username"], "display_name": me["display_name"]}

    @officer.get("/stats")
    def get_stats(conn=Depends(get_conn)):
        return queries.stats(conn)

    @officer.get("/cases")
    def get_cases(status: str | None = None, conn=Depends(get_conn)):
        return queries.list_cases(conn, status)

    @officer.get("/cases/{case_id}/reports")
    def get_case_reports(case_id: int, conn=Depends(get_conn)):
        return queries.case_reports(conn, case_id)

    @officer.get("/violators")
    def get_violators(conn=Depends(get_conn)):
        return queries.list_violators(conn)

    @officer.get("/violators/{vid}")
    def get_violator(vid: int, conn=Depends(get_conn)):
        v = queries.violator_detail(conn, vid)
        if v is None:
            raise HTTPException(404, "위반 주체를 찾을 수 없습니다.")
        return v

    class NameBody(BaseModel):
        business_name: str = ""   # 빈 값 = 확정 해제 (신고 표기에서 자동 선택)

    @officer.put("/violators/{vid}/name")
    def put_violator_name(vid: int, body: NameBody, conn=Depends(get_conn)):
        try:
            vid = pipeline.set_violator_name(conn, vid, body.business_name[:100])
        except ValueError as e:
            raise HTTPException(404, str(e))
        return queries.violator_detail(conn, vid)

    class FineBody(BaseModel):
        removal_day: str          # 처리할 위반 회차의 정기 철거일 (회차표의 값)
        memo: str = ""            # 처분 번호 등

    @officer.post("/violators/{vid}/fines")
    def post_fine(vid: int, body: FineBody, conn=Depends(get_conn)):
        """담당자가 실제 과태료를 부과한 뒤 그 회차에 '부과 처리' 기록을 남긴다."""
        try:
            pipeline.impose_fine(conn, vid, body.removal_day, body.memo[:200])
        except ValueError as e:
            raise HTTPException(400, str(e))
        return queries.violator_detail(conn, vid)

    @officer.post("/fines/{fine_id}/cancel")
    def post_fine_cancel(fine_id: int, conn=Depends(get_conn)):
        try:
            pipeline.cancel_fine(conn, fine_id)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}

    @officer.get("/settings")
    def get_settings(conn=Depends(get_conn)):
        return settings.listing(conn)

    @officer.put("/settings")
    def put_settings(body: dict[str, int | str], conn=Depends(get_conn)):
        """지자체 운영 설정 저장 ({키: 값}). 바로 회차·차수 계산에 반영된다."""
        try:
            return settings.update(conn, body)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @officer.get("/review")
    def get_review(conn=Depends(get_conn)):
        return queries.review_queue(conn)

    @officer.get("/audit")
    def get_audit(conn=Depends(get_conn)):
        return queries.audit(conn)

    @officer.get("/reports/{report_id}/image")
    def get_image(report_id: int, conn=Depends(get_conn)):
        row = conn.execute("SELECT image_path FROM reports WHERE id=?", (report_id,)).fetchone()
        path = pipeline.image_file(row["image_path"]) if row else None
        if path is None or not path.exists():
            raise HTTPException(404, "이미지가 없습니다.")
        return FileResponse(path)

    @officer.post("/reports/{report_id}/split")
    def post_split(report_id: int, conn=Depends(get_conn)):
        """위치로 한 정비 대상에 묶였지만 실제로는 다른 현수막인 신고를 새 정비 대상으로 나눈다."""
        try:
            return {"case_id": pipeline.split_report(conn, report_id)}
        except ValueError as e:
            raise HTTPException(400, str(e))

    @officer.post("/cases/{case_id}/close")
    def post_close(case_id: int, conn=Depends(get_conn)):
        try:
            pipeline.close_case(conn, case_id)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}

    class ApproveBody(BaseModel):
        phone: str | None = None              # 사진에서 확인한 번호
        violator_id: int | None = None        # 담당자가 직접 고른 기존 업체
        new_business_name: str | None = None  # 번호 없는 광고물을 새 업체로 등록

    @officer.post("/review/{cand_id}/approve")
    def post_approve(cand_id: int, body: ApproveBody | None = None, conn=Depends(get_conn)):
        body = body or ApproveBody()
        try:
            pipeline.approve_candidate(conn, cand_id, body.phone, body.violator_id, body.new_business_name)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}

    @officer.post("/review/{cand_id}/reject")
    def post_reject(cand_id: int, conn=Depends(get_conn)):
        try:
            pipeline.reject_candidate(conn, cand_id)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}

    app.include_router(public)
    app.include_router(officer)
    app.mount("/", StaticFiles(directory=config.BASE_DIR / "static", html=True), name="static")
    return app


app = create_app()
