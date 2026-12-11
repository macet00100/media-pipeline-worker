import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import Settings, TMP_DIR
from src.intelligence.gemini_client import GeminiClient
from src.intelligence.review_writer import ReviewWriter
from src.intelligence.seo_generator import SEOGenerator
from src.video.thumbnail_maker import ThumbnailMaker
from src.video.voice_driven_editor import VoiceDrivenEditor


class TestGrowthAndHookUpgrades(unittest.TestCase):
    def setUp(self):
        self.test_dir = TMP_DIR / "test_growth_hook_upgrades"
        shutil.rmtree(self.test_dir, ignore_errors=True)
        self.test_dir.mkdir(parents=True, exist_ok=True)
        self._orig_export_short = Settings.EXPORT_SHORT_HOOK_CLIP

    def tearDown(self):
        Settings.EXPORT_SHORT_HOOK_CLIP = self._orig_export_short
        shutil.rmtree(self.test_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # (a) Tiêu đề & mô tả không còn khuôn rập "Review Trọn Bộ" / "Full Từ Đầu Đến Kết"
    # ------------------------------------------------------------------
    def test_a_seo_title_and_description_no_boilerplate(self):
        with patch(
            "src.intelligence.seo_generator.GeminiClient.get_client_and_model",
            side_effect=RuntimeError("offline_test"),
        ):
            seo = SEOGenerator.generate_seo_package(
                raw_title="Hào Môn Phản Công",
                vietnamese_title="Hào Môn Phản Công",
                rolling_summary="Cô gái bị đuổi khỏi nhà trong đêm mưa, 3 năm sau trở về với thân phận chủ tịch tập đoàn khiến kẻ phản bội trả giá.",
                genre=SEOGenerator.GENRE_MODERN,
            )

        title = seo["title"]
        desc = seo["description"]
        self.assertNotIn("Review Trọn Bộ", title)
        self.assertNotIn("Full Từ Đầu Đến Kết", title)
        self.assertLessEqual(len(title), 82)
        self.assertGreaterEqual(len(title), 30)

        first_two_lines = "\n".join(desc.splitlines()[:2])
        self.assertNotIn("Chào mừng các bạn đến với kênh", first_two_lines)
        self.assertIn("Cool Mèo Phim", desc)
        self.assertIn("@CoolMeoPhim", desc)

    # ------------------------------------------------------------------
    # (b) Kịch bản Chương 1 bỏ câu chào kênh 00:00, bắt buộc Hook 5-7s
    # ------------------------------------------------------------------
    def test_b_chapter_1_uses_5_7s_hook_and_strips_greeting(self):
        prompt_ch1 = GeminiClient.build_multimodal_prompt(
            drama_title="Hào Môn Phản Công",
            v_dur=420.0,
            episode_index=1,
            total_episodes=4,
            is_first=True,
            is_last=False,
        )
        self.assertIn("HOOK 5-7 GIÂY", prompt_ch1)
        self.assertIn("CẤM CHÀO KÊNH Ở 00:00", prompt_ch1)
        self.assertNotIn("BẮT BUỘC có lời chào", prompt_ch1)

        # Kiểm tra hậu kiểm strip_channel_greeting_intro gỡ sạch lời chào nếu AI lỡ viết
        raw = "Chào mừng quý khán giả đến với kênh Cool Mèo Phim! Ngay trong đêm tân hôn, cô phát hiện chồng mình ngoại tình."
        stripped = ReviewWriter.strip_channel_greeting_intro(raw)
        self.assertFalse(stripped.startswith("Chào mừng quý khán giả"))
        self.assertTrue(stripped.startswith("Ngay trong đêm tân hôn"))

    # ------------------------------------------------------------------
    # (c) Thumbnail 3 cột 1280x720 vẽ 2 dòng chữ lớn trong vùng an toàn (chừa góc dưới phải)
    # ------------------------------------------------------------------
    def test_c_triptych_thumbnail_two_giant_lines_and_bottom_right_safe_zone(self):
        # Tạo 3 khung hình nền tối đơn sắc để kiểm tra chính xác không có chữ vàng/trắng lọt vào góc dưới phải
        panels = []
        for idx, color in enumerate([(60, 45, 35), (45, 65, 45), (40, 45, 70)]):
            frame = np.full((1280, 720, 3), color, dtype=np.uint8)
            panels.append({"frame": frame, "face_box": None, "segment_index": idx})

        out_yt = str(self.test_dir / "yt_triptych_2lines.jpg")
        ThumbnailMaker.render_triptych_youtube_thumbnail(
            panel_frames=panels,
            catchy_title="CÚ LẬT THÂN PHẬN",
            output_path=out_yt,
            layers={
                "line1_red_brush": "HÀO MÔN ĐÔ THỊ",
                "line2_big_yellow": "VẢ MẶT CỰC GẮT",
                "line3_yellow_block": "CẢ NHÀ PHẢI QUỲ XIN!",
            },
        )
        self.assertTrue(os.path.exists(out_yt))
        with Image.open(out_yt) as im:
            self.assertEqual(im.size, (1280, 720))
            arr = np.array(im)

        # Góc dưới phải (x > 1050, y > 610) phải trống chữ vàng/trắng rực (để không đè nhãn thời lượng YouTube)
        br_zone = arr[615:715, 1055:1275]
        bright_text_px = int(np.count_nonzero((br_zone[:, :, 0] > 210) & (br_zone[:, :, 1] > 190)))
        self.assertEqual(bright_text_px, 0, f"Phát hiện {bright_text_px} pixel chữ lọt vào góc dưới phải (x>1050, y>610)!")

        # Vùng chữ an toàn (x in 60..1000, y in 430..690) phải có đủ pixel chữ vàng/trắng lớn
        text_zone = arr[430:690, 60:1000]
        yellow_or_white = int(np.count_nonzero((text_zone[:, :, 0] > 220) & (text_zone[:, :, 1] > 200)))
        self.assertGreater(yellow_or_white, 5000, "Chữ 2 dòng trên Thumbnail 3 cột chưa đủ lớn/nổi bật!")

    # ------------------------------------------------------------------
    # (d) Xuất clip Hook ngắn short_hook.mp4 dài 45-55s (<= 58s)
    # ------------------------------------------------------------------
    def test_d_export_short_hook_clip_duration_and_toggle(self):
        src_70s = str(self.test_dir / "final_review_70s.mp4")
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-f", "lavfi", "-i", "testsrc=duration=70:size=720x1280:rate=15",
                "-f", "lavfi", "-i", "sine=frequency=500:duration=70",
                "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                src_70s,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )

        # Khi bật EXPORT_SHORT_HOOK_CLIP = True -> xuất short_hook.mp4 dài ~50s (<= 58s)
        Settings.EXPORT_SHORT_HOOK_CLIP = True
        out_short = str(self.test_dir / "short_hook.mp4")
        res_path = VoiceDrivenEditor.export_short_hook_clip(src_70s, out_short, target_duration_sec=50.0)
        self.assertEqual(res_path, out_short)
        self.assertTrue(os.path.exists(out_short))
        dur = float(VoiceDrivenEditor.probe_video(out_short).get("duration") or 0.0)
        self.assertGreaterEqual(dur, 44.0)
        self.assertLessEqual(dur, 58.0)

        # Khi tắt EXPORT_SHORT_HOOK_CLIP = False -> trả về None, không xuất file
        Settings.EXPORT_SHORT_HOOK_CLIP = False
        out_disabled = str(self.test_dir / "short_hook_off.mp4")
        self.assertIsNone(VoiceDrivenEditor.export_short_hook_clip(src_70s, out_disabled))
        self.assertFalse(os.path.exists(out_disabled))


if __name__ == "__main__":
    unittest.main(verbosity=2)
