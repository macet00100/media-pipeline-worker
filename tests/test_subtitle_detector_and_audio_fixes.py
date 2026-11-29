import os
import re
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from config.settings import TMP_DIR, Settings
from main import sanitize_narration_blocks
from src.audio.tts_engine import TTSEngine
from src.intelligence.review_writer import ReviewWriter
from src.intelligence.seo_generator import SEOGenerator
from src.video.copyright_shield import CopyrightShield
from src.video.subtitle_builder import SubtitleBuilder
from src.video.subtitle_detector import SubtitleBandDetector
from src.video.voice_driven_editor import VoiceDrivenEditor, VERTICAL_PROFILE, HORIZONTAL_PROFILE


class TestSubtitleDetectorAndAudioFixes(unittest.TestCase):
    """
    Kiểm thử toàn diện bộ nâng cấp dò phụ đề động, TTS & loại bỏ CTA trùng Outro:
    (a) Sub Trung nằm cao ~58% chiều cao khung.
    (b) Sub Trung nằm giữa ~66% chiều cao khung.
    (c) Sub Trung nằm thấp ~82% (kèm trường hợp nhảy 2 dòng).
    (d) Khung hình có logo/watermark tĩnh trong vùng ROI nhưng không có sub -> has_sub=False.
    (e) Tọa độ FFmpeg luôn chẵn (//2 * 2), xóa sub TRƯỚC bước zoom, nền kính mờ mỏng & ASS \\pos khớp tâm.
    (f) TTS phiên âm 'Cool Mèo Phim' -> 'Cu-un Mèo Phim' trên mọi lời thoại (kể cả câu mở đầu), giữ 'Cool Mèo Phim' ở ASS/SEO.
    (g) Gỡ bỏ câu CTA Like/Đăng ký trùng lặp ở cuối phần thân trước Outro.
    """

    def setUp(self):
        self.test_dir = TMP_DIR / "test_sub_detector_audio"
        shutil.rmtree(self.test_dir, ignore_errors=True)
        self.test_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def _create_synthetic_sub_video(
        self,
        filename: str,
        width: int = 720,
        height: int = 1280,
        mode: str = "sub",
        sub_y_ratio: float = 0.66,
        fps: int = 10,
        duration_sec: int = 6
    ) -> str:
        """Tạo video MP4 bằng OpenCV mô phỏng nền chuyển động + sub thay đổi hoặc logo tĩnh."""
        out_path = str(self.test_dir / filename)
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        writer = cv2.VideoWriter(out_path, fourcc, fps, (width, height))
        if not writer.isOpened():
            raise RuntimeError(f"Không mở được VideoWriter cho {out_path}")

        lines = [
            "TA KHONG THE TIN DUOC DIEU NAY",
            "BI MAT DONG TROI DA BI PHAT HIEN",
            "CHINH NGUOI THAN DA PHAN BOI HO",
            "SU THAT SE DUOC PHAN XU NGAY BAY GIO",
        ]
        total_frames = fps * duration_sec
        try:
            for i in range(total_frames):
                img = np.zeros((height, width, 3), dtype=np.uint8)
                # Nền chuyển động nhẹ mô phỏng cảnh diễn viên di chuyển
                cx = int((i * 19) % max(40, width - 160)) + 40
                cv2.rectangle(img, (cx, int(height * 0.14)), (cx + 100, int(height * 0.38)), (50, 90, 130), -1)
                cv2.rectangle(img, (cx, int(height * 0.54)), (cx + 90, int(height * 0.90)), (28, 34, 42), -1)

                # Thêm logo tĩnh ở góc trên bên phải
                cv2.putText(img, "VIP", (int(width * 0.80), int(height * 0.10)), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (220, 220, 220), 2, cv2.LINE_AA)

                if mode == "sub":
                    y = int(round(height * sub_y_ratio))
                    txt = lines[(i // max(1, fps // 2)) % len(lines)]
                    cv2.putText(img, txt, (int(width * 0.16), y), cv2.FONT_HERSHEY_SIMPLEX, 0.72, (0, 0, 0), 5, cv2.LINE_AA)
                    cv2.putText(img, txt, (int(width * 0.16), y), cv2.FONT_HERSHEY_SIMPLEX, 0.72, (255, 255, 255), 2, cv2.LINE_AA)
                    # Giả lập nhảy sang 2 dòng ở một số nhịp
                    if (i // max(1, fps // 2)) % 3 == 1:
                        txt2 = "NOI DUNG DONG HAI DANG CHAY"
                        cv2.putText(img, txt2, (int(width * 0.20), y + 36), cv2.FONT_HERSHEY_SIMPLEX, 0.68, (0, 0, 0), 5, cv2.LINE_AA)
                        cv2.putText(img, txt2, (int(width * 0.20), y + 36), cv2.FONT_HERSHEY_SIMPLEX, 0.68, (255, 240, 120), 2, cv2.LINE_AA)
                elif mode == "static_logo":
                    # Logo tĩnh nằm ngay bên trong ROI 15%-85%, 50%-94% nhưng không có phụ đề đổi theo thời gian
                    cv2.putText(img, "STATIC CHANNEL LOGO", (int(width * 0.22), int(height * 0.66)), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (0, 0, 0), 5, cv2.LINE_AA)
                    cv2.putText(img, "STATIC CHANNEL LOGO", (int(width * 0.22), int(height * 0.66)), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (255, 255, 255), 2, cv2.LINE_AA)

                writer.write(img)
        finally:
            writer.release()
        return out_path

    def test_a_detects_high_subtitle_58_percent(self):
        """(a) Sub Trung nằm cao ~58% khung -> phát hiện chuẩn xác & dời khung ASS lên tương ứng."""
        vid = self._create_synthetic_sub_video("sub_58.mp4", mode="sub", sub_y_ratio=0.58)
        det = SubtitleBandDetector.detect_subtitle_band(vid, num_frames=18)
        self.assertTrue(det["has_sub"], f"Phải phát hiện sub 58%: {det}")
        self.assertLessEqual(det["y_min_norm"], 0.58)
        self.assertGreaterEqual(det["y_max_norm"], 0.58)
        self.assertGreaterEqual(det["y_min_norm"], 0.50)

        probe_info = {"width": 720, "height": 1280, "profile": VERTICAL_PROFILE}
        geom = VoiceDrivenEditor.compute_chapter_subtitle_geometry(probe_info, det)
        self.assertTrue(geom["has_sub"])
        # Tâm 58% thấp hơn nhiều so với vị trí mặc định 78% (~926)
        self.assertLess(geom["y_center"], 810, f"ASS y_center chưa dịch chuyển lên đúng dải 58%: {geom}")

    def test_b_detects_mid_subtitle_66_percent(self):
        """(b) Sub Trung nằm giữa ~66% khung -> phát hiện chuẩn xác trong dải [0.60, 0.74]."""
        vid = self._create_synthetic_sub_video("sub_66.mp4", mode="sub", sub_y_ratio=0.66)
        det = SubtitleBandDetector.detect_subtitle_band(vid, num_frames=18)
        self.assertTrue(det["has_sub"])
        self.assertLessEqual(det["y_min_norm"], 0.66)
        self.assertGreaterEqual(det["y_max_norm"], 0.66)

        probe_info = {"width": 720, "height": 1280, "profile": VERTICAL_PROFILE}
        geom = VoiceDrivenEditor.compute_chapter_subtitle_geometry(probe_info, det)
        self.assertGreaterEqual(geom["y_center"], 790)
        self.assertLessEqual(geom["y_center"], 900)

    def test_c_detects_low_subtitle_82_percent_with_two_lines(self):
        """(c) Sub Trung nằm thấp ~82% kèm 2 dòng nhảy chữ -> bao trọn cả dòng 1 và dòng 2."""
        vid = self._create_synthetic_sub_video("sub_82.mp4", mode="sub", sub_y_ratio=0.82)
        det = SubtitleBandDetector.detect_subtitle_band(vid, num_frames=18)
        self.assertTrue(det["has_sub"])
        self.assertLessEqual(det["y_min_norm"], 0.82)
        self.assertGreaterEqual(det["y_max_norm"], 0.85)
        self.assertLessEqual(det["y_max_norm"], 0.94)

        probe_info = {"width": 720, "height": 1280, "profile": VERTICAL_PROFILE}
        geom = VoiceDrivenEditor.compute_chapter_subtitle_geometry(probe_info, det)
        self.assertGreaterEqual(geom["y_center"], 960)

    def test_d_static_logo_without_sub_returns_false(self):
        """(d) Khung hình có logo tĩnh trong vùng 50%-94% nhưng không có sub -> bỏ qua logo, trả về has_sub=False."""
        vid = self._create_synthetic_sub_video("static_logo_only.mp4", mode="static_logo")
        det = SubtitleBandDetector.detect_subtitle_band(vid, num_frames=18)
        self.assertFalse(det["has_sub"], f"Logo tĩnh không được phép bị nhận nhầm là phụ đề: {det}")
        self.assertIsNone(det["y_min_norm"])
        self.assertAlmostEqual(det["y_center_norm"], 0.78, places=2)

        # Khi has_sub=False, get_cut_filter KHÔNG chèn boxblur lên video gốc
        cut_f = CopyrightShield.get_cut_filter(width=720, height=1280, zoom_ratio=1.18, speed_factor=1.22, has_sub=False)
        self.assertNotIn("boxblur", cut_f)
        # Dải nền & ASS đặt ở vị trí thẩm mỹ mặc định ~78% khung lồng (không làm mờ bừa bãi video)
        probe_info = {"width": 720, "height": 1280, "profile": VERTICAL_PROFILE}
        geom = VoiceDrivenEditor.compute_chapter_subtitle_geometry(probe_info, det)
        self.assertFalse(geom["has_sub"])
        self.assertGreaterEqual(geom["y_center"], 916)
        self.assertLessEqual(geom["y_center"], 936)
        body_f = CopyrightShield.get_body_render_filter(
            720, 1280, "sub.ass", "fonts", fg_glass_y=geom["fg_glass_y"], fg_glass_h=geom["fg_glass_h"], has_sub=False
        )
        self.assertIn("color=black@0.38:t=fill", body_f)
        self.assertNotIn("[v_fg_sub]crop=", body_f)

    def test_e_even_coordinates_wipe_before_zoom_and_ass_pos_match(self):
        """(e) Tọa độ FFmpeg luôn chẵn (//2*2), xóa sub TRƯỚC zoom và khớp \\pos ASS (dọc & ngang)."""
        vid = self._create_synthetic_sub_video("sub_58_check.mp4", mode="sub", sub_y_ratio=0.58)
        det = SubtitleBandDetector.detect_subtitle_band(vid, num_frames=16)
        self.assertTrue(det["has_sub"])

        # Tọa độ pixel chẵn
        self.assertEqual(det["y_min_px"] % 2, 0)
        self.assertEqual(det["y_max_px"] % 2, 0)
        self.assertEqual(det["h_px"] % 2, 0)
        self.assertGreaterEqual(det["h_px"], 2)

        # Kiểm tra thứ tự filter: crop+boxblur+overlay nằm TRƯỚC scale=zoom_w:zoom_h trong get_cut_filter
        cut_f = CopyrightShield.get_cut_filter(
            width=720,
            height=1280,
            zoom_ratio=1.18,
            speed_factor=1.22,
            apply_dark_tint=False,
            sub_y_min_norm=det["y_min_norm"],
            sub_y_max_norm=det["y_max_norm"],
            has_sub=True
        )
        blur_idx = cut_f.find("boxblur=")
        zoom_idx = cut_f.find("scale=850:1510")
        self.assertGreater(blur_idx, 0)
        self.assertGreater(zoom_idx, blur_idx, "Bộ lọc xóa phụ đề bắt buộc phải chạy TRƯỚC bước zoom!")

        # Kiểm tra cả profile Dọc & Ngang ra tọa độ chẵn và khớp \pos trong file .ass
        for profile, w, h, cx in [(VERTICAL_PROFILE, 720, 1280, 360), (HORIZONTAL_PROFILE, 1280, 720, 640)]:
            geom = VoiceDrivenEditor.compute_chapter_subtitle_geometry({"width": w, "height": h, "profile": profile}, det)
            self.assertEqual(geom["fg_glass_y"] % 2, 0)
            self.assertEqual(geom["fg_glass_h"] % 2, 0)
            self.assertEqual(geom["y_center"] % 2, 0)

            ass_p = str(self.test_dir / f"check_{profile.name}.ass")
            VoiceDrivenEditor.generate_profile_subtitles_ass(
                [{"start": 0.0, "end": 3.5, "text": "Chào mừng quý khán giả đến với Cool Mèo Phim."}],
                ass_p,
                profile,
                custom_sub_pos=geom["sub_pos"]
            )
            ass_content = Path(ass_p).read_text(encoding="utf-8")
            self.assertIn(f"\\pos({cx},{geom['y_center']})", ass_content)
            self.assertIn("Cool Mèo Phim", ass_content)

        # Kiểm tra y_center tuỳ chỉnh ở SubtitleBuilder
        ass_sb = str(self.test_dir / "sb_custom.ass")
        SubtitleBuilder.generate_ass_subtitles(
            [{"index": 0, "start_sec": 0.0, "end_sec": 3.0, "duration": 3.0, "script": "Kiểm tra Cool Mèo Phim."}],
            ass_sb,
            y_center=742
        )
        self.assertIn("\\pos(360,742)\\an5", Path(ass_sb).read_text(encoding="utf-8"))

    @patch("src.audio.tts_engine.TTSEngine._synthesize_isolated_vtt")
    @patch("src.audio.tts_engine.TTSEngine.get_audio_duration", return_value=3.2)
    def test_tts_prepare_text_used_on_opening_and_preserves_display_brand(self, mock_dur, mock_vtt):
        """Kiểm tra TTS sử dụng 'Cu-un Mèo Phim' ngay từ câu mở đầu nhưng vẫn giữ 'Cool Mèo Phim' trên ASS/SEO."""
        out_mp3 = str(self.test_dir / "open.mp3")
        out_vtt = str(self.test_dir / "open.vtt")

        def _fake_synth(text, media_p, vtt_p, voice=None, timeout_sec=40.0):
            Path(media_p).write_bytes(b"ID3" + b"\x00" * 1000)
            Path(vtt_p).write_text("WEBVTT\n\n00:00:00.000 --> 00:00:03.200\n" + text + "\n", encoding="utf-8")
            return True

        mock_vtt.side_effect = _fake_synth
        src_open = "Chào mừng quý khán giả đến với Cool Mèo Phim. Câu chuyện bắt đầu."
        dur, timings = TTSEngine.synthesize_with_timestamps(src_open, out_mp3)
        self.assertEqual(dur, 3.2)
        spoken_arg = mock_vtt.call_args[0][0]
        self.assertIn("Cu-un Mèo Phim", spoken_arg)
        self.assertNotIn("Cool Mèo Phim", spoken_arg)
        self.assertNotIn("Cun Mèo Phim", spoken_arg)
        self.assertTrue(any("Cool Mèo Phim" in t["text"] for t in timings))
        self.assertFalse(any("Cu-un" in t["text"] for t in timings))

        with patch(
            "src.intelligence.seo_generator.GeminiClient.get_client_and_model",
            side_effect=RuntimeError("offline_unit_test"),
        ):
            seo = SEOGenerator.generate_seo_package(
                "Mối Tình Đầu",
                "Người Tình Trở Về",
                thumbnail_title="SỰ THẬT PHƠI BÀY",
            )
        self.assertIn("Cool Mèo Phim", seo["description"])
        self.assertNotIn("Cu-un", seo["description"])

    def test_no_duplicate_cta_before_outro(self):
        """Gỡ bỏ hoàn toàn câu CTA Like/Đăng ký bị trùng lặp với giọng Outro ở cuối phần thân."""
        blocks = [
            {
                "script": (
                    "Sau bao sóng gió, gia đình họ cuối cùng cũng được minh oan. "
                    "Hãy bấm like và đăng ký kênh Cool Mèo Phim để đón xem những bộ phim hấp dẫn tiếp theo nhé."
                ),
                "source_clip_ranges": [{"start": 40.0, "end": 80.0}]
            }
        ]
        cleaned = sanitize_narration_blocks(blocks, skip_ranges=[], max_duration=600.0, is_first_ep=False, is_last_ep=True)
        final_script = cleaned[-1]["script"]
        self.assertNotIn("bấm like", final_script.lower())
        self.assertNotIn("đăng ký kênh", final_script.lower())
        self.assertTrue(final_script.endswith("được minh oan."))

        # Kiểm tra ReviewWriter.strip_outro_duplicate_cta trực tiếp với mẫu câu Outro
        raw2 = "Kẻ ác bị trừng trị thích đáng! Nếu thấy phim hấp dẫn, hãy bấm like và đăng ký kênh để ủng hộ nhé."
        out2 = ReviewWriter.strip_outro_duplicate_cta(raw2)
        self.assertEqual(out2, "Kẻ ác bị trừng trị thích đáng!")


if __name__ == "__main__":
    unittest.main()
