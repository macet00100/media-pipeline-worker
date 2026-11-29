import os
import cv2
import numpy as np
from typing import Dict, Any, List, Optional, Tuple


class SubtitleBandDetector:
    """
    Bộ tự động dò vùng chứa phụ đề chữ Hán (hoặc phụ đề gốc bị đốt cứng trên video)
    theo từng chương bằng OpenCV + NumPy (không dùng GPU/API):
    - Trích đều 15-20 khung hình trong đoạn thời gian của chương.
    - Quét vùng ROI: ngang 15%-85% (tránh logo góc), dọc 50%-94% (tránh mặt diễn viên).
    - Kết hợp mật độ nét chữ tương phản cao (Sobel ngang-dọc) + khác biệt giữa các khung hình
      liên tiếp (absdiff) để triệt tiêu hoàn toàn logo/watermark tĩnh.
    - Trả về [y_min_norm, y_max_norm] cộng đệm an toàn ±2.2%, kẹp trong [0.50, 0.94]
      và tọa độ pixel chẵn (// 2 * 2) tương thích tuyệt đối với FFmpeg yuv420p.
    """

    ROI_X_START: float = 0.15
    ROI_X_END: float = 0.85
    ROI_Y_START: float = 0.50
    ROI_Y_END: float = 0.94
    SAFETY_MARGIN_NORM: float = 0.022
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
    def analyze_frames(
        cls,
        frames: List[np.ndarray],
        frame_width: Optional[int] = None,
        frame_height: Optional[int] = None
    ) -> Dict[str, Any]:
        """Phân tích danh sách khung hình BGR/Grayscale đã trích để định vị dải phụ đề gốc."""
        if not frames or len(frames) < 2:
            fw = cls.even_px(frame_width or 720, min_val=2)
            fh = cls.even_px(frame_height or 1280, min_val=2)
            return {
                "has_sub": False,
                "y_min_norm": None,
                "y_max_norm": None,
                "y_center_norm": cls.DEFAULT_AESTHETIC_CENTER_NORM,
                "confidence": 0.0,
                "frame_width": fw,
                "frame_height": fh,
                "y_min_px": 0,
                "y_max_px": 0,
                "h_px": 0,
                "frames_sampled": len(frames or []),
                "reason": "insufficient_frames"
            }

        first_h, first_w = frames[0].shape[:2]
        orig_w = int(frame_width or first_w)
        orig_h = int(frame_height or first_h)

        roi_crops: List[np.ndarray] = []
        grads: List[np.ndarray] = []
        target_rw = 320

        x0 = int(round(first_w * cls.ROI_X_START))
        x1 = max(x0 + 8, int(round(first_w * cls.ROI_X_END)))
        y0 = int(round(first_h * cls.ROI_Y_START))
        y1 = max(y0 + 16, int(round(first_h * cls.ROI_Y_END)))
        roi_w = x1 - x0
        roi_h = y1 - y0
        scale_rw = target_rw
        scale_rh = max(48, int(round(roi_h * (target_rw / float(roi_w)))))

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
            # Nét chữ văn bản luôn có mật độ biên dọc |sx| cao kết hợp góc cạnh |sy|,
            # giúp loại bỏ biên ngang đơn thuần của bàn ghế / khung hình chuyển động.
            grad = np.abs(sx) * 0.85 + np.minimum(np.abs(sx), np.abs(sy)) * 0.55
            grads.append(grad)

        if len(roi_crops) < 2:
            return {
                "has_sub": False,
                "y_min_norm": None,
                "y_max_norm": None,
                "y_center_norm": cls.DEFAULT_AESTHETIC_CENTER_NORM,
                "confidence": 0.0,
                "frame_width": cls.even_px(orig_w, min_val=2),
                "frame_height": cls.even_px(orig_h, min_val=2),
                "y_min_px": 0,
                "y_max_px": 0,
                "h_px": 0,
                "frames_sampled": len(roi_crops),
                "reason": "insufficient_valid_crops"
            }

        grad_stack = np.stack(grads, axis=0)
        # Nền cạnh tĩnh xuất hiện cố định xuyên suốt (>= 15% phân vị thấp) -> khử logo/watermark tĩnh
        static_anchor = np.percentile(grad_stack, 15, axis=0)

        pair_profiles: List[np.ndarray] = []
        for idx in range(len(roi_crops) - 1):
            g_a, g_b = roi_crops[idx], roi_crops[idx + 1]
            gr_a, gr_b = grads[idx], grads[idx + 1]

            diff_pix = cv2.absdiff(g_a, g_b)
            diff_grad = np.abs(gr_a - gr_b)
            max_grad_pair = np.maximum(gr_a, gr_b)

            # Triệt tiêu nét tĩnh của watermark ngay cả khi nền phía sau chuyển động
            persistence_weight = np.clip(1.0 - (static_anchor / (max_grad_pair + 1e-4)) * 0.90, 0.0, 1.0)
            dynamic_edges = np.maximum(0.0, diff_grad - 24.0) * (diff_pix > 12.0).astype(np.float32) * persistence_weight

            # Mật độ nét ngang của dòng chữ giúp loại bỏ biên cạnh đơn lẻ của người đi qua
            row_mean = np.mean(dynamic_edges, axis=1)
            row_stroke_frac = np.mean((dynamic_edges > 16.0).astype(np.float32), axis=1)
            row_score = row_mean * np.clip(row_stroke_frac * 9.0, 0.0, 1.8)
            pair_profiles.append(row_score)

        pair_mat = np.stack(pair_profiles, axis=0)
        # Lấy trung bình top 35% cặp khung hình có sự thay đổi chữ mạnh nhất
        top_k = max(2, int(np.ceil(len(pair_profiles) * 0.35)))
        sorted_mat = np.sort(pair_mat, axis=0)
        agg_profile = np.mean(sorted_mat[-top_k:], axis=0)

        # Làm mượt theo trục Y để gom trọn cả cụm 1-2 dòng phụ đề liên tiếp
        k_smooth = max(3, int(round(scale_rh * 0.032)) | 1)
        kernel = np.ones(k_smooth, dtype=np.float32) / float(k_smooth)
        smoothed = np.convolve(agg_profile, kernel, mode="same")

        peak_val = float(np.max(smoothed))
        baseline = float(np.percentile(smoothed, 35))
        snr = peak_val / (baseline + 0.05)

        if peak_val < 6.0 or snr < 2.5:
            return {
                "has_sub": False,
                "y_min_norm": None,
                "y_max_norm": None,
                "y_center_norm": cls.DEFAULT_AESTHETIC_CENTER_NORM,
                "confidence": round(min(snr, peak_val), 3),
                "frame_width": cls.even_px(orig_w, min_val=2),
                "frame_height": cls.even_px(orig_h, min_val=2),
                "y_min_px": 0,
                "y_max_px": 0,
                "h_px": 0,
                "frames_sampled": len(roi_crops),
                "reason": "no_clear_dynamic_subtitle_band"
            }

        # Xác định vùng năng lượng nổi bật (>= 22% đỉnh) và gộp khe hở giữa 2 dòng (<= 4.5% chiều cao khung gốc)
        thresh = max(0.45, peak_val * 0.22)
        active_mask = smoothed >= thresh
        active_indices = np.where(active_mask)[0]

        # Nếu phân bố dàn trải đều quá > 62% ROI (~27% toàn màn hình) -> nhiễu chuyển động toàn khung, không phải band sub
        if len(active_indices) > int(scale_rh * 0.62) and snr < 4.0:
            return {
                "has_sub": False,
                "y_min_norm": None,
                "y_max_norm": None,
                "y_center_norm": cls.DEFAULT_AESTHETIC_CENTER_NORM,
                "confidence": round(snr, 3),
                "frame_width": cls.even_px(orig_w, min_val=2),
                "frame_height": cls.even_px(orig_h, min_val=2),
                "y_min_px": 0,
                "y_max_px": 0,
                "h_px": 0,
                "frames_sampled": len(roi_crops),
                "reason": "broad_scene_motion_not_subtitle"
            }

        # Gom các đoạn liên tục, nối hai dòng sub nằm sát nhau (khe <= 5% khung tổng)
        roi_span_norm = cls.ROI_Y_END - cls.ROI_Y_START
        max_gap_rows = max(2, int(round((0.05 / roi_span_norm) * scale_rh)))

        segments: List[Tuple[int, int, float]] = []
        seg_start = int(active_indices[0])
        seg_prev = seg_start
        for r_idx in active_indices[1:]:
            r_int = int(r_idx)
            if r_int - seg_prev <= max_gap_rows:
                seg_prev = r_int
            else:
                seg_peak = float(np.max(smoothed[seg_start:seg_prev + 1]))
                segments.append((seg_start, seg_prev, seg_peak))
                seg_start = r_int
                seg_prev = r_int
        seg_peak = float(np.max(smoothed[seg_start:seg_prev + 1]))
        segments.append((seg_start, seg_prev, seg_peak))

        # Lọc các cụm đủ mạnh (>= 32% đỉnh cao nhất) và nối nếu nằm trong tầm cụm sub đôi
        strong_segs = [s for s in segments if s[2] >= peak_val * 0.32]
        if not strong_segs:
            strong_segs = [max(segments, key=lambda s: s[2])]

        # Chọn cụm chính chứa đỉnh cao nhất, mở rộng gộp lân cận mạnh nếu tổng bề dày <= 22% màn hình
        peak_row = int(np.argmax(smoothed))
        main_seg = next((s for s in strong_segs if s[0] <= peak_row <= s[1]), strong_segs[0])
        r_min, r_max = main_seg[0], main_seg[1]
        max_merged_rows = int(round((0.20 / roi_span_norm) * scale_rh))
        for s_st, s_en, _ in strong_segs:
            cand_min = min(r_min, s_st)
            cand_max = max(r_max, s_en)
            if (cand_max - cand_min + 1) <= max_merged_rows:
                r_min, r_max = cand_min, cand_max

        raw_y_min = cls.ROI_Y_START + (r_min / float(scale_rh)) * roi_span_norm
        raw_y_max = cls.ROI_Y_START + ((r_max + 1) / float(scale_rh)) * roi_span_norm

        # Cộng đệm an toàn ±2.2% và kẹp trong [0.50, 0.94]
        y_min_norm = round(max(cls.ROI_Y_START, raw_y_min - cls.SAFETY_MARGIN_NORM), 4)
        y_max_norm = round(min(cls.ROI_Y_END, raw_y_max + cls.SAFETY_MARGIN_NORM), 4)
        if y_max_norm <= y_min_norm + 0.02:
            y_max_norm = round(min(cls.ROI_Y_END, y_min_norm + 0.04), 4)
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
    def detect_subtitle_band(
        cls,
        video_path: str,
        start_sec: float = 0.0,
        end_sec: Optional[float] = None,
        num_frames: int = 18
    ) -> Dict[str, Any]:
        """
        Trích đều 15-20 khung hình từ video nguồn trong đoạn [start_sec, end_sec]
        và tự động phát hiện dải phụ đề gốc (không dùng GPU/API).
        """
        num_frames = max(15, min(20, int(num_frames)))
        if not video_path or not os.path.exists(video_path):
            return cls.analyze_frames([])

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return cls.analyze_frames([])

        try:
            orig_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 720)
            orig_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 1280)
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            duration = (total_frames / fps) if (fps > 0 and total_frames > 0) else 0.0

            s_sec = max(0.0, float(start_sec))
            e_sec = float(end_sec) if (end_sec is not None and end_sec > s_sec) else duration
            if e_sec <= s_sec and duration > 0:
                s_sec, e_sec = 0.0, duration

            frames: List[np.ndarray] = []
            if total_frames > 1 and fps > 0 and e_sec > s_sec:
                s_f = max(0, min(total_frames - 1, int(round(s_sec * fps))))
                e_f = max(s_f + 1, min(total_frames - 1, int(round(e_sec * fps))))
                sample_indices = np.linspace(s_f, e_f, num=num_frames, dtype=int)
                for f_idx in sample_indices:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, int(f_idx))
                    ok, frame = cap.read()
                    if ok and frame is not None:
                        frames.append(frame)
            else:
                # Fallback đọc tuần tự nếu container thiếu tổng số frame
                raw_reads = []
                while len(raw_reads) < 120:
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        break
                    raw_reads.append(frame)
                if raw_reads:
                    pick = np.linspace(0, len(raw_reads) - 1, num=min(num_frames, len(raw_reads)), dtype=int)
                    frames = [raw_reads[i] for i in pick]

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
        finally:
            cap.release()
