"""판독 서버 연결부(app/ocr.py) 테스트. 실제 서버 대신 가짜 HTTP 응답을 쓴다."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from app import config, ocr

URL = "http://vision.test"


def server_reply(*reads, crop=None):
    body = {"crop": crop or {"found": True, "score": 0.5}, "reads": list(reads), "seconds": 1.0}
    return httpx.Response(200, json=body, request=httpx.Request("POST", f"{URL}/read"))


class VisionServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.img = str(Path(self.tmp.name) / "a.jpg")
        Path(self.img).write_bytes(b"not used by the fake server")
        patcher = mock.patch.object(config, "VISION_URL", URL)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_with(self, response=None, error=None, local=None):
        post = mock.patch("app.ocr.httpx.post", return_value=response, side_effect=error)
        fallback = mock.patch("app.ocr._local_ocr_batch",
                              return_value={self.img: local or ocr.OcrResult("로컬", 0.7, ["0425551234"])})
        with post as p, fallback as f:
            return ocr.run_ocr(self.img), p, f

    def test_two_engines_agree_is_trusted(self):
        res, _, local = self.run_with(server_reply(
            {"engine": "qwen", "text": "한별태권도\n042-555-0147\n042-555-0147", "business_name": "한별태권도"},
            {"engine": "paddle", "text": "한별태권도\n☎ 042)555-0147"}))
        self.assertEqual(res.phones, ["0425550147"])
        self.assertEqual(res.confidence, 0.9)      # 두 엔진 일치 -> 자동 연결 기준(0.8) 이상
        self.assertEqual(res.business_name, "한별태권도")
        self.assertTrue(res.from_vision)                # 판독 서버 결과 표시 (업체명 규칙 추정을 끄는 근거)
        local.assert_not_called()

    def test_one_engine_only_goes_to_review(self):
        # Qwen 텍스트 안에 같은 번호가 두 번 있어도 엔진 1개 = 판독 1번
        res, _, _ = self.run_with(server_reply(
            {"engine": "qwen", "text": "042-555-0147\n042-555-0147", "business_name": ""},
            {"engine": "paddle", "text": "한별태권도"}))
        self.assertEqual(res.confidence, 0.7)
        self.assertLess(res.confidence, config.OCR_TRUST_THRESHOLD)
        self.assertEqual(res.business_name, "")

    def test_failed_engine_is_ignored(self):
        res, _, local = self.run_with(server_reply(
            {"engine": "qwen", "text": "", "error": "CUDA out of memory"},
            {"engine": "paddle", "text": "042-555-0147"}))
        self.assertEqual((res.phones, res.confidence), (["0425550147"], 0.7))
        local.assert_not_called()

    def test_server_down_falls_back_to_local_engine(self):
        res, _, local = self.run_with(error=httpx.ConnectError("connection refused"))
        self.assertEqual(res.text, "로컬")
        self.assertFalse(res.from_vision)               # 로컬 엔진 결과는 규칙 추정 대상
        local.assert_called_once_with([self.img])

    def test_all_engines_failed_falls_back(self):
        res, _, local = self.run_with(server_reply({"engine": "qwen", "text": "", "error": "x"}))
        self.assertEqual(res.text, "로컬")
        local.assert_called_once()

    def test_disabled_server_is_not_called(self):
        with mock.patch.object(config, "VISION_URL", ""):
            res, post, _ = self.run_with(server_reply({"engine": "qwen", "text": "x"}))
        post.assert_not_called()
        self.assertEqual(res.text, "로컬")

    def test_engine_name_when_server_down(self):
        with mock.patch("app.ocr.httpx.get", side_effect=httpx.ConnectError("refused")), \
             mock.patch("app.ocr._local_engine_name", return_value="windows"):
            self.assertEqual(ocr.engine_name(), "windows")


if __name__ == "__main__":
    unittest.main()
