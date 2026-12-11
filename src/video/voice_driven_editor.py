import os
import re
import math
import time
import json
import subprocess
from pathlib import Path
from dataclasses import dataclass, field
from typing import List, Dict, Any, Tuple, Optional
from config.settings import Settings, ASSETS_DIR, TMP_DIR
from src.audio.tts_engine import TTSEngine

# Từ điển các cụm từ ghép tiếng Việt và danh xưng thường gặp trong review phim
COMPOUND_PAIRS = {
    ('tiểu', 'thư'), ('tổng', 'tài'), ('hoàng', 'thượng'), ('hoàng', 'hậu'),
    ('hoàng', 'đế'), ('thái', 'tử'), ('vương', 'gia'), ('vương', 'phi'),
    ('công', 'chúa'), ('công', 'tử'), ('phu', 'nhân'), ('thiếu', 'gia'),
    ('gia', 'chủ'), ('đại', 'nhân'), ('tướng', 'quân'), ('nô', 'tỳ'),
    ('nha', 'hoàn'), ('thị', 'vệ'), ('mẫu', 'thân'), ('phụ', 'thân'),
    ('huynh', 'đệ'), ('tỷ', 'muội'), ('tuyệt', 'đối'), ('xuyên', 'không'),
    ('trùng', 'sinh'), ('tai', 'nạn'), ('hôn', 'mê'), ('tỉnh', 'dậy'),
    ('bất', 'ngờ'), ('kinh', 'hoàng'), ('nguy', 'hiểm'), ('sống', 'sót'),
    ('hãm', 'hại'), ('trả', 'thù'), ('phản', 'bội'), ('đau', 'đớn'),
    ('tuyệt', 'vọng'), ('biến', 'mất'), ('xuất', 'hiện'), ('thân', 'phận'),
    ('sự', 'thật'), ('hợp', 'đồng'), ('kết', 'hôn'), ('ly', 'hôn'),
    ('tập', 'đoàn'), ('tiểu', 'thuyết'), ('bảo', 'bọc'), ('bình', 'thường'),
    ('khán', 'giả'), ('long', 'thành'), ('mèo', 'phim'), ('tiếp', 'theo'),
    ('đón', 'xem'), ('đăng', 'ký'), ('thực', 'sự'), ('đặc', 'biệt'),
    ('hạnh', 'phúc'), ('tương', 'lai'), ('quá', 'khứ'), ('hiện', 'tại'),
    ('thiên', 'kim'), ('tướng', 'quốc'), ('đối', 'ngoại'), ('nữ', 'cường')
}

def clean_word_for_bond(w: str) -> str:
    return re.sub(r'[^\w\s]', '', w).lower()

def is_bonded_pair(w1: str, w2: str) -> bool:
    """Kiểm tra xem 2 từ liền kề có phải từ ghép hoặc tên riêng cần giữ liền dòng không."""
    c1, c2 = clean_word_for_bond(w1), clean_word_for_bond(w2)
    if (c1, c2) in COMPOUND_PAIRS:
        return True
    # Giữ liền tên riêng viết hoa 2 từ liên tiếp (Lâm Chiêu, Chiêu Hoa, Vũ Miên, Long Thành...)
    if w1 and w2 and w1[0].isupper() and w2[0].isupper() and not w1.isupper() and not w2.isupper():
        return True
    return False

def split_words_naturally(words: List[str], min_w: int = 4, max_w: int = 6) -> List[List[str]]:
    """
    Tách danh sách từ thành các cụm 4-6 từ tự nhiên, không ngắt đôi từ ghép hoặc tên nhân vật.
    Sử dụng quy hoạch động để tối ưu độ dài và tránh để lại từ mồ côi (1-2 từ).
    """
    n = len(words)
    if n <= max_w:
        return [words]

    memo = {}

    def solve(idx: int) -> Tuple[float, List[List[str]]]:
        if idx == n:
            return 0.0, []
        rem = n - idx
        if rem <= max_w:
            return 0.0, [words[idx:]]
        if idx in memo:
            return memo[idx]

        best_cost = float('inf')
        best_lines = []

        for take in range(min_w, max_w + 1):
            next_idx = idx + take
            if next_idx > n:
                break
            rem_after = n - next_idx
            if 0 < rem_after < min_w:
                continue

            # Ưu tiên các dòng 4-5 từ
            cost = (take - 5) ** 2
            # Phạt nặng nếu điểm ngắt chia đôi từ ghép hoặc tên riêng
            if next_idx < n and is_bonded_pair(words[next_idx - 1], words[next_idx]):
                cost += 500.0
            # Thưởng nhẹ nếu ngắt tại dấu ngắt nhịp (, ; :)
            if words[next_idx - 1].endswith((',', ';', ':')):
                cost -= 15.0

            future_cost, future_lines = solve(next_idx)
            total = cost + future_cost
            if total < best_cost:
                best_cost = total
                best_lines = [words[idx:next_idx]] + future_lines

        if best_cost == float('inf'):
            mid = (rem + 1) // 2
            take = max(min_w - 1, min(max_w + 1, mid))
            next_idx = idx + take
            _, future_lines = solve(next_idx)
            best_lines = [words[idx:next_idx]] + future_lines
            best_cost = 100.0

        memo[idx] = (best_cost, best_lines)
        return memo[idx]

    _, result = solve(0)
    return result if result else [words]

@dataclass
class OrientationProfile:
    """Hồ sơ định dạng video (Dọc hoặc Ngang)."""
    name: str
    width: int
    height: int
    fps: int
    frosted_glass_x: int
    frosted_glass_y: int
    frosted_glass_w: int
    frosted_glass_h: int
    frosted_glass_center_y: int
    sub_font: str
    sub_fontsize: int
    sub_pos: str
    sub_words_per_line_min: int
    sub_words_per_line_max: int
    logo_size: int
    logo_x: int
    logo_y: int
    is_vertical: bool

VERTICAL_PROFILE = OrientationProfile(
    name="vertical_720x1280",
    width=720,
    height=1280,
    fps=30,
    frosted_glass_x=Settings.FROSTED_GLASS_X,
    frosted_glass_y=Settings.FROSTED_GLASS_Y,
    frosted_glass_w=Settings.FROSTED_GLASS_W,
    frosted_glass_h=Settings.FROSTED_GLASS_H,
    frosted_glass_center_y=Settings.FROSTED_GLASS_CENTER_Y,
    sub_font="Arial",
    sub_fontsize=Settings.SUBTITLE_FONT_SIZE_VERTICAL,
    sub_pos=rf"\pos(360,{Settings.FROSTED_GLASS_CENTER_Y})",
    sub_words_per_line_min=4,
    sub_words_per_line_max=6,
    logo_size=120,
    logo_x=32,
    logo_y=32,
    is_vertical=True
)

HORIZONTAL_PROFILE = OrientationProfile(
    name="horizontal_1280x720",
    width=1280,
    height=720,
    fps=30,
    frosted_glass_x=128,
    frosted_glass_y=472,
    frosted_glass_w=1024,
    frosted_glass_h=100,
    frosted_glass_center_y=522,
    sub_font="Arial",
    sub_fontsize=Settings.SUBTITLE_FONT_SIZE_HORIZONTAL,
    sub_pos=r"\pos(640,522)",
    sub_words_per_line_min=4,
    sub_words_per_line_max=6,
    logo_size=110,
    logo_x=32,
    logo_y=32,
    is_vertical=False
)

class CompressionPlanner:
    """
    Bộ lập kế hoạch nén thông minh:
    - Đoản kịch dọc (gốc 2-3h): nén còn 40%-50% (45-90p trọn bộ).
    - Phim bộ dài (gốc 15-30h): nén còn 15%-25% (2-3.5h trọn bộ, tự chia Part nếu > 3.5h = 12600s).
    - Cắt sạch thời lượng chết: nhạc đầu/cuối tập, cảnh đi lại chậm, nhìn nhau im lặng.
    """

    MAX_PART_DURATION_SEC: float = 3.5 * 3600.0  # 12600s = 3.5h

    @classmethod
    def calculate_plan(
        cls,
        raw_duration_sec: float,
        drama_type: str = "short_drama"
    ) -> Dict[str, Any]:
        """
        Tính toán mục tiêu thời lượng nén và số Part phân chia.
        """
        raw_hours = raw_duration_sec / 3600.0

        if drama_type == "long_series" or raw_hours > 5.0:
            # Phim bộ dài: nén còn 15% - 25% (mặc định chọn 20%)
            min_ratio, max_ratio, target_ratio = 0.15, 0.25, 0.20
            target_duration = raw_duration_sec * target_ratio

            # Nếu > 3.5 giờ (12600s), tự động chia Part
            if target_duration > cls.MAX_PART_DURATION_SEC:
                num_parts = math.ceil(target_duration / cls.MAX_PART_DURATION_SEC)
                part_duration = target_duration / num_parts
            else:
                num_parts = 1
                part_duration = target_duration

            target_min_sec = raw_duration_sec * min_ratio
            target_max_sec = raw_duration_sec * max_ratio
            desc = f"Phim bộ dài ({raw_hours:.1f}h gốc) -> Nén {target_ratio*100:.0f}% còn {target_duration/3600:.2f}h chia {num_parts} Part"

        else:
            # Đoản kịch dọc: nén còn 40% - 50% (mặc định chọn 45%)
            min_ratio, max_ratio, target_ratio = 0.40, 0.50, 0.45
            target_duration = raw_duration_sec * target_ratio

            # Đảm bảo phạm vi 45p (2700s) - 90p (5400s) nếu phim gốc 2-3h
            if raw_duration_sec >= 7200.0:
                target_duration = max(2700.0, min(5400.0, target_duration))

            num_parts = 1
            part_duration = target_duration
            target_min_sec = raw_duration_sec * min_ratio
            target_max_sec = raw_duration_sec * max_ratio
            desc = f"Đoản kịch dọc ({raw_hours:.1f}h gốc) -> Nén {target_ratio*100:.0f}% còn {target_duration/60:.1f} phút trọn bộ"

        return {
            "drama_type": drama_type,
            "raw_duration_sec": raw_duration_sec,
            "target_ratio": target_ratio,
            "target_duration_sec": target_duration,
            "target_min_sec": target_min_sec,
            "target_max_sec": target_max_sec,
            "num_parts": num_parts,
            "part_duration_sec": part_duration,
            "description": desc
        }

    @classmethod
    def filter_dead_time(
        cls,
        clip_ranges: List[Dict[str, float]],
        episode_duration: float,
        intro_cut_sec: float = 35.0,
        outro_cut_sec: float = 45.0
    ) -> List[Dict[str, float]]:
        """
        Lọc bỏ thời lượng chết:
        - Cắt sạch nhạc intro đầu tập (0 .. intro_cut_sec)
        - Cắt sạch nhạc outro cuối tập (episode_duration - outro_cut_sec .. episode_duration)
        """
        valid_ranges = []
        active_start = intro_cut_sec
        active_end = max(active_start, episode_duration - outro_cut_sec)

        for r in clip_ranges:
            start = max(active_start, r.get("start", 0.0))
            end = min(active_end, r.get("end", episode_duration))
            if end - start >= 2.0:
                valid_ranges.append({
                    "start": round(start, 2),
                    "end": round(end, 2),
                    "duration": round(end - start, 2)
                })

        return valid_ranges

