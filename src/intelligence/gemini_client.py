import os
import time
import json
import re
import subprocess
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
import urllib.request
import urllib.parse
import io
import numpy as np
from PIL import Image, ImageFilter, ImageEnhance, ImageDraw, ImageOps

from config.settings import Settings
from src.intelligence.story_bible import normalize_character_names
from google import genai
from google.genai import types


class GeminiAuthError(RuntimeError):
    """Lỗi xác thực hoặc hết hiệu lực Gemini API Key (401/403/Invalid Key)."""
    pass


class GeminiTransientError(Exception):
    """Lỗi quá tải / giới hạn tạm thời từ Gemini API (503, UNAVAILABLE, high demand, 429, RESOURCE_EXHAUSTED, 504, DEADLINE_EXCEEDED)."""
    pass


def is_transient_overload_error(err: Any) -> bool:
    """Nhận diện lỗi quá tải tạm thời từ Gemini API (tách biệt 401/403 Auth và lỗi 404 CDN phim)."""
    return GeminiClient.is_transient_overload_error(err)


def is_gemini_transient_exception(err: Any) -> bool:
    """Nhận diện ngoại lệ quá tải thuộc về Gemini API (không nhầm với lỗi tải CDN phim hoặc lỗi xác thực)."""
    return GeminiClient.is_gemini_transient_exception(err)


