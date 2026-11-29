import os
import re
import unicodedata
import json
import time
from typing import List, Dict, Any, Optional
from config.settings import Settings
from src.intelligence.gemini_client import GeminiClient

class ReviewWriter:
    """
    Biên tập kịch bản Review phim ngôi thứ ba chuyên nghiệp
    kết nối trực tiếp với Gemini API. Tuyệt đối KHÔNG sử dụng văn mẫu bịa đặt.
    """

    @classmethod
    def clean_text_for_vietnamese(cls, text: str) -> str:
        """
        Lọc sạch 100% ký tự chữ Hán, tên kênh lạ hoặc web cờ bạc.
        Đảm bảo văn bản thuần Việt 100%.
        """
        if not text:
            return ""
        # 0. Chuẩn hóa Unicode NFC
        text = unicodedata.normalize("NFC", text)
        # 1. Xóa sạch ký tự chữ Hán (Unicode CJK Unified Ideographs)
        text = re.sub(r"[\u4e00-\u9fff]+", "", text)
        # 2. Xóa sạch ký tự mở ngoặc đóng ngoặc thừa nếu còn lại sau khi xóa chữ Hán
        text = re.sub(r"\(\s*\)|\[\s*\]", "", text)
        # Sửa từ lóng cợt nhả hoặc lỗi chính tả
        text = re.sub(r"\bHÀM\b", "HAI", text, flags=re.IGNORECASE)
        text = re.sub(r"\bsương\s*sương\b", "bất ngờ", text, flags=re.IGNORECASE)
        # 3. Chuẩn hóa thương hiệu về Cool Mèo Phim
        blacklist = Settings.load_blacklist()
        for rogue in blacklist.get("forbidden_channel_names", []):
            text = re.sub(re.escape(rogue), Settings.CHANNEL_NAME, text, flags=re.IGNORECASE)
        for g_kw in blacklist.get("gambling_keywords", []):
            text = re.sub(g_kw, "", text, flags=re.IGNORECASE)
        # 4. Xóa khoảng trắng thừa
        text = re.sub(r"\s+", " ", text).strip()
        return text

    VISUAL_LOGIC_PROMPT_RULES = (
        "\n[RÀNG BUỘC LOGIC HÌNH ẢNH & MẠCH KỊCH BẢN BẮT BUỘC]\n"
        "1. KIỂM TRA CHÉO NHÂN VẬT & ĐỘ TUỔI VỚI HÌNH ẢNH: Đối chiếu kỹ người xuất hiện trong khung hình và ảnh/đạo cụ trên màn hình. "
        "Tuyệt đối KHÔNG miêu tả sai lệch độ tuổi, thế hệ hoặc giới tính (VD CẤM tuyệt đối câu phi logic như 'người phụ nữ trưởng thành trong ảnh chính là mình lúc nhỏ', "
        "hoặc nhầm trẻ nhỏ với người lớn, nhầm mẹ/chị với chính nhân vật khi còn nhỏ).\n"
        "2. CHỐNG LẶP MỐI NỐI CHƯƠNG: KHÔNG lặp lại từ khóa hoặc tóm tắt lại câu cuối của phần trước khi mở đầu khối thoại mới.\n"
        "3. CÂU CHỐT TRỌN VẸN Ở PHẦN CUỐI: Nếu là phần cuối (is_last=True), BẮT BUỘC viết ít nhất 1 câu kết thúc trọn vẹn số phận các nhân vật chính, "
        "kết thúc bằng dấu chấm (.), KHÔNG bỏ lửng và KHÔNG chèn lời kêu gọi Like/Đăng ký kênh (vì video Outro đã có sẵn).\n"
    )

    @classmethod
    def build_visual_logic_prompt_context(
        cls,
        base_summary: str,
        is_first: Optional[bool] = None,
        is_last: Optional[bool] = None
    ) -> str:
        """Gắn các ràng buộc kiểm tra chéo hình ảnh/độ tuổi và mạch truyện vào context truyền cho Gemini."""
        extra = cls.VISUAL_LOGIC_PROMPT_RULES
        if is_last:
            extra += "-> ĐÂY LÀ CHƯƠNG CUỐI CÙNG: Bắt buộc chốt hạ trọn vẹn cái kết thực tế của phim ở đoạn cuối cùng (không chèn CTA Like/Đăng ký kênh trùng lặp với Outro).\n"
        return ((base_summary or "").strip() + "\n" + extra).strip()

    @classmethod
    def strip_outro_duplicate_cta(cls, text: str) -> str:
        """
        Gỡ bỏ các câu kêu gọi Like / Đăng ký kênh bị trùng lặp với lời đọc sẵn trong video Outro ở cuối thân phim.
        """
        if not text:
            return ""
        cta_patterns = [
            r"(?:nếu\s+thấy\s+(?:phim\s+)?hấp\s+dẫn[,\s]*)?(?:hãy|nhớ|đừng\s+quên)?\s*(?:bấm|nhấn)\s*like\s*(?:và|,)?\s*(?:chia\s*sẻ[,\s]*)?(?:bấm\s*)?(?:đăng\s*ký|theo\s*dõi|subscribe)\s*kênh.*$",
            r"(?:hãy|đừng\s+quên)\s*(?:đăng\s*ký|theo\s*dõi)\s*kênh\s*(?:Cool\s*Mèo\s*Phim)?.*$",
            r"(?:hẹn\s+gặp\s+lại\s+ở\s+tập\s+tiếp\s+theo|đón\s+xem\s+tập\s+tiếp\s+theo).*$",
        ]
        cleaned = text.strip()
        for pat in cta_patterns:
            candidate = re.sub(pat, "", cleaned, flags=re.IGNORECASE).strip()
            if candidate != cleaned and candidate:
                cleaned = candidate
        cleaned = re.sub(r"[,;:\-–—]+$", "", cleaned).strip()
        return cleaned

    @classmethod
    def deduplicate_stuttered_words(cls, text: str) -> str:
        """
        Khử lỗi lặp vấp từ / cụm từ tại đầu câu hoặc dấu ngắt nhịp
        (VD: 'Cương Tử... Cương Tử tìm thấy...' -> 'Cương Tử tìm thấy...').
        """
        if not text:
            return ""
        # Bắt mẫu: <Cụm 1-4 từ> + (... / , / - / —) + <chính cụm đó>
        pattern = re.compile(
            r"\b([^\W\d_][\w-]*(?:\s+[^\W\d_][\w-]*){0,3})\s*(?:\.\.\.+|…+|[,;\-–—]+)\s*\1\b",
            flags=re.IGNORECASE | re.UNICODE
        )
        cleaned = text
        for _ in range(3):
            nxt = pattern.sub(r"\1", cleaned)
            if nxt == cleaned:
                break
            cleaned = nxt
        return re.sub(r"\s+", " ", cleaned).strip()

    @classmethod
    def deduplicate_seam_overlap(cls, prev_text: str, next_text: str) -> str:
        """
        Khử lặp từ hoặc vế mở đầu chương/đoạn sau trùng với đuôi chương/đoạn trước ở mối nối (seam).
        VD: prev ends with '...tìm thấy Cương Tử.' và next starts with 'Cương Tử... Cương Tử tìm thấy...'
        """
        cleaned_next = cls.deduplicate_stuttered_words(next_text)
        if not prev_text or not cleaned_next:
            return cleaned_next

        prev_sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", prev_text.strip()) if s.strip()]
        next_sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned_next.strip()) if s.strip()]
        if not prev_sentences or not next_sentences:
            return cleaned_next

        last_prev = re.sub(r"[.!?…]+$", "", prev_sentences[-1]).strip()
        first_next = next_sentences[0]
        first_next_clean = re.sub(r"[.!?…]+$", "", first_next).strip()

        # 1. Nếu nguyên câu đầu của đoạn sau trùng hệt câu cuối đoạn trước -> bỏ câu trùng
        if last_prev.lower() == first_next_clean.lower() and len(next_sentences) > 1:
            return " ".join(next_sentences[1:]).strip()

        # 2. Nếu đầu đoạn sau lặp lại đúng 2-5 từ cuối của đoạn trước kèm dấu ngắt (VD: 'Cương Tử, ...')
        prev_words = last_prev.split()
        next_words = first_next.split()
        for k in range(min(5, len(prev_words), len(next_words)), 1, -1):
            tail_k = [re.sub(r"[^\w]", "", w).lower() for w in prev_words[-k:]]
            head_k = [re.sub(r"[^\w]", "", w).lower() for w in next_words[:k]]
            if tail_k == head_k and len(next_words) > k + 2:
                trimmed_first = " ".join(next_words[k:]).lstrip(" ,.:;-–—…")
                if trimmed_first:
                    trimmed_first = trimmed_first[0].upper() + trimmed_first[1:]
                    next_sentences[0] = trimmed_first
                    return " ".join(next_sentences).strip()

        return cleaned_next

    @classmethod
    def ensure_complete_closing_sentence(cls, blocks: List[Dict[str, Any]], is_last: Optional[bool] = None) -> List[Dict[str, Any]]:
        """
        Đảm bảo kịch bản đoạn cuối luôn kết thúc bằng câu hoàn chỉnh trọn vẹn ngữ nghĩa (kết thúc bằng . ! ?),
        không bị cắt lửng trước CTA / Outro.
        """
        if not blocks or is_last is False:
            return blocks
        last_block = blocks[-1]
        script = (last_block.get("script") or "").strip()
        if not script:
            return blocks
        script = re.sub(r"(?:\.\.\.+|…+|[,;\-–—]+)$", "", script).strip()
        if script and script[-1] not in ".!?":
            script += "."
        last_block["script"] = script
        return blocks

    @classmethod
    def write_full_review_multimodal(
        cls,
        source_video: str,
        drama_title: str,
        tmp_dir: str,
        episode_index: int = 1,
        total_episodes: int = 1,
        previous_summary: str = "",
        target_duration_sec: Optional[float] = None,
        story_bible: Optional[Any] = None,
        is_first: Optional[bool] = None,
        is_last: Optional[bool] = None
    ) -> Dict[str, Any]:
        """
        Biên tập review đa phương thức:
        Gửi video nháp cho Gemini Multimodal để AI thực sự xem phim, nghe thoại, đọc phụ đề gốc.
        Hỗ trợ điều phối mạch truyện liền mạch (Seamless Story Flow) và Dynamic Duration Budget.
        """
        print(f"[ReviewWriter] Bắt đầu phân tích Multimodal Video thật cho [{drama_title}] (Phần {episode_index}/{total_episodes})...")
        
        # Nếu có Story Bible, lấy context đầy đủ (gồm bảng tên nhân vật đã khóa)
        base_summary = previous_summary
        if story_bible and hasattr(story_bible, "format_prompt_context"):
            base_summary = story_bible.format_prompt_context()

        prompt_summary = cls.build_visual_logic_prompt_context(base_summary, is_first=is_first, is_last=is_last)

        result = GeminiClient.analyze_movie_multimodal(
            source_video=source_video,
            drama_title=drama_title,
            tmp_dir=tmp_dir,
            episode_index=episode_index,
            total_episodes=total_episodes,
            previous_summary=prompt_summary,
            target_duration_sec=target_duration_sec,
            is_first=is_first,
            is_last=is_last
        )

        if not result or "narration_blocks" not in result or not result["narration_blocks"]:
            raise RuntimeError(f"LỖI: Gemini không trả về kịch bản hợp lệ cho phim {drama_title}!")

        # Chuẩn hóa sạch 100% tiếng Việt
        result["vietnamese_title"] = cls.clean_text_for_vietnamese(result.get("vietnamese_title", drama_title))
        if not result["vietnamese_title"]:
            result["vietnamese_title"] = "Siêu Phẩm Kịch Tính"

        result["thumbnail_title"] = cls.clean_text_for_vietnamese(result.get("thumbnail_title", "SỰ THẬT KINH HOÀNG"))

        if "rolling_summary" in result and result["rolling_summary"]:
            result["rolling_summary"] = cls.clean_text_for_vietnamese(result["rolling_summary"])

        prev_block_script = ""
        for block in result["narration_blocks"]:
            raw_script = block.get("script", "")
            # Áp dụng chuẩn hóa tên nhân vật từ Story Bible nếu có
            if story_bible and hasattr(story_bible, "apply_glossary_to_text"):
                raw_script = story_bible.apply_glossary_to_text(raw_script)

            cleaned = cls.clean_text_for_vietnamese(raw_script)
            cleaned = cls.deduplicate_seam_overlap(prev_block_script, cleaned)
            block["script"] = cleaned
            if not block["script"]:
                raise RuntimeError("LỖI: Khối kịch bản review của Gemini bị rỗng!")
            prev_block_script = block["script"]

        cls.ensure_complete_closing_sentence(result["narration_blocks"], is_last=is_last)

        print(f"[ReviewWriter] Đã hoàn tất biên soạn {len(result['narration_blocks'])} phân đoạn kịch bản thật từ Gemini.")
        return result
