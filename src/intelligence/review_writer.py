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

    @classmethod
    def detect_self_paired_name_errors(
        cls,
        text: str,
        known_names: Optional[List[str]] = None
    ) -> List[str]:
        """
        Phát hiện các mẫu lặp tên nhân vật phi logic trong cùng mệnh đề:
        VD: 'Lâm Long và Lâm Long...', 'Lâm Long tiết lộ với Lâm Long...', 'giữa Lâm Long và Lâm Long'.
        """
        if not text:
            return []
        found: List[str] = []
        candidates: List[str] = []
        for kn in (known_names or []):
            kn_clean = re.sub(r"\s+", " ", str(kn or "")).strip()
            if len(kn_clean.split()) >= 1 and len(kn_clean) >= 2:
                candidates.append(re.escape(kn_clean))

        # Tự phát hiện cụm tên riêng viết hoa >= 2 từ (Lâm Long, Tống Hạo, Trần Diệp...)
        auto_caps = r"[A-ZÀ-Ỹ][a-zà-ỹĐđ]+(?:\s+[A-ZÀ-Ỹ][a-zà-ỹĐđ]+){1,3}"
        name_group = "|".join(candidates + [auto_caps]) if candidates else auto_caps

        p1 = re.compile(
            rf"(?:giữa\s+)?(?P<n>{name_group})\s+(?:và|cùng(?:\s+với)?|với)\s+(?P=n)\b",
            flags=re.UNICODE,
        )
        p2 = re.compile(
            rf"\b(?P<n>{name_group})\s+(?:[^.!?]{{1,45}}?\s+)?(?:với|cho|cùng|tới)\s+(?P=n)\b",
            flags=re.UNICODE,
        )
        for m in p1.finditer(text):
            found.append(m.group(0).strip())
        for m in p2.finditer(text):
            s = m.group(0).strip()
            if s not in found:
                found.append(s)
        return found

    @classmethod
    def fix_self_paired_name_repetition(
        cls,
        text: str,
        known_names: Optional[List[str]] = None
    ) -> str:
        """
        Kiểm tra hậu kỳ và tự động sửa/loại bỏ các mẫu lặp tên vô lý dạng
        '<Tên X> và <Tên X>' hoặc '<Tên X> ... với <Tên X>' trong kịch bản.
        """
        if not text:
            return ""
        candidates: List[str] = []
        for kn in (known_names or []):
            kn_clean = re.sub(r"\s+", " ", str(kn or "")).strip()
            if len(kn_clean.split()) >= 1 and len(kn_clean) >= 2:
                candidates.append(re.escape(kn_clean))

        auto_caps = r"[A-ZÀ-Ỹ][a-zà-ỹĐđ]+(?:\s+[A-ZÀ-Ỹ][a-zà-ỹĐđ]+){1,3}"
        name_group = "|".join(candidates + [auto_caps]) if candidates else auto_caps

        cleaned = text
        # 1. 'giữa Lâm Long và Lâm Long' -> 'bên phía Lâm Long' / 'Lâm Long và Lâm Long' -> 'Lâm Long'
        cleaned = re.sub(
            rf"\bgiữa\s+(?P<n>{name_group})\s+(?:và|cùng(?:\s+với)?|với)\s+(?P=n)\b",
            r"\g<n>",
            cleaned,
            flags=re.IGNORECASE | re.UNICODE,
        )
        cleaned = re.sub(
            rf"(?P<n>{name_group})\s+(?:và|cùng(?:\s+với)?)\s+(?P=n)\b",
            r"\g<n>",
            cleaned,
            flags=re.UNICODE,
        )
        # 2. 'Lâm Long tiết lộ với Lâm Long rằng...' -> bỏ vế thừa ' với <Tên X>' / ' cùng <Tên X>'
        p_action = re.compile(
            rf"(?P<n>{name_group})(?P<mid>\s+[^.!?]{{1,45}}?)\s+(?:với|cho|cùng|tới)\s+(?P=n)\b",
            flags=re.UNICODE,
        )
        for _ in range(3):
            nxt = p_action.sub(r"\g<n>\g<mid>", cleaned)
            if nxt == cleaned:
                break
            cleaned = nxt

        return re.sub(r"\s+", " ", cleaned).strip()

    @classmethod
    def enforce_character_pronouns(cls, text: str, story_bible: Optional[Any] = None) -> str:
        """
        Kiểm tra nhất quán đại từ xưng hô trong cùng câu dựa trên character_registry đã khóa cứng:
        Nếu câu chỉ nhắc tới duy nhất một nhân vật đã khóa giới tính nữ ('cô') mà AI lỡ trượt thành 'anh',
        tự động chỉnh lại đúng đại từ đã khóa (chỉ sửa khi câu không nhắc tới bất kỳ nhân vật nam nào).
        """
        if not text or not story_bible or not getattr(story_bible, "character_registry", None):
            return text
        registry = story_bible.character_registry
        female_names = [n for n, info in registry.items() if str(info.get("gender", "")).lower() == "nữ"]
        male_names = [n for n, info in registry.items() if str(info.get("gender", "")).lower() == "nam"]
        if not female_names and not male_names:
            return text

        sentences = re.split(r"(?<=[.!?])\s+", text.strip())
        fixed_sents = []
        for sent in sentences:
            has_f = [n for n in female_names if re.search(rf"(?<!\w){re.escape(n)}(?!\w)", sent)]
            has_m = [n for n in male_names if re.search(rf"(?<!\w){re.escape(n)}(?!\w)", sent)]
            if len(has_f) == 1 and not has_m and not re.search(r"\b(anh\s+trai|anh\s+ta|chồng|nam|ông|chú|bố|cha)\b", sent, re.IGNORECASE):
                req_pronoun = registry[has_f[0]].get("pronoun", "cô") or "cô"
                sent = re.sub(rf"({re.escape(has_f[0])}[^.!?]{{0,40}}?,\s*)anh(\b)", rf"\1{req_pronoun}\2", sent)
            elif len(has_m) == 1 and not has_f and not re.search(r"\b(cô\s+gái|chị|vợ|nữ|bà|mẹ|tiểu\s+thư)\b", sent, re.IGNORECASE):
                req_pronoun = registry[has_m[0]].get("pronoun", "anh") or "anh"
                sent = re.sub(rf"({re.escape(has_m[0])}[^.!?]{{0,40}}?,\s*)cô(\b)", rf"\1{req_pronoun}\2", sent)
            fixed_sents.append(sent)
        return " ".join(fixed_sents).strip()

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
    def strip_channel_greeting_intro(cls, text: str) -> str:
        """Gỡ bỏ câu chào kênh rập khuôn ở giây 00:00 để vào thẳng Hook 5-7 giây đầu."""
        if not text:
            return text
        cleaned = re.sub(
            r"^\s*(?:chào\s+mừng\s+(?:quý\s+khán\s+giả|các\s+bạn|mọi\s+người)\s+(?:đã\s+)?(?:quay\s+trở\s+lại|trở\s+lại|đến)\s+với\s+(?:kênh\s+)?(?:cool\s+)?mèo\s+phim[!.,:\s]*)",
            "",
            text,
            flags=re.IGNORECASE,
        ).strip()
        return cleaned if cleaned else text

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
            is_last=is_last,
            story_bible=story_bible,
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

        known_names: List[str] = []
        if story_bible and getattr(story_bible, "character_registry", None):
            known_names = list(story_bible.character_registry.keys())

        from src.intelligence.story_bible import normalize_character_names
        prev_block_script = ""
        for b_idx, block in enumerate(result["narration_blocks"]):
            raw_script = block.get("script", "")
            # Áp dụng chuẩn hóa tên nhân vật từ Story Bible (glossary + chống trôi âm Hán-Việt)
            if story_bible and hasattr(story_bible, "apply_glossary_to_text"):
                raw_script = story_bible.apply_glossary_to_text(raw_script)
            if story_bible:
                raw_script = normalize_character_names(raw_script, story_bible)
            if b_idx == 0 and (is_first or (is_first is None and episode_index == 1)):
                raw_script = cls.strip_channel_greeting_intro(raw_script)

            cleaned = cls.clean_text_for_vietnamese(raw_script)
            rep_hits = cls.detect_self_paired_name_errors(cleaned, known_names=known_names)
            if rep_hits:
                print(f"[ReviewWriter] ⚠️ Phát hiện lỗi lặp tên phi logic {rep_hits} -> tự động chuẩn hóa sạch.")
                cleaned = cls.fix_self_paired_name_repetition(cleaned, known_names=known_names)
            if story_bible:
                cleaned = cls.enforce_character_pronouns(cleaned, story_bible=story_bible)
            cleaned = cls.deduplicate_seam_overlap(prev_block_script, cleaned)
            block["script"] = cleaned
            if not block["script"]:
                raise RuntimeError("LỖI: Khối kịch bản review của Gemini bị rỗng!")
            prev_block_script = block["script"]

        cls.ensure_complete_closing_sentence(result["narration_blocks"], is_last=is_last)

        print(f"[ReviewWriter] Đã hoàn tất biên soạn {len(result['narration_blocks'])} phân đoạn kịch bản thật từ Gemini.")
        return result
