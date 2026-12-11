import os
import json
import re
import unicodedata
from typing import Dict, Any, List, Optional
from config.settings import Settings
from src.intelligence.gemini_client import GeminiClient
from src.intelligence.review_writer import ReviewWriter

class SEOGenerator:
    """Tạo Tiêu đề, Mô tả, Hashtag và Chữ trên Thumbnail chuẩn SEO cho @CoolMeoPhim."""

    GENRE_MODERN = "modern"          # Hiện đại / Đô thị / Hào môn / Tổng tài
    GENRE_ANCIENT = "ancient"        # Cổ trang / Cung đấu / Kiếm hiệp
    GENRE_TRANSMIGRATION = "transmigration"  # Xuyên không / Trọng sinh
    GENRE_ACTION = "action"          # Hành động / Chiến thần / Sát thủ
    GENRE_GENERAL = "general"        # Kịch tính chung

    GENRE_NAMES_VI = {
        GENRE_MODERN: "Hiện đại / Đô thị / Hào môn",
        GENRE_ANCIENT: "Cổ trang / Cung đấu",
        GENRE_TRANSMIGRATION: "Xuyên không / Trọng sinh",
        GENRE_ACTION: "Hành động / Chiến thần",
        GENRE_GENERAL: "Kịch tính / Xung đột gia tộc"
    }

    FORBIDDEN_GENRE_KEYWORDS = {
        GENRE_MODERN: [
            "cung đình", "xuyên không", "hoàng thượng", "hoàng đế", "vương phi", "vương gia",
            "thái tử", "hoàng hậu", "di nương", "trắc phi", "thứ nữ", "lãnh cung", "bệ hạ",
            "thần thiếp", "hoàng huynh", "nương nương", "thái giám", "triều đình"
        ],
        GENRE_ANCIENT: [
            "tổng tài", "xe hơi", "bệnh viện", "công ty", "tập đoàn", "chủ tịch", "hợp đồng",
            "thực tập", "ly hôn", "du học"
        ]
    }

    @classmethod
    def detect_genre(
        cls,
        movie_title: str = "",
        rolling_summary: str = "",
        script_corpus: str = ""
    ) -> str:
        """
        Phân loại thể loại phim dựa trên tiêu đề, tóm tắt và kịch bản (Single Source of Truth).
        Trả về: 'modern', 'ancient', 'transmigration', 'action', hoặc 'general'.
        """
        corpus = f"{movie_title} {rolling_summary} {script_corpus}".lower()

        scores = {
            cls.GENRE_MODERN: 0,
            cls.GENRE_ANCIENT: 0,
            cls.GENRE_TRANSMIGRATION: 0,
            cls.GENRE_ACTION: 0
        }

        ancient_kws = [
            "cung đình", "hoàng đế", "hoàng hậu", "phi tần", "vương gia", "vương phi",
            "thái tử", "lãnh cung", "trắc phi", "thứ nữ", "di nương", "nương nương",
            "bệ hạ", "thần thiếp", "hoàng huynh", "thái giám", "triều đình", "tiên hiệp",
            "kiếm hiệp", "tu tiên", "cung đấu", "nhiếp chính vương", "hoàng triều", "hoàng cung"
        ]
        for kw in ancient_kws:
            cnt = corpus.count(kw)
            if cnt:
                scores[cls.GENRE_ANCIENT] += cnt * 3

        trans_kws = [
            "xuyên không", "trọng sinh", "sống lại một đời", "chuyển sinh",
            "kiếp trước", "sống lại", "xuyên thành", "xuyên về"
        ]
        for kw in trans_kws:
            cnt = corpus.count(kw)
            if cnt:
                scores[cls.GENRE_TRANSMIGRATION] += cnt * 4

        modern_kws = [
            "tổng tài", "hào môn", "tập đoàn", "công ty", "hợp đồng", "ly hôn",
            "mẹ kế", "tiểu thư", "thiếu gia", "bệnh viện", "bác sĩ", "chủ tịch",
            "đô thị", "hiện đại", "thực tập", "hôn nhân", "phá sản", "thư ký",
            "thương trường", "người yêu cũ", "thủ tiết", "trả thù", "vợ cũ", "chồng cũ",
            "bạn gái", "bạn trai", "mười tám năm", "18 năm", "năm xưa", "thẩm gia", "cố gia"
        ]
        for kw in modern_kws:
            cnt = corpus.count(kw)
            if cnt:
                scores[cls.GENRE_MODERN] += cnt * 2

        action_kws = [
            "chiến thần", "chiến vương", "đại soái", "binh vương", "sát thủ",
            "dị năng", "võ thần", "đặc công", "vua chiến trường"
        ]
        for kw in action_kws:
            cnt = corpus.count(kw)
            if cnt:
                scores[cls.GENRE_ACTION] += cnt * 3

        max_genre = max(scores, key=scores.get)
        if scores[max_genre] > 0:
            return max_genre

        title_lower = movie_title.lower()
        if any(w in title_lower for w in ["hoàng", "phi", "cung", "vương", "đế", "kiếm", "nương"]):
            return cls.GENRE_ANCIENT
        if any(w in title_lower for w in ["xuyên", "trọng sinh", "sống lại"]):
            return cls.GENRE_TRANSMIGRATION
        if any(w in title_lower for w in ["chiến thần", "soái", "sát thủ"]):
            return cls.GENRE_ACTION

        return cls.GENRE_MODERN

    @classmethod
    def generate_clean_synopsis(
        cls,
        movie_title: str,
        raw_summary: str,
        script_corpus: str = ""
    ) -> str:
        """
        Gọi Gemini viết riêng 1 đoạn Tóm tắt tổng quan cả bộ phim duy nhất:
        - Tổng hợp TOÀN CỤC toàn bộ nội dung thành 3-4 câu súc tích, hấp dẫn.
        - TUYỆT ĐỐI CẤM mở đầu bằng các câu kiểu tập lẻ như 'Tập phim tiếp tục...', 'Diễn biến tiếp theo...', 'Ở tập này...'.
        - TUYỆT ĐỐI KHÔNG chứa rác [Diễn biến mới]: hay lặp ý.
        """
        combined_source = f"{raw_summary} {script_corpus[:1500]}".strip()
        if not combined_source:
            return ""

        # Lọc sạch rác tag sơ bộ và các cụm mở đầu kiểu tập lẻ
        cleaned_input = re.sub(r"\[(?:Diễn biến mới|Tập\s*\d+)\]:\s*", "", combined_source)
        cleaned_input = re.sub(r"(?i)\b(?:tập\s*phim\s*tiếp\s*tục|diễn\s*biến\s*tiếp\s*theo|ở\s*tập\s*này|tập\s*\d+|tiếp\s*tục\s*câu\s*chuyện)\b[:,-]?\s*", "", cleaned_input)
        cleaned_input = re.sub(r"\s+", " ", cleaned_input).strip()

        # Thử gọi Gemini AI
        try:
            client, model_name = GeminiClient.get_client_and_model()
            prompt = (
                f"Bạn là biên kịch chuyên nghiệp của kênh YouTube Cool Mèo Phim (@CoolMeoPhim).\n"
                f"Hãy viết một đoạn TÓM TẮT TOÀN CỤC CẢ BỘ PHIM duy nhất cho tác phẩm '{movie_title}'.\n\n"
                f"Dữ liệu nội dung câu chuyện:\n\"{cleaned_input[:2000]}\"\n\n"
                f"YÊU CẦU BẮT BUỘC:\n"
                f"1. Độ dài đúng 3 đến 4 câu súc tích, ngữ điệu kịch tính, lôi cuốn, văn phong review phim hấp dẫn.\n"
                f"2. Nêu bật hoàn cảnh, mâu thuẫn chính và hành trình của nhân vật chính từ đầu đến cao trào.\n"
                f"3. TUYỆT ĐỐI CẤM mở đầu bằng các cụm từ kiểu tập lẻ như 'Tập phim tiếp tục...', 'Diễn biến tiếp theo...', 'Ở tập này...', 'Tập 1:...'. Mở đầu trực tiếp bằng bối cảnh số phận nhân vật.\n"
                f"4. TUYỆT ĐỐI KHÔNG spoil cái kết của phim.\n"
                f"5. TUYỆT ĐỐI KHÔNG chứa các nhãn rác như '[Diễn biến mới]:', '[Tập 1]:', 'Review:', v.v.\n"
                f"6. TUYỆT ĐỐI KHÔNG lặp câu hoặc lặp ý giữa các tập.\n"
                f"7. 100% Tiếng Việt tự nhiên chuẩn văn phong review phim, không chữ Hán."
            )
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt
            )
            if resp and resp.text:
                ai_synopsis = resp.text.strip()
                ai_synopsis = re.sub(r"^[\"']|[\"']$", "", ai_synopsis)
                ai_synopsis = re.sub(r"\[(?:Diễn biến mới|Tập\s*\d+)\]:\s*", "", ai_synopsis)
                # Xóa sạch nếu Gemini vô tình mở đầu bằng 'Tập phim tiếp tục'
                ai_synopsis = re.sub(r"(?i)^(?:tập\s*phim\s*tiếp\s*tục|diễn\s*biến\s*tiếp\s*theo|ở\s*tập\s*này|tập\s*\d+|tiếp\s*tục\s*câu\s*chuyện)\s*[:,-]?\s*", "", ai_synopsis).strip()
                ai_synopsis = ReviewWriter.clean_text_for_vietnamese(ai_synopsis)
                if len(ai_synopsis.split()) >= 20:
                    return ai_synopsis
        except Exception as e:
            print(f"[SEOGenerator] Gọi Gemini viết tóm tắt gặp lỗi: {e}. Áp dụng bộ lọc khử trùng tự động.")

        # Fallback lọc thông minh bằng Python (khử trùng câu, tag và loại bỏ câu mở đầu kiểu tập lẻ)
        sentences = re.split(r"(?<=[.!?])\s+", cleaned_input)
        unique_sents = []
        seen = set()
        for s in sentences:
            s_clean = s.strip()
            if re.search(r"(?i)^(?:tập\s*phim\s*tiếp\s*tục|diễn\s*biến\s*tiếp\s*theo|ở\s*tập\s*này|tập\s*\d+|tiếp\s*tục)", s_clean):
                continue
            key = re.sub(r"[^\w\s]", "", s_clean.lower())[:40]
            if len(s_clean.split()) >= 6 and key not in seen:
                seen.add(key)
                unique_sents.append(s_clean)
            if len(unique_sents) >= 4:
                break

        return " ".join(unique_sents)

    @classmethod
    def generate_thumbnail_layers(
        cls,
        movie_title: str,
        rolling_summary: str = "",
        fallback_title: str = "",
        script_corpus: str = "",
        genre: str = ""
    ) -> Dict[str, str]:
        """
        Dùng Gemini tạo cấu trúc tiêu đề Thumbnail 3 tầng chuẩn kênh triệu view:
        {
          "line1_red_brush": "2-3 từ bối cảnh/hook, tối đa 16 ký tự",
          "line2_big_yellow": "2-3 từ hành động cực lớn, tối đa 15 ký tự",
          "line3_yellow_block": "3-5 từ kết quả gây sốc (tự ngắt 2 dòng nếu dài)"
        }
        Bắt buộc bám sát 100% thể loại thật (Single Source of Truth), cấm lẫn lộn từ khóa thể loại khác.
        """
        def _clean_complete_phrase(text: str) -> str:
            """Chuẩn hóa khoảng trắng và dấu ngoặc thừa, TUYỆT ĐỐI KHÔNG chặt bỏ từ giữa cụm."""
            cleaned = re.sub(r"\s+", " ", (text or "")).strip()
            return cleaned.strip(" |:\"'«»")

        # Xác định thể loại chuẩn xác
        if not genre:
            genre = cls.detect_genre(movie_title, rolling_summary, script_corpus)
        genre_vi = cls.GENRE_NAMES_VI.get(genre, "Hiện đại / Đô thị")

        # Thử Gemini với cơ chế retry tối đa 2 lần (tổng 3 attempts)
        for attempt in range(3):
            try:
                client, model_name = GeminiClient.get_client_and_model()
                extra_hint = ""
                if attempt > 0:
                    extra_hint = "\nCHÚ Ý: Lần thử trước trả về JSON sai hoặc xung đột thể loại. Bắt buộc trả về đúng định dạng JSON chuẩn không có code fence!"

                prompt = (
                    f"Bạn là chuyên gia thiết kế thumbnail YouTube triệu view của kênh Cool Mèo Phim (@CoolMeoPhim).\n"
                    f"Hãy viết tiêu đề Thumbnail 3 tầng cực kỳ giật gân, tò mò, chuẩn tiếng Việt cho phim: '{movie_title}'.\n"
                    f"Thể loại phim: {genre_vi}.\n\n"
                    f"Nội dung tóm tắt phim:\n\"{rolling_summary[:800]}\"\n\n"
                    f"QUY TẮC BẮT BUỘC THEO THỂ LOẠI:\n"
                    f"- Bắt buộc 100% bám sát thể loại '{genre_vi}'.\n"
                    f"- TUYỆT ĐỐI CẤM dùng từ ngữ thuộc thể loại khác. "
                    f"(Ví dụ: Phim Hiện đại / Đô thị TUYỆT ĐỐI CẤM dùng 'XUYÊN KHÔNG', 'CUNG ĐÌNH', 'HOÀNG ĐẾ', 'VƯƠNG PHI', 'LÃNH CUNG', 'DI NƯƠNG').\n\n"
                    f"QUY TẮC ĐỘ DÀI & ĐA DẠNG BẮT BUỘC:\n"
                    f"- line1_red_brush: ĐÚNG 2–3 TỪ HOÀN CHỈNH TRỌN NGHĨA rút trực tiếp từ BỐI CẢNH / ĐỀ TÀI THẬT CỦA PHIM trong tóm tắt "
                    f"(VD: {('ĐIỀN VĂN TU TIÊN, NÔNG SẢN LINH KHÍ, ĐÔ THỊ KHỞI NGHIỆP, TIỂU THƯ THẬT, HÀO MÔN ĐẠI CHIẾN' if genre == cls.GENRE_MODERN else 'XUYÊN KHÔNG, CỔ TRANG CUNG ĐẤU, TRỌNG SINH BÁO THÙ')}). "
                    f"CẤM gán nhãn 'HÀO MÔN ĐÔ THỊ' hay 'TỔNG TÀI' cho phim nông thôn, điền văn, làm ruộng, nông sản hay cổ trang!\n"
                    f"- line2_big_yellow: ĐÚNG 3–4 TỪ HOÀN CHỈNH TRỌN NGHĨA bám sát cao trào thật của phim.\n"
                    f"- line3_yellow_block: ĐÚNG 4–5 TỪ HOÀN CHỈNH TRỌN NGHĨA bám sát kết quả thực tế, TUYỆT ĐỐI KHÔNG lặp 'CẢ NHÀ QUỲ XIN'.\n"
                    f"- TÍNH THỐNG NHẤT 3 TẦNG: Dòng 1 (bối cảnh thật) PHẢI khớp 100% cùng thế giới/câu chuyện với Dòng 2 và Dòng 3, cấm đá bối cảnh nhau.\n"
                    "- QUY TẮC BẮT BUỘC: Mỗi dòng PHẢI là một cụm từ hoàn chỉnh trọn vẹn ngữ nghĩa tiếng Việt. CẤM tuyệt đối cắt cụt giữa cụm từ hoặc bỏ lửng từ cuối (VD CẤM: 'BÍ MẬT HÀO', 'PHÁT HIỆN BÍ', 'CÔ VỢ CỦA', 'SỰ THẬT BỊ').\n"
                    "- CẤM CẮT LỬNG THÀNH NGỮ 4 CHỮ: Không dùng thành ngữ 4 chữ nếu không đủ chỗ viết trọn cả 2 vế (TUYỆT ĐỐI CẤM bỏ lửng nửa vế cuối như 'DỞ KHÓC' [của dở khóc dở cười], 'TIẾN THOÁI' [của tiến thoái lưỡng nan], 'SINH TỬ' lửng nghĩa, 'DỞ SỐNG', 'BÁN TÍN', 'NGHÌN CÂN'...). Nếu thiếu chỗ, hãy thay bằng cụm kết trọn nghĩa (VD: 'ĐÊM TÂN HÔN SÓNG GIÓ', 'ĐÊM TÂN HÔN BẤT NGỜ').\n\n"
                    f"YÊU CẦU CẤU TRÚC JSON CHÍNH XÁC:\n"
                    f"{{\n"
                    f'  "line1_red_brush": "2-3 từ bối cảnh/hook",\n'
                    f'  "line2_big_yellow": "2-3 từ hành động cực sốc",\n'
                    f'  "line3_yellow_block": "3-5 từ kết quả gây sốc bám sát cốt truyện"\n'
                    f"}}\n"
                    f"Lưu ý: 100% tiếng Việt có dấu Unicode NFC, viết HOA toàn bộ các chữ. Trả về đúng định dạng JSON thuần túy.{extra_hint}"
                )
                resp = client.models.generate_content(
                    model=model_name,
                    contents=prompt
                )
                if resp and resp.text:
                    txt = resp.text.strip()
                    txt = re.sub(r"^```(?:json)?", "", txt, flags=re.MULTILINE)
                    txt = re.sub(r"```$", "", txt, flags=re.MULTILINE).strip()
                    data = json.loads(txt)
                    l1 = ReviewWriter.clean_text_for_vietnamese(data.get("line1_red_brush", "")).upper().strip()
                    l2 = ReviewWriter.clean_text_for_vietnamese(data.get("line2_big_yellow", "")).upper().strip()
                    l3 = ReviewWriter.clean_text_for_vietnamese(data.get("line3_yellow_block", "")).upper().strip()

                    # Chống lặp câu 'CẢ NHÀ QUỲ XIN'
                    if "QUỲ XIN" in l3 and ("CẢ NHÀ" in l3 or "CẢ HỌ" in l3):
                        if genre == cls.GENRE_ANCIENT:
                            l3 = "CUNG ĐÌNH CHẤN ĐỘNG!"
                        elif genre == cls.GENRE_MODERN:
                            l3 = "MẸ KẾ HOẢNG LOẠN!"
                        else:
                            l3 = "BẤT NGỜ PHÚT CUỐI!"

                    # Kiểm tra xem có dính từ cấm hoặc đá bối cảnh (dán nhãn 'HÀO MÔN ĐÔ THỊ' cho phim làm ruộng/điền văn/cổ trang) không
                    combined_check = f"{l1} {l2} {l3}".lower()
                    l1_lower = l1.lower()
                    forbidden_list = cls.FORBIDDEN_GENRE_KEYWORDS.get(genre, [])
                    has_conflict = any(kw in combined_check for kw in forbidden_list)

                    story_text_lower = f"{movie_title} {rolling_summary} {script_corpus[:1200]}".lower()
                    rural_kws = ["làm ruộng", "trồng trọt", "chủng điền", "điền văn", "nông sản", "nông thôn", "làng quê", "vườn rau", "chăn nuôi", "nông trại"]
                    mansion_kws = ["hào môn", "tổng tài", "tập đoàn", "chủ tịch", "tiểu thư", "mẹ kế", "gia tộc", "biệt thự"]
                    is_rural_story = any(k in story_text_lower for k in rural_kws) and not any(k in story_text_lower for k in ["hào môn", "tổng tài", "tập đoàn"])
                    if is_rural_story and any(bad in l1_lower for bad in ["hào môn", "đô thị", "tổng tài"]):
                        has_conflict = True
                    # Dòng 1 tự mâu thuẫn với nội dung dòng 2-3 (VD dòng 1 hào môn nhưng dòng 2-3 nông thôn)
                    if any(bad in l1_lower for bad in ["hào môn", "đô thị"]) and any(k in f"{l2} {l3}".lower() for k in rural_kws):
                        has_conflict = True

                    if has_conflict:
                        print(f"[SEOGenerator] ⚠️ Gemini sinh chữ thumbnail xung đột thể loại/bối cảnh '{genre}' (line1='{l1}'). Đang thử lại (lần {attempt + 1}/3)...")
                        continue

                    if l1 and l2 and l3:
                        c1 = _clean_complete_phrase(l1).upper()
                        c2 = _clean_complete_phrase(l2).upper()
                        c3 = _clean_complete_phrase(l3).upper()
                        from src.qa.validator import QualityValidator
                        trunc_ok, trunc_reason = QualityValidator.check_thumbnail_phrase_completeness({
                            "line1_red_brush": c1,
                            "line2_big_yellow": c2,
                            "line3_yellow_block": c3,
                        })
                        if not trunc_ok:
                            print(f"[SEOGenerator] Phát hiện cụm chữ bị cắt cụt/bỏ lửng ({trunc_reason}) -> yêu cầu Gemini sinh lại cụm hoàn chỉnh...")
                            continue
                        return {
                            "line1_red_brush": c1,
                            "line2_big_yellow": c2,
                            "line3_yellow_block": c3
                        }
            except Exception as e:
                print(f"[SEOGenerator] Lỗi khi tạo thumbnail_layers với Gemini (lần {attempt + 1}/3): {e}")

        # Fallback thông minh TUYỆT ĐỐI BÁM THEO BỐI CẢNH & THỂ LOẠI THẬT (Cấm gán nhãn Hào môn cho phim điền văn/nông thôn)
        print(f"[SEOGenerator] Áp dụng fallback chuẩn thể loại '{genre}' cho thumbnail...")
        sum_lower = f"{rolling_summary} {movie_title} {fallback_title} {script_corpus[:800]}".lower()

        rural_kws = ["làm ruộng", "trồng trọt", "chủng điền", "điền văn", "nông sản", "nông thôn", "làng quê", "vườn rau", "chăn nuôi", "linh khí"]
        is_rural_theme = any(k in sum_lower for k in rural_kws)

        if genre == cls.GENRE_ANCIENT:
            return {
                "line1_red_brush": "CỔ TRANG XUYÊN KHÔNG" if "xuyên" in sum_lower else "CỔ TRANG CUNG ĐẤU",
                "line2_big_yellow": "ĐOẠT QUYỀN",
                "line3_yellow_block": "CUNG ĐÌNH CHẤN ĐỘNG!"
            }
        elif genre == cls.GENRE_TRANSMIGRATION:
            return {
                "line1_red_brush": "ĐIỀN VĂN TRỌNG SINH" if is_rural_theme else "TRỌNG SINH BÁO THÙ",
                "line2_big_yellow": "VẢ MẶT NGƯỢC DÒNG",
                "line3_yellow_block": "CẢ GIA TỘC HỐI HẬN!"
            }
        elif genre == cls.GENRE_ACTION:
            return {
                "line1_red_brush": "CHIẾN THẦN TRỞ LẠI",
                "line2_big_yellow": "QUY LÃI PHÁ ĐẢO",
                "line3_yellow_block": "TOÀN THÀNH RUN RẨY!"
            }
        elif genre == cls.GENRE_MODERN:
            if is_rural_theme:
                return {
                    "line1_red_brush": "NÔNG SẢN LINH KHÍ" if "linh khí" in sum_lower else "ĐIỀN VĂN ĐỔI ĐỜI",
                    "line2_big_yellow": "LÀM GIÀU ĐỘC BƯỚC",
                    "line3_yellow_block": "LÀNG QUÊ ĐỔI ĐỜI CHẤN ĐỘNG!"
                }
            if any(k in sum_lower for k in ["hào môn", "tổng tài", "tiểu thư", "mẹ kế", "thẩm gia", "cố gia"]):
                return {
                    "line1_red_brush": "TIỂU THƯ THẬT",
                    "line2_big_yellow": "VẢ MẶT HÀO MÔN",
                    "line3_yellow_block": "MẸ KẾ HOẢNG LOẠN!"
                }
            from src.qa.validator import QualityValidator
            cand = _clean_complete_phrase(fallback_title or movie_title).upper()
            c_words = cand.split()
            cand_ok, _ = QualityValidator.is_truncated_thumbnail_phrase(cand, min_words=2)
            if 2 <= len(c_words) <= 4 and not cand_ok:
                return {
                    "line1_red_brush": "ĐÔ THỊ KỊCH TÍNH",
                    "line2_big_yellow": cand,
                    "line3_yellow_block": "SỰ THẬT CHẤN ĐỘNG ĐƯỢC PHƠI BÀY!"
                }
            return {
                "line1_red_brush": "PHIM HAY TRỌN BỘ",
                "line2_big_yellow": "QUAY VỀ BÁO THÙ",
                "line3_yellow_block": "KỊCH TÍNH TỚI PHÚT CUỐI!"
            }

        # Fallback chung
        from src.qa.validator import QualityValidator
        cand = _clean_complete_phrase(fallback_title or movie_title).upper()
        c_words = cand.split()
        cand_ok, _ = QualityValidator.is_truncated_thumbnail_phrase(cand, min_words=2)
        if 2 <= len(c_words) <= 4 and not cand_ok:
            return {
                "line1_red_brush": "TRỌN BỘ FULL",
                "line2_big_yellow": cand,
                "line3_yellow_block": "KỊCH TÍNH ĐẾN PHÚT CUỐI!"
            }
        return {
            "line1_red_brush": "SIÊU PHẨM",
            "line2_big_yellow": "KỊCH TÍNH",
            "line3_yellow_block": "BẤT NGỜ PHÚT CUỐI!"
        }

    @classmethod
    def _sanitize_hook_title(cls, raw_candidate: str) -> str:
        """Loại bỏ triệt để khuôn rập 'Review Trọn Bộ' và '| Full Từ Đầu Đến Kết' khỏi tiêu đề."""
        t = ReviewWriter.clean_text_for_vietnamese(raw_candidate or "")
        t = re.sub(r"^\s*review\s*trọn\s*bộ\s*[:\-–—|]*\s*", "", t, flags=re.IGNORECASE)
        t = re.sub(r"\s*\|?\s*full\s*từ\s*đầu\s*đến\s*kết\s*$", "", t, flags=re.IGNORECASE)
        t = re.sub(r"[\"'`]+", "", t).strip(" |-–—")
        if len(t) > 78:
            # Cắt gọn tại ranh giới từ để không cụt chữ
            cut = t[:78].rsplit(" ", 1)[0].rstrip(",;:-–—")
            t = cut if len(cut) >= 40 else t[:78].strip()
        return t.strip()

    @classmethod
    def generate_hook_title(
        cls,
        clean_title: str,
        rolling_summary: str = "",
        script_corpus: str = "",
        genre: str = "",
    ) -> str:
        """
        Sinh tiêu đề dạng Hook tình huống / nghịch lý / cú lật cao trào (55-78 ký tự).
        TUYỆT ĐỐI CẤM mở đầu bằng 'Review Trọn Bộ' và CẤM đuôi '| Full Từ Đầu Đến Kết'.
        """
        context_snippet = (rolling_summary or script_corpus or clean_title)[:600].strip()
        prompt = (
            "Bạn là chuyên gia tối ưu CTR YouTube cho kênh kể chuyện phim.\n"
            f"Tên phim tham khảo: '{clean_title}' | Thể loại: '{genre or 'drama'}'\n"
            f"Nội dung chính: {context_snippet}\n\n"
            "Hãy viết ĐÚNG 1 TIÊU ĐỀ tiếng Việt dạng HOOK tình huống / nghịch lý / cú lật cao trào:\n"
            "- Độ dài BẮT BUỘC từ 55 đến 78 ký tự.\n"
            "- CẤM TUYỆT ĐỐI mở đầu bằng 'Review Trọn Bộ' hoặc 'Review Phim'.\n"
            "- CẤM TUYỆT ĐỐI kết thúc bằng '| Full Từ Đầu Đến Kết' hay 'Full Tập'.\n"
            "- Xoay vòng cấu trúc tự nhiên (tương phản thân phận, hành động gây sốc, bí mật phơi bày), không cần nhét nguyên tên phim nếu không gây tò mò.\n"
            "- Chỉ trả về duy nhất 1 dòng tiêu đề, không ngoặc kép, không giải thích."
        )
        try:
            client, model_name = GeminiClient.get_client_and_model()
            resp = client.models.generate_content(model=model_name, contents=prompt)
            cand = cls._sanitize_hook_title((resp.text or "").splitlines()[0])
            if 35 <= len(cand) <= 82 and not re.search(r"review\s*trọn\s*bộ|full\s*từ\s*đầu\s*đến\s*kết", cand, re.IGNORECASE):
                return cand
        except Exception:
            pass

        # Fallback đa dạng theo cấu trúc Hook (không rập khuôn, không dính cụm cấm)
        templates = [
            f"Bị coi thường tận đáy, cú lật thân phận khiến cả nhà sững sờ: {clean_title}",
            f"Sự thật chấn động đằng sau màn phản bội khiến kẻ ác trả giá đắt - {clean_title}",
            f"Tưởng là quân cờ yếu thế, không ngờ màn phản công lại gắt đến vậy ({clean_title})",
            f"Bí mật giấu kín nhiều năm bất ngờ bị phơi bày giữa bữa tiệc: {clean_title}",
        ]
        idx = sum(ord(ch) for ch in clean_title) % len(templates)
        return cls._sanitize_hook_title(templates[idx])

    @classmethod
    def generate_seo_package(
        cls,
        raw_title: str,
        vietnamese_title: str = "",
        thumbnail_title: str = "",
        rolling_summary: str = "",
        script_corpus: str = "",
        genre: str = ""
    ) -> Dict[str, Any]:
        """Tạo trọn bộ thông tin SEO hoàn chỉnh (Hook title 55-78 ký tự + Mô tả mở bằng 2 câu Hook riêng phim)."""
        # Ưu tiên tiêu đề tiếng Việt đã dịch chuẩn, xóa sạch các hậu tố tập/phần (ví dụ: - Tập 1)
        clean_title = vietnamese_title.strip() if vietnamese_title else raw_title.strip()
        clean_title = ReviewWriter.clean_text_for_vietnamese(clean_title)
        clean_title = re.sub(r"(?:[-–—]\s*)?(?:tập|tap|ep|episode)\s*\d+.*$", "", clean_title, flags=re.IGNORECASE).strip()
        clean_title = re.sub(r"(?:[-–—]\s*)?phần\s*\d+.*$", "", clean_title, flags=re.IGNORECASE).strip()
        clean_title = re.sub(r"^(?:review\s*phim|review\s*trọn\s*bộ)\s*", "", clean_title, flags=re.IGNORECASE).strip()
        clean_title = re.sub(r"[|:\"'«»]", "", clean_title).strip()
        if not clean_title:
            clean_title = "Siêu Phẩm Kịch Tính"

        # Xác định thể loại cốt lõi
        if not genre:
            genre = cls.detect_genre(clean_title, rolling_summary, script_corpus)

        # 1. Tiêu đề dạng Hook tình huống/nghịch lý/cú lật (55-78 ký tự, CẤM khuôn rập cũ)
        final_title = cls.generate_hook_title(
            clean_title=clean_title,
            rolling_summary=rolling_summary,
            script_corpus=script_corpus,
            genre=genre,
        )

        # 2. Sinh tiêu đề cho Thumbnail chuẩn theo Genre
        explicit_thumb = ReviewWriter.clean_text_for_vietnamese(thumbnail_title).upper() if thumbnail_title else ""
        thumbnail_layers = cls.generate_thumbnail_layers(
            clean_title,
            rolling_summary=rolling_summary,
            fallback_title=explicit_thumb,
            script_corpus=script_corpus,
            genre=genre
        )

        # 2.1 Tiêu đề ngắn cho Thumbnail
        thumb_title = explicit_thumb if explicit_thumb else thumbnail_layers.get("line2_big_yellow", "SỰ THẬT KINH HOÀNG")

        # 3. Danh sách Hashtag xu hướng (Khớp 100% với thể loại thật)
        hashtags = [
            "#CoolMeoPhim",
            "#ReviewPhim",
            "#TomTatPhim",
            "#PhimNganTrungQuoc",
            "#PhimHay2026",
            "#PhimMoi",
            "#DramaTrungQuoc",
            "#TikTokPhim"
        ]
        if genre == cls.GENRE_MODERN:
            hashtags.extend(["#PhimTongTai", "#PhimHaoMon", "#PhimDoThi", "#ReviewPhimHay"])
        elif genre == cls.GENRE_ANCIENT:
            hashtags.extend(["#PhimCoTrang", "#PhimCungDau", "#KiemHiep", "#ReviewPhimHay"])
        elif genre == cls.GENRE_TRANSMIGRATION:
            hashtags.extend(["#PhimXuyenKhong", "#PhimTrongSinh", "#ReviewPhimHay"])
        elif genre == cls.GENRE_ACTION:
            hashtags.extend(["#PhimChienThan", "#PhimHanhDong", "#ReviewPhimHay"])
        else:
            hashtags.extend(["#ReviewPhimHay", "#PhimKichTinh"])

        # 4. Mô tả mở đầu bằng 2 câu Hook kịch tính riêng của bộ phim (bỏ câu chào copy-paste ở 2 dòng đầu)
        clean_synopsis = cls.generate_clean_synopsis(clean_title, rolling_summary, script_corpus=script_corpus)
        if clean_synopsis:
            hook_intro = clean_synopsis
        else:
            hook_intro = (
                f"Chỉ một quyết định sai lầm đã đẩy nhân vật chính trong '{clean_title}' vào vòng xoáy phản bội không lối thoát. "
                f"Nhưng khi thân phận thật bất ngờ lộ diện, cái kết nghẹt thở sẽ khiến mọi kẻ từng coi thường phải trả giá!"
            )

        description = (
            f"{hook_intro}\n\n"
            f"🎬 {final_title}\n"
            f"📌 Kênh: {Settings.CHANNEL_NAME} ({Settings.CHANNEL_HANDLE}) — Kể chuyện phim kịch tính, trọn mạch cảm xúc.\n"
            "👉 Nhấn LIKE, BÌNH LUẬN cảm nghĩ và ĐĂNG KÝ KÊNH để không bỏ lỡ những siêu phẩm tiếp theo!\n\n"
            "--------------------------------------------------\n"
            "⚖️ TUYÊN BỐ MIỄN TRỪ TRÁCH NHIỆM (FAIR USE):\n"
            "- Kênh @CoolMeoPhim không sở hữu toàn bộ hình ảnh gốc của bộ phim. Video được biên tập, "
            "thuyết minh và sáng tạo lại với mục đích bình luận, phê bình và giải trí theo nguyên tắc Sử dụng Hợp lý (Fair Use Law).\n"
            "- Mọi vấn đề liên quan đến bản quyền hoặc hợp tác nội dung, xin vui lòng liên hệ qua email của kênh.\n\n"
            + " ".join(hashtags)
        )

        return {
            "title": final_title,
            "thumbnail_title": thumb_title,
            "thumbnail_layers": thumbnail_layers,
            "genre": genre,
            "description": description,
            "tags": [h.replace("#", "") for h in hashtags],
            "channel_handle": Settings.CHANNEL_HANDLE,
            "channel_name": Settings.CHANNEL_NAME
        }

    @classmethod
    def export_seo_files(cls, seo_data: Dict[str, Any], output_dir: str):
        """Xuất ra cả file json và txt tiện dụng để copy ngay lập tức, kèm metadata thumbnail."""
        os.makedirs(output_dir, exist_ok=True)
        # 1. File JSON SEO
        json_path = os.path.join(output_dir, "seo_metadata.json")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(seo_data, f, ensure_ascii=False, indent=2)

        # 2. File TXT
        txt_path = os.path.join(output_dir, "seo_ready_to_copy.txt")
        layers = seo_data.get("thumbnail_layers", {})
        layers_str = ""
        if layers:
            layers_str = (
                f"- Tầng 1 (Vệt cọ đỏ): {layers.get('line1_red_brush', '')}\n"
                f"- Tầng 2 (Chữ vàng lớn): {layers.get('line2_big_yellow', '')}\n"
                f"- Tầng 3 (Mảng cọ vàng): {layers.get('line3_yellow_block', '')}\n"
            )

        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(f"=== TIÊU ĐỀ VIDEO (TITLE) ===\n{seo_data.get('title', '')}\n\n")
            f.write(f"=== CHỮ TRÊN THUMBNAIL (1 DÒNG) ===\n{seo_data.get('thumbnail_title', '')}\n\n")
            if layers_str:
                f.write(f"=== TIÊU ĐỀ THUMBNAIL 3 TẦNG (TRIỆU VIEW) ===\n{layers_str}\n")
            f.write(f"=== MÔ TẢ VIDEO (DESCRIPTION) ===\n{seo_data.get('description', '')}\n\n")
            tags = seo_data.get('tags', [])
            f.write(f"=== DANH SÁCH TAGS ===\n{', '.join(tags)}\n")

        # 3. File metadata Thumbnail chuyên dụng cho QA Gate đối chiếu trực tiếp
        thumb_meta_path = os.path.join(output_dir, "thumbnail_metadata.json")
        with open(thumb_meta_path, "w", encoding="utf-8") as f:
            json.dump({
                "genre": seo_data.get("genre", cls.GENRE_MODERN),
                "line1_red_brush": layers.get("line1_red_brush", ""),
                "line2_big_yellow": layers.get("line2_big_yellow", ""),
                "line3_yellow_block": layers.get("line3_yellow_block", ""),
                "movie_title": seo_data.get("title", "")
            }, f, ensure_ascii=False, indent=2)

        print(f"[SEOGenerator] Đã xuất trọn bộ file SEO & Thumbnail Metadata: {output_dir}")
