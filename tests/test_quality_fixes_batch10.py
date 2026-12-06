import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
from PIL import Image, ImageDraw

from config.settings import Settings, TMP_DIR, ASSETS_DIR
from src.intelligence.seo_generator import SEOGenerator
from src.intelligence.review_writer import ReviewWriter
from src.qa.validator import QualityValidator
from src.video.thumbnail_maker import ThumbnailMaker
from src.video.copyright_shield import CopyrightShield
from src.video.subtitle_builder import SubtitleBuilder
from src.video.voice_driven_editor import VoiceDrivenEditor, VERTICAL_PROFILE, HORIZONTAL_PROFILE
from src.audio.tts_engine import TTSEngine


class TestQualityFixesBatch10(unittest.TestCase):
    """
    Bộ unit test kiểm chứng toàn diện 5 nhóm vá lỗi sau kiểm toán lz_168026:
    (a) Chữ thumbnail không bị cắt cụt giữa cụm (BÍ MẬT HÀO) & QA Gate chặn lỗi cắt cụt.
    (b) ThumbnailMaker ưu tiên khung hình từ video raw sạch không dính logo/khung 80%.
    (c) Tọa độ dải kính mờ che kín vùng phụ đề Trung 70%-86% trong khung 80% (576x1024) + sub Việt +20-25% căn giữa.
    (d) slice_visual_to_audio không lặp timestamp nguồn (No-Loop), co bước nhảy >= 2.5s, chống tĩnh mặt 18s.
    (e) TTS phiên âm 'Cool Mèo Phim' -> 'Cun Mèo Phim' giữ nguyên chữ '.ass', khử lặp mối nối chương, đệm im lặng cuối & logic kịch bản.
    """

    def setUp(self):
        self.test_dir = TMP_DIR / "test_batch10_fixes"
        shutil.rmtree(self.test_dir, ignore_errors=True)
        self.test_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # (a) Thumbnail phrase completeness + no hard word truncation + QA Gate
    # ------------------------------------------------------------------
    @patch("src.intelligence.gemini_client.GeminiClient.get_client_and_model")
    def test_a_no_mid_phrase_truncation_and_gemini_retry(self, mock_client):
        mock_ai = MagicMock()
        mock_client.return_value = (mock_ai, "gemini-model")

        # Lần 1: Gemini trả về chuỗi bị cắt cụt giữa cụm ('BÍ MẬT HÀO') -> bị từ chối và retry
        resp_trunc = MagicMock()
        resp_trunc.text = (
            '{"line1_red_brush": "BÍ MẬT HÀO", '
            '"line2_big_yellow": "CÔ VỢ CỦA", '
            '"line3_yellow_block": "SỰ THẬT BỊ PHÁT HIỆN NHƯNG"}'
        )

        # Lần 2: Gemini trả về cụm hoàn chỉnh trọn nghĩa (kể cả hơi dài cũng KHÔNG bị chặt bỏ từ cuối)
        resp_good = MagicMock()
        resp_good.text = (
            '{"line1_red_brush": "BÍ MẬT HÀO MÔN", '
            '"line2_big_yellow": "TỔNG TÀI BẠI LỘ THÂN PHẬN", '
            '"line3_yellow_block": "MƯỜI TÁM NĂM CHỜ ĐỢI VỠ ÒA!"}'
        )
        mock_ai.models.generate_content.side_effect = [resp_trunc, resp_good]

        layers = SEOGenerator.generate_thumbnail_layers(
            movie_title="Người Tình Đợi Chờ Mười Tám Năm",
            rolling_summary="Tổng tài hào môn phát hiện sự thật sau mười tám năm xa cách.",
            genre=SEOGenerator.GENRE_MODERN
        )
        self.assertEqual(mock_ai.models.generate_content.call_count, 2)
        self.assertEqual(layers["line1_red_brush"], "BÍ MẬT HÀO MÔN")
        self.assertEqual(layers["line2_big_yellow"], "TỔNG TÀI BẠI LỘ THÂN PHẬN")
        self.assertEqual(layers["line3_yellow_block"], "MƯỜI TÁM NĂM CHỜ ĐỢI VỠ ÒA!")

    def test_a_qa_gate_catches_truncated_thumbnail_phrases(self):
        thumb_path = str(self.test_dir / "thumb.jpg")
        Image.new("RGB", (720, 1280), color=(90, 110, 140)).save(thumb_path, "JPEG", quality=95)

        bad_cases = [
            {"line1_red_brush": "BÍ MẬT HÀO", "line2_big_yellow": "VẢ MẶT HÀO MÔN", "line3_yellow_block": "MẸ KẾ HOẢNG LOẠN!"},
            {"line1_red_brush": "TIỂU THƯ THẬT", "line2_big_yellow": "CÔ VỢ CỦA", "line3_yellow_block": "SỰ THẬT PHƠI BÀY!"},
            {"line1_red_brush": "TIỂU THƯ THẬT", "line2_big_yellow": "HÀO", "line3_yellow_block": "MẸ KẾ HOẢNG LOẠN!"},
            {"line1_red_brush": "TIỂU THƯ THẬT", "line2_big_yellow": "VẢ MẶT HÀO MÔN", "line3_yellow_block": "KỊCH TÍNH NGHẸT"},
        ]
        for bad_layers in bad_cases:
            seo_bad = {
                "title": "Review Trọn Bộ Phim Hiện Đại",
                "genre": SEOGenerator.GENRE_MODERN,
                "thumbnail_layers": bad_layers,
            }
            meta_p = self.test_dir / "thumbnail_metadata.json"
            if meta_p.exists():
                meta_p.unlink()
            ok, metrics = QualityValidator.check_thumbnail_consistency(thumb_path, seo_bad, str(self.test_dir))
            self.assertFalse(ok, f"QA Gate phải đánh FAIL cụm bị cắt cụt: {bad_layers}")
            self.assertIn("cắt cụt", metrics.get("error", "").lower())

        # Trường hợp hợp lệ phải PASS và ThumbnailMaker render đầy đủ không cắt chữ dù chuỗi hơi dài
        good_layers = {
            "line1_red_brush": "BÍ MẬT HÀO MÔN",
            "line2_big_yellow": "LỘ THÂN PHẬN THẬT SỰ",
            "line3_yellow_block": "CẢ GIA TỘC PHẢI TRẢ GIÁ ĐẮT!",
        }
        seo_good = {"title": "Review Trọn Bộ Phim", "genre": SEOGenerator.GENRE_MODERN, "thumbnail_layers": good_layers}
        ok_good, metrics_good = QualityValidator.check_thumbnail_consistency(thumb_path, seo_good, str(self.test_dir))
        self.assertTrue(ok_good, f"Cụm hoàn chỉnh phải PASS QA nhưng lỗi: {metrics_good.get('error')}")

        # Render dọc với chuỗi dài để đảm bảo tự co font_size không tràn, không crash
        rendered_v = str(self.test_dir / "rendered_long_v.jpg")
        ThumbnailMaker.render_vertical_thumbnail(thumb_path, "VẢ MẶT HÀO MÔN", rendered_v, layers=good_layers)
        self.assertTrue(os.path.exists(rendered_v))
        with Image.open(rendered_v) as im_v:
            self.assertEqual(im_v.size, (720, 1280))

    # ------------------------------------------------------------------
    # (b) ThumbnailMaker prefers clean raw video (no logo/80% inset)
    # ------------------------------------------------------------------
    @patch("src.intelligence.gemini_client.GeminiClient.select_best_thumbnail_frame")
    def test_b_thumbnail_prefers_raw_video_over_final_review(self, mock_ai_pick):
        # Tạo final_review.mp4 giả màu ĐỎ, và raw_ep_001.mp4 sạch màu XANH LỤC (kèm grain để JPEG > 10KB)
        raw_ep = str(self.test_dir / "raw_ep_001.mp4")
        final_rev = str(self.test_dir / "final_review.mp4")
        subprocess.run([
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=0x109030:s=720x1280:d=10:r=30,noise=alls=20:allf=t",
            "-c:v", "libx264", "-preset", "ultrafast", raw_ep
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        subprocess.run([
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=0xB01010:s=720x1280:d=10:r=30,noise=alls=20:allf=t",
            "-c:v", "libx264", "-preset", "ultrafast", final_rev
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)

        # Kiểm tra resolve_clean_video_source tự phát hiện raw_ep_001.mp4 cùng thư mục
        resolved = ThumbnailMaker.resolve_clean_video_source(final_rev)
        self.assertEqual(Path(resolved).name, "raw_ep_001.mp4")

        # Giả lập AI chọn frame đầu tiên (tuple 3 phần tử theo contract GeminiClient)
        def _pick(paths):
            return (0, paths[0], 0.5)
        mock_ai_pick.side_effect = _pick

        out_v = str(self.test_dir / "thumb_v.jpg")
        out_h = str(self.test_dir / "thumb_h.jpg")
        ThumbnailMaker.generate_thumbnails(
            video_path=final_rev,
            catchy_title="BÍ MẬT HÀO MÔN",
            output_vertical_path=out_v,
            output_horizontal_path=out_h,
            tmp_dir=str(self.test_dir),
            raw_video_path=raw_ep,
        )
        self.assertTrue(os.path.exists(out_v))
        self.assertTrue(os.path.exists(out_h))
        # Vùng giữa-trên của thumbnail phải mang màu XANH LỤC của raw_ep_001 (không bị khung 80% đen/đỏ của final_review)
        with Image.open(out_v) as im:
            r, g, b = im.getpixel((360, 420))
            self.assertGreater(g, r + 30, f"Thumbnail vẫn lấy frame từ video bẩn thay vì raw_ep_001! RGB=({r},{g},{b})")

    # ------------------------------------------------------------------
    # (c) Frosted glass coordinates in 80% inset (576x1024) + ASS font +20-25%
    # ------------------------------------------------------------------
    def test_c_frosted_glass_coordinates_and_ass_font_upgrade(self):
        # Khung lồng 80% trên 720x1280 -> 576x1024 tại (inner_x=72, inner_y=128)
        inset_h = 1024
        inner_y = 128

        # Kiểm tra tọa độ Settings nằm gọn trong dải 70%-86% của 576x1024 (từ 716.8..880.6 -> canvas 844.8..1008.6)
        self.assertEqual(Settings.FROSTED_GLASS_W, 576)
        self.assertEqual(Settings.FROSTED_GLASS_X, 72)
        rel_top_pct = (Settings.FROSTED_GLASS_Y - inner_y) / float(inset_h)
        rel_bot_pct = ((Settings.FROSTED_GLASS_Y + Settings.FROSTED_GLASS_H) - inner_y) / float(inset_h)
        self.assertLessEqual(rel_top_pct, 0.70, f"Dải kính mờ bắt đầu quá muộn ({rel_top_pct*100:.1f}% > 70%)")
        self.assertGreaterEqual(rel_bot_pct, 0.86, f"Dải kính mờ kết thúc quá sớm ({rel_bot_pct*100:.1f}% < 86%)")

        # Trọng tâm dải mờ nằm giữa [FROSTED_GLASS_Y .. FROSTED_GLASS_Y + FROSTED_GLASS_H]
        expected_center = Settings.FROSTED_GLASS_Y + Settings.FROSTED_GLASS_H // 2
        self.assertEqual(Settings.FROSTED_GLASS_CENTER_Y, expected_center)

        # Cỡ chữ tăng 20-25% so với mức cũ 26pt (26 * 1.20 = 31.2, 26 * 1.25 = 32.5 -> 32pt)
        self.assertGreaterEqual(Settings.SUBTITLE_FONT_SIZE_VERTICAL, 31)
        self.assertLessEqual(Settings.SUBTITLE_FONT_SIZE_VERTICAL, 33)
        self.assertGreaterEqual(Settings.SUBTITLE_FONT_SIZE_HORIZONTAL, 33)

        # Kiểm tra filtergraph của nhánh fallback 80% inset + band_blur vẽ kính mờ mỏng trực tiếp lên khung lồng 576x1024
        body_f_legacy = CopyrightShield.get_body_render_filter(
            720, 1280, "sub.ass", "fonts", inset_ratio=0.80, full_bleed=False, mask_mode="band_blur"
        )
        self.assertIn("[v_in_fg]scale=576:1024", body_f_legacy)
        self.assertIn("crop=576:", body_f_legacy)
        self.assertIn("boxblur=", body_f_legacy)
        self.assertIn("color=black@0.40:t=fill", body_f_legacy)

        # Kiểm tra chế độ mặc định mới Full-Bleed + per_char_inpaint: không 80% inset, không mảng mờ ngang
        body_f_fb = CopyrightShield.get_body_render_filter(720, 1280, "sub.ass", "fonts")
        self.assertNotIn("scale=576:1024", body_f_fb)
        self.assertNotIn("color=black@0.40:t=fill", body_f_fb)
        self.assertIn(f"overlay={Settings.FULL_BLEED_LOGO_X}:{Settings.FULL_BLEED_LOGO_Y}", body_f_fb)

        # Kiểm tra file ASS ở cả hai chế độ Full-Bleed và Legacy 80% inset
        sample_seg = [{
            "index": 0,
            "start_sec": 0.0,
            "end_sec": 4.0,
            "duration": 4.0,
            "actual_tts_duration": 4.0,
            "script": "Kênh Cool Mèo Phim xin chào quý khán giả."
        }]
        ass_fb = str(self.test_dir / "check_fb.ass")
        SubtitleBuilder.generate_ass_subtitles(sample_seg, ass_fb, full_bleed=True)
        content_fb = Path(ass_fb).read_text(encoding="utf-8")
        self.assertIn(f"Arial,{Settings.SUBTITLE_FONT_SIZE_VERTICAL},", content_fb)
        self.assertIn(f"\\pos(360,{Settings.FULL_BLEED_SUB_CENTER_Y})\\an5", content_fb)

        ass_legacy = str(self.test_dir / "check_legacy.ass")
        SubtitleBuilder.generate_ass_subtitles(sample_seg, ass_legacy, full_bleed=False)
        content_legacy = Path(ass_legacy).read_text(encoding="utf-8")
        self.assertIn(f"\\pos(360,{Settings.FROSTED_GLASS_CENTER_Y})\\an5", content_legacy)

    # ------------------------------------------------------------------
    # (d) No-Loop visual slicing, proportional jump >= 2.5s & scene variety
    # ------------------------------------------------------------------
    def test_d_slice_visual_to_audio_no_loop_and_pool_expansion(self):
        # Trường hợp 1: Quỹ dải hẹp (22s) cho 10s thoại (trước đây chạm cuối rồi quay vòng lại t=100.0 gây lặp!)
        cuts = VoiceDrivenEditor.slice_visual_to_audio(
            t_audio=10.0,
            source_clip_ranges=[{"start": 100.0, "end": 122.0}]
        )
        self.assertGreaterEqual(len(cuts), 4)
        total_d = round(sum(c["duration"] for c in cuts), 2)
        self.assertAlmostEqual(total_d, 10.0, delta=0.25)

        # Tuyệt đối không có 2 lát nào trùng/chồng lấn timestamp nguồn (No-Loop)
        for i in range(len(cuts) - 1):
            self.assertGreater(
                cuts[i + 1]["start"],
                cuts[i]["end"],
                f"Phát hiện lặp/quay vòng timestamp nguồn tại lát {i}->{i+1}: {cuts[i]} -> {cuts[i+1]}"
            )
            self.assertGreaterEqual(
                cuts[i + 1]["start"] - cuts[i]["end"],
                2.4,
                f"Bước nhảy co tỷ lệ vẫn phải >= ~2.5s khi đủ quỹ: {cuts}"
            )

        # Trường hợp 2: Quỹ hẹp hơn nữa kèm chapter_pool_ranges -> tự kéo cảnh lân cận trong chương, đa dạng cảnh
        used = []
        pool = [
            {"start": 130.0, "end": 146.0},
            {"start": 150.0, "end": 168.0},
            {"start": 172.0, "end": 190.0},
        ]
        cuts_pooled = VoiceDrivenEditor.slice_visual_to_audio(
            t_audio=14.0,
            source_clip_ranges=[{"start": 100.0, "end": 115.0}],
            chapter_pool_ranges=pool,
            used_intervals=used
        )
        self.assertAlmostEqual(sum(c["duration"] for c in cuts_pooled), 14.0, delta=0.3)
        # Kiểm tra dùng thêm cảnh từ pool (> 130.0) và không có lát nào trùng lặp
        starts = [c["start"] for c in cuts_pooled]
        self.assertTrue(any(s >= 130.0 for s in starts), "Không kéo thêm lát lân cận từ chapter_pool_ranges khi hẹp quỹ!")
        self.assertEqual(len(starts), len(set(starts)), "Trùng lặp mốc thời gian start!")

        # Gọi tiếp block thứ 2 với cùng used_intervals -> không tái sử dụng cảnh đã tiêu thụ
        cuts_next = VoiceDrivenEditor.slice_visual_to_audio(
            t_audio=6.0,
            source_clip_ranges=[{"start": 100.0, "end": 190.0}],
            chapter_pool_ranges=pool,
            used_intervals=used
        )
        for c_n in cuts_next:
            for c_p in cuts_pooled:
                overlaps = not (c_n["end"] <= c_p["start"] or c_n["start"] >= c_p["end"])
                self.assertFalse(overlaps, f"Block sau tái sử dụng timestamp của block trước: {c_n} vs {c_p}")

    # ------------------------------------------------------------------
    # (e) TTS pronunciation vs ASS brand, seam stutter dedup, closing/logic
    # ------------------------------------------------------------------
    def test_e_tts_phonetic_cool_meo_phim_keeps_ass_intact(self):
        src = "Chào mừng quý khán giả đến với Cool Mèo Phim! Hãy đăng ký @CoolMeoPhim ngay."
        tts_out = TTSEngine.prepare_tts_text(src)
        self.assertIn("kênh Mèo Phim", tts_out)
        self.assertNotIn("Cool Mèo Phim", tts_out)
        self.assertNotIn("Cu-un", tts_out)

        # Trong khi đó hiển thị ASS và normalize_narration_text luôn giữ nguyên "Cool Mèo Phim"
        norm_disp = TTSEngine.normalize_narration_text(src)
        self.assertIn("Cool Mèo Phim", norm_disp)
        self.assertNotIn("Cu-un Mèo Phim", norm_disp)

        ass_p = str(self.test_dir / "brand.ass")
        SubtitleBuilder.generate_ass_subtitles([{
            "index": 0,
            "start_sec": 0.0,
            "end_sec": 5.0,
            "duration": 5.0,
            "actual_tts_duration": 5.0,
            "script": "Chào mừng bạn đến với Cu-un Mèo Phim, Cun Mèo Phim và Cool Mèo Phim."
        }], ass_p)
        ass_text = Path(ass_p).read_text(encoding="utf-8")
        self.assertIn("Cool Mèo Phim", ass_text)
        self.assertNotIn("Cu-un Mèo Phim", ass_text)
        self.assertNotIn("Cun Mèo Phim", ass_text)

    def test_e_seam_stutter_dedup_closing_and_visual_logic_rules(self):
        # 1. Khử lặp từ đầu chương / vấp mối nối ('Cương Tử... Cương Tử tìm thấy...')
        stuttered = "Cương Tử... Cương Tử tìm thấy chứng cứ ngoại tình của vợ."
        fixed = ReviewWriter.deduplicate_stuttered_words(stuttered)
        self.assertEqual(fixed, "Cương Tử tìm thấy chứng cứ ngoại tình của vợ.")

        # 2. Khử lặp cụm từ giao nhau giữa 2 chương liên tiếp
        prev_tail = "Đêm hôm đó mọi ánh mắt đều đổ dồn về phía Cương Tử."
        next_head = "Phía Cương Tử, Cương Tử liền tung ra toàn bộ đoạn ghi âm bí mật."
        cleaned_next = ReviewWriter.deduplicate_seam_overlap(prev_tail, next_head)
        self.assertFalse(cleaned_next.lower().startswith("phía cương tử, cương tử"))
        self.assertIn("tung ra toàn bộ đoạn ghi âm bí mật", cleaned_next)

        # 3. Đảm bảo câu chốt phần cuối có dấu kết thúc hoàn chỉnh
        blocks = [{"script": "Cuối cùng tất cả kẻ ác đều phải trả giá đắt trước pháp luật..."}]
        closed = ReviewWriter.ensure_complete_closing_sentence(blocks, is_last=True)
        self.assertTrue(closed[-1]["script"].endswith("."))
        self.assertFalse(closed[-1]["script"].endswith("..."))

        # 4. Prompt ReviewWriter phải chứa ràng buộc kiểm tra chéo nhân vật/độ tuổi với hình ảnh
        ctx = ReviewWriter.build_visual_logic_prompt_context("Tóm tắt trước đó.", is_last=True)
        self.assertIn("KIỂM TRA CHÉO NHÂN VẬT & ĐỘ TUỔI", ctx)
        self.assertIn("lúc nhỏ", ctx)
        self.assertIn("CHƯƠNG CUỐI CÙNG", ctx)

    @patch("src.video.voice_driven_editor.TTSEngine.get_audio_duration")
    @patch("src.video.voice_driven_editor.TTSEngine.synthesize_with_timestamps")
    def test_e_voice_driven_trailing_silence_pad_and_no_early_cutoff(self, mock_tts, mock_get_dur):
        # Tạo video nguồn 30s
        src_vid = str(self.test_dir / "src_30s.mp4")
        subprocess.run([
            "ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=duration=30:size=720x1280:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=500:duration=30",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", src_vid
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)

        # Tạo voice mock chuẩn 4.0s
        def _fake_tts(text, out_mp3, max_retries=8):
            subprocess.run([
                "ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=480:duration=4.0",
                "-c:a", "libmp3lame", "-ar", "24000", "-ac", "1", out_mp3
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            timings = [{
                "index": 0,
                "text": TTSEngine.normalize_narration_text(text),
                "start_sec": 0.0,
                "end_sec": 4.0,
                "duration": 4.0
            }]
            return 4.0, timings

        mock_tts.side_effect = _fake_tts
        mock_get_dur.side_effect = lambda p: TTSEngine.get_audio_duration.__wrapped__(p) if hasattr(TTSEngine.get_audio_duration, "__wrapped__") else self._probe_real_dur(p)

        out_body = str(self.test_dir / "body_out.mp4")
        render_tmp = self.test_dir / "render_tmp"
        blocks = [{
            "script": "Cả gia đình cuối cùng cũng đoàn tụ bên nhau trong niềm hạnh phúc trọn vẹn trên Cool Mèo Phim.",
            "source_clip_ranges": [{"start": 2.0, "end": 26.0}]
        }]
        ok = VoiceDrivenEditor.render_voice_driven_video(
            source_video=src_vid,
            narration_blocks=blocks,
            output_video_path=out_body,
            tmp_dir=str(render_tmp),
            include_outro=False,
        )
        self.assertTrue(ok)
        self.assertTrue(os.path.exists(out_body))

        # Tổng thời lượng thân phim phải >= 4.0s + 0.6s (do có đệm im lặng 0.7s cuối câu và không cắt sớm do setpts!)
        real_dur = self._probe_real_dur(out_body)
        self.assertGreaterEqual(real_dur, 4.55, f"Thân phim bị cắt cụt trước khi audio + đệm im lặng dứt hẳn: {real_dur:.2f}s")
        self.assertLessEqual(real_dur, 5.2)

        # Kiểm tra phụ đề ASS trong render_tmp giữ đúng Cool Mèo Phim & căn đúng tọa độ khung lồng
        ass_path = render_tmp / "subtitles_profile.ass"
        ass_text = ass_path.read_text(encoding="utf-8")
        self.assertIn("Cool Mèo Phim", ass_text)
        self.assertIn(f"Arial,{Settings.SUBTITLE_FONT_SIZE_VERTICAL},", ass_text)
        self.assertRegex(ass_text, r"\\pos\(360,\d+\)")

    @staticmethod
    def _probe_real_dur(media_path: str) -> float:
        cmd = [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", media_path
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return float(res.stdout.strip() or 0.0)


if __name__ == "__main__":
    unittest.main()
