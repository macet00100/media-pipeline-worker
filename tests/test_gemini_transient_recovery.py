import json
import shutil
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from config.settings import TMP_DIR
from src.intelligence.gemini_client import (
    GeminiAuthError,
    GeminiClient,
    GeminiTransientError,
    is_gemini_transient_exception,
    is_transient_overload_error,
)
from src.state.state_manager import StateManager
import main as pipeline_main


class TestGeminiTransientRecovery(unittest.TestCase):
    """
    Kiểm thử cơ chế tách bạch & bảo toàn hàng chờ khi Gemini API gặp quá tải tạm thời (503/429/504):
    (a) Nhận diện chính xác 503 UNAVAILABLE / high demand / 429 / 504 -> retry backoff & raise GeminiTransientError.
    (b) main.py / process_drama_voice_driven bắt GeminiTransientError -> TUYỆT ĐỐI KHÔNG ghi vào failed_ids
        và giữ nguyên status='queued' trong production_queue.json.
    (c) Khi >= 2 phim liên tiếp dính GeminiTransientError trong cùng 1 run -> dừng pipeline sớm (sys.exit(1)),
        tránh tải phim lãng phí trên Runner.
    """

    def setUp(self):
        self.test_dir = TMP_DIR / "test_gemini_transient"
        shutil.rmtree(self.test_dir, ignore_errors=True)
        self.state_dir = self.test_dir / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_file = self.state_dir / "processed_db.json"
        self.queue_file = self.state_dir / "production_queue.json"
        self.db_file.write_text(
            json.dumps({
                "processed_ids": [],
                "failed_ids": {},
                "copyright_blocked_ids": {},
                "pending_review": {},
                "completed": {},
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.sample_queue = [
            {
                "id": "lz_168031",
                "title": "这个侯爷不正经",
                "source_id": "lz",
                "status": "queued",
                "m3u8_groups": ["https://example.com/31.m3u8"],
            },
            {
                "id": "lz_168025",
                "title": "灵气种田",
                "source_id": "lz",
                "status": "queued",
                "m3u8_groups": ["https://example.com/25.m3u8"],
            },
            {
                "id": "lz_168023",
                "title": "此爱难两清",
                "source_id": "lz",
                "status": "queued",
                "m3u8_groups": ["https://example.com/23.m3u8"],
            },
        ]
        self.queue_file.write_text(
            json.dumps({"queue": self.sample_queue, "total_items": 3}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_a_detects_503_high_demand_and_raises_gemini_transient_error(self):
        """(a) Nhận diện chính xác 503 UNAVAILABLE / high demand, retry backoff 15->30->60s và raise GeminiTransientError."""
        err_503 = RuntimeError(
            "503 UNAVAILABLE. {'error': {'code': 503, 'message': 'This model is currently experiencing high demand.', 'status': 'UNAVAILABLE'}}"
        )
        err_429 = RuntimeError("429 RESOURCE_EXHAUSTED: Quota exceeded")
        err_cdn = RuntimeError("Pre-flight failed: http_status_404_at_ep_1 from https://lzv34.com/index.m3u8")
        err_auth = RuntimeError("401 UNAUTHENTICATED: API key not valid")

        self.assertTrue(is_transient_overload_error(err_503))
        self.assertTrue(is_gemini_transient_exception(err_429))
        self.assertFalse(is_gemini_transient_exception(err_cdn))
        self.assertFalse(is_gemini_transient_exception(err_auth))

        from google.genai import types
        mock_client = MagicMock()
        up_file = MagicMock()
        up_file.name = "files/mock_vid"
        up_file.state = types.FileState.ACTIVE
        mock_client.files.upload.return_value = up_file
        mock_client.files.get.return_value = up_file
        mock_client.models.generate_content.side_effect = RuntimeError(
            "503 UNAVAILABLE. This model is currently experiencing high demand."
        )

        mock_video = str(self.test_dir / "mock_in.mp4")
        Path(mock_video).write_bytes(b"\x00" * 1024)

        sleep_calls = []

        def _fake_draft(src, dst, duration_sec=None):
            Path(dst).write_bytes(b"\x00" * 512)
            return dst

        with (
            patch.object(GeminiClient, "get_client_and_model", return_value=(mock_client, "gemini-3.1-flash-lite")),
            patch.object(GeminiClient, "make_draft_video", side_effect=_fake_draft),
            patch("src.intelligence.gemini_client.subprocess.run") as mock_subp,
            patch("src.intelligence.gemini_client.time.sleep", side_effect=lambda s: sleep_calls.append(s)),
        ):
            mock_subp.return_value = MagicMock(returncode=0, stdout="120.0")
            with self.assertRaises(GeminiTransientError):
                GeminiClient.analyze_movie_multimodal(
                    source_video=mock_video,
                    drama_title="Test 503",
                    tmp_dir=str(self.test_dir),
                )

        # Kiểm chứng có sử dụng giãn cách tăng dần 15 -> 30 -> 60s khi retry lỗi 503
        self.assertIn(15, sleep_calls)
        self.assertIn(30, sleep_calls)
        self.assertIn(60, sleep_calls)

    def test_b_process_drama_transient_preserves_queue_and_skips_failed_ids(self):
        """(b) process_drama_voice_driven gặp GeminiTransientError: KHÔNG thêm vào failed_ids, giữ nguyên status='queued'."""
        def _fake_download(url, dst, max_duration_sec=7200):
            Path(dst).parent.mkdir(parents=True, exist_ok=True)
            Path(dst).write_bytes(b"\x00" * 600000)
            return True

        with (
            patch("src.state.state_manager.STATE_DIR", self.state_dir),
            patch("src.state.state_manager.DB_FILE", self.db_file),
            patch("src.state.state_manager.QUEUE_FILE", self.queue_file),
            patch("src.intelligence.story_bible.STATE_DIR", self.state_dir),
            patch("main.TMP_DIR", self.test_dir / "tmp"),
            patch("main.OUTPUT_DIR", self.test_dir / "output"),
            patch("main.Downloader.download_episode", side_effect=_fake_download),
            patch("main.VoiceDrivenEditor.probe_video", return_value={"duration": 180.0, "profile": MagicMock(name="p")}),
            patch("main.ReviewWriter.write_full_review_multimodal", side_effect=GeminiTransientError("503 UNAVAILABLE: high demand")),
        ):
            with self.assertRaises(GeminiTransientError):
                pipeline_main.process_drama_voice_driven(self.sample_queue[0])

        db_after = json.loads(self.db_file.read_text(encoding="utf-8"))
        q_after = json.loads(self.queue_file.read_text(encoding="utf-8"))
        self.assertNotIn("lz_168031", db_after.get("failed_ids", {}))
        self.assertEqual(q_after["queue"][0]["status"], "queued")

    def test_c_main_stops_early_after_two_consecutive_transient_errors(self):
        """(c) Dừng sớm bằng sys.exit(1) ngay khi có 2 ứng viên liên tiếp dính GeminiTransientError (không tải phim #3)."""
        tried_ids = []

        def _fake_process(cand, max_episodes=None):
            tried_ids.append(cand["id"])
            raise GeminiTransientError(f"503 UNAVAILABLE on {cand['id']}")

        old_cwd = Path.cwd()
        # Tạo bản copy state/ cục bộ tạm hoặc patch Path trong main()
        orig_open = open

        with (
            patch("src.state.state_manager.STATE_DIR", self.state_dir),
            patch("src.state.state_manager.DB_FILE", self.db_file),
            patch("src.state.state_manager.QUEUE_FILE", self.queue_file),
            patch("main.StateManager", StateManager),
            patch("main.verify_assets_ready", return_value=True),
            patch("main.preflight_check_gemini_or_exit", return_value="gemini-3.1-flash-lite"),
            patch("main.MovieCurator.preflight_check_m3u8", return_value=(True, "OK")),
            patch("main.process_drama_voice_driven", side_effect=_fake_process),
            patch("main.Publisher.send_telegram_alert") as mock_tg,
            patch.object(sys, "argv", ["main.py"]),
            patch("builtins.open", side_effect=lambda p, *a, **kw: orig_open(
                self.queue_file if str(p).replace("\\", "/").endswith("state/production_queue.json") else p, *a, **kw
            )),
        ):
            with self.assertRaises(SystemExit) as cm:
                pipeline_main.main()
            self.assertEqual(cm.exception.code, 1)

        # Chỉ thử đúng 2 phim liên tiếp -> dừng sớm, KHÔNG đụng tới phim #3 (lz_168023)
        self.assertEqual(tried_ids, ["lz_168031", "lz_168025"])
        mock_tg.assert_called_once()

        db_after = json.loads(self.db_file.read_text(encoding="utf-8"))
        q_after = json.loads(self.queue_file.read_text(encoding="utf-8"))
        self.assertEqual(db_after.get("failed_ids", {}), {})
        self.assertTrue(all(it["status"] == "queued" for it in q_after["queue"]))


if __name__ == "__main__":
    unittest.main()
