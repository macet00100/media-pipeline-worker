import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import Settings, TMP_DIR
from src.delivery.publisher import Publisher


class TestShortsReelsPublisher(unittest.TestCase):
    def setUp(self):
        self.test_dir = TMP_DIR / "test_shorts_reels_pub"
        shutil.rmtree(self.test_dir, ignore_errors=True)
        self.test_dir.mkdir(parents=True, exist_ok=True)
        self._orig_shorts = Settings.AUTO_PUBLISH_SHORTS_REELS
        self._orig_delay = Settings.SHORTS_DELAY_MINUTES

        # Tạo gói xét duyệt giả lập đạt QA Gate kèm short_hook.mp4
        (self.test_dir / "final_review.mp4").write_bytes(b"full_video_bytes" * 50)
        (self.test_dir / "short_hook.mp4").write_bytes(b"short_hook_bytes" * 30)
        (self.test_dir / "thumbnail.jpg").write_bytes(b"thumb_v" * 20)
        (self.test_dir / "thumbnail_horizontal.jpg").write_bytes(b"thumb_h" * 20)
        (self.test_dir / "qa_report.json").write_text(json.dumps({"passed": True}), encoding="utf-8")
        (self.test_dir / "seo_metadata.json").write_text(
            json.dumps({
                "title": "Bị đuổi khỏi nhà đêm mưa, 3 năm sau cô trở về khiến cả gia tộc quỳ gối",
                "description": "Một quyết định sai lầm đẩy cô vào bước đường cùng.\nNhưng màn phản công sau 3 năm khiến tất cả sững sờ!",
                "tags": ["ReviewPhim", "CoolMeoPhim"],
            }, ensure_ascii=False),
            encoding="utf-8",
        )

    def tearDown(self):
        Settings.AUTO_PUBLISH_SHORTS_REELS = self._orig_shorts
        Settings.SHORTS_DELAY_MINUTES = self._orig_delay
        shutil.rmtree(self.test_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # (a) upload_youtube_short (#Shorts, watch?v=, +30 phút) & upload_facebook_reel (3 bước, +1800s)
    # ------------------------------------------------------------------
    def test_a_upload_youtube_short_and_facebook_reel_flow(self):
        Settings.AUTO_PUBLISH_SHORTS_REELS = True
        Settings.SHORTS_DELAY_MINUTES = 30
        short_path = str(self.test_dir / "short_hook.mp4")
        seo = {
            "title": "Bị đuổi khỏi nhà đêm mưa, 3 năm sau cô trở về khiến cả gia tộc quỳ gối",
            "description": "Một quyết định sai lầm đẩy cô vào bước đường cùng.\nNhưng màn phản công sau 3 năm khiến tất cả sững sờ!",
        }

        # 1. Kiểm thử upload_youtube_short
        fake_yt_service = MagicMock()
        fake_insert_req = MagicMock()
        fake_insert_req.next_chunk.return_value = (None, {"id": "yt_short_999"})
        fake_yt_service.videos.return_value.insert.return_value = fake_insert_req

        with patch.object(Publisher, "get_youtube_service", return_value=fake_yt_service), \
             patch("googleapiclient.http.MediaFileUpload", return_value=MagicMock()):
            res_yts = Publisher.upload_youtube_short(
                short_video_path=short_path,
                full_video_id="FULL_VID_123",
                seo_data=seo,
                scheduled_time_iso="2026-12-12T10:30:00Z",
            )

        self.assertTrue(res_yts["success"])
        self.assertEqual(res_yts["video_id"], "yt_short_999")
        self.assertEqual(res_yts["publish_at_utc"], "2026-12-12T11:00:00Z")  # +30 phút
        body_sent = fake_yt_service.videos.return_value.insert.call_args[1]["body"]
        self.assertTrue(body_sent["snippet"]["title"].endswith("#Shorts"))
        self.assertLessEqual(len(body_sent["snippet"]["title"]), 95)
        self.assertIn("https://www.youtube.com/watch?v=FULL_VID_123", body_sent["snippet"]["description"])
        self.assertEqual(body_sent["status"]["privacyStatus"], "private")
        self.assertEqual(body_sent["status"]["publishAt"], "2026-12-12T11:00:00Z")

        # 2. Kiểm thử upload_facebook_reel (3 bước +1800s)
        r_start = SimpleNamespace(status_code=200, content=b"{}", text="", json=lambda: {"video_id": "fb_reel_888", "upload_url": "https://rupload.facebook.com/video-upload/v20.0/fb_reel_888"})
        r_up = SimpleNamespace(status_code=200, content=b"{}", text="", json=lambda: {"success": True})
        r_fin = SimpleNamespace(status_code=200, content=b"{}", text="", json=lambda: {"success": True})

        with patch.dict(os.environ, {"FB_PAGE_ID": "page_123", "FB_PAGE_ACCESS_TOKEN": "tok_xyz"}), \
             patch("requests.post", side_effect=[r_start, r_up, r_fin]) as mock_post:
            res_fbr = Publisher.upload_facebook_reel(
                short_video_path=short_path,
                full_fb_video_id="fb_full_777",
                seo_data=seo,
                scheduled_timestamp=1800000000,
            )

        self.assertTrue(res_fbr["success"])
        self.assertEqual(res_fbr["video_id"], "fb_reel_888")
        self.assertEqual(res_fbr["scheduled_publish_time"], 1800001800)  # +1800s
        self.assertEqual(mock_post.call_count, 3)
        fin_data = mock_post.call_args_list[2][1]["data"]
        self.assertEqual(fin_data["upload_phase"], "finish")
        self.assertEqual(fin_data["video_state"], "SCHEDULED")
        self.assertEqual(fin_data["scheduled_publish_time"], 1800001800)
        self.assertIn("Fanpage Cool Mèo Phim", fin_data["description"])

    # ------------------------------------------------------------------
    # (b) Cách ly lỗi: Shorts/Reels ném exception -> video dài vẫn thành công bình thường
    # ------------------------------------------------------------------
    def test_b_shorts_reels_exception_does_not_fail_full_video(self):
        Settings.AUTO_PUBLISH_SHORTS_REELS = True
        fake_slot = {
            "slot_vn": "2026-12-12 17:30",
            "golden_hour": "17:30",
            "publish_at_utc": "2026-12-12T10:30:00Z",
            "scheduled_publish_timestamp": 1800000000,
        }

        with patch.object(Publisher, "recalculate_golden_hour_slot", return_value=fake_slot), \
             patch.object(Publisher, "get_video_dimensions", return_value=(720, 1280)), \
             patch.object(Publisher, "upload_to_youtube", return_value={"success": True, "video_id": "yt_full_1", "video_url": "https://youtu.be/yt_full_1"}), \
             patch.object(Publisher, "upload_to_facebook", return_value={"success": True, "video_id": "fb_full_1", "video_url": "https://fb.com/1"}), \
             patch.object(Publisher, "upload_youtube_short", side_effect=RuntimeError("YouTube quota exceeded")), \
             patch.object(Publisher, "upload_facebook_reel", side_effect=RuntimeError("Graph API Reels rejected")), \
             patch("src.delivery.publisher.StateManager.mark_completed"), \
             patch("src.delivery.publisher.StateManager.mark_failed"):
            res = Publisher.publish_package(
                package_dir=self.test_dir,
                force_publish=True,
                video_id="lz_test_iso",
            )

        self.assertTrue(res["overall_success"])
        self.assertTrue(res["youtube"]["success"])
        self.assertTrue(res["facebook"]["success"])
        self.assertFalse(res["youtube_short"]["success"])
        self.assertIn("quota exceeded", res["youtube_short"]["error"])
        self.assertFalse(res["facebook_reel"]["success"])
        self.assertIn("Reels rejected", res["facebook_reel"]["error"])

    # ------------------------------------------------------------------
    # (c) Khi AUTO_PUBLISH_SHORTS_REELS = False -> bỏ qua hoàn toàn Shorts & Reels
    # ------------------------------------------------------------------
    def test_c_disabled_flag_skips_shorts_and_reels(self):
        Settings.AUTO_PUBLISH_SHORTS_REELS = False
        fake_slot = {
            "slot_vn": "2026-12-12 17:30",
            "golden_hour": "17:30",
            "publish_at_utc": "2026-12-12T10:30:00Z",
            "scheduled_publish_timestamp": 1800000000,
        }

        with patch.object(Publisher, "recalculate_golden_hour_slot", return_value=fake_slot), \
             patch.object(Publisher, "get_video_dimensions", return_value=(720, 1280)), \
             patch.object(Publisher, "upload_to_youtube", return_value={"success": True, "video_id": "yt_full_2"}), \
             patch.object(Publisher, "upload_to_facebook", return_value={"success": True, "video_id": "fb_full_2"}), \
             patch.object(Publisher, "upload_youtube_short") as mock_yts, \
             patch.object(Publisher, "upload_facebook_reel") as mock_fbr, \
             patch("src.delivery.publisher.StateManager.mark_completed"):
            res = Publisher.publish_package(
                package_dir=self.test_dir,
                force_publish=True,
                video_id="lz_test_skip",
            )

        mock_yts.assert_not_called()
        mock_fbr.assert_not_called()
        self.assertTrue(res["overall_success"])
        self.assertTrue(res["youtube_short"]["skipped"])
        self.assertTrue(res["facebook_reel"]["skipped"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
