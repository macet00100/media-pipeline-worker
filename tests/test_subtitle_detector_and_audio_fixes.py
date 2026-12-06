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
from src.qa.validator import QualityValidator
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
        # Kiểm tra nhánh Full-Bleed mặc định (~998 trên 720x1280, không mờ bừa bãi)
        probe_info = {"width": 720, "height": 1280, "profile": VERTICAL_PROFILE}
        geom_fb = VoiceDrivenEditor.compute_chapter_subtitle_geometry(probe_info, det, full_bleed=True)
        self.assertFalse(geom_fb["has_sub"])
        self.assertGreaterEqual(geom_fb["y_center"], 980)
        self.assertLessEqual(geom_fb["y_center"], 1016)
        body_fb = CopyrightShield.get_body_render_filter(
            720, 1280, "sub.ass", "fonts",
            fg_glass_y=geom_fb["fg_glass_y"], fg_glass_h=geom_fb["fg_glass_h"],
            has_sub=False, full_bleed=True, mask_mode="per_char_inpaint"
        )
        self.assertNotIn("boxblur", body_fb)
        self.assertNotIn("color=black@0.38:t=fill", body_fb)

        # Kiểm tra nhánh fallback legacy 80% + band_blur
        geom = VoiceDrivenEditor.compute_chapter_subtitle_geometry(probe_info, det, full_bleed=False)
        self.assertFalse(geom["has_sub"])
        self.assertGreaterEqual(geom["y_center"], 916)
        self.assertLessEqual(geom["y_center"], 936)
        body_f = CopyrightShield.get_body_render_filter(
            720, 1280, "sub.ass", "fonts",
            fg_glass_y=geom["fg_glass_y"], fg_glass_h=geom["fg_glass_h"],
            has_sub=False, full_bleed=False, mask_mode="band_blur"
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

        # Kiểm tra nhánh band_blur fallback: crop+boxblur+overlay nằm TRƯỚC scale=zoom_w:zoom_h
        cut_f_blur = CopyrightShield.get_cut_filter(
            width=720,
            height=1280,
            zoom_ratio=1.18,
            speed_factor=1.22,
            apply_dark_tint=False,
            sub_y_min_norm=det["y_min_norm"],
            sub_y_max_norm=det["y_max_norm"],
            has_sub=True,
            mask_mode="band_blur",
        )
        blur_idx = cut_f_blur.find("boxblur=")
        zoom_idx = cut_f_blur.find("scale=850:1510")
        self.assertGreater(blur_idx, 0)
        self.assertGreater(zoom_idx, blur_idx, "Bộ lọc xóa phụ đề bắt buộc phải chạy TRƯỚC bước zoom!")

        # Kiểm tra chế độ mặc định per_char_inpaint: không tạo boxblur/drawbox che ngang
        cut_f_inpaint = CopyrightShield.get_cut_filter(
            width=720,
            height=1280,
            zoom_ratio=1.10,
            speed_factor=1.06,
            sub_y_min_norm=det["y_min_norm"],
            sub_y_max_norm=det["y_max_norm"],
            has_sub=True,
            mask_mode="per_char_inpaint",
        )
        self.assertNotIn("boxblur=", cut_f_inpaint)
        self.assertNotIn("drawbox=", cut_f_inpaint)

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
        """Kiểm tra TTS sử dụng 'kênh Mèo Phim' ngay từ câu mở đầu nhưng vẫn giữ 'Cool Mèo Phim' trên ASS/SEO."""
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
        self.assertIn("kênh Mèo Phim", spoken_arg)
        self.assertNotIn("kênh kênh", spoken_arg.lower())
        self.assertNotIn("Cool Mèo Phim", spoken_arg)
        self.assertNotIn("Cu-un", spoken_arg)
        self.assertNotIn("Cun Mèo Phim", spoken_arg)
        self.assertTrue(any("Cool Mèo Phim" in t["text"] for t in timings))
        self.assertFalse(any("kênh Mèo Phim" in t["text"] for t in timings))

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

    # ==================================================================
    # Bộ test kiểm chứng 5 vá lỗi mới sau kiểm toán HXTbKx1YzDw (lz_168025)
    # ==================================================================
    def test_final_chapter_endcard_trim_and_backward_expand_no_freeze(self):
        """(a) Chương cuối chạm biên nguồn: cắt 6s end-card, mở rộng lùi ngược quỹ cảnh thay vì freeze > 1.5s."""
        # Giả lập tập/chương cuối dài 180s nhưng Gemini chỉ đánh dấu clip tới giây 172..179 (chạm end-card 174..180)
        # và cần 16s hình ảnh -> phải cắt bỏ [174..180] và mở rộng lùi ngược mượn cảnh chưa dùng trước 174s!
        used = [(20.0, 120.0)]  # phần đầu 20..120 đã dùng
        cuts = VoiceDrivenEditor.slice_visual_to_audio(
            t_audio=16.0,
            source_clip_ranges=[{"start": 168.0, "end": 180.0}],
            used_intervals=used,
            source_duration=180.0,
            is_last_chapter=True,
            allow_backward_expand=True,
        )
        total_visual = round(sum(c["duration"] for c in cuts), 2)
        self.assertGreaterEqual(total_visual, 16.0 - VoiceDrivenEditor.MAX_TPAD_SEC)
        for c in cuts:
            self.assertLessEqual(
                float(c.get("raw_end", c["end"])),
                180.0 - VoiceDrivenEditor.END_CARD_TRIM_SEC + 0.05,
                f"Phát hiện lát cắt chạm vùng end-card 6s cuối: {c}",
            )
        # Phải mượn thêm cảnh lùi ngược (< 168.0) thay vì để thiếu gây freeze
        self.assertTrue(any(c["start"] < 168.0 for c in cuts), f"Không mở rộng lùi ngược lấy cảnh: {cuts}")

    @patch("src.video.voice_driven_editor.TTSEngine.get_audio_duration")
    @patch("src.video.voice_driven_editor.TTSEngine.synthesize_with_timestamps")
    def test_final_chapter_render_caps_tpad_and_keeps_subtitles_to_end(self, mock_tts, mock_get_dur):
        """(a2) Render thật chương cuối 45s với range gần EOF -> không đứng hình > 4s và ASS kéo kín tới câu cuối."""
        import subprocess
        from src.qa.validator import QualityValidator
        from src.video.series_stitcher import SeriesStitcher

        src_vid = str(self.test_dir / "final_ch_45s.mp4")
        subprocess.run([
            "ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=duration=45:size=720x1280:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=500:duration=45",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", src_vid
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)

        def _fake_tts(text, out_mp3, max_retries=8):
            subprocess.run([
                "ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=480:duration=6.5",
                "-c:a", "libmp3lame", "-ar", "24000", "-ac", "1", out_mp3
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            sents = TTSEngine.split_into_sentences(text)
            t0 = 0.0
            timings = []
            for idx, s in enumerate(sents):
                s_dur = 6.5 / max(1, len(sents))
                timings.append({
                    "index": idx,
                    "text": TTSEngine.normalize_narration_text(s),
                    "start_sec": round(t0, 3),
                    "end_sec": round(t0 + s_dur, 3),
                    "duration": round(s_dur, 3),
                })
                t0 += s_dur
            return 6.5, timings

        mock_tts.side_effect = _fake_tts
        mock_get_dur.side_effect = lambda p: SeriesStitcher.get_media_duration(p)

        render_tmp = self.test_dir / "render_final_tmp"
        out_mp4 = str(self.test_dir / "final_ch_rendered.mp4")
        blocks = [
            {
                "script": "Lâm Long thu hoạch vụ mùa đầu tiên thắng lớn. Dân làng vỡ òa vui mừng.",
                "source_clip_ranges": [{"start": 35.0, "end": 44.0}],
            },
            {
                "script": "Cuối cùng cô đã đưa cả thôn vượt qua nghịch cảnh thành công rực rỡ.",
                "source_clip_ranges": [{"start": 38.0, "end": 45.0}],
            },
        ]
        ok = VoiceDrivenEditor.render_voice_driven_video(
            source_video=src_vid,
            narration_blocks=blocks,
            output_video_path=out_mp4,
            tmp_dir=str(render_tmp),
            include_outro=False,
            is_last_chapter=True,
        )
        self.assertTrue(ok)
        self.assertTrue(os.path.exists(out_mp4))

        freeze_ok, freeze_m = QualityValidator.detect_freeze_frames(out_mp4, min_freeze_sec=4.0)
        self.assertTrue(freeze_ok, f"Chương cuối vẫn bị freeze-frame > 4s: {freeze_m}")

        ass_p = str(render_tmp / "subtitles_profile.ass")
        gap_ok, gap_m = QualityValidator.check_ass_trailing_gap(ass_p, out_mp4, max_gap_sec=4.0)
        self.assertTrue(gap_ok, f"Phụ đề cuối bị trống > 4s: {gap_m}")
        self.assertIn("thành công rực rỡ", Path(ass_p).read_text(encoding="utf-8"))

    @patch("src.audio.tts_engine.TTSEngine._synthesize_isolated_vtt")
    @patch("src.audio.tts_engine.TTSEngine.get_audio_duration", return_value=9.0)
    def test_block_vtt_mismatch_never_drops_trailing_sentences(self, mock_dur, mock_vtt):
        """(a3) Khi Block-VTT trả về ít cue hơn số câu, câu cuối tuyệt đối không bị rớt khỏi timings/.ass."""
        out_mp3 = str(self.test_dir / "mismatch.mp3")

        def _fake_vtt(text, media_p, vtt_p, voice=None, timeout_sec=40.0):
            Path(media_p).write_bytes(b"ID3" + b"\x00" * 1000)
            # Chỉ có 1 cue cho block gồm 3 câu
            Path(vtt_p).write_text("WEBVTT\n\n00:00:00.000 --> 00:00:08.500\nGom toàn bộ đoạn\n", encoding="utf-8")
            return True

        mock_vtt.side_effect = _fake_vtt
        text_3_sents = "Câu một mở đầu cảnh quay. Câu hai diễn biến cao trào. Câu ba chốt kết trọn vẹn."
        dur, timings = TTSEngine.synthesize_with_timestamps(text_3_sents, out_mp3)
        self.assertEqual(dur, 9.0)
        self.assertEqual(len(timings), 3)
        self.assertIn("Câu ba chốt kết trọn vẹn", timings[-1]["text"])
        self.assertGreaterEqual(timings[-1]["end_sec"], 8.9)

    def test_qa_gate_catches_freeze_frame_and_trailing_sub_gap(self):
        """(b) QA Gate đánh FAIL khi có đoạn đứng hình > 4s (dù có noise=alls=5) hoặc trống sub cuối > 4s."""
        import subprocess
        from src.qa.validator import QualityValidator

        # 1. Tạo video 2s động + 6s đóng băng tpad kèm noise=alls=5
        frozen_vid = str(self.test_dir / "frozen_with_noise.mp4")
        subprocess.run([
            "ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=576x1024:rate=30",
            "-vf", "tpad=stop_mode=clone:stop_duration=6,pad=720:1280:72:128,eq=contrast=1.10:saturation=1.16:gamma=1.04,noise=alls=5:allf=t",
            "-c:v", "libx264", "-preset", "ultrafast", frozen_vid
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        ok_f, m_f = QualityValidator.detect_freeze_frames(frozen_vid, min_freeze_sec=4.0)
        self.assertFalse(ok_f, f"QA Gate không bắt được freeze-frame > 4s: {m_f}")
        self.assertGreater(m_f["max_freeze_duration_sec"], 4.0)

        # 2. Phụ đề dừng ở 2.0s trên thân video dài 8.0s -> trống 6.0s > 4.0s -> FAIL
        bad_ass = str(self.test_dir / "short_sub.ass")
        Path(bad_ass).write_text(
            "[Script Info]\nScriptType: v4.00+\n[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:00.00,0:00:02.00,Default,,0,0,0,,Chỉ hiện hai giây đầu.\n",
            encoding="utf-8",
        )
        ok_s, m_s = QualityValidator.check_ass_trailing_gap(bad_ass, frozen_vid, max_gap_sec=4.0)
        self.assertFalse(ok_s, f"QA Gate không bắt được lỗi trống phụ đề > 4s: {m_s}")
        self.assertGreater(m_s["trailing_gap_sec"], 4.0)

    def test_story_bible_character_registry_locks_gender_and_fixes_name_repeat(self):
        """(d) StoryBible khóa character_registry (giới tính/đại từ/vai trò) và ReviewWriter lọc lặp 'Lâm Long và Lâm Long'."""
        from src.intelligence.story_bible import StoryBible

        bible = StoryBible(series_id="test_lam_long_lock", series_title="Linh Khí Trồng Trọt")
        try:
            bible.batch_lock_character_registry({
                "Lâm Long": {"gender": "nữ", "pronoun": "cô", "role": "Nữ chính"},
                "Tống Hạo": {"gender": "nam", "pronoun": "anh", "role": "Nam chính"},
            })
            # Thử ghi đè ngược giới tính ở chương sau -> PHẢI giữ nguyên khóa cũ 'nữ'/'cô'
            bible.lock_character("Lâm Long", "Lâm Long", role="Nam phụ", gender="nam", pronoun="anh")
            self.assertEqual(bible.character_registry["Lâm Long"]["gender"], "nữ")
            self.assertEqual(bible.character_registry["Lâm Long"]["pronoun"], "cô")

            ctx = bible.format_prompt_context()
            self.assertIn("Lâm Long", ctx)
            self.assertIn("nữ", ctx)
            self.assertIn("cô", ctx)
            self.assertIn("character_registry", ctx)

            bad_text = (
                "Sáng hôm đó, Lâm Long và Lâm Long bắt đầu hái rau linh khí. "
                "Sau đó Lâm Long tiết lộ với Lâm Long bí mật của vườn cây. "
                "Lâm Long mỉm cười, anh lập tức gọi thương lái tới."
            )
            errs = ReviewWriter.detect_self_paired_name_errors(bad_text, known_names=["Lâm Long"])
            self.assertGreaterEqual(len(errs), 2)

            fixed = ReviewWriter.fix_self_paired_name_repetition(bad_text, known_names=["Lâm Long"])
            fixed = ReviewWriter.enforce_character_pronouns(fixed, story_bible=bible)
            self.assertNotIn("Lâm Long và Lâm Long", fixed)
            self.assertNotIn("với Lâm Long", fixed)
            self.assertIn("cô lập tức", fixed)
            self.assertNotIn("mỉm cười, anh", fixed)
        finally:
            shutil.rmtree(bible.series_dir, ignore_errors=True)

    @patch("src.intelligence.gemini_client.GeminiClient.get_client_and_model")
    def test_thumbnail_line1_matches_rural_setting_not_hao_mon_do_thi(self, mock_client):
        """(e) Thumbnail dòng 1 không gắn nhãn Hào Môn Đô Thị cho phim điền văn/trồng trọt nông sản."""
        from unittest.mock import MagicMock

        mock_ai = MagicMock()
        mock_client.return_value = (mock_ai, "gemini-model")
        # Giả lập lần 1 Gemini trả về 'HÀO MÔN ĐÔ THỊ' đá bối cảnh nông thôn -> bị từ chối và retry sang lần 2
        r1 = MagicMock()
        r1.text = (
            '{"line1_red_brush": "HÀO MÔN ĐÔ THỊ", '
            '"line2_big_yellow": "NÔNG SẢN CHÁY HÀNG", '
            '"line3_yellow_block": "LÀNG QUÊ ĐỔI ĐỜI NHANH CHÓNG!"}'
        )
        r2 = MagicMock()
        r2.text = (
            '{"line1_red_brush": "NÔNG SẢN LINH KHÍ", '
            '"line2_big_yellow": "NÔNG SẢN CHÁY HÀNG", '
            '"line3_yellow_block": "LÀNG QUÊ ĐỔI ĐỜI NHANH CHÓNG!"}'
        )
        mock_ai.models.generate_content.side_effect = [r1, r2]

        layers = SEOGenerator.generate_thumbnail_layers(
            movie_title="Linh Khí Trồng Trọt Nông Sản Nhà Tôi Cháy Hàng",
            rolling_summary="Cô gái về quê trồng rau bằng linh khí giúp nông dân làm giàu.",
            genre=SEOGenerator.GENRE_MODERN,
        )
        self.assertEqual(mock_ai.models.generate_content.call_count, 2)
        self.assertNotIn("HÀO MÔN", layers["line1_red_brush"])
        self.assertEqual(layers["line1_red_brush"], "NÔNG SẢN LINH KHÍ")

    def test_detect_movie_subtitle_band_clamps_height_with_heavy_motion_noise(self):
        """(a, c) detect_movie_subtitle_band luôn giữ độ dày <= 0.15 và y_min >= 0.54 dù có nhiễu chuyển động dày ở 0.50-0.90."""
        out_path = str(self.test_dir / "movie_noisy_motion_sub.mp4")
        w, h, fps, dur = 540, 960, 10, 10
        writer = cv2.VideoWriter(out_path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
        rng = np.random.default_rng(42)
        lines = [
            "CHUONG MOT HOI KY",
            "BONG NHIEN PHAT HIEN RA",
            "SU THAT KHO TIN NAY",
            "KHONG THE NGUOI NGOAI BIET",
        ]
        try:
            for i in range(fps * dur):
                img = np.zeros((h, w, 3), dtype=np.uint8)
                # Gây nhiễu chuyển động liên tục khắp vùng 0.48 - 0.91 trong MỌI khung hình
                for k in range(5):
                    y_box = int(h * (0.48 + 0.08 * ((i + k * 2) % 5)))
                    x_box = int(rng.integers(int(w * 0.16), int(w * 0.72)))
                    col = (int(rng.integers(40, 135)), int(rng.integers(40, 135)), int(rng.integers(40, 135)))
                    cv2.rectangle(img, (x_box, y_box), (min(w - 20, x_box + 85), min(h - 20, y_box + 26)), col, -1)
                    cv2.line(img, (int(w * 0.18), y_box + 8), (int(w * 0.80), y_box + 14), (110, 110, 110), 2)

                # Intro (0-0.5s) và End-card (9.2-10s) không có sub, còn lại có sub cố định ở ~68%
                if 5 <= i < 92:
                    y_sub = int(round(h * 0.68))
                    txt = lines[(i // 4) % len(lines)]
                    cv2.putText(img, txt, (int(w * 0.16), y_sub), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (0, 0, 0), 4, cv2.LINE_AA)
                    cv2.putText(img, txt, (int(w * 0.16), y_sub), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (255, 255, 255), 2, cv2.LINE_AA)
                writer.write(img)
        finally:
            writer.release()

        det = SubtitleBandDetector.detect_movie_subtitle_band(out_path, num_frames=42)
        self.assertTrue(det["has_sub"], f"Phải bắt trúng dải sub dù có nhiễu chuyển động 0.50-0.90: {det}")
        band_h = det["y_max_norm"] - det["y_min_norm"]
        self.assertLessEqual(band_h, 0.15, f"Độ dày vượt trần 0.15: {det}")
        self.assertGreaterEqual(band_h, 0.08)
        self.assertGreaterEqual(det["y_min_norm"], 0.54, f"y_min chạm vùng mặt nhân vật: {det}")
        self.assertLessEqual(det["y_min_norm"], 0.68)
        self.assertGreaterEqual(det["y_max_norm"], 0.68)

    def test_detect_movie_subtitle_band_survives_action_segments_without_false_negative(self):
        """(b, c) Không rơi về has_sub=False khi có 1-2 đoạn hành động hỗn loạn xen giữa các đoạn có phụ đề."""
        out_path = str(self.test_dir / "movie_action_interleaved.mp4")
        w, h, fps, dur = 540, 960, 10, 12
        writer = cv2.VideoWriter(out_path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
        lines = [
            "HAU GIA KHONG DUNG DAN",
            "TINH THE DA THAY DOI",
            "KE THUA BI VACH TRAN",
            "TOAN THANH RUNG DONG",
        ]
        try:
            for i in range(fps * dur):
                img = np.zeros((h, w, 3), dtype=np.uint8)
                t_sec = i / float(fps)
                # 2 đoạn cảnh hành động hỗn loạn không có phụ đề (giây 3.0-4.2 và 8.0-9.5)
                in_action = (3.0 <= t_sec < 4.2) or (8.0 <= t_sec < 9.5)
                if in_action:
                    for b in range(7):
                        yx = int(h * (0.50 + 0.05 * ((i + b) % 8)))
                        xx = int(((i * 37 + b * 61) % max(40, w - 180)) + 60)
                        cv2.rectangle(img, (xx, yx), (xx + 110, yx + 34), (190, 190, 190), 2)
                        cv2.rectangle(img, (xx + 5, yx + 5), (xx + 95, yx + 28), (45, 45, 45), -1)
                else:
                    y_sub = int(round(h * 0.67))
                    txt = lines[(i // 4) % len(lines)]
                    cv2.putText(img, txt, (int(w * 0.16), y_sub), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (0, 0, 0), 4, cv2.LINE_AA)
                    cv2.putText(img, txt, (int(w * 0.16), y_sub), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (255, 255, 255), 2, cv2.LINE_AA)
                writer.write(img)
        finally:
            writer.release()

        det = SubtitleBandDetector.detect_movie_subtitle_band(out_path, num_frames=40)
        self.assertTrue(det["has_sub"], f"Không được rơi về has_sub=False khi chỉ có 2 đoạn hành động xen giữa: {det}")
        self.assertLessEqual(det["y_max_norm"] - det["y_min_norm"], 0.15)
        self.assertGreaterEqual(det["y_min_norm"], 0.54)
        self.assertLessEqual(det["y_min_norm"], 0.67)
        self.assertGreaterEqual(det["y_max_norm"], 0.67)

    @patch("src.intelligence.gemini_client.GeminiClient.get_client_and_model")
    def test_thumbnail_rejects_half_idiom_dem_tan_hon_do_khoc(self, mock_client):
        """(d) is_truncated_thumbnail_phrase đánh FAIL cụm lửng thành ngữ 'ĐÊM TÂN HÔN DỞ KHÓC' & SEOGenerator retry."""
        from unittest.mock import MagicMock

        bad_trunc, reason = QualityValidator.is_truncated_thumbnail_phrase("ĐÊM TÂN HÔN DỞ KHÓC", min_words=2)
        self.assertTrue(bad_trunc, "Phải đánh FAIL chuỗi cắt lửng thành ngữ 'ĐÊM TÂN HÔN DỞ KHÓC'")
        self.assertIn("DỞ KHÓC", reason)

        for half_bad in ["RƠI VÀO TIẾN THOÁI", "TÂM LÝ BÁN TÍN", "BI KỊCH DỞ CƯỜI"]:
            t_flag, _ = QualityValidator.is_truncated_thumbnail_phrase(half_bad, min_words=2)
            self.assertTrue(t_flag, f"Phải đánh FAIL nửa thành ngữ '{half_bad}'")

        for valid_phrase in ["ĐÊM TÂN HÔN DỞ KHÓC DỞ CƯỜI", "ĐÊM TÂN HÔN BẤT NGỜ", "TRẬN CHIẾN SINH TỬ"]:
            ok_flag, ok_r = QualityValidator.is_truncated_thumbnail_phrase(valid_phrase, min_words=2)
            self.assertFalse(ok_flag, f"Cụm trọn nghĩa '{valid_phrase}' không được đánh FAIL ({ok_r})")

        mock_ai = MagicMock()
        mock_client.return_value = (mock_ai, "gemini-model")
        r1 = MagicMock()
        r1.text = (
            '{"line1_red_brush": "CỔ TRANG CUNG ĐẤU", '
            '"line2_big_yellow": "NHẠC PHỤ THỬ TÀI", '
            '"line3_yellow_block": "ĐÊM TÂN HÔN DỞ KHÓC"}'
        )
        r2 = MagicMock()
        r2.text = (
            '{"line1_red_brush": "CỔ TRANG CUNG ĐẤU", '
            '"line2_big_yellow": "NHẠC PHỤ THỬ TÀI", '
            '"line3_yellow_block": "ĐÊM TÂN HÔN BẤT NGỜ!"}'
        )
        mock_ai.models.generate_content.side_effect = [r1, r2]
        layers = SEOGenerator.generate_thumbnail_layers(
            movie_title="Hầu Gia Không Đứng Đắn",
            rolling_summary="Phim cổ trang cung đấu, đêm tân hôn nhạc phụ thử tài chàng rể xuyên không.",
            genre=SEOGenerator.GENRE_ANCIENT,
        )
        self.assertEqual(mock_ai.models.generate_content.call_count, 2)
        self.assertEqual(layers["line3_yellow_block"], "ĐÊM TÂN HÔN BẤT NGỜ!")

    def test_detect_movie_subtitle_band_pure_uniform_noise_no_sub_returns_false(self):
        """(e2) Video chỉ có nhiễu chuyển động đều khắp khung, hoàn toàn KHÔNG có phụ đề -> has_sub=False."""
        out_path = str(self.test_dir / "movie_pure_uniform_noise.mp4")
        w, h, fps, dur = 360, 640, 10, 6
        writer = cv2.VideoWriter(out_path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
        rng = np.random.default_rng(7)
        try:
            for i in range(fps * dur):
                # Nhiễu đều đồng nhất khắp ROI, không có dải chữ tập trung nào
                img = rng.integers(30, 120, size=(h, w, 3), dtype=np.uint8)
                writer.write(img)
        finally:
            writer.release()

        det = SubtitleBandDetector.detect_movie_subtitle_band(out_path, num_frames=36)
        self.assertFalse(det["has_sub"], f"Video chỉ có nhiễu đồng đều không có sub phải trả has_sub=False: {det}")

    @patch("src.video.subtitle_detector.SubtitleBandDetector.detect_movie_subtitle_band")
    @patch("src.video.subtitle_detector.SubtitleBandDetector.detect_subtitle_band")
    def test_render_reuses_passed_movie_sub_detection_without_redetect(self, mock_chap_det, mock_movie_det):
        """Khi main.py truyền sub_detection đồng thuận toàn phim, render_voice_driven_video dùng lại tọa độ đó không dò lại."""
        vid = self._create_synthetic_sub_video("reuse_geom_src.mp4", mode="sub", sub_y_ratio=0.68, duration_sec=4)
        fixed_det = {
            "has_sub": True,
            "y_min_norm": 0.62,
            "y_max_norm": 0.74,
            "y_center_norm": 0.68,
            "confidence": 9.5,
            "frame_width": 720,
            "frame_height": 1280,
            "y_min_px": 794,
            "y_max_px": 948,
            "h_px": 154,
            "frames_sampled": 42,
            "reason": "detected",
        }
        out_mp4 = str(self.test_dir / "reuse_geom_out.mp4")
        ok = VoiceDrivenEditor.render_voice_driven_video(
            source_video=vid,
            narration_blocks=[{
                "script": "Chào mừng khán giả đến với Cool Mèo Phim, Hầu gia bất ngờ phát hiện bí mật.",
                "source_clip_ranges": [{"start": 0.0, "end": 3.8}],
            }],
            output_video_path=out_mp4,
            tmp_dir=str(self.test_dir / "reuse_geom_tmp"),
            include_outro=False,
            is_last_chapter=False,
            sub_detection=fixed_det,
        )
        self.assertTrue(ok)
        mock_chap_det.assert_not_called()
        mock_movie_det.assert_not_called()
        geom = VoiceDrivenEditor.compute_chapter_subtitle_geometry(
            VoiceDrivenEditor.probe_video(vid), fixed_det
        )
        self.assertAlmostEqual(geom["raw_y_min_norm"], 0.62)
        self.assertAlmostEqual(geom["raw_y_max_norm"], 0.74)


if __name__ == "__main__":
    unittest.main()