class VoiceDrivenEditor:
    r"""
    Bộ dựng video theo Thuật toán Tiếng Dẫn Hình (Voice-Driven Editing):
    1. Nhận diện tỷ lệ khung hình (Orientation Profile) bằng ffprobe.
    2. Nhận narration_blocks (lời kể ngôi 3 + source_clip_ranges).
    3. Đo T_audio thực tế từng câu với edge-tts / ffprobe.
    4. Cắt ghép hình ảnh đúng chính xác T_audio giây từ source_clip_ranges,
       tuyệt đối không giữ một góc quay quá 6-7s (chia lát cắt động 3-6s).
    5. Render theo Dual Orientation Profile:
       - Profile Dọc: 720x1280 @ 30fps, Khung 80% 576x1024 tại (72,128), Frosted Glass y=840..1020, Sub Arial 32pt \pos(360,930), Logo 120x120.
       - Profile Ngang: 1280x720 @ 30fps, Khung 80% 1024x576 tại (128,72), Frosted Glass y=472..572, Sub Arial 34pt \pos(640,522), Logo 110x110,
         Outro dọc đặt giữa nền blurred pillarbox 1280x720 100% volume.
    """

    last_render_stats: Dict[str, Any] = {}
    END_CARD_TRIM_SEC: float = 6.0
    MAX_TPAD_SEC: float = 1.5
    BACKWARD_BORROW_SEC: float = 180.0

    @classmethod
    def probe_video(cls, video_path: str) -> Dict[str, Any]:
        """Dò thông số kỹ thuật và nhận diện tỷ lệ khung hình video bằng ffprobe."""
        if not os.path.exists(video_path):
            raise FileNotFoundError(f"Không tìm thấy file video: {video_path}")

        cmd = [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height,r_frame_rate,duration",
            "-of", "json",
            video_path
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            raise RuntimeError(f"Lỗi ffprobe: {res.stderr}")

        data = json.loads(res.stdout)
        stream = data["streams"][0]
        width = int(stream["width"])
        height = int(stream["height"])

        # Tính duration nếu stream chưa có
        duration = float(stream.get("duration", 0.0))
        if duration <= 0:
            cmd_dur = [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                video_path
            ]
            r_dur = subprocess.run(cmd_dur, capture_output=True, text=True, timeout=10)
            duration = float(r_dur.stdout.strip() or 0.0)

        is_vertical = height > width
        profile = VERTICAL_PROFILE if is_vertical else HORIZONTAL_PROFILE

        return {
            "width": width,
            "height": height,
            "duration": duration,
            "aspect_ratio": width / height if height > 0 else 1.0,
            "is_vertical": is_vertical,
            "orientation": "vertical" if is_vertical else "horizontal",
            "profile": profile
        }

    @staticmethod
    def _subtract_used_intervals(
        ranges: List[Dict[str, float]],
        used_intervals: Optional[List[Tuple[float, float]]],
        min_len: float = 2.6
    ) -> List[Dict[str, float]]:
        """Trừ bỏ các khoảng timestamp nguồn đã dùng khỏi danh sách range để tránh lặp cảnh 100%."""
        if not used_intervals:
            return [dict(r) for r in ranges if (r["end"] - r["start"]) >= min_len]

        cleaned: List[Dict[str, float]] = []
        sorted_used = sorted(used_intervals, key=lambda x: x[0])
        for r in ranges:
            cur_list = [(float(r["start"]), float(r["end"]))]
            for u_st, u_en in sorted_used:
                next_list = []
                for c_st, c_en in cur_list:
                    if u_en <= c_st + 0.1 or u_st >= c_en - 0.1:
                        next_list.append((c_st, c_en))
                    else:
                        if u_st - c_st >= min_len:
                            next_list.append((c_st, u_st))
                        if c_en - u_en >= min_len:
                            next_list.append((u_en, c_en))
                cur_list = next_list
            for st, en in cur_list:
                if en - st >= min_len:
                    cleaned.append({"start": round(st, 2), "end": round(en, 2), "len": round(en - st, 2)})
        return cleaned

    @classmethod
    def _build_backward_pool_ranges(
        cls,
        usable_end: float,
        used_intervals: Optional[List[Tuple[float, float]]] = None,
        window_sec: float = 180.0,
        chunk_sec: float = 12.0,
    ) -> List[Dict[str, float]]:
        """
        Mở rộng lùi ngược tối đa 2-3 phút (mặc định 180s) trước end-card để mượn các lát cảnh chưa dùng
        khi chương cuối chạm biên nguồn. Luôn bảo đảm mốc kết thúc <= usable_end.
        """
        if usable_end <= 4.0:
            return []
        borrow_start = max(0.0, usable_end - max(30.0, window_sec))
        raw_chunks: List[Dict[str, float]] = []
        t = borrow_start
        step = max(6.0, min(14.0, chunk_sec))
        while t + 2.6 <= usable_end:
            c_en = min(usable_end, round(t + step, 2))
            if c_en - t >= 2.6:
                raw_chunks.append({"start": round(t, 2), "end": c_en, "len": round(c_en - t, 2)})
            t = round(c_en + 0.5, 2)
        if not raw_chunks and usable_end - borrow_start >= 2.6:
            raw_chunks.append({"start": round(borrow_start, 2), "end": round(usable_end, 2), "len": round(usable_end - borrow_start, 2)})
        return cls._subtract_used_intervals(raw_chunks, used_intervals, min_len=2.6)

    @classmethod
    def slice_visual_to_audio(
        cls,
        t_audio: float,
        source_clip_ranges: List[Dict[str, float]],
        min_cut_sec: float = 2.0,
        max_cut_sec: float = 2.8,
        chapter_pool_ranges: Optional[List[Dict[str, float]]] = None,
        used_intervals: Optional[List[Tuple[float, float]]] = None,
        max_consecutive_same_range: int = 2,
        source_duration: Optional[float] = None,
        is_last_chapter: bool = False,
        allow_backward_expand: bool = True,
        full_bleed: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        """
        Thuật toán Chia Lát Cắt Động Không Lặp Cảnh (No-Loop Dynamic Visual Slicing):
        - Rút ngắn mỗi lát cắt xuống 2.0s - 2.8s (tuyệt đối <= 3.0s).
        - Ở chương cuối (is_last_chapter=True), luôn loại bỏ 5-8s end-card/credits tĩnh ở cuối file gốc (6.0s mặc định).
        - Nếu quỹ cảnh của chương cuối không đủ thời lượng audio (do chạm biên cuối), tự động mở rộng lùi ngược
          biên bắt đầu (mượn các lát cảnh chưa dùng trong 2-3 phút cuối trước end-card) thay vì đứng hình tpad.
        - TUYỆT ĐỐI KHÔNG quay vòng lại mốc thời gian nguồn đã dùng trong cùng đoạn thoại khi vẫn còn cảnh chưa dùng.
        - Full-Bleed (`full_bleed=True`): zoom `1.08x - 1.12x` + lệch tâm ±2%, tốc độ `1.04x - 1.08x`, nhảy cóc `3.5s - 6.0s`.
        - Legacy (`full_bleed=False`): zoom `1.08x / 1.18x`, tốc độ `1.16x / 1.22x`, nhảy cóc `4.5s - 8.0s`.
        """
        if t_audio <= 0:
            return []

        use_full_bleed = Settings.FULL_BLEED_MODE if full_bleed is None else bool(full_bleed)
        zoom_cycle = (1.08, 1.10, 1.12) if use_full_bleed else (1.18, 1.08)
        speed_cycle = (1.04, 1.06, 1.08) if use_full_bleed else (1.22, 1.16)
        offset_x_cycle = (0.02, -0.02, 0.015, -0.015) if use_full_bleed else (0.0,)
        offset_y_cycle = (0.015, -0.02, -0.015, 0.02) if use_full_bleed else (0.0,)

        usable_end: Optional[float] = None
        if source_duration is not None and source_duration > 0:
            if is_last_chapter and source_duration > 25.0:
                usable_end = max(12.0, float(source_duration) - cls.END_CARD_TRIM_SEC)
            elif is_last_chapter and source_duration > 15.0:
                usable_end = max(8.0, float(source_duration) - min(cls.END_CARD_TRIM_SEC, float(source_duration) * 0.20))
            else:
                usable_end = float(source_duration)

        def _clamp_ranges(r_list: List[Dict[str, float]]) -> List[Dict[str, float]]:
            out = []
            for r in (r_list or []):
                st = max(0.0, float(r.get("start", 0.0)))
                en = float(r.get("end", 0.0))
                if usable_end is not None:
                    en = min(usable_end, en)
                if en - st >= 1.0:
                    out.append({"start": round(st, 2), "end": round(en, 2), "len": round(en - st, 2)})
            return out

        # 1. Chuẩn hóa dải nguồn chính, kẹp theo usable_end (cắt end-card), trừ khoảng đã sử dụng
        raw_primary = _clamp_ranges(source_clip_ranges or [])
        if not raw_primary:
            if usable_end is not None:
                fb_start = max(0.0, usable_end - cls.BACKWARD_BORROW_SEC)
                raw_primary = [{"start": round(fb_start, 2), "end": round(usable_end, 2), "len": round(max(1.0, usable_end - fb_start), 2)}]
            else:
                raw_primary = [{"start": 35.0, "end": 90.0, "len": 55.0}]

        working_ranges = cls._subtract_used_intervals(raw_primary, used_intervals, min_len=2.2)
        if not working_ranges and not allow_backward_expand:
            working_ranges = [dict(r) for r in raw_primary]
        for wr in working_ranges:
            wr["is_pool"] = False

        # 2. Tính danh sách thời lượng các lát cắt (2.0s - 2.8s)
        if t_audio <= max_cut_sec:
            slice_durations = [round(t_audio, 2)]
        else:
            k = max(2, math.ceil(t_audio / max_cut_sec))
            avg = t_audio / k
            while avg > max_cut_sec:
                k += 1
                avg = t_audio / k

            if avg < min_cut_sec and k > 2 and (t_audio / (k - 1)) <= max_cut_sec:
                k -= 1
                avg = t_audio / k

            slice_durations = []
            rem = t_audio
            for i in range(k - 1):
                cur = round(avg, 2)
                slice_durations.append(cur)
                rem -= cur
            slice_durations.append(round(rem, 2))

        k = len(slice_durations)
        needed_raw_video = sum(
            dur * speed_cycle[idx % len(speed_cycle)]
            for idx, dur in enumerate(slice_durations)
        )
        default_jump_est = max(0, k - 1) * (4.5 if use_full_bleed else 5.2)

        # Kéo thêm dải cảnh lân cận chưa sử dụng trong cùng chương nếu thiếu quỹ thời gian hoặc thiếu đa dạng cảnh
        available_duration = sum(r["len"] for r in working_ranges)
        clamped_pool = _clamp_ranges(chapter_pool_ranges or [])
        if clamped_pool and (available_duration < needed_raw_video + default_jump_est or (len(working_ranges) == 1 and k >= 4)):
            existing_spans = [(r["start"], r["end"]) for r in working_ranges]
            combined_used = list(used_intervals or []) + existing_spans
            extra_pool = cls._subtract_used_intervals(clamped_pool, combined_used, min_len=3.2)
            tail_anchor = working_ranges[-1]["end"] if working_ranges else 0.0
            forward_extra = [ep for ep in extra_pool if ep["start"] > tail_anchor]
            other_extra = [ep for ep in extra_pool if ep["start"] <= tail_anchor]
            for ep in forward_extra + other_extra:
                ep["is_pool"] = True
                working_ranges.append(ep)
            available_duration = sum(r["len"] for r in working_ranges)

        # Mở rộng lùi ngược biên bắt đầu nếu chạm biên cuối nguồn hoặc thiếu quỹ thời gian thực tế
        if allow_backward_expand and usable_end is not None and available_duration < needed_raw_video + 2.0:
            existing_spans = [(r["start"], r["end"]) for r in working_ranges]
            combined_used = list(used_intervals or []) + existing_spans
            backward_extra = cls._build_backward_pool_ranges(
                usable_end=usable_end,
                used_intervals=combined_used,
                window_sec=cls.BACKWARD_BORROW_SEC,
                chunk_sec=12.0,
            )
            if not backward_extra and usable_end > cls.BACKWARD_BORROW_SEC:
                backward_extra = cls._build_backward_pool_ranges(
                    usable_end=usable_end,
                    used_intervals=combined_used,
                    window_sec=usable_end,
                    chunk_sec=12.0,
                )
            for be in backward_extra:
                be["is_pool"] = True
                working_ranges.append(be)
            available_duration = sum(r["len"] for r in working_ranges)

        if not working_ranges:
            working_ranges = [dict(r) for r in raw_primary]
            for wr in working_ranges:
                wr["is_pool"] = False
            available_duration = sum(r["len"] for r in working_ranges)

        num_transitions = max(1, k - len(working_ranges))
        surplus = max(0.0, available_duration - needed_raw_video)
        affordable_jump = surplus / float(num_transitions)

        range_cursors = []
        for r in working_ranges:
            range_cursors.append({
                "start": float(r["start"]),
                "end": float(r["end"]),
                "cursor": float(r["start"]),
                "is_pool": bool(r.get("is_pool", False)),
            })

        def _find_next_usable_slot(req_raw_dur: float, prefer_idx: int, last_idx: int, consec: int) -> Tuple[int, float]:
            n_r = len(range_cursors)
            if n_r == 0:
                return -1, 0.0
            candidate_order = list(range(n_r))
            start_pos = prefer_idx % n_r
            candidate_order = candidate_order[start_pos:] + candidate_order[:start_pos]
            if consec >= max_consecutive_same_range and n_r > 1 and last_idx in candidate_order:
                candidate_order.remove(last_idx)
                candidate_order.append(last_idx)

            for r_i in candidate_order:
                rc = range_cursors[r_i]
                if rc["cursor"] + req_raw_dur <= rc["end"] + 0.05:
                    return r_i, rc["cursor"]

            best_i = -1
            best_rem = 0.0
            for r_i in range(n_r):
                rc = range_cursors[r_i]
                rem_len = rc["end"] - rc["cursor"]
                if rem_len > best_rem:
                    best_rem = rem_len
                    best_i = r_i
            if best_i != -1 and best_rem >= 1.0:
                return best_i, range_cursors[best_i]["cursor"]
            return -1, 0.0

        visual_cuts: List[Dict[str, Any]] = []
        cur_pref_idx = 0
        last_used_idx = -1
        consec_count = 0

        for idx, dur in enumerate(slice_durations):
            cut_zoom = zoom_cycle[idx % len(zoom_cycle)]
            cut_speed = speed_cycle[idx % len(speed_cycle)]
            c_off_x = offset_x_cycle[idx % len(offset_x_cycle)]
            c_off_y = offset_y_cycle[idx % len(offset_y_cycle)]
            req_raw_dur = round(dur * cut_speed, 2)

            if use_full_bleed:
                nominal_jump = 3.5 + round(((idx + 1) * 1.1) % 2.5, 2)
                min_nom = 3.5
            else:
                nominal_jump = 4.5 + round(((idx + 1) * 1.7) % 3.5, 2)
                min_nom = 4.5

            if affordable_jump >= nominal_jump:
                step_jump = nominal_jump
            elif affordable_jump >= min_nom:
                step_jump = round(max(min_nom, affordable_jump * 0.92), 2)
            elif affordable_jump >= 2.5:
                step_jump = round(max(2.5, affordable_jump * 0.90), 2)
            else:
                step_jump = round(max(0.2, affordable_jump * 0.80), 2)

            r_i, cut_start = _find_next_usable_slot(dur, cur_pref_idx, last_used_idx, consec_count)

            if r_i == -1:
                break

            rc = range_cursors[r_i]
            avail_here = rc["end"] - cut_start
            raw_consume = min(avail_here, max(dur, req_raw_dur))
            cut_dur = round(min(dur, avail_here), 2)
            if cut_dur < dur and (dur - cut_dur) > 0.25:
                cut_start = round(cut_start, 2)
                cut_end = round(min(rc["end"], cut_start + cut_dur), 2)
                actual_dur = round(cut_end - cut_start, 2)
                visual_cuts.append({
                    "start": cut_start,
                    "end": cut_end,
                    "raw_end": round(min(rc["end"], cut_start + actual_dur * cut_speed), 2),
                    "duration": actual_dur,
                    "zoom": cut_zoom,
                    "speed": cut_speed,
                    "crop_offset_x": c_off_x,
                    "crop_offset_y": c_off_y,
                })
                rc["cursor"] = rc["end"]
                rem_dur = round(dur - actual_dur, 2)
                next_i, n_start = _find_next_usable_slot(rem_dur, r_i + 1, r_i, 1)
                if next_i != -1:
                    nrc = range_cursors[next_i]
                    sub_dur = round(min(rem_dur, nrc["end"] - n_start), 2)
                    sub_end = round(n_start + sub_dur, 2)
                    visual_cuts.append({
                        "start": round(n_start, 2),
                        "end": sub_end,
                        "raw_end": round(min(nrc["end"], n_start + sub_dur * cut_speed), 2),
                        "duration": sub_dur,
                        "zoom": cut_zoom,
                        "speed": cut_speed,
                        "crop_offset_x": c_off_x,
                        "crop_offset_y": c_off_y,
                    })
                    nrc["cursor"] = max(nrc["cursor"], n_start + sub_dur * cut_speed + step_jump)
                    cur_pref_idx = next_i
                    last_used_idx = next_i
                    consec_count = 1
                continue

            cut_start = round(cut_start, 2)
            cut_end = round(min(rc["end"], cut_start + dur), 2)
            raw_end = round(min(rc["end"], cut_start + raw_consume), 2)
            actual_dur = round(cut_end - cut_start, 2)

            visual_cuts.append({
                "start": cut_start,
                "end": cut_end,
                "raw_end": raw_end,
                "duration": actual_dur,
                "zoom": cut_zoom,
                "speed": cut_speed,
                "crop_offset_x": c_off_x,
                "crop_offset_y": c_off_y,
            })

            next_needed_here = slice_durations[idx + 1] if idx + 1 < k else dur
            max_safe_jump = max(0.0, (rc["end"] - next_needed_here) - cut_end)
            effective_jump = step_jump
            if len(range_cursors) == 1 or rc["end"] - cut_end >= next_needed_here + step_jump:
                effective_jump = min(step_jump, max_safe_jump) if max_safe_jump > 0 else step_jump

            next_cursor = cut_end + effective_jump
            if raw_end <= cut_end + effective_jump:
                next_cursor = max(next_cursor, raw_end + min(0.5, max(0.0, max_safe_jump - effective_jump)))
            rc["cursor"] = round(next_cursor, 2)

            if r_i == last_used_idx:
                consec_count += 1
            else:
                last_used_idx = r_i
                consec_count = 1

            if rc["cursor"] + min_cut_sec > rc["end"] or (consec_count >= max_consecutive_same_range and len(range_cursors) > 1):
                cur_pref_idx = (r_i + 1) % len(range_cursors)
            else:
                cur_pref_idx = r_i

        # Ghi nhận khoảng đã tiêu thụ trước khi xét bù khẩn cấp
        if used_intervals is not None:
            for vc in visual_cuts:
                used_intervals.append((float(vc["start"]), float(vc.get("raw_end", vc["end"]))))

        # Khóa chống thiếu quỹ hình gây freeze tpad > 1.5s: nếu vẫn còn thiếu > 1.2s so với t_audio,
        # rút thêm lát cắt thật (speed=1.0, luân phiên lát 2.0-2.6s) từ toàn bộ dải [0..usable_end] sạch
        covered = sum(vc["duration"] for vc in visual_cuts)
        if usable_end is not None and usable_end > 4.0 and covered + cls.MAX_TPAD_SEC < t_audio:
            deficit = round(t_audio - covered, 2)
            borrow_hi = usable_end
            borrow_lo = max(0.0, borrow_hi - cls.BACKWARD_BORROW_SEC)
            step_pos = borrow_lo
            guard_i = 0
            while deficit > 0.5 and guard_i < 40:
                guard_i += 1
                piece_dur = round(min(2.4, max(1.2, deficit)), 2)
                if step_pos + piece_dur > borrow_hi:
                    step_pos = 0.0 if (borrow_lo > 0.0 and guard_i == 1) else borrow_lo
                    if step_pos + piece_dur > borrow_hi:
                        piece_dur = round(max(1.0, borrow_hi - step_pos), 2)
                        if piece_dur < 1.0:
                            break
                c_end = round(min(borrow_hi, step_pos + piece_dur), 2)
                actual_p = round(c_end - step_pos, 2)
                if actual_p < 0.8:
                    break
                visual_cuts.append({
                    "start": round(step_pos, 2),
                    "end": c_end,
                    "raw_end": c_end,
                    "duration": actual_p,
                    "zoom": zoom_cycle[guard_i % len(zoom_cycle)],
                    "speed": 1.0,
                    "crop_offset_x": offset_x_cycle[guard_i % len(offset_x_cycle)],
                    "crop_offset_y": offset_y_cycle[guard_i % len(offset_y_cycle)],
                })
                deficit = round(deficit - actual_p, 2)
                step_pos = round(step_pos + actual_p + 3.2, 2)
                if step_pos + 1.5 > borrow_hi:
                    step_pos = max(0.0, borrow_lo + ((guard_i * 1.3) % max(1.0, (borrow_hi - borrow_lo) * 0.5)))

        return visual_cuts

    @classmethod
    def compute_chapter_subtitle_geometry(
        cls,
        probe_info: Dict[str, Any],
        sub_detection: Optional[Dict[str, Any]] = None,
        inset_ratio: float = 0.80,
        avg_zoom: Optional[float] = None,
        full_bleed: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Quy đổi tọa độ dải phụ đề gốc [y_min_norm, y_max_norm] qua phép zoom trung bình
        về tọa độ cố định trên khung thành phẩm:
        - Khi `full_bleed=True`: tính trực tiếp trên canvas đầy đủ `w x h` (không trừ 128px viền 80%).
        - Khi `full_bleed=False`: tính trên khung lồng 80% + offset `inner_y` như legacy.
        """
        use_full_bleed = Settings.FULL_BLEED_MODE if full_bleed is None else bool(full_bleed)
        eff_zoom = (1.10 if use_full_bleed else 1.13) if avg_zoom is None else float(avg_zoom)

        profile: OrientationProfile = probe_info["profile"]
        w, h = profile.width, profile.height
        cx = w // 2
        det = sub_detection or {}
        has_sub = bool(det.get("has_sub", False))
        slim_glass_h = 112 if h > w else 92

        if use_full_bleed:
            inner_w = (w // 2) * 2
            inner_h = (h // 2) * 2
            inner_x = 0
            inner_y = 0

            if has_sub and det.get("y_min_norm") is not None and det.get("y_max_norm") is not None:
                raw_y_min = float(det["y_min_norm"])
                raw_y_max = float(det["y_max_norm"])
                raw_center_norm = 0.5 * (raw_y_min + raw_y_max)
                zoomed_center_norm = max(0.56, min(0.82, 0.5 + eff_zoom * (raw_center_norm - 0.5)))
                fg_center_target = zoomed_center_norm * inner_h
            else:
                raw_y_min = None
                raw_y_max = None
                fg_center_target = (
                    float(Settings.FULL_BLEED_SUB_CENTER_Y)
                    if (w == 720 and h == 1280)
                    else 0.78 * inner_h
                )

            fg_glass_y = max(
                8,
                min(inner_h - slim_glass_h - 8, (int(round(fg_center_target - slim_glass_h / 2.0)) // 2) * 2),
            )
            y_center = (int(round(fg_center_target)) // 2) * 2
            return {
                "has_sub": has_sub,
                "full_bleed": True,
                "raw_y_min_norm": raw_y_min,
                "raw_y_max_norm": raw_y_max,
                "inner_w": inner_w,
                "inner_h": inner_h,
                "inner_x": inner_x,
                "inner_y": inner_y,
                "fg_glass_y": fg_glass_y,
                "fg_glass_h": slim_glass_h,
                "y_center": y_center,
                "sub_pos": rf"\pos({cx},{y_center})",
            }

        inner_w = (round(w * inset_ratio) // 2) * 2
        inner_h = (round(h * inset_ratio) // 2) * 2
        inner_x = (w - inner_w) // 2
        inner_y = (h - inner_h) // 2

        if has_sub and det.get("y_min_norm") is not None and det.get("y_max_norm") is not None:
            raw_y_min = float(det["y_min_norm"])
            raw_y_max = float(det["y_max_norm"])
            raw_center_norm = 0.5 * (raw_y_min + raw_y_max)
            zoomed_center_norm = max(0.54, min(0.91, 0.5 + eff_zoom * (raw_center_norm - 0.5)))
            fg_center_target = zoomed_center_norm * inner_h
        else:
            raw_y_min = None
            raw_y_max = None
            fg_center_target = 0.78 * inner_h

        fg_glass_y = max(
            8,
            min(inner_h - slim_glass_h - 8, (int(round(fg_center_target - slim_glass_h / 2.0)) // 2) * 2)
        )
        fg_center_actual = fg_glass_y + slim_glass_h // 2
        y_center = (int(round(inner_y + fg_center_actual)) // 2) * 2

        return {
            "has_sub": has_sub,
            "full_bleed": False,
            "raw_y_min_norm": raw_y_min,
            "raw_y_max_norm": raw_y_max,
            "inner_w": inner_w,
            "inner_h": inner_h,
            "inner_x": inner_x,
            "inner_y": inner_y,
            "fg_glass_y": fg_glass_y,
            "fg_glass_h": slim_glass_h,
            "y_center": y_center,
            "sub_pos": rf"\pos({cx},{y_center})"
        }

    @classmethod
    def generate_profile_subtitles_ass(
        cls,
        subtitles_data: List[Dict[str, Any]],
        output_ass_path: str,
        profile: OrientationProfile,
        custom_sub_pos: Optional[str] = None,
        full_bleed: Optional[bool] = None,
    ):
        r"""
        Sinh file phụ đề ASS chuẩn hóa theo Profile:
        - Bắt buộc chia cứng 4-6 từ/dòng tự nhiên qua split_words_naturally, TUYỆT ĐỐI TỐI ĐA 1 DÒNG DUY NHẤT.
        - Chiều cao không bao giờ vượt quá dải kính mờ (h=116px ngang / h=96px dọc).
        - Hậu kiểm timestamp: block[i].end <= block[i+1].start (0% đè chữ).
        - Lọc sạch 100% ký tự chữ Hán.
        """
        def format_ass_time(seconds: float) -> str:
            h = int(seconds // 3600)
            m = int((seconds % 3600) // 60)
            s = int(seconds % 60)
            cs = int(round((seconds - int(seconds)) * 100))
            if cs >= 100:
                s += 1
                cs = 0
            return f"{h:01d}:{m:02d}:{s:02d}.{cs:02d}"

        # 1. Tách từng câu thành các chunk 4-6 từ tự nhiên với mốc thời gian riêng biệt
        w_min = profile.sub_words_per_line_min
        w_max = profile.sub_words_per_line_max

        raw_events = []
        for sub in subtitles_data:
            text = re.sub(r"[\u4e00-\u9fff]+", "", sub.get("text", "")).strip()
            text = re.sub(r"(?:Cu\s*lờ|Kun|Cun|Cu-?un|Cu-?ul|Kool)\s*Mèo\s*Phim", "Cool Mèo Phim", text, flags=re.IGNORECASE)
            if "Cool" not in text:
                text = re.sub(r"\bkênh\s+Mèo\s+Phim\b", "Cool Mèo Phim", text, flags=re.IGNORECASE)
            text = re.sub(r"\s+", " ", text).strip()
            if not text:
                continue

            words = text.split()
            if not words:
                continue

            t_start = float(sub["start"])
            t_end = float(sub["end"])
            t_dur = max(0.4, t_end - t_start)

            # Chia từ thành các cụm 4-6 từ tự nhiên, không ngắt đôi từ ghép hoặc tên riêng
            chunks = split_words_naturally(words, w_min, w_max)

            total_words = len(words)
            cur_t = t_start
            for c_idx, c in enumerate(chunks):
                c_dur = max(0.25, (len(c) / total_words) * t_dur)
                c_end = t_end if (c_idx == len(chunks) - 1) else min(t_end, cur_t + c_dur)
                c_end = max(cur_t + 0.15, c_end)
                line_str = " ".join(c)
                raw_events.append({
                    "start": cur_t,
                    "end": c_end,
                    "text": line_str
                })
                cur_t = c_end

        # 2. Hậu kiểm timestamp: Đảm bảo 0% chồng lấn và KHÔNG BAO GIỜ làm rơi câu cuối
        raw_events.sort(key=lambda x: x["start"])
        clean_events = []
        for i in range(len(raw_events)):
            ev = dict(raw_events[i])
            if clean_events:
                prev = clean_events[-1]
                if prev["end"] > ev["start"]:
                    # Rút gọn mốc kết thúc dòng trước tránh chồng lấn, giữ dòng sau đủ hiển thị
                    prev["end"] = max(prev["start"] + 0.15, ev["start"] - 0.02)
                    ev["start"] = max(ev["start"], prev["end"] + 0.01)
                    ev["end"] = max(ev["start"] + 0.20, ev["end"])
            if ev["end"] > ev["start"] + 0.08:
                clean_events.append(ev)

        # 3. Tạo header và events
        use_full_bleed = Settings.FULL_BLEED_MODE if full_bleed is None else bool(full_bleed)
        font_name = profile.sub_font
        fontsize = profile.sub_fontsize
        default_fb_y = (
            Settings.FULL_BLEED_SUB_CENTER_Y
            if profile.is_vertical
            else int(round(profile.height * 0.78))
        )
        pos_tag = custom_sub_pos or (
            rf"\pos({profile.width // 2},{default_fb_y})"
            if use_full_bleed
            else profile.sub_pos
        )
        if use_full_bleed:
            style_line = (
                f"Style: CoolStyle,{font_name},{fontsize},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
                "-1,0,0,0,100,100,0.4,0,1,3.2,2.0,5,60,60,200,1"
            )
        else:
            style_line = (
                f"Style: CoolStyle,{font_name},{fontsize},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
                "-1,0,0,0,100,100,0.5,0,1,2.0,1.0,5,80,80,20,1"
            )

        header = f"""[Script Info]
Title: Cool Mèo Phim Subtitles ({profile.name})
ScriptType: v4.00+
WrapStyle: 0
ScaledBorderAndShadow: yes
PlayResX: {profile.width}
PlayResY: {profile.height}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{style_line}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
        event_lines = []
        for ev in clean_events:
            s_str = format_ass_time(ev["start"])
            e_str = format_ass_time(ev["end"])
            text_field = f"{{{pos_tag}}}{ev['text']}"
            event_lines.append(f"Dialogue: 0,{s_str},{e_str},CoolStyle,,0,0,0,,{text_field}")

        content = header + "\n".join(event_lines) + "\n"
        with open(output_ass_path, "w", encoding="utf-8") as f:
            f.write(content)
        print(f"[VoiceDrivenEditor] Đã tạo phụ đề ASS ({profile.name}) chuẩn 4-6 từ/dòng ({len(event_lines)} dòng): {output_ass_path}")

    @classmethod
    def prepare_outro_for_profile(
        cls,
        outro_input: str,
        output_path: str,
        profile: OrientationProfile
    ) -> bool:
        """
        Chuẩn hóa Outro Mèo Thần Tài (100% volume gốc):
        - Profile Dọc: scale=720:1280 @ 30fps stereo 48k.
        - Profile Ngang: Outro dọc đặt giữa nền blurred pillarbox 1280x720 100% volume!
        """
        if not os.path.exists(outro_input):
            print(f"[VoiceDrivenEditor] Cảnh báo: Không tìm thấy outro {outro_input}")
            return False

        if profile.is_vertical:
            # Profile Dọc
            vf = (
                f"scale={profile.width}:{profile.height}:force_original_aspect_ratio=increase,"
                f"crop={profile.width}:{profile.height},setsar=1,fps={profile.fps},"
                f"format={Settings.VIDEO_PIX_FMT}"
            )
            cmd = [
                "ffmpeg", "-y",
                "-i", outro_input,
                "-vf", vf,
                "-af", "aresample=48000:async=1,aformat=channel_layouts=stereo,volume=1.0",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                "-c:a", "aac", "-b:a", "192k",
                output_path
            ]
        else:
            # Profile Ngang: Outro dọc đặt ở trung tâm nền blurred pillarbox 1280x720
            vf = (
                f"[0:v]scale={profile.width}:{profile.height}:force_original_aspect_ratio=increase,"
                f"crop={profile.width}:{profile.height},boxblur=20:5,setsar=1,fps={profile.fps}[bg];"
                f"[0:v]scale=-2:{profile.height}:force_original_aspect_ratio=decrease,setsar=1,fps={profile.fps}[fg];"
                f"[bg][fg]overlay=(W-w)/2:0:shortest=1,format={Settings.VIDEO_PIX_FMT}[v_out]"
            )
            cmd = [
                "ffmpeg", "-y",
                "-i", outro_input,
                "-filter_complex", vf,
                "-map", "[v_out]",
                "-map", "0:a",
                "-af", "aresample=48000:async=1,aformat=channel_layouts=stereo,volume=1.0",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                "-c:a", "aac", "-b:a", "192k",
                output_path
            ]

        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return res.returncode == 0 and os.path.exists(output_path)

    @classmethod
    def render_voice_driven_video(
        cls,
        source_video: str,
        narration_blocks: List[Dict[str, Any]],
        output_video_path: str,
        tmp_dir: str,
        drama_type: str = "short_drama",
        include_outro: bool = True,
        is_last_chapter: bool = False,
        sub_detection: Optional[Dict[str, Any]] = None
    ) -> bool:
        """
        Quy trình Dựng Tiếng Dẫn Hình toàn diện:
        1. Nhận diện tỷ lệ bằng ffprobe -> Khởi tạo Profile (Dọc hoặc Ngang), dùng dải sub đồng thuận toàn phim (hoặc tự dò toàn file nếu chưa truyền).
        2. Tổng hợp giọng đọc TTS và đo thời lượng T_audio từng câu.
        3. Cắt lát hình ảnh 2.0-2.8s từ source_clip_ranges khớp từng T_audio (tự động loại 6s end-card & mở rộng lùi ngược ở chương cuối).
        4. Render video áp dụng kính mờ Frosted Glass + Logo + Subtitle ASS theo đúng Profile (tpad tối đa <= 1.5s).
        5. Ghép Outro 100% volume gốc.
        """
        tmp_path = Path(tmp_dir)
        tmp_path.mkdir(parents=True, exist_ok=True)

        # 1. Nhận diện tỷ lệ & Dùng dải phụ đề đồng thuận toàn phim (hoặc tự dò toàn video nếu chưa truyền)
        from src.video.subtitle_detector import SubtitleBandDetector
        probe_info = cls.probe_video(source_video)
        profile: OrientationProfile = probe_info["profile"]
        use_full_bleed = bool(Settings.FULL_BLEED_MODE)
        active_mask_mode = Settings.SUBTITLE_MASK_MODE.strip().lower()
        eff_logo_x, eff_logo_y, eff_logo_size = Settings.get_logo_placement(
            profile.width, profile.height, full_bleed=use_full_bleed
        )
        if sub_detection is None:
            sub_detection = SubtitleBandDetector.detect_movie_subtitle_band(source_video)
        sub_geom = cls.compute_chapter_subtitle_geometry(
            probe_info,
            sub_detection,
            inset_ratio=(1.0 if use_full_bleed else 0.80),
            full_bleed=use_full_bleed,
        )
        mode_desc = f"FullBleed={'ON' if use_full_bleed else 'OFF'}|Mask={active_mask_mode}"
        print(
            f"[VoiceDrivenEditor] Kích hoạt hồ sơ: {profile.name} ({probe_info['width']}x{probe_info['height']}) [{mode_desc}] | "
            f"Sub gốc={'y=[' + str(sub_geom['raw_y_min_norm']) + ', ' + str(sub_geom['raw_y_max_norm']) + ']' if sub_geom['has_sub'] else 'KHÔNG CÓ'} -> "
            f"ASS={sub_geom['sub_pos']}, Logo=({eff_logo_x},{eff_logo_y},{eff_logo_size})"
        )

        # 2. Xử lý kịch bản, TTS và Lát cắt hình ảnh
        from src.intelligence.review_writer import ReviewWriter
        processed_blocks = []
        all_cuts = []
        all_subtitles = []
        current_timeline = 0.0
        total_voice_duration = 0.0

        valid_blocks = [b for b in narration_blocks if b.get("script", "").strip()]
        num_valid = len(valid_blocks)
        pause_dur = 1.2 if num_valid > 1 else 0.0
        buffer_pad_sec = 0.7  # Đệm im lặng 0.6s-0.8s cuối câu kết trước Outro

        # Xác định biên cuối hữu dụng: luôn cắt bỏ 5-8s end-card/credits tĩnh ở cuối chương cuối
        source_dur = float(probe_info.get("duration") or 0.0)
        if is_last_chapter and source_dur > 25.0:
            usable_end = max(12.0, source_dur - cls.END_CARD_TRIM_SEC)
        elif is_last_chapter and source_dur > 15.0:
            usable_end = max(8.0, source_dur - min(cls.END_CARD_TRIM_SEC, source_dur * 0.20))
        else:
            usable_end = source_dur

        chapter_pool_ranges: List[Dict[str, float]] = []
        for b in valid_blocks:
            for cr in (b.get("source_clip_ranges") or []):
                st_c = max(0.0, float(cr.get("start", 0.0)))
                en_c = min(usable_end, float(cr.get("end", 0.0))) if usable_end > 0 else float(cr.get("end", 0.0))
                if en_c - st_c >= 2.0:
                    chapter_pool_ranges.append({"start": st_c, "end": en_c, "len": en_c - st_c})
        if usable_end > 20.0:
            safe_s = min(35.0, usable_end * 0.12) if not is_last_chapter else max(0.0, usable_end - cls.BACKWARD_BORROW_SEC)
            safe_e = usable_end if is_last_chapter else max(safe_s + 10.0, usable_end - min(35.0, usable_end * 0.12))
            for chunk_s in range(int(safe_s), max(int(safe_s), int(safe_e) - 4), 12):
                c_end = min(safe_e, float(chunk_s + 12))
                if c_end - chunk_s >= 3.0:
                    chapter_pool_ranges.append({"start": float(chunk_s), "end": round(c_end, 2), "len": round(c_end - chunk_s, 2)})

        used_intervals: List[Tuple[float, float]] = []
        prev_script_text = ""

        for idx, block in enumerate(valid_blocks):
            raw_script = block.get("script", "").strip()
            script_text = ReviewWriter.deduplicate_seam_overlap(prev_script_text, raw_script)
            script_text = ReviewWriter.fix_self_paired_name_repetition(script_text)
            if not script_text:
                script_text = ReviewWriter.deduplicate_stuttered_words(raw_script)
            is_first = (idx == 0)
            is_last = (idx == num_valid - 1)
            if is_last:
                script_text = ReviewWriter.strip_outro_duplicate_cta(script_text) or script_text
            prev_script_text = script_text
            clip_ranges = block.get("source_clip_ranges", [])

            # Nghỉ thở tự nhiên 1.2s giữa các khối kịch bản (trừ khối đầu tiên)
            b_pause = 0.0 if is_first else pause_dur
            # Khoảng đệm 0.7s (trong ngưỡng 0.6s-0.8s) sau câu cuối để câu chốt vang trọn vẹn trước Outro
            b_pad = buffer_pad_sec if is_last else 0.0

            # 1. Tạo audio giọng đọc cho block kèm timestamps từng câu
            time.sleep(1.5)
            block_audio_file = str(tmp_path / f"voice_block_{idx}.mp3")
            t_audio, sent_timings = TTSEngine.synthesize_with_timestamps(script_text, block_audio_file)
            measured_audio = TTSEngine.get_audio_duration(block_audio_file)
            if measured_audio > 0:
                t_audio = max(t_audio, measured_audio)
            if t_audio <= 0:
                raise RuntimeError(f"LỖI TTS: Không thể tạo audio cho khối #{idx}: '{script_text[:40]}...'. Dừng job để sửa kết nối, tuyệt đối không dùng audio giả!")

            total_voice_duration += t_audio

            # 2. Xử lý audio pause đệm giữa các cảnh (tạo MP3 đồng chuẩn 48kHz stereo để concat sạch 100%)
            if b_pause > 0:
                pause_mp3 = str(tmp_path / f"voice_pause_{idx}.mp3")
                subprocess.run([
                    "ffmpeg", "-nostdin", "-y", "-f", "lavfi",
                    "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                    "-t", str(b_pause),
                    "-c:a", "libmp3lame", "-ar", "48000", "-ac", "2", "-b:a", "192k",
                    pause_mp3
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                processed_blocks.append({
                    "block_id": f"pause_{idx}",
                    "script": "",
                    "t_audio": b_pause,
                    "audio_file": pause_mp3,
                    "cuts": []
                })

            processed_blocks.append({
                "block_id": idx,
                "script": script_text,
                "t_audio": t_audio,
                "audio_file": block_audio_file,
                "cuts": []
            })

            # Nếu là khối cuối, thêm đệm im lặng 0.7s trước Outro
            if b_pad > 0:
                pad_mp3 = str(tmp_path / "voice_pad_final.mp3")
                subprocess.run([
                    "ffmpeg", "-nostdin", "-y", "-f", "lavfi",
                    "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                    "-t", str(b_pad),
                    "-c:a", "libmp3lame", "-ar", "48000", "-ac", "2", "-b:a", "192k",
                    pad_mp3
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                processed_blocks.append({
                    "block_id": "pad_final",
                    "script": "",
                    "t_audio": b_pad,
                    "audio_file": pad_mp3,
                    "cuts": []
                })

            # 3. Tính tổng thời lượng hình ảnh cho khối này (khớp chính xác thời lượng audio + pad)
            t_visual_needed = round(b_pause + t_audio + b_pad, 2)

            # Cắt lát hình ảnh không lặp cảnh (No-Loop), tự động cắt end-card & mở rộng lùi ngược khi chạm biên cuối
            cuts = cls.slice_visual_to_audio(
                t_visual_needed,
                clip_ranges,
                chapter_pool_ranges=chapter_pool_ranges,
                used_intervals=used_intervals,
                source_duration=usable_end if usable_end > 0 else source_dur,
                is_last_chapter=is_last_chapter,
                allow_backward_expand=True,
            )
            all_cuts.extend(cuts)

            # 4. Tạo dữ liệu phụ đề: Đảm bảo MỌI phân đoạn có tiếng nói đều sinh đủ dòng ASS tới hết câu cuối
            sub_start_base = current_timeline + b_pause
            if sent_timings:
                block_sub_start_idx = len(all_subtitles)
                for st in sent_timings:
                    disp = TTSEngine.normalize_narration_text(st.get("text", "")).strip()
                    if not disp:
                        continue
                    s_abs = sub_start_base + float(st.get("start_sec", 0.0))
                    e_abs = sub_start_base + max(float(st.get("end_sec", 0.0)), float(st.get("duration", 0.0)) + float(st.get("start_sec", 0.0)))
                    if all_subtitles and s_abs < all_subtitles[-1]["end"]:
                        s_abs = all_subtitles[-1]["end"] + 0.01
                        e_abs = max(s_abs + 0.25, e_abs)
                    all_subtitles.append({
                        "start": s_abs,
                        "end": max(s_abs + 0.25, e_abs),
                        "text": disp
                    })
                if len(all_subtitles) > block_sub_start_idx:
                    all_subtitles[-1]["end"] = max(all_subtitles[-1]["end"], sub_start_base + t_audio)
                else:
                    all_subtitles.append({
                        "start": sub_start_base,
                        "end": sub_start_base + t_audio,
                        "text": TTSEngine.normalize_narration_text(script_text) or script_text
                    })
            else:
                all_subtitles.append({
                    "start": sub_start_base,
                    "end": sub_start_base + t_audio,
                    "text": TTSEngine.normalize_narration_text(script_text) or script_text
                })

            current_timeline += t_visual_needed

        cls.last_render_stats = {
            "total_voice_duration": total_voice_duration,
            "timeline_duration": current_timeline
        }

        if not processed_blocks:
            print("[VoiceDrivenEditor] Không có khối nội dung nào để dựng.")
            return False

        # 3. Ghép nối toàn bộ audio giọng đọc (re-encode đồng bộ 48kHz stereo để tránh lỗi mối nối & lệch PTS)
        concat_audio_txt = str(tmp_path / "audio_concat.txt")
        full_voice_path = str(tmp_path / "full_voice_track.mp3")
        with open(concat_audio_txt, "w", encoding="utf-8") as f:
            for b in processed_blocks:
                safe_p = Path(b["audio_file"]).resolve().as_posix()
                f.write(f"file '{safe_p}'\n")

        subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-f", "concat", "-safe", "0",
            "-i", concat_audio_txt,
            "-af", "aresample=48000:async=1,aformat=channel_layouts=stereo",
            "-c:a", "libmp3lame", "-ar", "48000", "-ac", "2", "-b:a", "192k",
            full_voice_path
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # 4. Cắt và nối các lát cắt hình ảnh từ phim gốc với Lá Chắn Bản Quyền Lớp 1 & Lớp 2
        from src.video.copyright_shield import CopyrightShield
        from src.video.subtitle_eraser import SubtitleEraser

        max_valid_end = usable_end if usable_end > 0 else source_dur
        should_inpaint_sub = (
            active_mask_mode == "per_char_inpaint"
            and bool(sub_geom["has_sub"])
            and sub_geom["raw_y_min_norm"] is not None
            and sub_geom["raw_y_max_norm"] is not None
        )

        def _render_single_cut(cut_info: Dict[str, Any], out_p: str, cut_tag_idx: int) -> bool:
            c_start = max(0.0, float(cut_info["start"]))
            if max_valid_end > 1.0 and c_start >= max_valid_end - 0.5:
                c_start = max(0.0, max_valid_end - min(3.0, max_valid_end * 0.5))
            c_dur = float(cut_info["duration"])
            c_zoom = cut_info.get("zoom", 1.10 if use_full_bleed else (1.08 if (cut_tag_idx % 2 == 1) else 1.18))
            c_speed = cut_info.get("speed", 1.06 if use_full_bleed else (1.16 if (cut_tag_idx % 2 == 1) else 1.22))
            c_off_x = float(cut_info.get("crop_offset_x", 0.0))
            c_off_y = float(cut_info.get("crop_offset_y", 0.0))
            avail_src = max(0.5, max_valid_end - c_start) if max_valid_end > 0 else (c_dur * c_speed + 0.15)
            raw_read_dur = round(min(avail_src, c_dur * c_speed + 0.15), 3)
            eff_out_dur = round(min(c_dur, raw_read_dur / max(1.0, c_speed) + 0.05), 3)

            cut_filter = CopyrightShield.get_cut_filter(
                width=profile.width,
                height=profile.height,
                zoom_ratio=c_zoom,
                speed_factor=c_speed,
                apply_dark_tint=False,
                sub_y_min_norm=sub_geom["raw_y_min_norm"],
                sub_y_max_norm=sub_geom["raw_y_max_norm"],
                has_sub=sub_geom["has_sub"],
                crop_offset_x=c_off_x,
                crop_offset_y=c_off_y,
                full_bleed=use_full_bleed,
                mask_mode=active_mask_mode,
            )

            if should_inpaint_sub:
                try:
                    stats = SubtitleEraser.erase_video_clip(
                        input_path=source_video,
                        output_path=out_p,
                        y_min_norm=sub_geom["raw_y_min_norm"],
                        y_max_norm=sub_geom["raw_y_max_norm"],
                        ffmpeg_vf=cut_filter,
                        crf=22,
                        preset="ultrafast",
                        start_sec=c_start,
                        duration_sec=raw_read_dur,
                        out_duration_sec=max(0.3, eff_out_dur),
                        use_ffmpeg_decoder=True,
                    )
                    if stats.get("frames_processed", 0) > 0 and os.path.exists(out_p) and os.path.getsize(out_p) > 5000:
                        return True
                except Exception as e:
                    print(f"[VoiceDrivenEditor] SubtitleEraser fallback FFmpeg cho lát {cut_tag_idx}: {e}")

            cmd_cut = [
                "ffmpeg", "-nostdin", "-y",
                "-ss", f"{c_start:.3f}",
                "-t", f"{raw_read_dur:.3f}",
                "-i", source_video,
                "-filter_complex", cut_filter,
                "-map", "[v_out]",
                "-t", f"{max(0.3, eff_out_dur):.3f}",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22",
                "-an",
                out_p
            ]
            subprocess.run(cmd_cut, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return os.path.exists(out_p) and os.path.getsize(out_p) > 5000

        sliced_video_clips = []
        for c_idx, cut in enumerate(all_cuts):
            clip_out = str(tmp_path / f"cut_{c_idx}.mp4")
            if _render_single_cut(cut, clip_out, c_idx):
                sliced_video_clips.append(clip_out)

        # Nếu rỗng vì lý do bất khả kháng -> cắt lát động trực tiếp từ [0..max_valid_end] (CẤM -c copy lộ end-card!)
        if not sliced_video_clips and max_valid_end > 2.0:
            fb_cuts = cls.slice_visual_to_audio(
                max(4.0, current_timeline),
                [{"start": 0.0, "end": max_valid_end}],
                source_duration=max_valid_end,
                is_last_chapter=is_last_chapter,
                allow_backward_expand=True,
            )
            for fc_idx, f_cut in enumerate(fb_cuts):
                f_out = str(tmp_path / f"cut_fb_{fc_idx}.mp4")
                if _render_single_cut(f_cut, f_out, fc_idx):
                    sliced_video_clips.append(f_out)

        # Ghép các lát cắt hình ảnh
        raw_stitched_video = str(tmp_path / "raw_visual_stitched.mp4")
        if sliced_video_clips:
            v_concat_txt = str(tmp_path / "visual_concat.txt")
            with open(v_concat_txt, "w", encoding="utf-8") as f:
                for v in sliced_video_clips:
                    safe_vp = Path(v).resolve().as_posix()
                    f.write(f"file '{safe_vp}'\n")
            res_v = subprocess.run([
                "ffmpeg", "-nostdin", "-y", "-f", "concat", "-safe", "0",
                "-i", v_concat_txt, "-c", "copy", raw_stitched_video
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if res_v.returncode != 0 or not os.path.exists(raw_stitched_video) or os.path.getsize(raw_stitched_video) == 0:
                subprocess.run([
                    "ffmpeg", "-nostdin", "-y", "-f", "concat", "-safe", "0",
                    "-i", v_concat_txt, "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22", "-an", raw_stitched_video
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            # Fallback cuối cùng re-encode với setpts=PTS-STARTPTS
            subprocess.run([
                "ffmpeg", "-nostdin", "-y", "-t", f"{min(max_valid_end or current_timeline, current_timeline):.3f}",
                "-i", source_video, "-vf", "setpts=PTS-STARTPTS,hflip",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22", "-an", raw_stitched_video
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # Khóa chống đứng hình tpad > 1.5s: nếu hình còn thiếu > 1.5s so với audio, mượn thêm cảnh chuyển động thật thay vì clone 1 frame!
        actual_full_voice_dur = TTSEngine.get_audio_duration(full_voice_path)
        actual_raw_vid_dur = 0.0
        try:
            actual_raw_vid_dur = cls.probe_video(raw_stitched_video).get("duration", 0.0)
        except Exception:
            pass

        if actual_full_voice_dur > 0 and actual_raw_vid_dur > 0 and actual_raw_vid_dur < actual_full_voice_dur - cls.MAX_TPAD_SEC:
            extra_needed = round(actual_full_voice_dur - actual_raw_vid_dur, 2)
            print(f"[VoiceDrivenEditor] ⚠️ Phát hiện hình còn thiếu {extra_needed:.2f}s (> {cls.MAX_TPAD_SEC}s) -> tự động mượn thêm lát cảnh chuyển động (cấm tpad đóng băng)...")
            extra_lo = max(0.0, (max_valid_end - cls.BACKWARD_BORROW_SEC)) if max_valid_end > 0 else 0.0
            extra_hi = max(extra_lo + 4.0, max_valid_end) if max_valid_end > 0 else 60.0
            extra_cuts = cls.slice_visual_to_audio(
                extra_needed,
                [{"start": round(extra_lo, 2), "end": round(extra_hi, 2)}],
                used_intervals=[],
                source_duration=extra_hi,
                is_last_chapter=False,
                allow_backward_expand=True,
            )
            extra_clips = []
            for ex_i, ex_c in enumerate(extra_cuts):
                ex_p = str(tmp_path / f"cut_extra_{ex_i}.mp4")
                ex_c["speed"] = 1.0
                if _render_single_cut(ex_c, ex_p, len(sliced_video_clips) + ex_i):
                    extra_clips.append(ex_p)
            if extra_clips:
                all_comb = sliced_video_clips + extra_clips
                ex_concat_txt = str(tmp_path / "visual_concat_extended.txt")
                with open(ex_concat_txt, "w", encoding="utf-8") as f:
                    for v in all_comb:
                        f.write(f"file '{Path(v).resolve().as_posix()}'\n")
                ext_stitched = str(tmp_path / "raw_visual_extended.mp4")
                res_ex = subprocess.run([
                    "ffmpeg", "-nostdin", "-y", "-f", "concat", "-safe", "0",
                    "-i", ex_concat_txt, "-c", "copy", ext_stitched
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if res_ex.returncode == 0 and os.path.exists(ext_stitched) and os.path.getsize(ext_stitched) > 5000:
                    raw_stitched_video = ext_stitched
                    try:
                        actual_raw_vid_dur = cls.probe_video(raw_stitched_video).get("duration", actual_raw_vid_dur)
                    except Exception:
                        pass

        # Khóa cứng tpad chỉ dùng làm đệm tối đa <= 1.5s
        if actual_full_voice_dur > 0 and actual_raw_vid_dur > 0 and actual_raw_vid_dur < actual_full_voice_dur + 0.05:
            missing_dur = round(min(cls.MAX_TPAD_SEC, (actual_full_voice_dur + 0.10) - actual_raw_vid_dur), 2)
            if missing_dur > 0.02:
                padded_visual = str(tmp_path / "raw_visual_padded.mp4")
                res_pad = subprocess.run([
                    "ffmpeg", "-nostdin", "-y", "-i", raw_stitched_video,
                    "-vf", f"setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={missing_dur:.2f}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22", "-an", padded_visual
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if res_pad.returncode == 0 and os.path.exists(padded_visual) and os.path.getsize(padded_visual) > 5000:
                    raw_stitched_video = padded_visual

        # 5. Tạo file phụ đề ASS chuẩn theo Profile & căn đúng tọa độ Full-Bleed / Khung 80%
        ass_sub_path = str(tmp_path / "subtitles_profile.ass")
        cls.generate_profile_subtitles_ass(
            all_subtitles,
            ass_sub_path,
            profile,
            custom_sub_pos=sub_geom["sub_pos"],
            full_bleed=use_full_bleed,
        )

        # 6. Render thân phim hoàn chỉnh với Lá Chắn Bản Quyền Lớp 3 & Lớp 4
        movie_body_path = str(tmp_path / "movie_body_rendered.mp4")
        logo_path = str(ASSETS_DIR / "logo.png")
        fonts_dir = str(ASSETS_DIR / "fonts")
        bgm_path = str(ASSETS_DIR / "bgm" / "ambient_bgm.mp3")
        has_bgm = os.path.exists(bgm_path)

        safe_ass = Path(ass_sub_path).resolve().as_posix().replace(":", "\\:")
        safe_fonts = Path(fonts_dir).resolve().as_posix().replace(":", "\\:")

        # FILTERGRAPH THÂN PHIM: hỗ trợ cả Full-Bleed 100% lẫn fallback 80% inset
        v_filters = CopyrightShield.get_body_render_filter(
            width=profile.width,
            height=profile.height,
            safe_ass_path=safe_ass,
            safe_fonts_dir=safe_fonts,
            logo_size=eff_logo_size,
            logo_x=eff_logo_x,
            logo_y=eff_logo_y,
            inset_ratio=(1.0 if use_full_bleed else 0.80),
            fg_glass_y=sub_geom["fg_glass_y"],
            fg_glass_h=sub_geom["fg_glass_h"],
            has_sub=sub_geom["has_sub"],
            full_bleed=use_full_bleed,
            mask_mode=active_mask_mode,
        )

        # Hòa âm: Giọng đọc 150% + BGM 6% (nếu có)
        if has_bgm:
            a_filters = (
                f"[1:a]volume={Settings.VOL_TTS_VOICE},alimiter=limit=0.95[a_voice];"
                f"[3:a]volume={Settings.VOL_BGM}[a_bgm];"
                f"[a_voice][a_bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
                f"aresample=48000:async=1,aformat=channel_layouts=stereo[a_out]"
            )
        else:
            a_filters = (
                f"[1:a]volume={Settings.VOL_TTS_VOICE},alimiter=limit=0.95,aresample=48000:async=1,"
                f"aformat=channel_layouts=stereo[a_out]"
            )

        cmd_render = [
            "ffmpeg", "-nostdin", "-y",
            "-i", raw_stitched_video,
            "-i", full_voice_path,
            "-loop", "1", "-i", logo_path
        ]
        if has_bgm:
            cmd_render.extend(["-stream_loop", "-1", "-i", bgm_path])

        cmd_render.extend([
            "-filter_complex", f"{v_filters};{a_filters}",
            "-map", "[v_out]",
            "-map", "[a_out]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
            "-c:a", "aac", "-b:a", "192k",
            "-shortest",
            movie_body_path
        ])
        res_r = subprocess.run(cmd_render, capture_output=True, text=True, timeout=1800)
        if res_r.returncode != 0 or not os.path.exists(movie_body_path):
            print(f"[VoiceDrivenEditor] Lỗi render thân phim: {res_r.stderr[-300:]}")
            return False

        # Nếu không yêu cầu outro (ví dụ checkpoint từng tập), xuất trực tiếp thân phim
        if not include_outro:
            if os.path.exists(output_video_path):
                try: os.remove(output_video_path)
                except: pass
            os.replace(movie_body_path, output_video_path)
            print(f"[VoiceDrivenEditor] Hoàn tất render thân phim checkpoint (không outro): {output_video_path}")
            return True

        # 7. Ghép nối Outro Mèo Thần Tài (100% volume gốc)
        outro_source = str(ASSETS_DIR / "outtro.mp4")
        normalized_outro = str(tmp_path / f"normalized_outro_{profile.name}.mp4")
        if cls.prepare_outro_for_profile(outro_source, normalized_outro, profile):
            final_concat_txt = str(tmp_path / "final_outro_concat.txt")
            with open(final_concat_txt, "w", encoding="utf-8") as f:
                f.write(f"file '{Path(movie_body_path).resolve().as_posix()}'\n")
                f.write(f"file '{Path(normalized_outro).resolve().as_posix()}'\n")

            cmd_concat = [
                "ffmpeg", "-nostdin", "-y", "-f", "concat", "-safe", "0",
                "-i", final_concat_txt,
                "-c", "copy",
                output_video_path
            ]
            res_c = subprocess.run(cmd_concat, capture_output=True, text=True, timeout=300)
            if res_c.returncode != 0 or not os.path.exists(output_video_path) or os.path.getsize(output_video_path) == 0:
                print("[VoiceDrivenEditor] Thử lại ghép outro bằng re-encode...")
                cmd_reencode = [
                    "ffmpeg", "-nostdin", "-y", "-f", "concat", "-safe", "0",
                    "-i", final_concat_txt,
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22",
                    "-c:a", "aac", "-b:a", "192k",
                    output_video_path
                ]
                res_c = subprocess.run(cmd_reencode, capture_output=True, text=True, timeout=600)

            if res_c.returncode == 0 and os.path.exists(output_video_path) and os.path.getsize(output_video_path) > 0:
                print(f"[VoiceDrivenEditor] Hoàn tất render video Tiếng Dẫn Hình ({profile.name}): {output_video_path}")
                return True

        # Nếu không có outro hoặc lỗi outro, dùng luôn body
        os.replace(movie_body_path, output_video_path)
        print(f"[VoiceDrivenEditor] Hoàn tất render thân phim (không outro): {output_video_path}")
        return True

    @classmethod
    def export_short_hook_clip(
        cls,
        final_video_path: str,
        output_short_path: str,
        target_duration_sec: float = 50.0,
        min_sec: float = 45.0,
        max_sec: float = 55.0,
    ) -> Optional[str]:
        """
        Tự động cắt 1 clip Hook ngắn 45-55 giây từ đoạn mở đầu kịch tính nhất của final_review.mp4
        (đã có sẵn giọng đọc + phụ đề Việt + logo) để đăng kéo traffic YouTube Shorts / Facebook Reels.
        """
        if not Settings.EXPORT_SHORT_HOOK_CLIP:
            return None
        if not final_video_path or not os.path.exists(final_video_path):
            return None

        src_dur = float(cls.probe_video(final_video_path).get("duration") or 0.0)
        if src_dur <= 1.0:
            return None

        clamped_target = max(min_sec, min(max_sec, float(target_duration_sec)))
        clip_dur = round(min(src_dur, clamped_target), 2)
        os.makedirs(os.path.dirname(os.path.abspath(output_short_path)), exist_ok=True)

        # Thử stream copy siêu tốc trước
        cmd_copy = [
            "ffmpeg", "-nostdin", "-y",
            "-ss", "0",
            "-i", final_video_path,
            "-t", f"{clip_dur:.2f}",
            "-c", "copy",
            "-movflags", "+faststart",
            output_short_path,
        ]
        res = subprocess.run(cmd_copy, capture_output=True, text=True, timeout=120)
        if res.returncode != 0 or not os.path.exists(output_short_path) or os.path.getsize(output_short_path) < 10000:
            cmd_reenc = [
                "ffmpeg", "-nostdin", "-y",
                "-ss", "0",
                "-i", final_video_path,
                "-t", f"{clip_dur:.2f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart",
                output_short_path,
            ]
            res2 = subprocess.run(cmd_reenc, capture_output=True, text=True, timeout=300)
            if res2.returncode != 0 or not os.path.exists(output_short_path):
                print(f"[VoiceDrivenEditor] ⚠️ Không thể xuất short_hook.mp4: {res2.stderr[-200:]}")
                return None

        print(f"[VoiceDrivenEditor] 🎬 Đã xuất clip Hook ngắn ({clip_dur:.1f}s) cho Shorts/Reels: {output_short_path}")
        return output_short_path
