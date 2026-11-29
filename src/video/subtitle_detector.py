import os
import cv2
import numpy as np
from typing import Dict, Any, List, Optional, Tuple


class SubtitleBandDetector:
    """
    Bộ tự động dò vùng chứa phụ đề chữ Hán (hoặc phụ đề gốc bị đốt cứng trên video)
    bằng OpenCV + NumPy (không dùng GPU/API):
    - Chế độ toàn phim (`detect_movie_subtitle_band`): trích đều 36-48 khung hình rải suốt
      5% -> 92% thời lượng bộ phim gốc để tạo 1 bản đồ năng lượng chữ đồng thuận toàn phim.
    - Quét vùng ROI: ngang 15%-85% (tránh logo góc), dọc 55%-92% (tránh leo lên mặt diễn viên).
    - Kết hợp lọc tương phản chữ trắng/viền đen + khác biệt khung hình liên tiếp (absdiff)
      để triệt tiêu hoàn toàn logo/watermark tĩnh và cảnh nhiễu hành động rời rạc.
    - Quét cửa sổ trượt tìm đỉnh sắc nét nhất, khóa cứng độ cao dải xóa
      0.08 <= (y_max - y_min) <= 0.14 (đệm tối đa ±0.015, tuyệt đối <= 0.15, y_min >= 0.54)
      và trả về tọa độ pixel chẵn (// 2 * 2) tương thích tuyệt đối FFmpeg yuv420p.
    """

    ROI_X_START: float = 0.15
    ROI_X_END: float = 0.85
    ROI_Y_START: float = 0.55
    ROI_Y_END: float = 0.92

    MIN_Y_NORM_BOUND: float = 0.54
    MAX_Y_NORM_BOUND: float = 0.92
    MIN_BAND_HEIGHT_NORM: float = 0.08
    MAX_BAND_HEIGHT_NORM: float = 0.14
    CORE_MAX_HEIGHT_NORM: float = 0.11
    SAFETY_MARGIN_NORM: float = 0.015

    MOVIE_SAMPLE_START_RATIO: float = 0.05
    MOVIE_SAMPLE_END_RATIO: float = 0.92
    DEFAULT_MOVIE_SAMPLE_FRAMES: int = 42
    DEFAULT_AESTHETIC_CENTER_NORM: float = 0.78

    @classmethod
    def even_px(cls, val: float, min_val: int = 0, max_val: Optional[int] = None) -> int:
        """Làm tròn số nguyên chẵn (chia hết cho 2) an toàn cho FFmpeg YUV420P."""
        ev = (int(round(val)) // 2) * 2
        if ev < min_val:
            ev = min_val if min_val % 2 == 0 else min_val + 1
        if max_val is not None:
            even_max = (int(max_val) // 2) * 2
            if ev > even_max:
                ev = even_max
        return ev

    @classmethod
    def _empty_result(
        cls,
        orig_w: int,
        orig_h: int,
        frames_sampled: int,
        confidence: float,
        reason: str
    ) -> Dict[str, Any]:
        """Trả kết quả mặc định khi không phát hiện phụ đề gốc rõ ràng trên toàn bộ mẫu."""
        return {
            "has_sub": False,
            "y_min_norm": None,
            "y_max_norm": None,
            "y_center_norm": cls.DEFAULT_AESTHETIC_CENTER_NORM,
            "confidence": confidence,
            "frame_width": cls.even_px(orig_w, min_val=2),
            "frame_height": cls.even_px(orig_h, min_val=2),
            "y_min_px": 0,
            "y_max_px": 0,
            "h_px": 0,
            "frames_sampled": frames_sampled,
            "reason": reason
        }

    @classmethod
    def _clamp_band_bounds(
        cls,
        raw_y_min: float,
        raw_y_max: float,
        core_center_norm: Optional[float] = None
    ) -> Tuple[float, float]:
        """
        Cộng đệm an toàn tối đa ±0.015, kẹp y_min >= 0.54, y_max <= 0.92
        và khóa cứng độ dày 0.08 <= (y_max - y_min) <= 0.14 (không bao giờ > 0.15).
        """
        y_min = max(cls.MIN_Y_NORM_BOUND, raw_y_min - cls.SAFETY_MARGIN_NORM)
        y_max = min(cls.MAX_Y_NORM_BOUND, raw_y_max + cls.SAFETY_MARGIN_NORM)
        center = core_center_norm if core_center_norm is not None else 0.5 * (raw_y_min + raw_y_max)

        span = y_max - y_min
        if span > cls.MAX_BAND_HEIGHT_NORM:
            half = 0.5 * cls.MAX_BAND_HEIGHT_NORM
            y_min = max(cls.MIN_Y_NORM_BOUND, center - half)
            y_max = y_min + cls.MAX_BAND_HEIGHT_NORM
            if y_max > cls.MAX_Y_NORM_BOUND:
                y_max = cls.MAX_Y_NORM_BOUND
                y_min = max(cls.MIN_Y_NORM_BOUND, y_max - cls.MAX_BAND_HEIGHT_NORM)
        elif span < cls.MIN_BAND_HEIGHT_NORM:
            # Dùng 0.082 nội bộ khi cần bù đủ sàn để hiệu 2 số float làm tròn 4 chữ số luôn >= 0.08
            floor_span = min(cls.MAX_BAND_HEIGHT_NORM, cls.MIN_BAND_HEIGHT_NORM + 0.002)
            half = 0.5 * floor_span
            mid = 0.5 * (y_min + y_max)
            y_min = max(cls.MIN_Y_NORM_BOUND, mid - half)
            y_max = y_min + floor_span
            if y_max > cls.MAX_Y_NORM_BOUND:
                y_max = cls.MAX_Y_NORM_BOUND
                y_min = max(cls.MIN_Y_NORM_BOUND, y_max - floor_span)

        y_min_r = round(float(y_min), 4)
        y_max_r = round(float(y_max), 4)
        if y_max_r - y_min_r > cls.MAX_BAND_HEIGHT_NORM:
            y_max_r = round(y_min_r + cls.MAX_BAND_HEIGHT_NORM - 0.0002, 4)
        return y_min_r, y_max_r

    @classmethod
    def analyze_frames(
        cls,
        frames: List[np.ndarray],
        frame_width: Optional[int] = None,
        frame_height: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Phân tích đồng thuận danh sách khung hình BGR/Grayscale để định vị dải phụ đề gốc:
        - Lọc tương phản chữ sáng viền tối + cạnh chữ Sobel + absdiff khử logo tĩnh.
        - Giảm trọng số các khung nhiễu hành động lan rộng, tích lũy bản đồ năng lượng toàn phim.
        - Quét cửa sổ trượt tìm đỉnh sắc nét nhất trong vùng [0.55, 0.92], khóa trần độ cao <= 0.14.
        """
        if not frames or len(frames) < 2:
            return cls._empty_result(
                frame_width or 720,
                frame_height or 1280,
                len(frames or []),
                0.0,
                "insufficient_frames"
            )

        first_h, first_w = frames[0].shape[:2]
        orig_w = int(frame_width or first_w)
        orig_h = int(frame_height or first_h)

        roi_crops: List[np.ndarray] = []
        grads: List[np.ndarray] = []
        text_weights: List[np.ndarray] = []
        target_rw = 320

        x0 = int(round(first_w * cls.ROI_X_START))
        x1 = max(x0 + 8, int(round(first_w * cls.ROI_X_END)))
        y0 = int(round(first_h * cls.ROI_Y_START))
        y1 = max(y0 + 16, int(round(first_h * cls.ROI_Y_END)))
        roi_w = x1 - x0
        roi_h = y1 - y0
        scale_rw = target_rw
        scale_rh = max(48, int(round(roi_h * (target_rw / float(roi_w)))))

        k5 = np.ones((5, 5), dtype=np.uint8)
        k7 = np.ones((7, 7), dtype=np.uint8)

        for fr in frames:
            if fr is None or fr.size == 0:
                continue
            crop = fr[y0:y1, x0:x1]
            if crop.ndim == 3:
                gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            else:
                gray = crop
            resized = cv2.resize(gray, (scale_rw, scale_rh), interpolation=cv2.INTER_AREA).astype(np.float32)
            roi_crops.append(resized)

            sx = cv2.Sobel(resized, cv2.CV_32F, 1, 0, ksize=3)
            sy = cv2.Sobel(resized, cv2.CV_32F, 0, 1, ksize=3)
            grad = np.abs(sx) * 0.85 + np.minimum(np.abs(sx), np.abs(sy)) * 0.55
            grads.append(grad)

            # Lọc tương phản chữ trắng/vàng có viền đen xung quanh (triệt nhiễu áo/nền chuyển động tối)
            dark_nb = cv2.erode(resized, k7)
            light_nb = cv2.dilate(resized, k5)
            bright_near = np.clip((light_nb - 125.0) / 80.0, 0.0, 1.0)
            dark_near = np.clip((125.0 - dark_nb) / 70.0, 0.0, 1.0)
            tw = 0.15 + 0.85 * (bright_near * dark_near)
            text_weights.append(tw)

        if len(roi_crops) < 2:
            return cls._empty_result(orig_w, orig_h, len(roi_crops), 0.0, "insufficient_valid_crops")

        grad_stack = np.stack(grads, axis=0)
        static_anchor = np.percentile(grad_stack, 15, axis=0)

        pair_profiles: List[np.ndarray] = []
        for idx in range(len(roi_crops) - 1):
            g_a, g_b = roi_crops[idx], roi_crops[idx + 1]
            gr_a, gr_b = grads[idx], grads[idx + 1]
            tw_pair = np.maximum(text_weights[idx], text_weights[idx + 1])

            diff_pix = cv2.absdiff(g_a, g_b)
            diff_grad = np.abs(gr_a - gr_b)
            max_grad_pair = np.maximum(gr_a, gr_b)

            persistence_weight = np.clip(1.0 - (static_anchor / (max_grad_pair + 1e-4)) * 0.90, 0.0, 1.0)
            dynamic_edges = (
                np.maximum(0.0, diff_grad - 20.0)
                * (diff_pix > 12.0).astype(np.float32)
                * persistence_weight
                * tw_pair
            )

            row_mean = np.mean(dynamic_edges, axis=1)
            row_stroke_frac = np.mean((dynamic_edges > 14.0).astype(np.float32), axis=1)
            row_score = row_mean * np.clip(row_stroke_frac * 9.0, 0.0, 1.8)

            # Cảnh hành động hỗn loạn toàn khung bị hạ trọng số, cảnh thoại tập trung được ưu tiên
            pair_peak = float(np.max(row_score))
            pair_base = float(np.percentile(row_score, 45))
            pair_snr = pair_peak / (pair_base + 0.35)
            focus_w = float(np.clip(pair_snr / 3.0, 0.30, 1.60))
            pair_profiles.append(row_score * focus_w)

        pair_mat = np.stack(pair_profiles, axis=0)
        top_k = max(2, int(np.ceil(len(pair_profiles) * 0.35)))
        sorted_mat = np.sort(pair_mat, axis=0)
        # Kết hợp phân vị đồng thuận toàn phim + trung bình + top phản hồi để không bị 1-2 cảnh hành động đánh nhiễu
        agg_profile = (
            0.45 * np.percentile(pair_mat, 75, axis=0)
            + 0.35 * np.mean(pair_mat, axis=0)
            + 0.20 * np.mean(sorted_mat[-top_k:], axis=0)
        )

        k_smooth = max(3, int(round(scale_rh * 0.032)) | 1)
        kernel = np.ones(k_smooth, dtype=np.float32) / float(k_smooth)
        smoothed = np.convolve(agg_profile, kernel, mode="same")

        roi_span_norm = cls.ROI_Y_END - cls.ROI_Y_START
        core_win_rows = max(4, min(scale_rh, int(round((cls.CORE_MAX_HEIGHT_NORM / roi_span_norm) * scale_rh))))

        # Quét cửa sổ trượt độ cao <= 0.11 tìm dải mật độ nét chữ cao nhất trong [0.55, 0.92]
        csum = np.concatenate(([0.0], np.cumsum(smoothed, dtype=np.float64)))
        win_sums = csum[core_win_rows:] - csum[:-core_win_rows]
        win_s = int(np.argmax(win_sums))
        win_e = win_s + core_win_rows

        local_slice = smoothed[win_s:win_e]
        peak_val = float(np.max(local_slice))

        outside_mask = np.ones(scale_rh, dtype=bool)
        pad_guard = max(2, k_smooth // 2)
        outside_mask[max(0, win_s - pad_guard):min(scale_rh, win_e + pad_guard)] = False
        if np.sum(outside_mask) >= max(6, scale_rh // 5):
            baseline = float(np.percentile(smoothed[outside_mask], 40))
        else:
            baseline = float(np.percentile(smoothed, 35))

        snr = peak_val / (baseline + 0.05)
        if peak_val < 5.0 or snr < 2.2:
            return cls._empty_result(
                orig_w,
                orig_h,
                len(roi_crops),
                round(min(snr, peak_val), 3),
                "no_clear_dynamic_subtitle_band"
            )

        # Co gọn sát dải chữ bên trong cửa sổ trượt tối ưu, tuyệt đối không cho lan sang nhiễu vùng khác
        local_thresh = max(0.35, peak_val * 0.24)
        local_active = np.where(local_slice >= local_thresh)[0]
        if len(local_active) > 0:
            r_min = win_s + int(local_active[0])
            r_max = win_s + int(local_active[-1])
        else:
            peak_rel = int(np.argmax(local_slice))
            r_min = win_s + peak_rel
            r_max = win_s + peak_rel

        raw_y_min = cls.ROI_Y_START + (r_min / float(scale_rh)) * roi_span_norm
        raw_y_max = cls.ROI_Y_START + ((r_max + 1) / float(scale_rh)) * roi_span_norm

        weights_core = np.maximum(0.0, smoothed[r_min:r_max + 1])
        if float(np.sum(weights_core)) > 0.0:
            rows_coord = np.arange(r_min, r_max + 1, dtype=np.float64) + 0.5
            center_row = float(np.sum(rows_coord * weights_core) / np.sum(weights_core))
            core_center_norm = cls.ROI_Y_START + (center_row / float(scale_rh)) * roi_span_norm
        else:
            core_center_norm = 0.5 * (raw_y_min + raw_y_max)

        y_min_norm, y_max_norm = cls._clamp_band_bounds(raw_y_min, raw_y_max, core_center_norm=core_center_norm)
        y_center_norm = round(0.5 * (y_min_norm + y_max_norm), 4)

        even_h = cls.even_px(orig_h, min_val=2)
        even_w = cls.even_px(orig_w, min_val=2)
        y_min_px = cls.even_px(y_min_norm * orig_h, min_val=0, max_val=even_h - 2)
        y_max_px = cls.even_px(y_max_norm * orig_h, min_val=y_min_px + 2, max_val=even_h)
        h_px = cls.even_px(max(2, y_max_px - y_min_px), min_val=2, max_val=even_h - y_min_px)

        return {
            "has_sub": True,
            "y_min_norm": y_min_norm,
            "y_max_norm": y_max_norm,
            "y_center_norm": y_center_norm,
            "confidence": round(snr, 2),
            "frame_width": even_w,
            "frame_height": even_h,
            "y_min_px": y_min_px,
            "y_max_px": y_min_px + h_px,
            "h_px": h_px,
            "frames_sampled": len(roi_crops),
            "reason": "detected"
        }

    @classmethod
    def _sample_video_frames(
        cls,
        video_path: str,
        start_sec: Optional[float] = None,
        end_sec: Optional[float] = None,
        start_ratio: Optional[float] = None,
        end_ratio: Optional[float] = None,
        num_frames: int = 18
    ) -> Tuple[List[np.ndarray], int, int]:
        """Đọc đều tối đa `num_frames` khung hình không trùng lặp từ file video gốc."""
        if not video_path or not os.path.exists(video_path):
            return [], 720, 1280

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return [], 720, 1280

        try:
            orig_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 720)
            orig_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 1280)
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            duration = (total_frames / fps) if (fps > 0 and total_frames > 0) else 0.0

            frames: List[np.ndarray] = []
            if total_frames > 1 and fps > 0 and duration > 0:
                if start_ratio is not None and end_ratio is not None:
                    s_f = int(round(total_frames * max(0.0, min(0.95, float(start_ratio)))))
                    e_f = int(round(total_frames * max(0.05, min(1.0, float(end_ratio)))))
                else:
                    s_sec = max(0.0, float(start_sec or 0.0))
                    e_sec = float(end_sec) if (end_sec is not None and end_sec > s_sec) else duration
                    if e_sec <= s_sec:
                        s_sec, e_sec = 0.0, duration
                    s_f = int(round(s_sec * fps))
                    e_f = int(round(e_sec * fps))

                s_f = max(0, min(total_frames - 2, s_f))
                e_f = max(s_f + 1, min(total_frames - 1, e_f))
                sample_indices = np.unique(np.linspace(s_f, e_f, num=num_frames, dtype=int))
                for f_idx in sample_indices:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, int(f_idx))
                    ok, frame = cap.read()
                    if ok and frame is not None:
                        frames.append(frame)
            else:
                raw_reads: List[np.ndarray] = []
                max_buf = max(120, num_frames * 4)
                while len(raw_reads) < max_buf:
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        break
                    raw_reads.append(frame)
                if raw_reads:
                    if start_ratio is not None and end_ratio is not None and len(raw_reads) >= 12:
                        lo = max(0, int(round(len(raw_reads) * start_ratio)))
                        hi = min(len(raw_reads) - 1, int(round(len(raw_reads) * end_ratio)))
                        raw_slice = raw_reads[lo:hi + 1] if hi > lo else raw_reads
                    else:
                        raw_slice = raw_reads
                    pick = np.unique(np.linspace(0, len(raw_slice) - 1, num=min(num_frames, len(raw_slice)), dtype=int))
                    frames = [raw_slice[i] for i in pick]

            return frames, orig_w, orig_h
        finally:
            cap.release()

    @classmethod
    def detect_movie_subtitle_band(
        cls,
        video_path: str,
        num_frames: int = DEFAULT_MOVIE_SAMPLE_FRAMES
    ) -> Dict[str, Any]:
        """
        Dò phụ đề đồng thuận 1 lần trên toàn bộ video gốc (`raw_ep_001.mp4`):
        - Trích đều 36-48 khung hình rải suốt từ 5% đến 92% thời lượng phim (tránh intro & end-card).
        - Kết quả áp dụng đồng nhất cho toàn bộ các chương (không để 1 chương bị hở sub như Ch.9).
        - Độ dày dải che khóa chặt trong [0.08, 0.14] (y_min >= 0.54).
        """
        n_frames = max(36, min(48, int(num_frames)))
        frames, orig_w, orig_h = cls._sample_video_frames(
            video_path,
            start_ratio=cls.MOVIE_SAMPLE_START_RATIO,
            end_ratio=cls.MOVIE_SAMPLE_END_RATIO,
            num_frames=n_frames,
        )
        res = cls.analyze_frames(frames, frame_width=orig_w, frame_height=orig_h)
        if res["has_sub"]:
            band_h = round(res["y_max_norm"] - res["y_min_norm"], 4)
            print(
                f"[SubtitleBandDetector] Dò đồng thuận toàn phim ({res['frames_sampled']} khung 5%-92%): "
                f"has_sub=True | y=[{res['y_min_norm']:.3f}, {res['y_max_norm']:.3f}] (cao={band_h:.3f}) | "
                f"px=[{res['y_min_px']}..{res['y_max_px']}] (h={res['h_px']}px) | conf={res['confidence']}"
            )
        else:
            print(
                f"[SubtitleBandDetector] Dò đồng thuận toàn phim ({res['frames_sampled']} khung 5%-92%): "
                f"has_sub=False (conf={res['confidence']}, reason={res['reason']}) -> giữ sạch hình gốc, đặt sub Việt mặc định ~78%."
            )
        return res

    @classmethod
    def detect_subtitle_band(
        cls,
        video_path: str,
        start_sec: float = 0.0,
        end_sec: Optional[float] = None,
        num_frames: int = 18
    ) -> Dict[str, Any]:
        """
        Trích đều 15-20 khung hình từ đoạn video [start_sec, end_sec]
        và tự động phát hiện dải phụ đề gốc (không dùng GPU/API).
        """
        n_frames = max(15, min(20, int(num_frames)))
        frames, orig_w, orig_h = cls._sample_video_frames(
            video_path,
            start_sec=start_sec,
            end_sec=end_sec,
            num_frames=n_frames,
        )
        res = cls.analyze_frames(frames, frame_width=orig_w, frame_height=orig_h)
        if res["has_sub"]:
            print(
                f"[SubtitleBandDetector] Phát hiện phụ đề gốc: has_sub=True | "
                f"y=[{res['y_min_norm']:.3f}, {res['y_max_norm']:.3f}] | "
                f"px=[{res['y_min_px']}..{res['y_max_px']}] (h={res['h_px']}px) | "
                f"conf={res['confidence']}"
            )
        else:
            print(
                f"[SubtitleBandDetector] Không phát hiện phụ đề gốc rõ ràng (has_sub=False, "
                f"conf={res['confidence']}, reason={res['reason']}) -> giữ sạch hình gốc, đặt sub Việt mặc định ~78%."
            )
        return res
