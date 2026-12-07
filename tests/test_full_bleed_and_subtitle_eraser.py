import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import ASSETS_DIR, Settings, TMP_DIR
from src.audio.tts_engine import TTSEngine
from src.qa.validator import QualityValidator
from src.video.copyright_shield import CopyrightShield
from src.video.subtitle_builder import SubtitleBuilder
from src.video.subtitle_eraser import SubtitleEraser
from src.video.voice_driven_editor import VERTICAL_PROFILE, VoiceDrivenEditor


def _draw_textured_frame(width: int = 720, height: int = 1280, phase: int = 0) -> np.ndarray:
    """Tạo khung hình nền có hoa văn màu sắc tự nhiên (tránh ảnh trơn phẳng)."""
    y_grad = np.linspace(45, 165, height, dtype=np.uint8)[:, None]
    x_grad = np.linspace(35, 185, width, dtype=np.uint8)[None, :]
    b = np.broadcast_to((x_grad + (phase * 3) % 40).astype(np.uint8), (height, width))
    g = np.broadcast_to((y_grad // 2 + x_grad // 3).astype(np.uint8), (height, width))
    r = np.broadcast_to(((200 - y_grad // 2) + (phase * 2) % 30).astype(np.uint8), (height, width))
    frame = np.stack([b, g, r], axis=-1).copy()
    # Thêm họa tiết chéo mảnh tự nhiên để kiểm tra chất lượng Telea inpaint
    cv2.line(frame, (80, 940), (640, 1020), (65, 125, 155), 2)
    cv2.rectangle(frame, (120, 400), (600, 750), (95, 130, 110), 2)
    return frame


def _draw_synthetic_cjk_subtitles(
    frame: np.ndarray,
    y_base: int = 995,
    num_chars: int = 9,
    yellow: bool = False,
) -> np.ndarray:
    """
    Vẽ chuỗi ký tự đa nét mô phỏng phụ đề chữ Hán có viền đen đậm quanh nét chữ sáng,
    trả về binary mask chính xác vị trí các nét chữ gốc đã vẽ.
    """
    h, w = frame.shape[:2]
    char_mask = np.zeros((h, w), dtype=np.uint8)
    fill_color = (90, 235, 250) if yellow else (250, 250, 250)
    total_span = num_chars * 40
    start_x = (w - total_span) // 2

    for idx in range(num_chars):
        cx = start_x + idx * 40
        cy = y_base
        # Mỗi ký tự giả lập gồm khung ngang, nét sổ, nét gập và 2 nét chéo giống chữ Hán
        segments = [
            ((cx + 4, cy + 4), (cx + 28, cy + 4)),
            ((cx + 16, cy + 2), (cx + 16, cy + 30)),
            ((cx + 6, cy + 12), (cx + 26, cy + 12)),
            ((cx + 6, cy + 12), (cx + 6, cy + 28)),
            ((cx + 26, cy + 12), (cx + 26, cy + 28)),
            ((cx + 6, cy + 28), (cx + 26, cy + 28)),
            ((cx + 8, cy + 18), (cx + 24, cy + 24)),
        ]
        # Viền đen 4px ngoài trước
        for p1, p2 in segments:
            cv2.line(frame, p1, p2, (12, 12, 12), 4, cv2.LINE_AA)
            cv2.line(char_mask, p1, p2, 255, 5)
        # Nét sáng 2px bên trong
        for p1, p2 in segments:
            cv2.line(frame, p1, p2, fill_color, 2, cv2.LINE_AA)
    return char_mask


class TestFullBleedAndSubtitleEraser(unittest.TestCase):
    def setUp(self):
        self.test_dir = TMP_DIR / "test_full_bleed_eraser"
        shutil.rmtree(self.test_dir, ignore_errors=True)
        self.test_dir.mkdir(parents=True, exist_ok=True)
        self._orig_full_bleed = Settings.FULL_BLEED_MODE
        self._orig_mask_mode = Settings.SUBTITLE_MASK_MODE

    def tearDown(self):
        Settings.FULL_BLEED_MODE = self._orig_full_bleed
        Settings.SUBTITLE_MASK_MODE = self._orig_mask_mode
        shutil.rmtree(self.test_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # (a) SubtitleEraser xóa sạch chữ Hán tổng hợp, giữ >90% nền ROI sạch & 100% ngoài ROI
    # ------------------------------------------------------------------
    def test_a_subtitle_eraser_removes_chars_and_preserves_surrounding_roi(self):
        y_min_norm, y_max_norm = 0.72, 0.84  # y=922..1075 trên 1280
        clean_bg = _draw_textured_frame(720, 1280, phase=1)
        dirty = clean_bg.copy()
        char_mask = _draw_synthetic_cjk_subtitles(dirty, y_base=985, num_chars=9, yellow=False)

        state = SubtitleEraser.create_state()
        erased = SubtitleEraser.erase_frame(
            dirty,
            y_min_norm=y_min_norm,
            y_max_norm=y_max_norm,
            state=state,
        )

        # 1. Tuyệt đối không chạm pixel ngoài ROI (đặc biệt vùng mặt/thân phía trên)
        y0 = int(round(1280 * y_min_norm))
        y1 = int(round(1280 * y_max_norm))
        self.assertTrue(np.array_equal(erased[:y0], dirty[:y0]), "Đã làm biến đổi pixel phía trên ROI!")
        self.assertTrue(np.array_equal(erased[y1:], dirty[y1:]), "Đã làm biến đổi pixel phía dưới ROI!")

        # 2. Bên trong ROI: > 90% pixel nền xung quanh không bị chạm tới (khác 0 px thay đổi)
        roi_diff = np.any(erased[y0:y1] != dirty[y0:y1], axis=-1)
        untouched_ratio = 1.0 - (float(np.count_nonzero(roi_diff)) / float(roi_diff.size))
        self.assertGreater(
            untouched_ratio,
            0.90,
            f"Xóa lan quá rộng trong ROI: chỉ giữ nguyên {untouched_ratio*100:.1f}% (yêu cầu > 90%)",
        )

        # 3. Các nét chữ sáng ban đầu phải được xóa sạch gần như hoàn toàn
        erased_on_chars = erased[char_mask > 0]
        dirty_on_chars = dirty[char_mask > 0]
        clean_on_chars = clean_bg[char_mask > 0]
        orig_err = float(np.mean(np.abs(dirty_on_chars.astype(np.float32) - clean_on_chars.astype(np.float32))))
        new_err = float(np.mean(np.abs(erased_on_chars.astype(np.float32) - clean_on_chars.astype(np.float32))))
        self.assertLess(
            new_err,
            orig_err * 0.45,
            f"Chưa xóa sạch nét chữ (sai số trước={orig_err:.1f}, sau={new_err:.1f})",
        )

        # 4. Kiểm tra chữ vàng/hổ phách cũng được xóa sạch
        dirty_yellow = clean_bg.copy()
        yellow_mask = _draw_synthetic_cjk_subtitles(dirty_yellow, y_base=985, num_chars=8, yellow=True)
        erased_yellow = SubtitleEraser.erase_frame(dirty_yellow, y_min_norm=y_min_norm, y_max_norm=y_max_norm)
        err_y_before = float(np.mean(np.abs(dirty_yellow[yellow_mask > 0].astype(np.float32) - clean_bg[yellow_mask > 0].astype(np.float32))))
        err_y_after = float(np.mean(np.abs(erased_yellow[yellow_mask > 0].astype(np.float32) - clean_bg[yellow_mask > 0].astype(np.float32))))
        self.assertLess(err_y_after, err_y_before * 0.45)

    def test_b_subtitle_eraser_no_sub_keeps_100_percent_original_pixels(self):
        clean_frame = _draw_textured_frame(720, 1280, phase=3)
        # Đặt một vùng áo trắng phẳng rộng bên trong ROI để xác nhận không nhận nhầm áo trắng thành sub
        cv2.rectangle(clean_frame, (180, 950), (340, 1055), (235, 235, 235), -1)

        state = SubtitleEraser.create_state()
        out = SubtitleEraser.erase_frame(
            clean_frame,
            y_min_norm=0.72,
            y_max_norm=0.84,
            state=state,
        )
        self.assertTrue(
            np.array_equal(out, clean_frame),
            "Khung hình không có phụ đề phải giữ nguyên 100% pixel gốc!",
        )
        # Cũng kiểm tra an toàn khi y_min_norm=None
        out_none = SubtitleEraser.erase_frame(clean_frame, y_min_norm=None, y_max_norm=None)
        self.assertTrue(np.array_equal(out_none, clean_frame))

    def test_b2_subtitle_eraser_removes_white_sub_on_bright_background(self):
        """Chữ Hán trắng có viền đen nằm trên nền trắng/kem sáng BGR=(235, 240, 245) phải bị xóa sạch."""
        y_min_norm, y_max_norm = 0.72, 0.84
        bright_bg = np.full((1280, 720, 3), (235, 240, 245), dtype=np.uint8)
        dirty = bright_bg.copy()
        char_mask = _draw_synthetic_cjk_subtitles(dirty, y_base=985, num_chars=9, yellow=False)

        state = SubtitleEraser.create_state()
        erased = SubtitleEraser.erase_frame(
            dirty,
            y_min_norm=y_min_norm,
            y_max_norm=y_max_norm,
            state=state,
        )

        y0 = int(round(1280 * y_min_norm))
        y1 = int(round(1280 * y_max_norm))
        # 1. Không chạm pixel ngoài ROI (vùng mặt/cổ phía trên)
        self.assertTrue(np.array_equal(erased[:y0], dirty[:y0]))
        self.assertTrue(np.array_equal(erased[y1:], dirty[y1:]))

        # 2. Giữ nguyên > 85% diện tích nền sáng xung quanh trong ROI
        roi_diff = np.any(erased[y0:y1] != dirty[y0:y1], axis=-1)
        untouched_ratio = 1.0 - (float(np.count_nonzero(roi_diff)) / float(roi_diff.size))
        self.assertGreater(
            untouched_ratio,
            0.85,
            f"Xóa lan quá rộng trên nền sáng: chỉ giữ nguyên {untouched_ratio*100:.1f}% (yêu cầu > 85%)",
        )

        # 3. Độ chênh lệch màu trong vùng chữ phải giảm mạnh về sát màu nền sáng (235, 240, 245)
        orig_err = float(np.mean(np.abs(dirty[char_mask > 0].astype(np.float32) - bright_bg[char_mask > 0].astype(np.float32))))
        new_err = float(np.mean(np.abs(erased[char_mask > 0].astype(np.float32) - bright_bg[char_mask > 0].astype(np.float32))))
        self.assertLess(
            new_err,
            orig_err * 0.25,
            f"Chưa xóa sạch chữ trắng viền đen trên nền sáng (err trước={orig_err:.1f}, sau={new_err:.1f})",
        )
        self.assertLess(new_err, 20.0, f"Màu sau inpaint chưa tiệm cận nền sáng (new_err={new_err:.1f})")

        # 4. Nền sáng có đường kẻ áo dài / cúc áo tối (không có phụ đề) vẫn giữ nguyên 100%
        clean_bright_clothes = bright_bg.copy()
        cv2.line(clean_bright_clothes, (100, 960), (620, 960), (45, 45, 45), 2)  # đường kẻ áo ngang dài
        cv2.circle(clean_bright_clothes, (360, 1020), 6, (30, 30, 30), -1)      # cúc áo tròn đặc
        out_clothes = SubtitleEraser.erase_frame(clean_bright_clothes, y_min_norm=y_min_norm, y_max_norm=y_max_norm)
        self.assertTrue(
            np.array_equal(out_clothes, clean_bright_clothes),
            "Đường kẻ áo dài hoặc cúc áo tối trên nền sáng không được bị nhận nhầm thành phụ đề!",
        )

    # ------------------------------------------------------------------
    # (b) Benchmark CPU throughput: video 15 phút (27,000 frames) < 5 phút (>= 90 FPS)
    # ------------------------------------------------------------------
    def test_c_subtitle_eraser_cpu_fps_benchmark(self):
        y_min_norm, y_max_norm = 0.72, 0.84
        # Chuẩn bị bộ frame 720x1280 đại diện (nền tối + nền sáng có chữ + không chữ)
        frames = []
        for k in range(12):
            if k % 3 == 0:
                base = np.full((1280, 720, 3), (235, 240, 245), dtype=np.uint8)
            else:
                base = _draw_textured_frame(720, 1280, phase=k)
            if k % 2 == 0:
                _draw_synthetic_cjk_subtitles(base, y_base=985, num_chars=9)
            frames.append(base)

        state = SubtitleEraser.create_state()
        # Warm-up 12 frame
        for f in frames:
            SubtitleEraser.erase_frame(f, y_min_norm, y_max_norm, state=state, copy_on_modify=False)

        total_iters = 600
        state = SubtitleEraser.create_state()
        t0 = time.perf_counter()
        for idx in range(total_iters):
            f = frames[idx % len(frames)].copy()
            SubtitleEraser.erase_frame(f, y_min_norm, y_max_norm, state=state, copy_on_modify=False)
        elapsed = max(1e-6, time.perf_counter() - t0)
        fps = total_iters / elapsed
        est_15min_sec = 27000.0 / fps
        print(
            f"[Benchmark SubtitleEraser 720x1280 CPU] {total_iters} frames trong {elapsed:.2f}s "
            f"=> {fps:.1f} FPS (ước tính 15 phút / 27k frames = {est_15min_sec:.1f}s)"
        )
        self.assertGreaterEqual(
            fps,
            90.0,
            f"Tốc độ SubtitleEraser CPU quá chậm ({fps:.1f} FPS < 90 FPS, video 15p sẽ quá 5 phút!)",
        )

    # ------------------------------------------------------------------
    # (c) Render end-to-end FULL_BLEED_MODE=True vs fallback False + QA Gate Logo & ASS
    # ------------------------------------------------------------------
    @patch("src.video.voice_driven_editor.TTSEngine.get_audio_duration")
    @patch("src.video.voice_driven_editor.TTSEngine.synthesize_with_timestamps")
    def test_d_full_bleed_output_and_legacy_fallback(self, mock_tts, mock_get_dur):
        # 1. Tạo nguồn video 720x1280 màu xanh ngọc rõ ở vùng ngoài 80% + chữ Hán giả lập ở dải dưới
        src_vid = str(self.test_dir / "src_720x1280_sub.mp4")
        writer = cv2.VideoWriter(src_vid, cv2.VideoWriter_fourcc(*"mp4v"), 30, (720, 1280))
        sub_y = 995
        try:
            for i in range(450):  # 15 giây
                img = np.zeros((1280, 720, 3), dtype=np.uint8)
                # Nền màu chuyển động sáng rõ ở cả mép ngoài lẫn trung tâm để phân biệt tràn viền vs khung 80%
                img[:, :] = (40 + (i % 40), 115 + (i % 30), 150)
                cv2.rectangle(img, (15, 250 + (i % 100)), (705, 420 + (i % 100)), (80, 190, 210), -1)
                # Chữ phụ đề đổi theo từng 0.5s tại y~78%
                txt_seed = (i // 15) % 3
                _draw_synthetic_cjk_subtitles(img, y_base=sub_y - txt_seed * 6, num_chars=8)
                writer.write(img)
        finally:
            writer.release()

        def _fake_tts(text, out_mp3, max_retries=8):
            subprocess.run([
                "ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=520:duration=4.2",
                "-c:a", "libmp3lame", "-ar", "24000", "-ac", "1", out_mp3
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            sents = TTSEngine.split_into_sentences(text)
            timings = []
            t0 = 0.0
            for idx, s in enumerate(sents):
                s_dur = 4.2 / max(1, len(sents))
                timings.append({
                    "index": idx,
                    "text": TTSEngine.normalize_narration_text(s),
                    "start_sec": round(t0, 3),
                    "end_sec": round(t0 + s_dur, 3),
                    "duration": round(s_dur, 3),
                })
                t0 += s_dur
            return 4.2, timings

        mock_tts.side_effect = _fake_tts
        mock_get_dur.return_value = 4.2

        blocks = [{
            "script": "Kênh Cool Mèo Phim đưa bạn vào bí mật gia tộc! Cô gái lập tức phát hiện sự thật.",
            "source_clip_ranges": [{"start": 0.5, "end": 14.0}],
            "chapter_pool_ranges": [{"start": 0.5, "end": 14.0}],
        }]
        det_sub = {"has_sub": True, "y_min_norm": 0.72, "y_max_norm": 0.84, "y_center_norm": 0.78}
        logo_path = str(ASSETS_DIR / "logo.png")

        # --- Case 1: FULL_BLEED_MODE=True + per_char_inpaint ---
        Settings.FULL_BLEED_MODE = True
        Settings.SUBTITLE_MASK_MODE = "per_char_inpaint"
        fb_tmp = self.test_dir / "fb_tmp"
        fb_out = str(self.test_dir / "fb_render.mp4")
        ok_fb = VoiceDrivenEditor.render_voice_driven_video(
            source_video=src_vid,
            narration_blocks=blocks,
            output_video_path=fb_out,
            tmp_dir=str(fb_tmp),
            include_outro=False,
            sub_detection=det_sub,
        )
        self.assertTrue(ok_fb and os.path.exists(fb_out))

        fb_probe = VoiceDrivenEditor.probe_video(fb_out)
        self.assertEqual((fb_probe["width"], fb_probe["height"]), (720, 1280))

        # Kiểm tra khung hình xuất ra KHÔNG có viền trắng của khung 80% tại x=76, y=200..600
        cap = cv2.VideoCapture(fb_out)
        cap.set(cv2.CAP_PROP_POS_FRAMES, 35)
        ret, fb_frame = cap.read()
        cap.release()
        self.assertTrue(ret)
        # Ở chế độ 80%, đường viền trong trắng (x=76, y=132..1148) tạo sọc trắng rực cố định > 170 so với nền tối
        # Ở full-bleed, vùng rìa trái x=20..65 phải hiển thị trực tiếp cảnh sắc nét không bị boxblur làm xám đều
        left_edge_std = float(np.std(fb_frame[250:550, 10:65]))
        self.assertGreater(left_edge_std, 10.0, f"Rìa trái có dấu hiệu nền mờ 80% thay vì tràn viền: std={left_edge_std:.2f}")

        # Kiểm tra Logo QA Gate ở (24, 28) PASS và ASS không có box đen
        logo_ok_fb, logo_metrics_fb = QualityValidator.check_logo_persistence(fb_out, logo_path, str(self.test_dir))
        self.assertTrue(logo_ok_fb, f"QA Logo Full-Bleed thất bại: {logo_metrics_fb}")
        self.assertEqual(logo_metrics_fb["expected_logo_placement"], {"x": 24, "y": 28, "size": 110})

        ass_fb = fb_tmp / "subtitles_profile.ass"
        ass_ok_fb, ass_m_fb = QualityValidator.check_ass_subtitles_quality(str(ass_fb))
        self.assertTrue(ass_ok_fb, f"QA ASS Full-Bleed thất bại: {ass_m_fb}")
        self.assertIn("3.2,2.0", ass_fb.read_text(encoding="utf-8"))

        # --- Case 2: Fallback FULL_BLEED_MODE=False + band_blur ---
        Settings.FULL_BLEED_MODE = False
        Settings.SUBTITLE_MASK_MODE = "band_blur"
        leg_tmp = self.test_dir / "leg_tmp"
        leg_out = str(self.test_dir / "leg_render.mp4")
        ok_leg = VoiceDrivenEditor.render_voice_driven_video(
            source_video=src_vid,
            narration_blocks=blocks,
            output_video_path=leg_out,
            tmp_dir=str(leg_tmp),
            include_outro=False,
            sub_detection=det_sub,
        )
        self.assertTrue(ok_leg and os.path.exists(leg_out))
        logo_ok_leg, logo_metrics_leg = QualityValidator.check_logo_persistence(leg_out, logo_path, str(self.test_dir))
        self.assertTrue(logo_ok_leg, f"QA Logo Legacy 80% thất bại: {logo_metrics_leg}")
        self.assertEqual(logo_metrics_leg["expected_logo_placement"], {"x": 32, "y": 32, "size": 120})


if __name__ == "__main__":
    unittest.main(verbosity=2)