class GeminiClient:
    """
    Trình kết nối Gemini API trung tâm hỗ trợ:
    1. Kiểm tra kết nối thật và tự động phát hiện model Flash khả dụng mới nhất.
    2. Phân tích video/audio đa phương thức (Multimodal File API) đọc hiểu nội dung thật.
    3. Nhận diện mở đầu, kết thúc, quảng cáo chèn giữa phim (Opening/Ending/Ads).
    4. Thẩm định và chọn khung hình Thumbnail có khuôn mặt biểu cảm kịch tính nhất.
    5. Tuyệt đối KHÔNG sử dụng kịch bản mẫu hay cơ chế giả mạo.
    """

    _cached_client: Optional[genai.Client] = None
    _cached_model: Optional[str] = None
    TRANSIENT_BACKOFF_SECONDS: Tuple[int, int, int] = (15, 30, 60)

    @staticmethod
    def is_auth_error(err: Any) -> bool:
        """Kiểm tra lỗi trả về có phải lỗi xác thực / phân quyền API key (401/403) hay không."""
        if isinstance(err, GeminiAuthError):
            return True
        msg = str(err or "").lower()
        auth_indicators = (
            "401",
            "403",
            "unauthenticated",
            "permission_denied",
            "api key not valid",
            "api_key_invalid",
            "access_token_type_unsupported",
            "invalid api key",
            "api key expired",
            "chưa cấu hình gemini_api_key",
        )
        return any(tok in msg for tok in auth_indicators)

    @staticmethod
    def is_transient_overload_error(err: Any) -> bool:
        """Kiểm tra lỗi trả về có phải lỗi quá tải / giới hạn tạm thời từ Gemini API hay không."""
        if isinstance(err, GeminiTransientError):
            return True
        if GeminiClient.is_auth_error(err):
            return False
        msg = str(err or "").lower()
        cdn_or_non_gemini_markers = (
            ".m3u8",
            "ts_segment",
            "http_status_404",
            "tải tập",
            "lzv34",
            "ffzy",
            "video/mp4",
        )
        if any(cm in msg for cm in cdn_or_non_gemini_markers):
            return False
        transient_indicators = (
            "503",
            "unavailable",
            "high demand",
            "overloaded",
            "429",
            "resource_exhausted",
            "504",
            "deadline_exceeded",
            "spikes in demand",
            "temporarily unavailable",
            "too many requests",
        )
        return any(tok in msg for tok in transient_indicators)

    @classmethod
    def is_gemini_auth_exception(cls, err: Any) -> bool:
        """Nhận diện chắc chắn lỗi xác thực thuộc về Gemini API (tránh nhầm với HTTP 403 của CDN phim)."""
        if isinstance(err, GeminiAuthError):
            return True
        msg = str(err or "").lower()
        strong_markers = (
            "api key not valid",
            "api_key_invalid",
            "access_token_type_unsupported",
            "generativelanguage.googleapis.com",
            "chưa cấu hình gemini_api_key",
            "lỗi xác thực gemini api key",
            "kết nối bất kỳ model gemini",
        )
        if any(m in msg for m in strong_markers):
            return True
        if cls.is_auth_error(msg) and ("gemini" in msg or "api key" in msg or "google" in msg):
            return True
        return False

    @classmethod
    def is_gemini_transient_exception(cls, err: Any) -> bool:
        """Nhận diện chắc chắn lỗi quá tải tạm thời thuộc về Gemini API."""
        if isinstance(err, GeminiTransientError):
            return True
        if isinstance(err, GeminiAuthError) or cls.is_gemini_auth_exception(err):
            return False
        return cls.is_transient_overload_error(err)

    @classmethod
    def verify_api_key_preflight(cls) -> Tuple[bool, str]:
        """
        Kiểm tra nhanh kết nối Gemini API Key ngay lúc khởi động (Fail-Fast).
        Trả về (True, working_model) nếu hợp lệ; ném GeminiAuthError nếu toàn bộ keys lỗi xác thực.
        """
        cls._cached_client = None
        cls._cached_model = None
        _, working_model = cls.get_client_and_model()
        return True, working_model

    @classmethod
    def get_client_and_model(cls) -> Tuple[genai.Client, str]:
        """Khởi tạo client và tự động dò model Flash hoạt động thực tế."""
        if cls._cached_client and cls._cached_model:
            return cls._cached_client, cls._cached_model

        api_keys = Settings.GEMINI_API_KEYS
        if not api_keys:
            env_keys = os.getenv("GEMINI_API_KEYS") or os.getenv("GEMINI_API_KEY") or ""
            api_keys = [k.strip() for k in env_keys.split(",") if k.strip()]
        if not api_keys:
            raise GeminiAuthError("LỖI: Chưa cấu hình GEMINI_API_KEY trong .env! Vui lòng cấu hình key hợp lệ.")

        last_error = None
        saw_non_auth_error = False
        saw_transient_error = False
        saw_fatal_non_transient_error = False
        for key_idx, key in enumerate(api_keys):
            key = key.strip()
            if not key:
                continue
            # Đồng bộ key sạch (đã loại bỏ \r\n) vào env để google-genai SDK không đọc nhầm bản thô
            os.environ["GEMINI_API_KEY"] = key
            os.environ["GOOGLE_API_KEY"] = key
            try:
                client = genai.Client(
                    api_key=key,
                    http_options=types.HttpOptions(
                        api_version="v1beta",
                        headers={"x-goog-api-key": key},
                        timeout=60000
                    )
                )
                # Dò danh sách model khả dụng từ Google AI Studio
                candidates = [
                    "gemini-3.1-flash-lite",
                    "gemini-3.5-flash-lite",
                    "gemini-flash-lite-latest",
                    "gemini-3.5-flash",
                    "gemini-3-flash-preview",
                    "gemini-3.7-flash",
                    "gemini-3.8-flash"
                ]

                working_model = None
                for cand in candidates:
                    try:
                        resp = client.models.generate_content(
                            model=cand,
                            contents="Ping. Reply with 1 word: OK",
                            config=types.GenerateContentConfig(temperature=0.1)
                        )
                        if resp.text and "OK" in resp.text.upper():
                            working_model = cand
                            break
                    except Exception as e_cand:
                        err_msg = str(e_cand).lower()
                        print(f"[GeminiClient] Thử model {cand} chưa thành công: {err_msg[:80]}...")
                        last_error = e_cand
                        if cls.is_auth_error(e_cand):
                            # Key lỗi 401/403 -> Fail-fast sang key kế tiếp ngay lập tức
                            break
                        saw_non_auth_error = True
                        if cls.is_transient_overload_error(e_cand):
                            saw_transient_error = True
                        else:
                            saw_fatal_non_transient_error = True
                        continue

                if working_model:
                    cls._cached_client = client
                    cls._cached_model = working_model
                    print(f"======================================================================")
                    print(f"[GeminiClient] Kết nối Gemini API thành công (Key #{key_idx+1})")
                    print(f"[GeminiClient] Model đang hoạt động: {working_model}")
                    print(f"======================================================================")
                    return client, working_model

            except Exception as e_key:
                last_error = e_key
                if not cls.is_auth_error(e_key):
                    saw_non_auth_error = True
                    if cls.is_transient_overload_error(e_key):
                        saw_transient_error = True
                    else:
                        saw_fatal_non_transient_error = True

        if last_error is not None and cls.is_auth_error(last_error) and not saw_non_auth_error:
            raise GeminiAuthError(f"LỖI XÁC THỰC GEMINI API KEY: Toàn bộ API key đều bị từ chối ({last_error})")
        if saw_transient_error and not saw_fatal_non_transient_error:
            raise GeminiTransientError(f"LỖI QUÁ TẢI GEMINI: Toàn bộ model đang quá tải (503/429/504): {last_error}")
        raise RuntimeError(f"LỖI: Không thể kết nối bất kỳ model Gemini Flash nào! Chi tiết lỗi: {last_error}")

    @classmethod
    def make_draft_video(cls, source_video: str, output_draft: str, duration_sec: Optional[float] = None) -> str:
        """
        Nén bản nháp siêu nhẹ của video (360p, 2fps, audio 64k mono)
        để gửi nhanh qua Gemini Multimodal File API.
        """
        cmd = [
            "ffmpeg", "-y",
            "-i", source_video
        ]
        if duration_sec:
            cmd.extend(["-t", str(duration_sec)])

        cmd.extend([
            "-vf", "scale=-2:360,fps=2",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32",
            "-c:a", "aac", "-b:a", "64k", "-ac", "1",
            output_draft
        ])
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if res.returncode != 0 or not os.path.exists(output_draft):
            raise RuntimeError(f"Lỗi tạo bản nháp video cho Gemini Multimodal: {source_video}")

        size_mb = os.path.getsize(output_draft) / (1024 * 1024)
        print(f"[GeminiClient] Đã tạo bản nháp nhẹ: {size_mb:.2f} MB ({output_draft})")
        return output_draft

    @classmethod
    def build_continuity_prompt_block(
        cls,
        story_bible: Optional[Any] = None,
        previous_summary: str = "",
    ) -> str:
        """
        Tạo block `HỒ SƠ NHÂN VẬT ĐÃ KHÓA (BẮT BUỘC TUÂN THỦ)` và `KẾT THÚC CHƯƠNG TRƯỚC`
        để tiêm vào prompt Gemini từ Chương 2 trở đi (KHÔNG bị cắt ngắn 300 ký tự).
        """
        characters: List[Dict[str, str]] = []
        last_ending = ""
        rolling_sum = ""

        if story_bible is not None:
            if isinstance(story_bible, dict):
                raw_chars = story_bible.get("characters") or []
                if isinstance(raw_chars, list):
                    characters = [c for c in raw_chars if isinstance(c, dict) and c.get("name")]
                elif isinstance(story_bible.get("character_registry"), dict):
                    for k, v in story_bible["character_registry"].items():
                        if isinstance(v, dict):
                            characters.append({
                                "name": v.get("name") or k,
                                "gender_pronoun": v.get("gender_pronoun") or v.get("pronoun") or "",
                                "role": v.get("role") or "",
                                "alignment": v.get("alignment") or "trung lập",
                                "status": v.get("status") or "còn sống",
                            })
                last_ending = str(story_bible.get("last_chapter_ending") or "").strip()
                rolling_sum = str(story_bible.get("rolling_summary") or "").strip()
            else:
                if hasattr(story_bible, "characters"):
                    characters = list(getattr(story_bible, "characters") or [])
                last_ending = str(getattr(story_bible, "last_chapter_ending", "") or "").strip()
                rolling_sum = str(getattr(story_bible, "rolling_summary", "") or "").strip()

        lines: List[str] = []
        if characters:
            lines.append("HỒ SƠ NHÂN VẬT ĐÃ KHÓA (BẮT BUỘC TUÂN THỦ):")
            for c in characters:
                cname = c.get("name", "")
                pronoun = c.get("gender_pronoun") or c.get("pronoun") or "tên riêng"
                role = c.get("role") or "Nhân vật"
                align = c.get("alignment") or "trung lập"
                status = c.get("status") or "còn sống"
                lines.append(
                    f"- {cname} | xưng hô: '{pronoun}' | vai trò: {role} | phe: {align} | trạng thái: {status}"
                )
            lines.append(
                "QUY TẮC KHÓA CỨNG NHÂN VẬT:\n"
                "  + Bắt buộc gọi ĐÚNG NGUYÊN VĂN từng chữ tên nhân vật trong danh sách đã khóa (CẤM tự biến thể âm Hán-Việt như Chu->Châu, Quát->Khoát/Khắc, Thâm->Thầm).\n"
                "  + Giữ nguyên phe (alignment) và vai trò (role) đã khóa; TUYỆT ĐỐI KHÔNG tự suy diễn đảo vai nạn nhân thành chủ mưu hoặc ngược lại.\n"
                "  + TUYỆT ĐỐI KHÔNG làm sống lại nhân vật đã có trạng thái 'đã chết'."
            )

        ending_text = last_ending or (rolling_sum[-400:] if rolling_sum else "") or (previous_summary[:400] if previous_summary else "")
        if ending_text:
            lines.append(f"\nKẾT THÚC CHƯƠNG TRƯỚC:\n{ending_text}")
            lines.append(
                "QUY TẮC NỐI MẠCH CHƯƠNG:\n"
                "  + Viết nối tiếp NGAY SAU `KẾT THÚC CHƯƠNG TRƯỚC`, KHÔNG kể lại tình tiết đã xảy ra ở cuối chương trước và không lùi thời gian mạch truyện."
            )

        return "\n".join(lines)

    @classmethod
    def build_multimodal_prompt(
        cls,
        drama_title: str,
        v_dur: float,
        episode_index: int = 1,
        total_episodes: int = 1,
        previous_summary: str = "",
        target_duration_sec: Optional[float] = None,
        is_first: Optional[bool] = None,
        is_last: Optional[bool] = None,
        story_bible: Optional[Any] = None,
    ) -> str:
        """Tạo prompt phân tích video đa phương thức cho Gemini (tiêm đầy đủ Story Bible từ Chương 2+)."""
        ending_hint = max(30.0, v_dur - 50.0)

        if target_duration_sec and target_duration_sec > 10.0:
            target_words = int(target_duration_sec * 2.7)
            min_blocks = max(4, min(25, int(target_duration_sec / 35.0)))
            max_blocks = max(min_blocks + 2, min(32, int(target_duration_sec / 20.0)))
            budget_instruction = (
                f"- ĐẶT MỤC TIÊU NÉN CHUẨN TOÀN BỘ: Phần này cần được nén thành khoảng {target_duration_sec:.1f} giây video review "
                f"(toàn bộ kịch bản phần này có khoảng {target_words} từ tiếng Việt, chia thành {min_blocks} đến {max_blocks} phân đoạn narration_blocks)."
            )
        else:
            budget_instruction = (
                "- ĐẶT MỤC TIÊU NÉN CHUẨN 35% – 45%: BẮT BUỘC chia phần phim thành đúng 10 ĐẾN 14 PHÂN ĐOẠN REVIEW CHI TIẾT "
                "(narration_blocks), tổng thời lượng review đạt khoảng 3.5 đến 4.5 phút (tương đương toàn bộ kịch bản có từ 550 đến 700 từ)."
            )

        is_first_part = (episode_index == 1) if is_first is None else is_first
        is_last_part = (episode_index == total_episodes) if is_last is None else is_last

        continuity_section = ""
        if is_first_part:
            flow_instruction = (
                "- MỞ ĐẦU HOOK 5-7 GIÂY (CẤM CHÀO KÊNH Ở 00:00): TUYỆT ĐỐI KHÔNG chào hỏi kiểu 'Chào mừng quý khán giả đến với kênh Mèo Phim / Cool Mèo Phim'.\n"
                "  BẮT BUỘC mở đầu ngay giây 00:00 (phân đoạn 1) bằng 1-2 câu HOOK gây tò mò/sốc nhất của bộ phim (dài khoảng 15-25 từ, đọc trong 5-7 giây), "
                "sau đó chuyển mượt ngay vào diễn biến mở đầu phim."
            )
        else:
            continuity_block = cls.build_continuity_prompt_block(
                story_bible=story_bible,
                previous_summary=previous_summary,
            )
            continuity_section = f"\n{continuity_block}\n" if continuity_block else ""
            flow_instruction = (
                f"- MẠCH TRUYỆN LIỀN MẠCH (Phần {episode_index}/{total_episodes}): "
                "TUYỆT ĐỐI KHÔNG chào hỏi lại, KHÔNG nhắc tên kênh hay kêu gọi like/sub. "
                "Vào thẳng ngay tình tiết mới nối tiếp ngay sau KẾT THÚC CHƯƠNG TRƯỚC một cách liền mạch!"
            )

        if is_last_part:
            ending_instruction = (
                "- LỜI KẾT TRỌN BỘ: Vì đây là phần kết thúc toàn bộ phim và video Outro phía sau đã có sẵn giọng đọc kêu gọi Like & Đăng ký kênh, "
                "ở cuối phân đoạn cuối cùng CHỈ viết 1 câu chốt trọn vẹn cái kết số phận các nhân vật, TUYỆT ĐỐI KHÔNG lặp lại câu kêu gọi "
                "'hãy bấm like và đăng ký kênh...' và TUYỆT ĐỐI KHÔNG nói 'hẹn gặp lại ở tập tiếp theo'!"
            )
        else:
            ending_instruction = (
                "- CÂU DẪN TÒ MÒ (CLIFFHANGER) CUỐI CHƯƠNG: TUYỆT ĐỐI CẤM các câu ngắt mạch kiểu 'Hãy cùng theo dõi diễn biến tiếp theo', 'tập sau sẽ rõ'. "
                "Thay vào đó, câu cuối chương này PHẢI là một câu dẫn gợi tò mò kịch tính (cliffhanger tự nhiên) nối thẳng mượt mà sang biến cố ở chương kế tiếp!"
            )

        return f"""
Bạn là Tổng Biên Tập Review Phim kiêm Chuyên gia Hậu kỳ Video chuyên nghiệp của kênh Cool Mèo Phim (@CoolMeoPhim).
Bạn vừa nhận được video bản nháp của tập phim có tên gốc là: '{drama_title}' (Tập {episode_index}/{total_episodes}).
THÔNG SỐ QUAN TRỌNG:
- Video này có tổng thời lượng chính xác là {v_dur:.1f} giây ({v_dur/60:.1f} phút).
- MỌI mốc thời gian trong JSON BẮT BUỘC nằm trong khoảng [0.0, {v_dur:.1f}]. CẤM TUYỆT ĐỐI bịa mốc thời gian vượt quá {v_dur:.1f}s!
{continuity_section}
HÃY XEM KỸ TỪNG GIÂY CỦA VIDEO, NGHE THOẠI TIẾNG TRUNG VÀ ĐỌC PHỤ ĐỀ TRUNG GỐC ĐỂ THỰC HIỆN CÁC NHIỆM VỤ SAU:

1. DỊCH TIÊU ĐỀ & TIÊU ĐỀ THUMBNAIL:
   - vietnamese_title: Dịch tên phim '{drama_title}' sang Tiếng Việt chuẩn xác, hấp dẫn, đậm chất phim ảnh (ví dụ: 'Song Thù Cung Lan Mộng'). XÓA MỌI HẬU TỐ '- Tập 1'.
   - thumbnail_title: 3 ĐẾN 5 TỪ IN HOA GIẬT GÂN, ĐÚNG CHÍNH TẢ TIẾNG VIỆT 100% (ví dụ: 'HAI CHỊ EM XUYÊN KHÔNG', 'SỰ THẬT KINH HOÀNG'). TUYỆT ĐỐI KHÔNG VIẾT SAI CHÍNH TẢ!
   - TUYỆT ĐỐI 100% TIẾNG VIỆT, KHÔNG CHỨA BẤT KỲ KÝ TỰ CHỮ HÁN NÀO.

2. PHÁT HIỆN ĐOẠN CẦN CẮT BỎ (skip_ranges):
   - Đánh dấu chính xác mốc thời gian [start_sec, end_sec] của:
     a) Opening Credits (đoạn nhạc dạo mở đầu, giới thiệu diễn viên/đạo diễn, thường từ 0s đến 35–45s).
     b) Ending Credits (nhạc kết, danh đề chạy chữ ở cuối tập, thường khoảng 45-60s cuối video từ giây {ending_hint:.1f} đến {v_dur:.1f}). Ghi chính xác mốc này để cắt bỏ hoàn toàn!
     c) MÀN HÌNH CHUYỂN TẬP / TITLE CARDS: Các đoạn màn hình đen hoặc bảng chữ ghi số tập (như '第一集', '第二集', '第1集', 'Tập 1', 'Tập 2'...) xuất hiện ở đầu hoặc giữa phim. BẮT BUỘC đánh dấu chính xác vào skip_ranges với reason 'title_card' để cắt bỏ triệt để!
     d) MỌI ĐOẠN QUẢNG CÁO CHÈN GIỮA PHIM (quảng cáo đồ ăn bim bim, app, web cờ bạc, mã QR hoặc cảnh diễn viên hiện đại lạc quẻ).

3. SỔ NHỚ CỐT TRUYỆN & KHÓA NHÂN VẬT (character_glossary & character_registry & rolling_summary & last_chapter_ending):
   - Nhận diện đúng các nhân vật chính xuất hiện trong tập phim, chuyển tên tiếng Trung sang Tên Hán Việt chuẩn xác.
   - BẮT BUỘC khai báo đầy đủ vào `character_registry`: giới tính (`nam` hoặc `nữ`), đại từ nhân xưng khóa cứng (`cô`/`anh`/`bà`/`ông`), vai trò (`role`), phe (`alignment`: `"chính diện"` | `"phản diện"` | `"trung lập"`), và trạng thái (`status`: `"còn sống"` | `"đã chết"` | `"mất tích"` | `"bị bắt"`).
   - rolling_summary: Tóm tắt diễn biến thật của tập phim theo góc nhìn NGHIÊM TÚC, kịch tính, hấp dẫn. TUYỆT ĐỐI CẤM dùng từ lóng cợt nhả cho các tình tiết tai nạn, đau thương, cái chết!
   - last_chapter_ending: Tóm tắt 1-2 câu NGẮN GỌN, CHÍNH XÁC trạng thái kết thúc của chương này (ai vừa qua đời/bị bắt/được cứu, bí mật nào vừa lộ) để chương sau viết nối tiếp chuẩn xác.

4. KỊCH BẢN REVIEW TIẾNG DẪN HÌNH CHI TIẾT:
   {budget_instruction}
   {flow_instruction}
   {ending_instruction}
   - PHONG CÁCH KỂ CHUYỆN CUỐN HÚT: Viết câu văn ngắn gọn, sắc nét, giàu nhịp điệu cao trào thay vì tóm tắt đều đều kiểu văn bản. Mỗi phân đoạn review khoảng 35 đến 50 từ tiếng Việt, kể sống động hành động, xung đột, lời thoại đắt giá và cú lật cảm xúc.
   - BẮT BUỘC KHỚP CẢNH 1-1: Mỗi phân đoạn phải có `source_clip_ranges` là khoảng thời gian [start, end] trong video gốc của chính cảnh đó. CẤM TUYỆT ĐỐI lấy hình ảnh rơi vào đoạn Ending Credits ({ending_hint:.1f}s đến {v_dur:.1f}s) hoặc đoạn Title Cards!
   - Lời đọc 100% bằng Tiếng Việt chuẩn ngữ pháp, xưng hô ngôi thứ ba, KHÔNG chứa chữ Hán, KHÔNG lặp câu vô nghĩa. CẤM TUYỆT ĐỐI lỗi lặp tên nhân vật với chính mình trong cùng câu (như 'Lâm Long và Lâm Long...', 'Lâm Long tiết lộ với Lâm Long...').
   - CHUẨN PHÁT THANH TRUYỀN HÌNH: Dùng câu văn giàu cảm xúc, đúng ngữ pháp. Tránh dùng các từ nhạy cảm dễ bị hệ thống giọng đọc chặn như 'kết thúc cuộc đời', 'đâm nát', 'chém giết' (thay bằng 'qua đời', 'va chạm mạnh', 'hư hỏng nặng', 'nguy cấp').

Trả về duy nhất định dạng JSON chuẩn:
{{
  "vietnamese_title": "Tên tiếng Việt chuẩn",
  "thumbnail_title": "3 ĐẾN 5 TỪ IN HOA GIẬT GÂN",
  "rolling_summary": "Tóm tắt cốt truyện tập này theo văn phong nghiêm túc...",
  "last_chapter_ending": "1-2 câu chốt chính xác trạng thái kết thúc chương này...",
  "character_glossary": {{
    "Tên_Gốc_Trung": "Tên_Hán_Việt"
  }},
  "character_registry": {{
    "Tên_Hán_Việt": {{"gender": "nữ", "pronoun": "cô", "role": "Nữ chính", "alignment": "chính diện", "status": "còn sống"}}
  }},
  "skip_ranges": [
    {{"start_sec": 0.0, "end_sec": 35.0, "reason": "opening_credits"}},
    {{"start_sec": {ending_hint:.1f}, "end_sec": {v_dur:.1f}, "reason": "ending_credits"}}
  ],
  "narration_blocks": [
    {{
      "block_index": 1,
      "source_clip_ranges": [{{"start": 35.0, "end": 75.0}}],
      "script": "Lời bình review chi tiết phân đoạn 1..."
    }}
  ]
}}
"""

    @classmethod
    def analyze_movie_multimodal(
        cls,
        source_video: str,
        drama_title: str,
        tmp_dir: str,
        episode_index: int = 1,
        total_episodes: int = 1,
        previous_summary: str = "",
        target_duration_sec: Optional[float] = None,
        is_first: Optional[bool] = None,
        is_last: Optional[bool] = None,
        story_bible: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Gửi bản nháp video qua Gemini File API để AI trực tiếp xem hình, nghe thoại
        và đọc phụ đề tiếng Trung gốc của phim.
        Hỗ trợ điều phối mạch truyện liền mạch (Seamless Story Flow) và Dynamic Budget cho Review Trọn Bộ:
        - Phần 1: Có lời chào thương hiệu mở đầu.
        - Phần 2..N: Tiêm đầy đủ Story Bible (nhân vật đã khóa + kết thúc chương trước), không lặp lại tình tiết.
        - Phần N (cuối): Có lời kết trọn bộ, tuyệt đối không nói 'hẹn tập tiếp theo'.
        """
        client, model_name = cls.get_client_and_model()

        draft_video = os.path.join(tmp_dir, f"gemini_multimodal_draft_ep{episode_index}.mp4")
        cls.make_draft_video(source_video, draft_video)

        # Lấy thời lượng thực tế của source_video
        dur_cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", source_video]
        try:
            r_dur = subprocess.run(dur_cmd, capture_output=True, text=True, timeout=10)
            v_dur = float(r_dur.stdout.strip() or 600.0)
        except Exception:
            v_dur = 600.0

        print(f"[GeminiClient] Đang tải bản nháp video tập {episode_index}/{total_episodes} lên Gemini File API...")
        uploaded_file = None
        for up_attempt in range(len(cls.TRANSIENT_BACKOFF_SECONDS) + 1):
            try:
                uploaded_file = client.files.upload(file=draft_video)
                break
            except Exception as e_up:
                if cls.is_auth_error(e_up):
                    cls._cached_client = None
                    cls._cached_model = None
                    raise GeminiAuthError(f"LỖI XÁC THỰC GEMINI API KEY khi tải file: {e_up}") from e_up
                if cls.is_transient_overload_error(e_up):
                    if up_attempt < len(cls.TRANSIENT_BACKOFF_SECONDS):
                        wait_s = cls.TRANSIENT_BACKOFF_SECONDS[up_attempt]
                        print(f"[GeminiClient] Upload File API quá tải ({e_up}). Đợi giãn cách {wait_s}s trước khi thử lại...")
                        time.sleep(wait_s)
                        continue
                    raise GeminiTransientError(f"LỖI QUÁ TẢI GEMINI (File upload 503/429/504): {e_up}") from e_up
                raise
        if uploaded_file is None:
            raise GeminiTransientError("LỖI QUÁ TẢI GEMINI: Không thể tải bản nháp lên File API.")
        print(f"[GeminiClient] File ID: {uploaded_file.name}. Đang đợi xử lý...")

        try:
            # Chờ file sẵn sàng
            while uploaded_file.state == types.FileState.PROCESSING:
                time.sleep(2)
                try:
                    uploaded_file = client.files.get(name=uploaded_file.name)
                except Exception as e_poll:
                    if cls.is_transient_overload_error(e_poll):
                        time.sleep(cls.TRANSIENT_BACKOFF_SECONDS[0])
                        continue
                    raise

            if uploaded_file.state != types.FileState.ACTIVE:
                raise RuntimeError(f"Lỗi tải video lên Gemini: File ở trạng thái {uploaded_file.state}")

            print(f"[GeminiClient] File đã sẵn sàng. Gemini ({model_name}) đang xem phim & phân tích kịch bản...")

            prompt = cls.build_multimodal_prompt(
                drama_title=drama_title,
                v_dur=v_dur,
                episode_index=episode_index,
                total_episodes=total_episodes,
                previous_summary=previous_summary,
                target_duration_sec=target_duration_sec,
                is_first=is_first,
                is_last=is_last,
                story_bible=story_bible,
            )
            candidate_models = [model_name, "gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-3.5-flash", "gemini-3-flash-preview"]
            seen = set()
            models_to_try = [m for m in candidate_models if not (m in seen or seen.add(m))]

            resp = None
            last_err = None
            saw_transient_error = False
            last_transient_err = None
            for m_idx, m_try in enumerate(models_to_try):
                # Model chính dùng đầy đủ bậc backoff (15s -> 30s -> 60s); các model dự phòng giãn 15s -> 30s
                max_attempts = 4 if m_idx == 0 else 2
                for attempt in range(max_attempts):
                    try:
                        print(f"[GeminiClient] Gọi model {m_try} xem phim & phân tích (Lần thử #{attempt+1})...")
                        resp = client.models.generate_content(
                            model=m_try,
                            contents=[
                                uploaded_file,
                                prompt
                            ],
                            config=types.GenerateContentConfig(
                                response_mime_type="application/json",
                                temperature=0.4
                            )
                        )
                        if resp and resp.text:
                            break
                    except Exception as e_gen:
                        last_err = e_gen
                        print(f"[GeminiClient] Model {m_try} gặp lỗi: {e_gen}")
                        if cls.is_auth_error(e_gen):
                            cls._cached_client = None
                            cls._cached_model = None
                            raise GeminiAuthError(f"LỖI XÁC THỰC GEMINI API KEY khi gọi model {m_try}: {e_gen}") from e_gen
                        if cls.is_transient_overload_error(e_gen):
                            saw_transient_error = True
                            last_transient_err = e_gen
                            if attempt < max_attempts - 1:
                                backoff_idx = min(attempt, len(cls.TRANSIENT_BACKOFF_SECONDS) - 1)
                                wait_sec = cls.TRANSIENT_BACKOFF_SECONDS[backoff_idx]
                                print(f"[GeminiClient] ⏳ Gemini quá tải tạm thời (503/429/504) trên {m_try}. Đợi giãn cách {wait_sec}s rồi thử lại...")
                                time.sleep(wait_sec)
                            continue
                        else:
                            break
                if resp and resp.text:
                    break

            if not resp or not resp.text:
                if (last_err and cls.is_transient_overload_error(last_err)) or saw_transient_error:
                    raise GeminiTransientError(
                        f"LỖI QUÁ TẢI GEMINI (503/429/504) sau khi thử toàn bộ model & backoff giãn cách: {last_transient_err or last_err}"
                    ) from (last_transient_err or last_err)
                raise RuntimeError(f"LỖI: Gọi Gemini phân tích video thất bại sau khi thử các model: {last_err}")

            text = resp.text.strip()
            if text.startswith("```json"):
                text = text[7:]
            if text.startswith("```"):
                text = text[3:]
            if text.endswith("```"):
                text = text[:-3]
            text = text.strip()

            data = json.loads(text)
            if isinstance(data, list):
                if len(data) > 0 and isinstance(data[0], dict):
                    if "vietnamese_title" in data[0] or "narration_blocks" in data[0]:
                        data = data[0]
                    else:
                        data = {
                            "vietnamese_title": drama_title,
                            "thumbnail_title": "SỰ THẬT KINH HOÀNG",
                            "narration_blocks": data
                        }
                else:
                    data = {"narration_blocks": []}

            print(f"[GeminiClient] ✅ Phân tích phim thành công! Tiêu đề Việt: {data.get('vietnamese_title')}")
            print(f"[GeminiClient] Phát hiện {len(data.get('skip_ranges', []))} đoạn quảng cáo/credits cần cắt bỏ.")
            print(f"[GeminiClient] Biên soạn {len(data.get('narration_blocks', []))} khối Tiếng Dẫn Hình.")
            return data

        finally:
            try:
                client.files.delete(name=uploaded_file.name)
                print(f"[GeminiClient] Đã dọn dẹp file tạm trên Gemini: {uploaded_file.name}")
            except Exception:
                pass
            if os.path.exists(draft_video):
                try: os.remove(draft_video)
                except Exception: pass

    @classmethod
    def select_best_thumbnail_frame(
        cls,
        candidate_frame_paths: List[str],
        story_context: Optional[Dict[str, Any]] = None
    ) -> Tuple[int, str, float]:
        """
        Dùng Gemini Vision để thẩm định 6-8 khung hình ứng viên,
        ưu tiên tuyệt đối khung hình có khuôn mặt NHÂN VẬT CHÍNH trẻ/nổi bật xuất hiện nhiều nhất, biểu cảm rõ nét,
        tránh chọn nhân vật phụ thoáng qua.
        Đồng thời ước lượng chính xác tọa độ tâm khuôn mặt (face_cx_ratio) để crop ảnh dọc 9:16 chuẩn xác.
        """
        if not candidate_frame_paths:
            raise RuntimeError("Danh sách khung hình ứng viên rỗng!")

        client, model_name = cls.get_client_and_model()

        ctx_hint = ""
        if isinstance(story_context, dict):
            title_h = story_context.get("vietnamese_title") or story_context.get("series_title") or ""
            reg_h = story_context.get("character_registry") or {}
            main_chars = []
            if isinstance(reg_h, dict):
                for cname, info in list(reg_h.items())[:4]:
                    if isinstance(info, dict):
                        main_chars.append(f"{cname} ({info.get('gender', '')}, {info.get('role', '')})")
            sum_h = str(story_context.get("rolling_summary", ""))[:350]
            if title_h or main_chars or sum_h:
                ctx_hint = (
                    f"\nBỐI CẢNH PHIM '{title_h}': Nhân vật chính: {', '.join(main_chars) or 'Chưa liệt kê rõ'}. "
                    f"Tóm tắt ngắn: {sum_h}\n"
                )

        images = []
        prompt_parts = [
            "Bạn là chuyên gia thiết kế Thumbnail YouTube triệu view cho kênh phim. "
            "Dưới đây là các khung hình được trích xuất từ các cảnh sạch của phim."
            f"{ctx_hint}\n"
            "Hãy đánh giá từng ảnh và CHỌN DUY NHẤT 1 KHUNG HÌNH TỐT NHẤT theo thứ tự ưu tiên nghiêm ngặt:\n"
            "1. ƯU TIÊN SỐ 1 — NHÂN VẬT CHÍNH NỔI BẬT: Chọn khung hình có KHUÔN MẶT NHÂN VẬT CHÍNH trẻ trung/nổi bật xuất hiện xuyên suốt trung tâm phim (nam chính / nữ chính), ánh mắt sắc nét và biểu cảm kịch tính (tức giận, bất ngờ, quyết đoán, đối đầu). TUYỆT ĐỐI TRÁNH chọn nhân vật phụ thoáng qua, quần chúng, hoặc vai phụ mờ nhạt nếu trong các ứng viên có ảnh rõ mặt nhân vật chính!\n"
            "2. RÕ MẶT & BỐ CỤC ĐẸP: Nửa thân trên hoặc cận mặt rõ nét, ánh sáng tốt, KHÔNG quay lưng, KHÔNG nhòe chuyển động, KHÔNG chỉ thấy chân/đồ vật.\n"
            "3. ƯỚC LƯỢNG TỌA ĐỘ TÂM KHUÔN MẶT NHÂN VẬT CHÍNH (theo chiều ngang từ 0.0 mép trái đến 1.0 mép phải).\n"
            "4. Trả về JSON: {\"selected_index\": <chỉ số từ 0 đến N-1>, \"reason\": \"lý do chọn nhân vật chính\", \"face_cx_ratio\": <float từ 0.1 đến 0.9>}\n"
        ]

        for idx, p in enumerate(candidate_frame_paths):
            try:
                img = Image.open(p)
                prompt_parts.append(f"Khung hình chỉ số {idx}:")
                prompt_parts.append(img)
            except Exception as e:
                print(f"[GeminiClient] Lỗi đọc ảnh {p}: {e}")

        candidate_models = [model_name, "gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-3.5-flash", "gemini-3-flash-preview"]
        seen = set()
        models_to_try = [m for m in candidate_models if not (m in seen or seen.add(m))]

        resp = None
        for m_try in models_to_try:
            try:
                resp = client.models.generate_content(
                    model=m_try,
                    contents=prompt_parts,
                    config=types.GenerateContentConfig(response_mime_type="application/json")
                )
                if resp and resp.text:
                    break
            except Exception as e_vis:
                print(f"[GeminiClient] Gemini Vision {m_try} lỗi: {e_vis}")
                time.sleep(2)

        try:
            res_json = json.loads(resp.text.strip())
            sel_idx = int(res_json.get("selected_index", 0))
            face_ratio = float(res_json.get("face_cx_ratio", 0.5))
            face_ratio = max(0.1, min(0.9, face_ratio))
            if 0 <= sel_idx < len(candidate_frame_paths):
                print(f"[GeminiClient] Đã chọn khung hình #{sel_idx} làm Thumbnail (face_cx_ratio={face_ratio:.2f}): {res_json.get('reason')}")
                return sel_idx, candidate_frame_paths[sel_idx], face_ratio
        except Exception:
            pass

        return 0, candidate_frame_paths[0], 0.5

    @classmethod
    def generate_cinematic_thumbnail_bg(
        cls,
        story_bible: Dict[str, Any],
        reference_frame_path: str,
        aspect_ratio: str = "16:9",
        output_path: Optional[str] = None,
        face_cx_ratio: float = 0.5
    ) -> Image.Image:
        """
        Tạo ảnh nền điện ảnh chuẩn kênh triệu view từ khung hình phim RAW thật:
        - Mặc định: Dùng khung hình RAW thật + Cinematic Color Grading (UnsharpMask, Contrast, Warm highlight)
                    + Bố cục Trái–Phải (Cinema Split cho khung dọc, Mirroring cho khung ngang) chống đè mặt 100%.
        - Chỉ gọi Gemini Image API nếu cờ ENABLE_PAID_AI_THUMBNAIL=true trong môi trường.
        - Hoàn toàn KHÔNG dùng bên thứ ba kém chất lượng hay ép watermark.
        """
        title = story_bible.get("vietnamese_title") or story_bible.get("series_title", "Drama")
        summary = str(story_bible.get("rolling_summary", ""))[:600]

        target_w, target_h = (1280, 720) if aspect_ratio == "16:9" else (720, 1280)

        ai_generated_image = None
        enable_paid_ai = os.getenv("ENABLE_PAID_AI_THUMBNAIL", "false").lower() in ("true", "1")

        if enable_paid_ai:
            try:
                client, flash_model = cls.get_client_and_model()
                prompt_draft = (
                    f"Write a 1-paragraph ultra-detailed cinematic movie poster image prompt in English for the drama '{title}'.\n"
                    f"Story context: {summary}\n\n"
                    f"COMPOSITION RULES:\n"
                    f"- Aspect ratio: {aspect_ratio}\n"
                    f"- For 16:9: The main character is on the LEFT side of frame (left 45%), facing viewer with intense dramatic expression. "
                    f"The right 45% of frame MUST be dark warm bokeh negative space for text overlay.\n"
                    f"- For 9:16: Character in upper two-thirds. Bottom 38% dark warm bokeh negative space.\n"
                    f"- ABSOLUTELY NO TEXT, NO LETTERS, NO SUBTITLES, NO WATERMARKS, NO LOGOS."
                )
                resp_p = client.models.generate_content(model=flash_model, contents=prompt_draft)
                image_prompt = resp_p.text.strip() if resp_p and resp_p.text else ""

                image_candidates = ["gemini-2.5-flash-image", "gemini-3.1-flash-image", "gemini-3-pro-image"]
                for img_m in image_candidates:
                    try:
                        res_img = client.models.generate_content(model=img_m, contents=image_prompt)
                        if res_img and res_img.candidates:
                            for p in res_img.candidates[0].content.parts:
                                if hasattr(p, "inline_data") and p.inline_data:
                                    img_bytes = p.inline_data.data
                                    ai_generated_image = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
                                    print(f"[GeminiClient] ✅ AI tạo ảnh thành công bằng Gemini ({img_m})!")
                                    break
                        if ai_generated_image:
                            break
                    except Exception:
                        continue
            except Exception as e_ai:
                print(f"[GeminiClient] Gemini Paid AI Image không khả dụng ({e_ai}).")

        # --- CHẾ ĐỘ MẶC ĐỊNH CHÍNH: KHUNG HÌNH PHIM RAW THẬT + BỐ CỤC CHỐNG ĐÈ MẶT ---
        if ai_generated_image:
            final_bg = ai_generated_image.resize((target_w, target_h), Image.Resampling.LANCZOS)
        else:
            print("[GeminiClient] Sử dụng Khung hình RAW thật + Cinematic Color Grading & Face-Safe Layout.")
            if not os.path.exists(reference_frame_path):
                final_bg = Image.new("RGBA", (target_w, target_h), (25, 20, 20, 255))
            else:
                src = Image.open(reference_frame_path).convert("RGBA")

                # 1. Cắt bỏ 100% viền đen letterbox
                arr_gray = np.array(src.convert("L"))
                h_src, w_src = arr_gray.shape
                row_m = np.max(arr_gray, axis=1)
                col_m = np.max(arr_gray, axis=0)
                non_b_rows = np.where(row_m > 20)[0]
                non_b_cols = np.where(col_m > 20)[0]
                if len(non_b_rows) > 0 and len(non_b_cols) > 0:
                    top_b, bot_b = non_b_rows[0], non_b_rows[-1]
                    left_b, right_b = non_b_cols[0], non_b_cols[-1]
                    if top_b > h_src * 0.01 or (h_src - 1 - bot_b) > h_src * 0.01 or left_b > w_src * 0.01 or (w_src - 1 - right_b) > w_src * 0.01:
                        src = src.crop((left_b, top_b, right_b + 1, bot_b + 1))
                        print(f"[GeminiClient] Đã cắt bỏ viền đen letterbox: {w_src}x{h_src} -> {src.size[0]}x{src.size[1]}")

                sw, sh = src.size
                is_vertical_source = (sh > sw * 1.15)

                if aspect_ratio == "16:9":
                    if is_vertical_source:
                        # NGUỒN DỌC -> BỐ CỤC CINEMA SPLIT 16:9 (XÓA TUYỆT ĐỐI 100% SUB TRÊN ÁO)
                        # Nền mờ 1280x720 từ ảnh gốc phóng đầy
                        bg_blur = src.resize((target_w, target_h), Image.Resampling.LANCZOS).filter(ImageFilter.GaussianBlur(radius=28))
                        tint_bg = Image.new("RGBA", (target_w, target_h), (12, 10, 14, 150))
                        final_bg = Image.alpha_composite(bg_blur, tint_bg)

                        # Nhân vật chính: CHỈ LẤY NỬA TRÊN ĐẦU & VAI (y=0..int(sh*0.60)), HOÀN TOÀN TRÊN VÙNG SUB GỐC
                        crop_head_h = int(sh * 0.60)
                        fg_head = src.crop((0, 0, sw, crop_head_h))

                        # Scale đầy chiều cao 720px (độ rộng ~670px tại 1x)
                        fg_h = target_h
                        fg_w = int(fg_h * (sw / float(crop_head_h)))
                        fg_scaled = fg_head.resize((fg_w, fg_h), Image.Resampling.LANCZOS)

                        # Làm mềm viền phải (feather 140px) hòa mượt vào nền tối
                        fg_mask = Image.new("L", (fg_w, fg_h), 255)
                        feather_w = min(140, int(fg_w * 0.25))
                        f_draw = ImageDraw.Draw(fg_mask)
                        for fx in range(fg_w - feather_w, fg_w):
                            r = (fg_w - 1 - fx) / float(feather_w)
                            f_draw.line([(fx, 0), (fx, fg_h)], fill=int(255 * r))
                        final_bg.paste(fg_scaled, (0, 0), fg_mask)
                        print(f"[GeminiClient] Cinema Split 16:9 (Cắt nửa trên y=0..{crop_head_h}px): Nhân vật ở NỬA TRÁI (0..{fg_w}px), sạch 100% sub Trung trên áo!")
                    else:
                        # NGUỒN NGANG -> XÓA SUB TRUNG & KHÓA CHỐNG ĐÈ MẶT BÊN PHẢI
                        sub_y1 = int(sh * 0.76)
                        sub_y2 = int(sh * 0.95)
                        feather = int(sh * 0.03)
                        sub_blurred = src.filter(ImageFilter.GaussianBlur(radius=20))
                        tint_layer = Image.new("RGBA", src.size, (0, 0, 0, 130))
                        sub_blurred_tinted = Image.alpha_composite(sub_blurred, tint_layer)
                        sub_mask = Image.new("L", src.size, 0)
                        s_draw = ImageDraw.Draw(sub_mask)
                        for cur_y in range(sub_y1, sub_y2):
                            if cur_y < sub_y1 + feather:
                                m_alpha = int(255 * ((cur_y - sub_y1) / float(feather)))
                            elif cur_y > sub_y2 - feather:
                                m_alpha = int(255 * ((sub_y2 - cur_y) / float(feather)))
                            else:
                                m_alpha = 255
                            s_draw.line([(0, cur_y), (sw, cur_y)], fill=m_alpha)
                        src.paste(sub_blurred_tinted, (0, 0), sub_mask)

                        # Nếu mặt lệch sang bên phải (> 0.45) -> Tự động lật ngang ảnh để mặt sang nửa TRÁI (10%..48%)
                        if face_cx_ratio > 0.45:
                            print(f"[GeminiClient] Mặt nhân vật lệch phải (face_cx_ratio={face_cx_ratio:.2f} > 0.45) -> Tự động lật ngang ảnh (ImageOps.mirror) sang nửa TRÁI!")
                            src = ImageOps.mirror(src)
                            face_cx_ratio = 1.0 - face_cx_ratio

                        t_ratio = target_w / target_h
                        s_ratio = sw / sh
                        if s_ratio > t_ratio:
                            crop_w = int(sh * t_ratio)
                            cropped = src.crop((0, 0, crop_w, sh))
                        else:
                            crop_h = int(sw / t_ratio)
                            cy = int((sh - crop_h) * 0.2)
                            cropped = src.crop((0, cy, sw, cy + crop_h))
                        final_bg = cropped.resize((target_w, target_h), Image.Resampling.LANCZOS)
                else:
                    # KHUNG DỌC 9:16 (Xóa sạch 100% vệt sub Trung y=58%..78%)
                    sub_y1 = int(sh * 0.58)
                    sub_y2 = int(sh * 0.78)
                    feather = int(sh * 0.035)
                    sub_blurred = src.filter(ImageFilter.GaussianBlur(radius=26))
                    tint_layer = Image.new("RGBA", src.size, (0, 0, 0, int(255 * 0.38)))
                    sub_blurred_tinted = Image.alpha_composite(sub_blurred, tint_layer)
                    sub_mask = Image.new("L", src.size, 0)
                    s_draw = ImageDraw.Draw(sub_mask)
                    for cur_y in range(sub_y1, sub_y2):
                        if cur_y < sub_y1 + feather:
                            m_alpha = int(255 * ((cur_y - sub_y1) / float(feather)))
                        elif cur_y > sub_y2 - feather:
                            m_alpha = int(255 * ((sub_y2 - cur_y) / float(feather)))
                        else:
                            m_alpha = 255
                        s_draw.line([(0, cur_y), (sw, cur_y)], fill=m_alpha)
                    src.paste(sub_blurred_tinted, (0, 0), sub_mask)

                    t_ratio = target_w / target_h
                    s_ratio = sw / sh
                    if s_ratio > t_ratio:
                        crop_w = int(sh * t_ratio)
                        cx = int(face_cx_ratio * sw - crop_w / 2)
                        cx = max(0, min(sw - crop_w, cx))
                        cropped = src.crop((cx, 0, cx + crop_w, sh))
                    else:
                        crop_h = int(sw / t_ratio)
                        cy = int((sh - crop_h) * 0.2)
                        cropped = src.crop((0, cy, sw, cy + crop_h))
                    final_bg = cropped.resize((target_w, target_h), Image.Resampling.LANCZOS)

        # 4. Cinematic Color Grading hoàn thiện
        final_bg = final_bg.filter(ImageFilter.UnsharpMask(radius=2, percent=150, threshold=3))
        final_bg = ImageEnhance.Color(final_bg).enhance(1.25)
        final_bg = ImageEnhance.Contrast(final_bg).enhance(1.15)

        # Ám vàng ấm highlight nhẹ
        arr = np.array(final_bg).astype(np.float32)
        lum = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
        h_mask = np.clip((lum - 90) / 165.0, 0, 1.0)[:, :, np.newaxis]
        arr[:, :, 0] += h_mask[:, :, 0] * 12.0
        arr[:, :, 1] += h_mask[:, :, 0] * 6.0
        arr[:, :, 2] -= h_mask[:, :, 0] * 10.0
        arr = np.clip(arr, 0, 255).astype(np.uint8)
        final_bg = Image.fromarray(arr).convert("RGBA")

        # 5. Phủ gradient vignette tối sâu tạo không gian tương phản cho chữ
        w, h = final_bg.size
        vignette = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        v_draw = ImageDraw.Draw(vignette)
        if aspect_ratio == "16:9":
            # Tối mờ dần từ x=45% sang phải x=100% để cụm chữ 3 tầng nổi bật tối đa
            x_start = int(w * 0.45)
            v_w = w - x_start
            for x in range(v_w):
                cur_x = x_start + x
                ratio = x / float(v_w)
                alpha = int(235 * (ratio ** 1.25))
                v_draw.line([(cur_x, 0), (cur_x, h)], fill=(6, 5, 10, alpha))
        else:
            # Tối mờ dần từ y=58% xuống đáy y=100% cho khung dọc
            y_start = int(h * 0.58)
            v_h = h - y_start
            for y in range(v_h):
                cur_y = y_start + y
                ratio = y / float(v_h)
                alpha = int(235 * (ratio ** 1.25))
                v_draw.line([(0, cur_y), (w, cur_y)], fill=(6, 5, 10, alpha))

        final_bg = Image.alpha_composite(final_bg, vignette)

        if output_path:
            final_bg.convert("RGB").save(output_path, "JPEG", quality=95)
            print(f"[GeminiClient] Đã lưu background điện ảnh: {output_path}")

        return final_bg
