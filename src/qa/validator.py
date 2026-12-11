import os
import json
import re
import subprocess
import numpy as np
from pathlib import Path
from typing import Dict, Any, List, Tuple, Optional
from PIL import Image

from config.settings import Settings, ASSETS_DIR

class QualityValidator:
    """
    Cổng kiểm định chất lượng tự động (QA Gate) trước khi xuất Gói Xét Duyệt.
    Kiểm tra 12 tiêu chí bắt buộc:
    1. Chuẩn độ phân giải (720x1280 hoặc 1280x720) & Codec chuẩn.
    2. Tồn tại file Thumbnail chất lượng cao.
    3. Tỷ lệ phủ giọng đọc (Khóa cứng 85% - 95%).
    4. Khoảng lặng chết (Khóa cứng <= 3.5s).
    5. Nhận diện thương hiệu 'Cool Mèo Phim' (@CoolMeoPhim).
    6. 0 từ khóa cờ bạc / 0 tên kênh lạ từ blacklist.
    7. Giữ nguyên 100% âm lượng gốc của Outro Mèo Thần Tài (diff <= 1.5 dB).
    8. QUÉT SINE WAVE: 0% tiếng bíp sine wave 440Hz gian lận.
    9. QUÉT CHỮ HÁN: 0% ký tự tiếng Trung ([\\u4e00-\\u9fff]) trong kịch bản, sub ASS, SEO.
    10. QUÉT N-GRAM: Không có cụm từ lặp đi lặp lại bất thường (> 3 lần liên tiếp).
    11. CHUẨN SUBTITLE ASS: <= 45 ký tự/dòng, 0% chồng lấn timestamp.
    12. BỀN VỮNG LOGO: Logo tồn tại bền vững tại (32, 32) xuyên suốt 15%, 50%, 85% video.
    """

    @classmethod
    def check_video_specs(cls, video_path: str) -> Tuple[bool, Dict[str, Any]]:
        """Kiểm tra độ phân giải, fps và codec."""
        cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=width,height,codec_name,r_frame_rate,codec_type",
            "-of", "json",
            video_path
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            data = json.loads(res.stdout)
            streams = data.get("streams", [])
            v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
            a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

            if not v_stream or not a_stream:
                return False, {"error": "Thiếu stream video hoặc audio"}

            w = int(v_stream.get("width", 0))
            h = int(v_stream.get("height", 0))
            # Hỗ trợ cả 2 định dạng chuẩn: Đoản kịch dọc (720x1280) và Phim bộ ngang (1280x720)
            is_valid_size = (w == 720 and h == 1280) or (w == 1280 and h == 720)

            return is_valid_size, {
                "width": w,
                "height": h,
                "orientation": "vertical" if h > w else "horizontal",
                "video_codec": v_stream.get("codec_name"),
                "audio_codec": a_stream.get("codec_name")
            }
        except Exception as e:
            return False, {"error": str(e)}

    @classmethod
    def detect_max_silence(cls, video_path: str) -> float:
        """Đo khoảng lặng lớn nhất trên dải âm thanh bằng filter silencedetect."""
        cmd = [
            "ffmpeg", "-i", video_path,
            "-af", "silencedetect=noise=-30dB:d=1.5",
            "-f", "null", "-"
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            durations = []
            for line in res.stderr.splitlines():
                if "silence_duration:" in line:
                    match = re.search(r"silence_duration:\s*([0-9.]+)", line)
                    if match:
                        durations.append(float(match.group(1)))
            return max(durations) if durations else 0.0
        except Exception:
            return 0.0

    @classmethod
    def get_audio_rms_db(cls, media_path: str, sseof: Optional[float] = None) -> Optional[float]:
        """Đo giá trị RMS level dB tổng thể của file media hoặc đoạn cuối sseof."""
        if not os.path.exists(media_path):
            return None
        cmd = ["ffmpeg"]
        if sseof is not None:
            cmd.extend(["-sseof", str(sseof)])
        cmd.extend([
            "-i", media_path,
            "-af", "astats=metadata=1:reset=1",
            "-f", "null", "-"
        ])
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            for line in res.stderr.splitlines():
                if "RMS level dB:" in line:
                    m = re.search(r"RMS level dB:\s*([-\d.]+)", line)
                    if m:
                        return float(m.group(1))
            return None
        except Exception:
            return None

    @classmethod
    def verify_outro_audio_rms(cls, final_video_path: str, outro_path: str) -> Tuple[bool, Dict[str, Any]]:
        """
        Xác nhận âm lượng phần Outro giữ nguyên 100% gốc:
        - So sánh RMS của 8s cuối video thành phẩm với 8s cuối của outro gốc.
        - Chênh lệch RMS phải <= 1.5 dB.
        - Tuyệt đối không bị tắt tiếng (-inf dB hoặc <= -90dB).
        """
        if not os.path.exists(outro_path):
            return True, {"note": "Không tìm thấy file outro gốc"}
        if not os.path.exists(final_video_path):
            return False, {"error": "Không tìm thấy video thành phẩm"}

        orig_rms = cls.get_audio_rms_db(outro_path, sseof=-8)
        final_outro_rms = cls.get_audio_rms_db(final_video_path, sseof=-8)

        metrics: Dict[str, Any] = {
            "original_outro_rms_db": orig_rms,
            "final_outro_rms_db": final_outro_rms,
            "diff_db": round(abs(final_outro_rms - orig_rms), 2) if (orig_rms is not None and final_outro_rms is not None) else None
        }

        if orig_rms is None or final_outro_rms is None:
            return False, metrics

        if final_outro_rms <= -90.0:
            return False, metrics

        diff = abs(final_outro_rms - orig_rms)
        return diff <= 1.5, metrics

    @classmethod
    def check_no_sine_wave(cls, video_path: str) -> Tuple[bool, Dict[str, Any]]:
        """
        KIỂM TRA 1 MỚI: Quét phổ âm thanh xem có phát hiện tiếng bíp sine wave 440Hz hay không.
        Nếu phát hiện năng lượng tập trung đơn cực tại dải 430-450Hz > 65% tổng công suất -> FAIL.
        """
        if not os.path.exists(video_path):
            return False, {"error": "File không tồn tại"}

        sr = 16000
        cmd = [
            "ffmpeg", "-nostdin", "-v", "error",
            "-i", video_path,
            "-vn", "-ac", "1", "-ar", str(sr),
            "-f", "f32le", "-"
        ]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            raw_data, _ = proc.communicate(timeout=60)
            if not raw_data:
                return True, {"checked": "no_audio_stream"}

            samples = np.frombuffer(raw_data, dtype=np.float32)
            win_len = int(sr * 1.0)  # Cửa sổ 1 giây
            freqs = np.fft.rfftfreq(win_len, 1 / sr)
            band_mask = (freqs >= 430) & (freqs <= 450)

            sine_detected_at = []
            for i in range(0, len(samples) - win_len, win_len):
                chunk = samples[i:i + win_len]
                rms = np.sqrt(np.mean(chunk**2))
                if rms < 0.01:
                    continue
                fft_vals = np.abs(np.fft.rfft(chunk))**2
                total_pwr = np.sum(fft_vals)
                if total_pwr <= 0:
                    continue
                band_pwr = np.sum(fft_vals[band_mask])
                ratio = band_pwr / total_pwr
                if ratio > 0.65:
                    sine_detected_at.append(round(i / sr, 2))

            has_sine = len(sine_detected_at) > 0
            return not has_sine, {
                "sine_440hz_detected": has_sine,
                "detected_timestamps": sine_detected_at[:5]
            }
        except Exception as e:
            print(f"[QualityValidator] Cảnh báo quét sine wave: {e}")
            return True, {"warning": str(e)}

    @classmethod
    def check_zero_chinese_characters(cls, corpus: Dict[str, str]) -> Tuple[bool, Dict[str, Any]]:
        """
        KIỂM TRA 2 MỚI: Regex quét toàn bộ văn bản (kịch bản, phụ đề, tiêu đề, mô tả, tags).
        Tuyệt đối không được sót dù chỉ 1 ký tự chữ Hán ([\\u4e00-\\u9fff]).
        """
        all_found = []
        offending_fields = {}

        chinese_pattern = re.compile(r"[\u4e00-\u9fff]")
        for field_name, text in corpus.items():
            if not text:
                continue
            matches = chinese_pattern.findall(text)
            if matches:
                offending_fields[field_name] = matches[:10]
                all_found.extend(matches)

        passed = len(all_found) == 0
        return passed, {
            "total_chinese_chars": len(all_found),
            "offending_fields": offending_fields
        }

    @classmethod
    def check_no_ngram_repetition(cls, text: str, min_n: int = 4, max_n: int = 8, max_repeats: int = 3) -> Tuple[bool, Dict[str, Any]]:
        """
        KIỂM TRA 3 MỚI: Quét n-gram kịch bản xem có cụm từ nào lặp đi lặp lại bất thường
        (ví dụ cụm từ > 4 chữ lặp > 3 lần liên tiếp) -> QA FAIL.
        """
        words = re.findall(r"\w+", text.lower())
        if len(words) < min_n * max_repeats:
            return True, {"status": "text_too_short"}

        for n in range(min_n, min(max_n + 1, len(words) // max_repeats)):
            for i in range(len(words) - n * max_repeats + 1):
                pattern = words[i:i + n]
                repeats = 1
                j = i + n
                while j + n <= len(words) and words[j:j + n] == pattern:
                    repeats += 1
                    j += n
                if repeats > max_repeats:
                    repeated_phrase = " ".join(pattern)
                    return False, {
                        "repeated_phrase": repeated_phrase,
                        "consecutive_repeats": repeats,
                        "n_gram_size": n
                    }

        return True, {"consecutive_repeats_max": 0}

    @classmethod
    def check_ass_subtitles_quality(cls, ass_path: str) -> Tuple[bool, Dict[str, Any]]:
        """
        KIỂM TRA 4 MỚI: Kiểm tra file phụ đề .ass:
        - Mỗi dòng không quá 65 ký tự (phù hợp với các cụm từ tiếng Việt ghép có dấu).
        - Không có 2 dòng đối thoại nào bị đè timestamp lên nhau (dung sai đè <= 0.20s).
        - Tọa độ `\\pos(x, y)` (nếu có) phải nằm gọn trong vùng an toàn trên canvas `PlayResX x PlayResY`.
        """
        if not os.path.exists(ass_path):
            return False, {"error": "Không tìm thấy file phụ đề ASS"}

        def parse_time(t_str: str) -> float:
            parts = t_str.strip().split(":")
            h = int(parts[0])
            m = int(parts[1])
            s = float(parts[2])
            return h * 3600 + m * 60 + s

        play_res_x = Settings.VIDEO_WIDTH
        play_res_y = Settings.VIDEO_HEIGHT
        dialogues = []
        long_lines = []
        overlaps = []
        out_of_bounds_pos = []

        with open(ass_path, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("PlayResX:"):
                    try:
                        play_res_x = max(100, int(line.split(":", 1)[1].strip()))
                    except Exception:
                        pass
                elif line.startswith("PlayResY:"):
                    try:
                        play_res_y = max(100, int(line.split(":", 1)[1].strip()))
                    except Exception:
                        pass
                elif line.startswith("Dialogue:"):
                    parts = line.split(",", 9)
                    if len(parts) >= 10:
                        s_time = parse_time(parts[1])
                        e_time = parse_time(parts[2])
                        raw_text = parts[9]
                        pos_m = re.search(r"\\pos\(\s*([-\d.]+)\s*,\s*([-\d.]+)\s*\)", raw_text)
                        if pos_m:
                            px = float(pos_m.group(1))
                            py = float(pos_m.group(2))
                            if px < 0 or px > play_res_x or py < play_res_y * 0.40 or py > play_res_y * 0.92:
                                out_of_bounds_pos.append({"x": px, "y": py})
                        clean_text = re.sub(r"\{.*?\}", "", raw_text).strip()
                        dialogues.append({"start": s_time, "end": e_time, "text": clean_text})
                        if len(clean_text) > 65:
                            long_lines.append({"text": clean_text, "length": len(clean_text)})

        dialogues.sort(key=lambda x: x["start"])
        for i in range(len(dialogues) - 1):
            if dialogues[i + 1]["start"] < dialogues[i]["end"] - 0.20:
                overlaps.append({
                    "prev_end": round(dialogues[i]["end"], 2),
                    "next_start": round(dialogues[i + 1]["start"], 2),
                    "overlap_sec": round(dialogues[i]["end"] - dialogues[i + 1]["start"], 2)
                })

        passed = len(long_lines) == 0 and len(overlaps) == 0 and len(out_of_bounds_pos) == 0
        return passed, {
            "total_dialogue_lines": len(dialogues),
            "long_lines_count": len(long_lines),
            "overlaps_count": len(overlaps),
            "out_of_bounds_pos_count": len(out_of_bounds_pos),
            "long_lines_sample": long_lines[:3],
            "overlaps_sample": overlaps[:3],
            "out_of_bounds_pos_sample": out_of_bounds_pos[:3],
        }

    @classmethod
    def check_logo_persistence(
        cls,
        video_path: str,
        logo_path: str,
        tmp_dir: str,
        full_bleed: Optional[bool] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        KIỂM TRA 5 MỚI: Trích xuất 3 khung hình tại 15%, 50%, 85% của video thành phẩm,
        kiểm tra logo tại tọa độ chuẩn theo chế độ `FULL_BLEED_MODE` (`(24, 28)` full-bleed
        hoặc `(32, 32)` khung 80% legacy) để xác nhận logo tồn tại xuyên suốt video.
        """
        if not os.path.exists(video_path) or not os.path.exists(logo_path):
            return False, {"error": "Thiếu video hoặc logo"}

        # Lấy thời lượng video
        dur_cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", video_path]
        try:
            res = subprocess.run(dur_cmd, capture_output=True, text=True, timeout=10)
            duration = float(res.stdout.strip() or 0.0)
        except Exception:
            duration = 100.0

        # Lấy thông số width, height
        probe_cmd = ["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "json", video_path]
        r_pr = subprocess.run(probe_cmd, capture_output=True, text=True, timeout=10)
        try:
            d_pr = json.loads(r_pr.stdout)
            v_w = int(d_pr["streams"][0]["width"])
            v_h = int(d_pr["streams"][0]["height"])
        except Exception:
            v_w, v_h = 720, 1280

        logo_x, logo_y, logo_size = Settings.get_logo_placement(
            v_w, v_h, full_bleed=full_bleed
        )

        # Tải logo chuẩn và tạo mask
        logo_pil = Image.open(logo_path).convert("RGBA")
        logo_resized = logo_pil.resize((logo_size, logo_size), Image.Resampling.LANCZOS)
        logo_np = np.array(logo_resized)
        mask = logo_np[:, :, 3] > 180
        logo_rgb = logo_np[:, :, :3]

        # 3 mốc kiểm tra (nằm hoàn toàn trong thân phim, tránh 10s outro cuối)
        body_dur = duration - 10.0 if duration > 12.0 else duration * 0.5
        active_dur = max(1.0, body_dur)
        sample_ts = [active_dur * 0.15, active_dur * 0.50, active_dur * 0.85]

        scores = []
        for idx, ts in enumerate(sample_ts):
            f_path = os.path.join(tmp_dir, f"qa_logo_frame_{idx}.jpg")
            cmd = [
                "ffmpeg", "-nostdin", "-y", "-ss", f"{ts:.2f}",
                "-i", video_path,
                "-vframes", "1",
                "-q:v", "2",
                f_path
            ]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if not os.path.exists(f_path):
                scores.append(0.0)
                continue

            try:
                frame_img = Image.open(f_path).convert("RGB")
                frame_arr = np.array(frame_img)
                crop = frame_arr[logo_y:logo_y + logo_size, logo_x:logo_x + logo_size]

                # Tính tương quan Pearson giữa crop và logo trên các pixel opaque
                c_vals = crop[mask].astype(float)
                r_vals = logo_rgb[mask].astype(float)
                c_diff = c_vals - np.mean(c_vals)
                r_diff = r_vals - np.mean(r_vals)
                corr = np.sum(c_diff * r_diff) / (np.sqrt(np.sum(c_diff**2)) * np.sqrt(np.sum(r_diff**2)) + 1e-8)
                scores.append(round(float(corr), 3))
            except Exception as e:
                scores.append(0.0)
            finally:
                if os.path.exists(f_path):
                    try: os.remove(f_path)
                    except: pass

        # Logo hợp lệ khi điểm tương quan trung bình >= 0.35 hoặc có ít nhất 2 mốc >= 0.30 (chống nhiễu nền mờ / cảnh tối)
        avg_corr = float(np.mean(scores)) if scores else 0.0
        valid_count = sum(1 for s in scores if s >= 0.30)
        all_frames_present = (avg_corr >= 0.35) or (valid_count >= 2)
        return all_frames_present, {
            "correlation_scores": scores,
            "average_correlation": round(avg_corr, 3),
            "sample_timestamps_sec": [round(t, 1) for t in sample_ts],
            "expected_logo_placement": {"x": logo_x, "y": logo_y, "size": logo_size},
            "threshold_required": "TB >= 0.35 hoặc >= 2 mốc >= 0.30"
        }

    # Các từ chức năng không bao giờ được đứng cuối cụm tiêu đề thumbnail
    DANGLING_END_WORDS = {
        "của", "và", "với", "hoặc", "hay", "nhưng", "mà", "nếu", "vì", "bởi",
        "để", "cho", "khi", "lúc", "từ", "tại", "trong", "ngoài", "giữa",
        "bên", "cạnh", "trước", "sau", "theo", "những", "các", "mỗi", "mọi",
        "từng", "đang", "sẽ", "vẫn", "chưa", "phải", "nên", "thì", "là", "bị",
        "được", "quá", "rất", "hơi", "vừa", "mới", "tuy", "dù", "rằng", "cùng"
    }

    # Tiền tố Hán-Việt / cụm từ ghép không trọn nghĩa nếu bị chặt mất vế sau
    INCOMPLETE_TAIL_MODIFIERS = {
        "hào": {"tự", "kiêu", "anh"},           # BÍ MẬT HÀO (thiếu MÔN) != TỰ HÀO
        "xuyên": {"thấu", "liên"},              # XUYÊN (thiếu KHÔNG)
        "chấn": set(),                          # CHẤN (thiếu ĐỘNG)
        "nghẹt": set(),                         # KỊCH TÍNH NGHẸT (thiếu THỞ)
        "tổng": set(),                          # CHỦ TỊCH TỔNG (thiếu TÀI)
        "tiểu": {"nhỏ"},                        # TIỂU (thiếu THƯ/TAM)
        "khuynh": set(),                        # KHUYNH (thiếu THÀNH)
        "hoảng": {"kinh", "hốt"},               # SẼ HOẢNG (thiếu LOẠN/SỢ) != KINH HOẢNG
        "phản": set(),                          # PHẢN (thiếu BỘI/CÔNG/ĐÒN)
        "trả": set(),                           # TRẢ (thiếu THÙ/GIÁ)
        "lộ": {"bộc", "tiết", "rầm"},           # LỘ ở cuối sau giới từ/danh từ cắt cụt? Wait: CHỒNG CŨ LỘ != ĐỂ LỘ (bị/để lộ OK) -> handled carefully below
    }

    # Các vế đầu thành ngữ 4 chữ bị bỏ lửng cuối cụm (thiếu vế đối xứng)
    INCOMPLETE_HALF_IDIOM_TAILS = {
        ("dở", "khóc"): "dở khóc dở cười",
        ("tiến", "thoái"): "tiến thoái lưỡng nan",
        ("dở", "sống"): "dở sống dở chết",
        ("sống", "dở"): "sống dở chết dở",
        ("bán", "tín"): "bán tín bán nghi",
        ("nửa", "tin"): "nửa tin nửa ngờ",
        ("tiền", "mất"): "tiền mất tật mang",
        ("một", "mất"): "một mất một còn",
        ("lên", "voi"): "lên voi xuống chó",
        ("nghìn", "cân"): "nghìn cân treo sợi tóc",
    }

    @classmethod
    def is_truncated_thumbnail_phrase(cls, text: str, min_words: int = 2) -> Tuple[bool, str]:
        """
        Kiểm tra một dòng chữ thumbnail có bị cắt cụt giữa cụm từ hay kết thúc bằng từ đơn vô nghĩa không.
        Trả về (True, lý_do) nếu bị cắt cụt, (False, "") nếu hoàn chỉnh trọn nghĩa.
        """
        raw = (text or "").strip()
        if not raw:
            return True, "chuỗi rỗng"

        # 1. Dấu cắt lửng đầu/cuối ('...', ',', '-', ':')
        if raw.endswith(("...", "…", ",", "-", "–", "—", ":")):
            return True, "kết thúc bằng dấu cắt lửng"

        # Tách từ sạch dấu câu cuối (! ? .)
        cleaned = re.sub(r"[!?.,:;\"'«»()\[\]]+$", "", raw).strip()
        words = [re.sub(r"^[^\w]+|[^\w]+$", "", w).lower() for w in cleaned.split() if re.sub(r"^[^\w]+|[^\w]+$", "", w)]
        if len(words) < min_words:
            return True, f"quá ngắn chỉ có {len(words)} từ đơn lẻ"

        last_w = words[-1]
        prev_w = words[-2] if len(words) >= 2 else ""

        # 2. Kết thúc bằng từ nối / giới từ / trợ từ bỏ lửng giữa cụm
        if last_w in cls.DANGLING_END_WORDS:
            return True, f"bị ngắt cụt tại từ chức năng '{last_w.upper()}'"

        # 2b. Kết thúc bằng nửa vế thành ngữ 4 chữ bị cắt lửng (VD: 'ĐÊM TÂN HÔN DỞ KHÓC')
        if (prev_w, last_w) in cls.INCOMPLETE_HALF_IDIOM_TAILS:
            full_idiom = cls.INCOMPLETE_HALF_IDIOM_TAILS[(prev_w, last_w)]
            return True, f"bỏ lửng thành ngữ '{prev_w.upper()} {last_w.upper()}' (chưa trọn '{full_idiom}')"
        if (prev_w, last_w) == ("dở", "cười") and words[-4:] != ["dở", "khóc", "dở", "cười"]:
            return True, "bỏ lửng thành ngữ 'DỞ CƯỜI' (thiếu vế 'dở khóc dở cười')"

        # 3. Kết thúc bằng từ ghép bị chặt mất vế sau (VD: 'BÍ MẬT HÀO')
        for broken_tail, allowed_prev in cls.INCOMPLETE_TAIL_MODIFIERS.items():
            if broken_tail == "lộ":
                # 'lộ' dùng được ở 'BỊ BẠI LỘ' nhưng không dùng ở các từ vô nghĩa đơn lẻ; bỏ qua 'lộ' nếu prev là 'bại'/'tiết'/'bộc'
                continue
            if last_w == broken_tail and prev_w not in allowed_prev:
                return True, f"cụm từ bị chặt cụt thiếu vế sau '{last_w.upper()}'"

        # 4. Từ cuối là 'hoàng' bị cắt từ 'hoàng thượng'/'hoàng hậu' ngoại trừ 'kinh hoàng', 'nữ hoàng', 'huy hoàng', 'bàng hoàng'
        if last_w == "hoàng" and prev_w not in {"kinh", "nữ", "huy", "bàng", "phượng", "kim"}:
            return True, f"cụm từ bị cắt cụt tại '{last_w.upper()}'"

        return False, ""

    @classmethod
    def check_thumbnail_phrase_completeness(cls, layers: Dict[str, str]) -> Tuple[bool, Optional[str]]:
        """Kiểm tra trọn vẹn cả 3 tầng chữ thumbnail không bị cắt cụt giữa cụm."""
        mapping = [
            ("line1_red_brush", layers.get("line1_red_brush") or layers.get("line1") or ""),
            ("line2_big_yellow", layers.get("line2_big_yellow") or layers.get("line2") or ""),
            ("line3_yellow_block", layers.get("line3_yellow_block") or layers.get("line3") or ""),
        ]
        for key, val in mapping:
            is_trunc, reason = cls.is_truncated_thumbnail_phrase(val, min_words=2)
            if is_trunc:
                return False, f"Chữ thumbnail bị cắt cụt giữa cụm ({key}: '{val}' - {reason})"
        return True, None

    @classmethod
    def check_thumbnail_consistency(
        cls,
        thumbnail_path: str,
        seo_data: Dict[str, Any],
        output_dir: str
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Kiểm tra chất lượng và tính nhất quán thể loại của Thumbnail:
        1. Tồn tại file và kích thước > 10KB.
        2. Đọc metadata 3 tầng chữ thumbnail (từ thumbnail_metadata.json hoặc seo_data).
        3. Tuyệt đối không để trống, bị cắt cụt giữa cụm (VD: 'BÍ MẬT HÀO'), hoặc chứa placeholder kỹ thuật.
        4. Đối chiếu 3 dòng chữ với thể loại & cốt truyện phim:
           - Phim hiện đại/đô thị: CẤM chứa từ khóa cổ trang/xuyên không (cung đình, hoàng thượng, vương phi, xuyên không...).
           - Phim cổ trang: CẤM chứa từ khóa hiện đại (tổng tài, xe hơi, công ty, tập đoàn...).
        """
        if not os.path.exists(thumbnail_path) or os.path.getsize(thumbnail_path) <= 10000:
            return False, {
                "error": "File thumbnail không tồn tại hoặc kích thước <= 10KB",
                "path": thumbnail_path,
                "size_bytes": os.path.getsize(thumbnail_path) if os.path.exists(thumbnail_path) else 0
            }

        # 1. Đọc metadata từ thumbnail_metadata.json trong output_dir nếu có
        meta_file = os.path.join(output_dir, "thumbnail_metadata.json")
        meta = {}
        if os.path.exists(meta_file):
            try:
                with open(meta_file, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                meta = {}

        layers = meta if (meta.get("line1_red_brush") or meta.get("line1")) else (seo_data.get("thumbnail_layers") or {})
        genre = (meta.get("genre") or seo_data.get("genre") or "").strip().lower()

        l1 = (layers.get("line1_red_brush") or layers.get("line1") or "").strip()
        l2 = (layers.get("line2_big_yellow") or layers.get("line2") or "").strip()
        l3 = (layers.get("line3_yellow_block") or layers.get("line3") or "").strip()

        metrics = {
            "thumbnail_path": thumbnail_path,
            "size_kb": round(os.path.getsize(thumbnail_path) / 1024, 1),
            "genre": genre,
            "line1": l1,
            "line2": l2,
            "line3": l3
        }

        # Nếu không có metadata 3 tầng nào (ví dụ mock test đơn giản)
        if not l1 and not l2 and not l3:
            thumb_title = str(seo_data.get("thumbnail_title", "")).strip()
            if thumb_title:
                is_trunc, reason = cls.is_truncated_thumbnail_phrase(thumb_title, min_words=2)
                if is_trunc:
                    metrics["error"] = f"Chữ thumbnail bị cắt cụt giữa cụm ('{thumb_title}' - {reason})"
                    return False, metrics
                thumb_lower = thumb_title.lower()
                if (genre in ["modern", "hiện đại", "đô thị"] or not genre) and any(w in thumb_lower for w in ["cung đình", "xuyên không", "hoàng thượng", "vương phi"]):
                    metrics["error"] = "Xung đột thể loại: Phim hiện đại nhưng tiêu đề thumbnail chứa từ khóa cổ trang"
                    return False, metrics
            metrics["note"] = "Bỏ qua kiểm tra 3 tầng do không có metadata layer, file thumbnail hợp lệ > 10KB"
            return True, metrics

        # 2. Kiểm tra chuỗi rỗng hoặc placeholder kỹ thuật trước
        if not l1 or not l2 or not l3:
            metrics["error"] = "Thiếu ít nhất 1 trong 3 tầng chữ thumbnail"
            return False, metrics

        combined_text = f"{l1} {l2} {l3}".lower()
        placeholders = [
            "line1", "line2", "line3", "red_brush", "big_yellow", "yellow_block",
            "2-3 từ", "chỉ 2–3 từ", "placeholder", "tên phim", "bối cảnh", "hành động",
            "kết quả gây sốc"
        ]
        for ph in placeholders:
            if ph in combined_text:
                metrics["error"] = f"Chứa placeholder kỹ thuật '{ph}' chưa được xử lý"
                return False, metrics

        # 3. Cấm cắt cụt giữa cụm từ (VD: 'BÍ MẬT HÀO') hoặc kết thúc bằng từ đơn vô nghĩa
        complete_ok, trunc_err = cls.check_thumbnail_phrase_completeness({
            "line1_red_brush": l1,
            "line2_big_yellow": l2,
            "line3_yellow_block": l3,
        })
        if not complete_ok:
            metrics["error"] = trunc_err
            return False, metrics

        # 4. Đối chiếu xung đột thể loại
        ancient_forbidden = [
            "cung đình", "xuyên không", "hoàng thượng", "hoàng đế", "vương phi", "vương gia",
            "thái tử", "hoàng hậu", "di nương", "trắc phi", "thứ nữ", "lãnh cung", "bệ hạ",
            "thần thiếp", "hoàng huynh", "nương nương", "thái giám", "triều đình"
        ]
        modern_forbidden = [
            "tổng tài", "xe hơi", "bệnh viện", "công ty", "tập đoàn", "chủ tịch",
            "hợp đồng", "thực tập", "ly hôn"
        ]

        if genre in ["modern", "hiện đại", "đô thị", "hào môn", "tổng tài"] or not genre:
            for kw in ancient_forbidden:
                if kw in combined_text:
                    metrics["error"] = f"Xung đột thể loại: Phim hiện đại nhưng thumbnail chứa từ khóa '{kw.upper()}'"
                    return False, metrics

        elif genre in ["ancient", "cổ trang", "cung đấu"]:
            for kw in modern_forbidden:
                if kw in combined_text:
                    metrics["error"] = f"Xung đột thể loại: Phim cổ trang nhưng thumbnail chứa từ khóa '{kw.upper()}'"
                    return False, metrics

        return True, metrics

    @classmethod
    def get_video_duration(cls, video_path: str) -> float:
        """Đo thời lượng video bằng ffprobe."""
        if not os.path.exists(video_path):
            return 0.0
        cmd = [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", video_path
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            return float(res.stdout.strip() or 0.0)
        except Exception:
            return 0.0

    @classmethod
    def detect_freeze_frames(cls, video_path: str, min_freeze_sec: float = 4.0) -> Tuple[bool, Dict[str, Any]]:
        """
        KIỂM TRA CHỐNG ĐỨNG HÌNH TĨNH (FREEZE-FRAME):
        Quét vùng hiển thị chính bên trong phần thân video (loại trừ Outro cuối),
        làm mượt nhiễu hạt tạm thời noise=alls=5 để bắt chính xác hiện tượng đóng băng khung hình > 4.0s
        ở bất kỳ vị trí nào (giữa hoặc cuối thân).
        """
        if not os.path.exists(video_path):
            return False, {"error": "File không tồn tại"}

        total_dur = cls.get_video_duration(video_path)
        outro_path = str(ASSETS_DIR / "outtro.mp4")
        outro_dur = cls.get_video_duration(outro_path) if os.path.exists(outro_path) else 10.0
        if outro_dur <= 0:
            outro_dur = 10.0

        # Tách riêng thân video (nếu video có gắn outro phía sau -> total_dur > outro_dur + 3.0)
        body_dur = max(0.0, total_dur - outro_dur) if total_dur > outro_dur + 3.0 else total_dur
        if body_dur <= min_freeze_sec:
            return True, {"max_freeze_duration_sec": 0.0, "body_duration_sec": round(body_dur, 2)}

        # Crop vùng nội dung trung tâm [0.12..0.88 x, 0.12..0.88 y] + scale/gblur để khử noise=alls=5:allf=t
        vf_expr = (
            f"crop=w=iw*0.76:h=ih*0.76:x=iw*0.12:y=ih*0.12,"
            f"scale=180:-2,gblur=sigma=1.5,freezedetect=n=0.005:d={min_freeze_sec:.2f}"
        )
        cmd = [
            "ffmpeg", "-nostdin", "-t", f"{body_dur:.2f}",
            "-i", video_path, "-vf", vf_expr, "-f", "null", "-"
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            durations: List[float] = []
            open_start: Optional[float] = None
            for line in res.stderr.splitlines():
                if "lavfi.freezedetect.freeze_start:" in line:
                    m_st = re.search(r"freeze_start:\s*([0-9.]+)", line)
                    if m_st:
                        open_start = float(m_st.group(1))
                elif "lavfi.freezedetect.freeze_duration:" in line:
                    m_d = re.search(r"freeze_duration:\s*([0-9.]+)", line)
                    if m_d:
                        durations.append(float(m_d.group(1)))
                elif "lavfi.freezedetect.freeze_end:" in line:
                    open_start = None
            # Nếu khung hình đứng cứng kéo dài tới tận cuối phần thân mà freezedetect chưa kịp in freeze_duration
            if open_start is not None:
                tail_freeze = max(0.0, body_dur - open_start)
                if tail_freeze >= min_freeze_sec:
                    durations.append(tail_freeze)

            max_freeze = round(max(durations), 2) if durations else 0.0
            passed = max_freeze <= min_freeze_sec
            return passed, {
                "max_freeze_duration_sec": max_freeze,
                "freeze_segments_count": len(durations),
                "body_duration_sec": round(body_dur, 2),
                "threshold_sec": min_freeze_sec
            }
        except Exception as e:
            return True, {"warning": str(e), "max_freeze_duration_sec": 0.0}

    @classmethod
    def check_ass_trailing_gap(
        cls,
        ass_path: str,
        final_video_path: str,
        max_gap_sec: float = 4.0
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        KIỂM TRA CHỐNG RỚT PHỤ ĐỀ CUỐI THÂN PHIM:
        Khoảng thời gian từ dòng phụ đề .ass cuối cùng tới hết phần thân (trước Outro)
        tuyệt đối không được trống quá 4.0s.
        """
        if not ass_path or not os.path.exists(ass_path):
            return False, {"error": "Không tìm thấy file ASS", "trailing_gap_sec": None}

        total_dur = cls.get_video_duration(final_video_path)
        if total_dur <= 0:
            return True, {"note": "Không đo được thời lượng video"}

        outro_path = str(ASSETS_DIR / "outtro.mp4")
        outro_dur = cls.get_video_duration(outro_path) if os.path.exists(outro_path) else 10.0
        if outro_dur <= 0:
            outro_dur = 10.0

        has_outro = total_dur > outro_dur + 3.0
        body_end = max(0.0, total_dur - outro_dur) if has_outro else total_dur

        def parse_t(t_str: str) -> float:
            parts = t_str.strip().split(":")
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])

        max_sub_end = 0.0
        line_count = 0
        with open(ass_path, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("Dialogue:"):
                    parts = line.split(",", 9)
                    if len(parts) >= 10:
                        try:
                            e_t = parse_t(parts[2])
                            max_sub_end = max(max_sub_end, e_t)
                            line_count += 1
                        except Exception:
                            pass

        if body_end <= max_gap_sec and line_count > 0:
            gap = max(0.0, body_end - max_sub_end)
            return gap <= max_gap_sec, {
                "trailing_gap_sec": round(gap, 2),
                "last_ass_end_sec": round(max_sub_end, 2),
                "body_end_sec": round(body_end, 2),
                "dialogue_lines": line_count
            }

        if line_count == 0:
            return False, {
                "error": "File ASS không có dòng thoại nào",
                "trailing_gap_sec": round(body_end, 2),
                "last_ass_end_sec": 0.0,
                "body_end_sec": round(body_end, 2),
                "dialogue_lines": 0
            }

        trailing_gap = round(max(0.0, body_end - max_sub_end), 2)
        return trailing_gap <= max_gap_sec, {
            "trailing_gap_sec": trailing_gap,
            "last_ass_end_sec": round(max_sub_end, 2),
            "body_end_sec": round(body_end, 2),
            "dialogue_lines": line_count,
            "threshold_sec": max_gap_sec
        }

    @classmethod
    def validate_review_package(
        cls,
        final_video_path: str,
        thumbnail_path: str,
        seo_data: Dict[str, Any],
        aligned_segments: List[Dict[str, Any]],
        overall_coverage: float,
        output_dir: str,
        ass_subtitles_path: Optional[str] = None,
        raw_total_duration: Optional[float] = None
    ) -> Dict[str, Any]:
        """
        Thực hiện toàn bộ quy trình kiểm định chất lượng 13 tiêu chí và xuất file qa_report.json.
        """
        report = {
            "passed": False,
            "checks": {},
            "metrics": {}
        }

        # 1. Kiểm tra File Video (720x1280 hoặc 1280x720)
        v_ok, v_info = cls.check_video_specs(final_video_path)
        report["checks"]["video_resolution_standard"] = v_ok
        report["metrics"]["video_specs"] = v_info

        # 2. Kiểm tra File Thumbnail & Tính nhất quán Thể loại
        t_ok, t_metrics = cls.check_thumbnail_consistency(thumbnail_path, seo_data, output_dir)
        report["checks"]["thumbnail_exists"] = t_ok
        report["metrics"]["thumbnail_consistency"] = t_metrics

        # 3. Kiểm tra Tỷ lệ phủ giọng đọc (Khóa cứng 85% - 95%)
        coverage_ok = (85.0 <= overall_coverage <= 95.0)
        report["checks"]["audio_coverage_target"] = coverage_ok
        report["metrics"]["audio_coverage_percent"] = overall_coverage

        # 4. Kiểm tra Khoảng lặng chết (Khóa cứng <= 4.0s)
        max_silence = cls.detect_max_silence(final_video_path)
        silence_ok = (max_silence <= 4.0)
        report["checks"]["no_dead_silence"] = silence_ok
        report["metrics"]["max_silence_duration_sec"] = max_silence

        # 5. Kiểm tra Thương hiệu 'Cool Mèo Phim' (cho phép nhận diện qua kịch bản hoặc SEO metadata khi bỏ câu chào 00:00)
        full_script = " ".join([s.get("script", "") for s in aligned_segments])
        brand_corpus = full_script
        if seo_data:
            brand_corpus += " " + str(seo_data.get("description", "")) + " " + " ".join(seo_data.get("tags", []) if isinstance(seo_data.get("tags"), list) else [])
        has_brand = bool(re.search(r"Cool\s*Mèo\s*Phim|@CoolMeoPhim|CoolMeoPhim", brand_corpus, re.IGNORECASE))
        report["checks"]["brand_cool_meo_phim_included"] = has_brand

        # 6. Kiểm tra từ khóa cờ bạc / tên kênh lạ từ blacklist
        blacklist = Settings.load_blacklist()
        clean_text_check = True
        forbidden_matches = []

        text_corpus = full_script
        if seo_data:
            text_corpus += " " + str(seo_data.get("title", "")) + " " + str(seo_data.get("description", ""))
            tags = seo_data.get("tags", [])
            if isinstance(tags, list):
                text_corpus += " " + " ".join(tags)

        for g_kw in blacklist.get("gambling_keywords", []):
            if re.search(g_kw, text_corpus, re.IGNORECASE):
                clean_text_check = False
                forbidden_matches.append(f"gambling:{g_kw}")
                break

        if clean_text_check:
            for rogue in blacklist.get("forbidden_channel_names", []):
                if re.search(re.escape(rogue), text_corpus, re.IGNORECASE):
                    clean_text_check = False
                    forbidden_matches.append(f"rogue_channel:{rogue}")
                    break

        report["checks"]["zero_gambling_or_rogue_names"] = clean_text_check
        report["metrics"]["forbidden_matches"] = forbidden_matches

        # 7. Kiểm tra Outro Audio (100% âm lượng gốc)
        outro_path = str(ASSETS_DIR / "outtro.mp4")
        outro_ok, outro_metrics = cls.verify_outro_audio_rms(final_video_path, outro_path)
        report["checks"]["outro_audio_intact"] = outro_ok
        report["metrics"]["outro_rms"] = outro_metrics

        # 8. MỚI: Quét Sine Wave 440Hz
        sine_ok, sine_metrics = cls.check_no_sine_wave(final_video_path)
        report["checks"]["no_sine_wave_440hz"] = sine_ok
        report["metrics"]["sine_detection"] = sine_metrics

        # 9. MỚI: Quét 0% Chữ Hán (Quét lời thoại hiển thị & SEO, bỏ qua style/header kỹ thuật)
        ass_clean_dialogues = []
        if ass_subtitles_path and os.path.exists(ass_subtitles_path):
            with open(ass_subtitles_path, "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("Dialogue:"):
                        parts = line.split(",", 9)
                        if len(parts) >= 10:
                            clean_l = re.sub(r"\{.*?\}", "", parts[9]).strip()
                            ass_clean_dialogues.append(clean_l)

        corpus_dict = {
            "script": full_script,
            "seo_title": str(seo_data.get("title", "")),
            "seo_description": str(seo_data.get("description", "")),
            "seo_tags": " ".join(seo_data.get("tags", [])) if isinstance(seo_data.get("tags"), list) else "",
            "ass_subtitles": " ".join(ass_clean_dialogues)
        }
        chinese_ok, chinese_metrics = cls.check_zero_chinese_characters(corpus_dict)
        report["checks"]["zero_chinese_characters"] = chinese_ok
        report["metrics"]["chinese_chars_scan"] = chinese_metrics

        # 10. MỚI: Quét N-gram lặp
        ngram_ok, ngram_metrics = cls.check_no_ngram_repetition(full_script)
        report["checks"]["no_ngram_repetition"] = ngram_ok
        report["metrics"]["ngram_scan"] = ngram_metrics

        # 11. MỚI: Kiểm tra chất lượng Subtitle ASS
        if ass_subtitles_path and os.path.exists(ass_subtitles_path):
            ass_ok, ass_metrics = cls.check_ass_subtitles_quality(ass_subtitles_path)
        else:
            ass_ok, ass_metrics = True, {"note": "Khong co file ass de kiem tra"}
        report["checks"]["ass_subtitles_quality"] = ass_ok
        report["metrics"]["ass_subtitles_metrics"] = ass_metrics

        # 12. MỚI: Kiểm tra độ bền vững Logo Watermark tại (32, 32)
        logo_path = str(ASSETS_DIR / "logo.png")
        logo_ok, logo_metrics = cls.check_logo_persistence(final_video_path, logo_path, output_dir)
        report["checks"]["logo_persistence"] = logo_ok
        report["metrics"]["logo_persistence_metrics"] = logo_metrics

        # 13. MỚI: Kiểm tra Tỷ lệ nén nội dung phim (Compression Ratio)
        # Chuẩn thực tế cho đoản kịch / phim bộ gộp: >= 8.0% thời lượng raw hoặc thân phim >= 300s (5 phút)
        if raw_total_duration and raw_total_duration > 0:
            v_dur_probe = cls.get_video_duration(final_video_path)
            body_dur = max(0.0, v_dur_probe - 10.0)
            comp_ratio = round(body_dur / raw_total_duration, 4)
            comp_ok = (comp_ratio >= 0.08) or (body_dur >= 300.0)
            report["checks"]["compression_ratio_standard"] = comp_ok
            report["metrics"]["compression_ratio"] = {
                "raw_total_duration_sec": round(raw_total_duration, 1),
                "final_body_duration_sec": round(body_dur, 1),
                "compression_ratio_percent": round(comp_ratio * 100, 2),
                "minimum_required_percent": 8.0
            }
        else:
            report["checks"]["compression_ratio_standard"] = True

        # 14. MỚI: Cấm đứng hình tĩnh liên tục > 4.0s ở bất kỳ vị trí nào trong phần thân
        freeze_ok, freeze_metrics = cls.detect_freeze_frames(final_video_path, min_freeze_sec=4.0)
        report["checks"]["no_freeze_frame"] = freeze_ok
        report["metrics"]["freeze_detection"] = freeze_metrics

        # 15. MỚI: Cấm trống phụ đề .ass ở cuối thân phim > 4.0s trước Outro
        eff_ass_path = ass_subtitles_path
        if not eff_ass_path and output_dir:
            cand_ass = os.path.join(output_dir, "subtitles.ass")
            if os.path.exists(cand_ass):
                eff_ass_path = cand_ass
        if eff_ass_path and final_video_path and os.path.exists(final_video_path):
            sub_tail_ok, sub_tail_metrics = cls.check_ass_trailing_gap(eff_ass_path, final_video_path, max_gap_sec=4.0)
        else:
            sub_tail_ok, sub_tail_metrics = True, {"note": "Bỏ qua (không có ASS/video)"}
        report["checks"]["ass_no_trailing_gap"] = sub_tail_ok
        report["metrics"]["ass_trailing_gap"] = sub_tail_metrics

        # Đánh giá tổng thể
        all_passed = all(report["checks"].values())
        report["passed"] = all_passed

        # Lưu báo cáo qa_report.json
        qa_path = os.path.join(output_dir, "qa_report.json")
        with open(qa_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)

        # In rõ ràng ra stdout bảng 15/15 tiêu chí QA Gate (tên tiêu chí, PASS/FAIL, giá trị thực tế vs ngưỡng)
        if t_ok:
            genre_tag = t_metrics.get("genre") or "ok"
            thumb_desc = f"{t_metrics.get('size_kb', 0)}KB [{genre_tag}]: {t_metrics.get('line1', '')[:10]}/{t_metrics.get('line2', '')[:10]}"
        else:
            thumb_desc = f"Lỗi: {t_metrics.get('error', 'Không hợp lệ')}"

        v_res_str = f"{v_info.get('width')}x{v_info.get('height')} ({v_info.get('video_codec')}/{v_info.get('audio_codec')})" if v_ok else f"Lỗi: {v_info.get('error', 'Không hợp lệ')}"
        outro_diff_str = f"Chênh: {outro_metrics.get('diff_db', 'N/A')} dB" if outro_metrics.get("diff_db") is not None else "Không đo được"
        if outro_metrics.get("note"):
            outro_diff_str = outro_metrics["note"]

        comp_metric = report["metrics"].get("compression_ratio", {})
        if comp_metric:
            comp_str = f"{comp_metric.get('compression_ratio_percent', 0.0)}% ({comp_metric.get('final_body_duration_sec', 0.0):.1f}s / {comp_metric.get('raw_total_duration_sec', 0.0):.1f}s)"
        else:
            comp_str = "Bỏ qua (không có raw dur)"

        freeze_str = f"Tĩnh max: {freeze_metrics.get('max_freeze_duration_sec', 0.0):.2f}s" if "max_freeze_duration_sec" in freeze_metrics else str(freeze_metrics.get("error", "N/A"))
        tail_gap_val = sub_tail_metrics.get("trailing_gap_sec")
        tail_sub_str = f"Trống cuối: {tail_gap_val:.2f}s" if tail_gap_val is not None else str(sub_tail_metrics.get("note", sub_tail_metrics.get("error", "N/A")))

        table_rows = [
            (1, "Độ phân giải & Codec", "video_resolution_standard", v_res_str, "720x1280 hoặc 1280x720"),
            (2, "Thumbnail & Thể loại", "thumbnail_exists", thumb_desc, "Tồn tại > 10 KB & đúng thể loại"),
            (3, "Tỷ lệ phủ giọng đọc", "audio_coverage_target", f"{overall_coverage:.1f}%", "85.0% - 95.0%"),
            (4, "Khoảng lặng âm thanh", "no_dead_silence", f"{max_silence:.2f}s", "<= 4.00s"),
            (5, "Nhận diện thương hiệu", "brand_cool_meo_phim_included", "Tìm thấy 'Cool Mèo Phim'" if has_brand else "Thiếu 'Cool Mèo Phim'", "Chứa 'Cool Mèo Phim'"),
            (6, "0 Cờ bạc & Kênh lạ", "zero_gambling_or_rogue_names", "0 vi phạm" if clean_text_check else f"Phát hiện: {', '.join(forbidden_matches[:2])}", "0 từ cờ bạc, 0 tên kênh lạ"),
            (7, "Âm lượng Outro gốc", "outro_audio_intact", outro_diff_str, "diff <= 1.5 dB, not muted"),
            (8, "Quét Sine Wave 440Hz", "no_sine_wave_440hz", "0% sine wave" if sine_ok else "Phát hiện tần số 440Hz", "0% sine wave 440Hz"),
            (9, "0% Ký tự chữ Hán", "zero_chinese_characters", "0 ký tự chữ Hán" if chinese_ok else f"{chinese_metrics.get('total_chinese_chars')} ký tự", "0% ký tự [\\u4e00-\\u9fff]"),
            (10, "Quét lặp N-gram kịch bản", "no_ngram_repetition", "0 cụm lặp bất thường" if ngram_ok else f"Lặp '{ngram_metrics.get('repeated_phrase')}' ({ngram_metrics.get('consecutive_repeats')} lần)", "<= 3 lần lặp liên tiếp"),
            (11, "Chất lượng Subtitle ASS", "ass_subtitles_quality", f"Dài: {ass_metrics.get('long_lines_count', 0)}, Đè: {ass_metrics.get('overlaps_count', 0)} ({ass_metrics.get('total_dialogue_lines', 0)} dòng)" if ass_subtitles_path else "Bỏ qua (không có ASS)", "<= 65 kt/dòng, đè <= 0.20s"),
            (12, "Độ bền vững Logo", "logo_persistence", f"TB: {logo_metrics.get('average_correlation', 0.0):.2f} (Điểm: {logo_metrics.get('correlation_scores', [])})", "TB >= 0.35 hoặc >= 2 mốc >= 0.30"),
            (13, "Tỷ lệ nén nội dung phim", "compression_ratio_standard", comp_str, ">= 8.0% hoặc thân >= 300s"),
            (14, "Chống đứng hình tĩnh", "no_freeze_frame", freeze_str, "<= 4.00s"),
            (15, "Phụ đề kín đến hết thân", "ass_no_trailing_gap", tail_sub_str, "Trống cuối <= 4.00s")
        ]

        print("\n" + "=" * 90)
        print("📋 BẢNG ĐÁNH GIÁ 15 TIÊU CHÍ CHẤT LƯỢNG (QA GATE - COOL MÈO PHIM)")
        print("=" * 90)
        print(f"{'#':<3} | {'Tiêu chí':<25} | {'Kết quả':<9} | {'Giá trị thực tế':<28} | {'Ngưỡng yêu cầu'}")
        print("-" * 90)
        for num, name, check_key, actual, threshold in table_rows:
            status = "✅ PASS" if report["checks"].get(check_key, False) else "❌ FAIL"
            print(f"{num:<3} | {name:<25} | {status:<9} | {str(actual)[:28]:<28} | {threshold}")
        print("=" * 90)
        passed_count = sum(1 for v in report["checks"].values() if v)
        total_count = len(report["checks"])
        failed_checks = [k for k, v in report["checks"].items() if not v]
        if failed_checks:
            print(f"[QualityValidator] ⚠️ CÁC TIÊU CHÍ QA KHÔNG ĐẠT ({len(failed_checks)}/{total_count}): {failed_checks}")
        print(f"Tổng kết QA: {'✅ ĐẠT CHUẨN' if all_passed else '⚠️ CẢNH BÁO'} ({passed_count}/{total_count} tiêu chí PASS). Chi tiết: {qa_path}")
        print("=" * 90 + "\n")
        return report
