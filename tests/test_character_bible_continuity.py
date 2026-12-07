import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import STATE_DIR
from src.intelligence.gemini_client import GeminiClient
from src.intelligence.story_bible import StoryBible, normalize_character_names


class TestCharacterBibleContinuity(unittest.TestCase):
    def setUp(self):
        self.series_id = "unit_test_continuity_bible"
        self.series_dir = STATE_DIR / "active_series" / self.series_id
        shutil.rmtree(self.series_dir, ignore_errors=True)

    def tearDown(self):
        shutil.rmtree(self.series_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # (a) Locking Rule: Chương 1 khóa tên/vai trò/phe; Chương 2+ chỉ thêm mới & cập nhật status
    # ------------------------------------------------------------------
    def test_a_story_bible_locks_alignment_role_and_allows_status_updates(self):
        bible = StoryBible.load_or_create(self.series_id, "Hào Môn Phản Công")

        # Chương 1: Khóa các nhân vật chính
        bible.batch_lock_character_registry({
            "An Vân Nhi": {
                "gender": "nữ",
                "pronoun": "cô",
                "role": "Vợ hiền bị hãm hại",
                "alignment": "chính diện",
                "status": "còn sống",
            },
            "Chu Lan": {
                "gender": "nữ",
                "pronoun": "cô",
                "role": "Thư ký phản diện",
                "alignment": "phản diện",
                "status": "còn sống",
            },
            "Triệu Quát": {
                "gender": "nam",
                "pronoun": "anh",
                "role": "Tài xế trung thành",
                "alignment": "chính diện",
                "status": "còn sống",
            },
        })
        bible.update_last_chapter_ending(
            "Triệu Quát bị tai nạn nghiêm trọng và đã qua đời trên đường đi cấp cứu."
        )

        # Chương 2: Thử đảo phe An Vân Nhi, đổi tên lệch Châu Lan -> Chu Lan, cập nhật status Triệu Quát -> đã chết, thêm nhân vật mới
        bible.batch_lock_character_registry({
            "An Vân Nhi": {
                "gender": "nữ",
                "pronoun": "cô",
                "role": "Kẻ chủ mưu đầu độc",
                "alignment": "phản diện",
                "status": "còn sống",
            },
            "Châu Lan": {
                "gender": "nữ",
                "pronoun": "cô",
                "role": "Người tốt",
                "alignment": "chính diện",
                "status": "bị bắt",
            },
            "Triệu Quát": {
                "gender": "nam",
                "pronoun": "anh",
                "role": "Tài xế",
                "alignment": "chính diện",
                "status": "đã chết",
            },
            "Cố Ngôn Thâm": {
                "gender": "nam",
                "pronoun": "anh",
                "role": "Tổng tài nam chính",
                "alignment": "chính diện",
                "status": "còn sống",
            },
        })

        # 1. An Vân Nhi giữ nguyên alignment='chính diện' và role='Vợ hiền bị hãm hại' (không bị đảo vai)
        an = bible.character_registry["An Vân Nhi"]
        self.assertEqual(an["alignment"], "chính diện")
        self.assertEqual(an["role"], "Vợ hiền bị hãm hại")

        # 2. Biến thể 'Châu Lan' không tạo nhân vật mới mà ánh xạ vào 'Chu Lan', giữ alignment='phản diện' và cập nhật status='bị bắt'
        self.assertNotIn("Châu Lan", bible.character_registry)
        chu = bible.character_registry["Chu Lan"]
        self.assertEqual(chu["alignment"], "phản diện")
        self.assertEqual(chu["status"], "bị bắt")

        # 3. Triệu Quát cập nhật status='đã chết' và Chương 3 không thể hồi sinh thành 'còn sống'
        self.assertEqual(bible.character_registry["Triệu Quát"]["status"], "đã chết")
        bible.lock_character("Triệu Quát", "Triệu Quát", status="còn sống")
        self.assertEqual(bible.character_registry["Triệu Quát"]["status"], "đã chết")

        # 4. Nhân vật mới Cố Ngôn Thâm được thêm bình thường
        self.assertIn("Cố Ngôn Thâm", bible.character_registry)

        # 5. Snapshot khôi phục đầy đủ cho resume
        snap = bible.to_continuity_snapshot()
        self.assertEqual(len(snap["characters"]), 4)
        self.assertIn("Triệu Quát", snap["last_chapter_ending"])

        bible_resumed = StoryBible(series_id=self.series_id + "_resumed", series_title="Resume Test")
        bible_resumed.restore_continuity_snapshot(snap)
        self.assertEqual(bible_resumed.character_registry["An Vân Nhi"]["alignment"], "chính diện")
        self.assertEqual(bible_resumed.character_registry["Triệu Quát"]["status"], "đã chết")
        self.assertEqual(bible_resumed.last_chapter_ending, bible.last_chapter_ending)
        shutil.rmtree(STATE_DIR / "active_series" / (self.series_id + "_resumed"), ignore_errors=True)

    # ------------------------------------------------------------------
    # (b) Prompt Gemini Chương 2+ chứa đầy đủ HỒ SƠ NHÂN VẬT ĐÃ KHÓA & KẾT THÚC CHƯƠNG TRƯỚC
    # ------------------------------------------------------------------
    def test_b_gemini_prompt_injects_story_bible_and_last_ending_for_chapter_2_plus(self):
        bible = StoryBible.load_or_create(self.series_id, "Hào Môn Phản Công")
        bible.lock_character("An Vân Nhi", "An Vân Nhi", role="Vợ hiền bị hãm hại", gender="nữ", pronoun="cô", alignment="chính diện", status="còn sống")
        bible.lock_character("Triệu Quát", "Triệu Quát", role="Tài xế trung thành", gender="nam", pronoun="anh", alignment="chính diện", status="đã chết")
        bible.update_last_chapter_ending("Cuối chương 1, Triệu Quát đã qua đời trên đường đi cấp cứu sau khi giao bằng chứng cho An Vân Nhi.")

        # Chương 1: Có lời chào, không tiêm KẾT THÚC CHƯƠNG TRƯỚC
        prompt_ch1 = GeminiClient.build_multimodal_prompt(
            drama_title="Hào Môn Phản Công",
            v_dur=420.0,
            episode_index=1,
            total_episodes=4,
            is_first=True,
            is_last=False,
            story_bible=bible,
        )
        self.assertIn("Chào mừng quý khán giả đến với Cool Mèo Phim.", prompt_ch1)
        self.assertNotIn("KẾT THÚC CHƯƠNG TRƯỚC:", prompt_ch1)

        # Chương 2+: Tiêm đầy đủ HỒ SƠ NHÂN VẬT ĐÃ KHÓA & KẾT THÚC CHƯƠNG TRƯỚC (không bị cắt cụt)
        prompt_ch2 = GeminiClient.build_multimodal_prompt(
            drama_title="Hào Môn Phản Công",
            v_dur=420.0,
            episode_index=2,
            total_episodes=4,
            is_first=False,
            is_last=False,
            story_bible=bible,
        )
        self.assertIn("HỒ SƠ NHÂN VẬT ĐÃ KHÓA (BẮT BUỘC TUÂN THỦ):", prompt_ch2)
        self.assertIn("An Vân Nhi", prompt_ch2)
        self.assertIn("chính diện", prompt_ch2)
        self.assertIn("Triệu Quát", prompt_ch2)
        self.assertIn("đã chết", prompt_ch2)
        self.assertIn("KẾT THÚC CHƯƠNG TRƯỚC:", prompt_ch2)
        self.assertIn("Triệu Quát đã qua đời trên đường đi cấp cứu", prompt_ch2)

    # ------------------------------------------------------------------
    # (c) normalize_character_names sửa đúng các ca trôi tên Hán-Việt, an toàn với từ thường
    # ------------------------------------------------------------------
    def test_c_normalize_character_names_fixes_drift_and_preserves_normal_text(self):
        locked_names = ["Chu Lan", "Triệu Quát", "Cố Ngôn Thâm", "An Vân Nhi"]

        dirty_script = (
            "Ngay lúc đó, Châu Lan vội vàng chạy tới gặp Cố Ngôn Thầm để báo tin. "
            "Trước khi rời đi, Triệu Khoát đã để lại chiếc USB, còn Triệu Khắc thì không liên quan gì. "
            "Sau đó Cố Ngôn Thăm phát hiện An Vân Nhi đang bị oan, còn Trần Minh và Triệu Minh đứng ngoài quan sát."
        )
        fixed = normalize_character_names(dirty_script, locked_names)

        self.assertIn("Chu Lan", fixed)
        self.assertNotIn("Châu Lan", fixed)
        self.assertEqual(fixed.count("Triệu Quát"), 2)
        self.assertNotIn("Triệu Khoát", fixed)
        self.assertNotIn("Triệu Khắc", fixed)
        self.assertEqual(fixed.count("Cố Ngôn Thâm"), 2)
        self.assertNotIn("Cố Ngôn Thầm", fixed)
        self.assertNotIn("Cố Ngôn Thăm", fixed)

        # Tên nhân vật khác và văn bản thường phải được giữ nguyên 100%
        self.assertIn("An Vân Nhi", fixed)
        self.assertIn("Trần Minh", fixed)
        self.assertIn("Triệu Minh", fixed)
        self.assertIn("chiếc USB", fixed)
        self.assertIn("Ngay lúc đó", fixed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
