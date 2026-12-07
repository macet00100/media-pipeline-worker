import os
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

import cv2
import numpy as np


@dataclass
class _EraserTemporalState:
    """Trạng thái nội bộ giữ ổn định mask giữa các frame liên tiếp để chống nhấp nháy và tăng FPS."""

    frame_idx: int = 0
    prev_tiny: Optional[np.ndarray] = None
    cached_proc_mask: Optional[np.ndarray] = None
    has_sub_cached: bool = False
    empty_streak: int = 0


class SubtitleEraser:
    """
    Bộ xóa phụ đề chữ Hán bám sát từng nét chữ bằng OpenCV + NumPy (CPU-only, không dùng GPU/AI nặng).

    Thiết kế tối ưu cho tốc độ GitHub Actions CPU (`>= 90 FPS` trên `720x1280`):
    - Chỉ cắt đúng dải ROI hẹp `[y_min_norm, y_max_norm]` do `SubtitleBandDetector` xác định
      (tuyệt đối không chạm vùng mặt/thân trên diễn viên).
    - Nếu khung hình không có phụ đề trong dải ROI -> giữ nguyên 100% pixel gốc (0ms inpaint).
    - Nhận diện chữ trắng (Value cao, Saturation thấp) & vàng/hổ phách kết hợp độ tương phản nét
      (`MORPH_TOPHAT` + viền tối bao quanh) + lọc connected-components theo kích thước ký tự.
    - Ổn định thời gian (`sample_stride=2` + phát hiện biến thiên ROI nhanh) để không nhấp nháy.
    - Chỉ `cv2.inpaint(..., inpaintRadius=4, flags=cv2.INPAINT_TELEA)` đúng bounding box hẹp quanh
      mask ký tự (nở 3–5px cả viền đen), sau đó hòa trộn Gaussian feather ở mép ngoài.
    """

    ROI_X_START: float = 0.08
    ROI_X_END: float = 0.92
    DETECTION_MAX_WIDTH: int = 440
    INPAINT_MAX_WIDTH: int = 440
    DEFAULT_INPAINT_RADIUS: int = 4
    DEFAULT_SAMPLE_STRIDE: int = 2
    BBOX_CONTEXT_PAD_PX: int = 10

    # Kernel pre-allocated để tránh cấp phát lặp lại trên hàng chục nghìn frame
    _K_TOPHAT = cv2.getStructuringElement(cv2.MORPH_RECT, (15, 15))
    _K_BLACKHAT = cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9))
    _K_BRIGHT_ADJ = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    _K_OUTLINE_CLOSE = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    _K_DARK_HALO = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    _K_CHAR_DILATE = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    _K_CONNECT_X = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 1))

    @classmethod
    def create_state(cls) -> _EraserTemporalState:
        """Tạo state ổn định thời gian cho 1 clip/luồng frame liên tiếp."""
        return _EraserTemporalState()

    @classmethod
    def compute_roi_box(
        cls,
        frame_w: int,
        frame_h: int,
        y_min_norm: Optional[float],
        y_max_norm: Optional[float],
        x_min_norm: float = ROI_X_START,
        x_max_norm: float = ROI_X_END,
    ) -> Optional[Tuple[int, int, int, int]]:
        """Quy đổi tọa độ chuẩn hóa `[y_min_norm, y_max_norm]` sang box pixel `(x0, y0, x1, y1)` hợp lệ."""
        if y_min_norm is None or y_max_norm is None:
            return None
        if frame_w < 16 or frame_h < 16:
            return None

        y0 = max(0, min(frame_h - 4, int(round(frame_h * float(y_min_norm)))))
        y1 = max(y0 + 4, min(frame_h, int(round(frame_h * float(y_max_norm)))))
        x0 = max(0, min(frame_w - 8, int(round(frame_w * float(x_min_norm)))))
        x1 = max(x0 + 8, min(frame_w, int(round(frame_w * float(x_max_norm)))))
        if (x1 - x0) < 16 or (y1 - y0) < 8:
            return None
        return x0, y0, x1, y1

    @classmethod
    def detect_char_mask_in_roi(cls, roi_bgr: np.ndarray) -> np.ndarray:
        """
        Tạo binary mask (uint8, giá trị 0 hoặc 255) bám sát từng chữ Hán/phụ đề trong vùng ROI.
        Trả về mask kích thước khớp `roi_bgr.shape[:2]`. Nếu không có chữ -> trả về toàn 0.
        """
        roi_h, roi_w = roi_bgr.shape[:2]
        if roi_h < 8 or roi_w < 16:
            return np.zeros((roi_h, roi_w), dtype=np.uint8)

        scale = 1.0
        if roi_w > cls.DETECTION_MAX_WIDTH:
            scale = cls.DETECTION_MAX_WIDTH / float(roi_w)
            proc_w = cls.DETECTION_MAX_WIDTH
            proc_h = max(12, int(round(roi_h * scale)))
            proc_roi = cv2.resize(roi_bgr, (proc_w, proc_h), interpolation=cv2.INTER_AREA)
        else:
            proc_roi = roi_bgr
            proc_h, proc_w = roi_h, roi_w

        mask_proc = cls._detect_char_mask_proc(proc_roi)
        if not np.any(mask_proc):
            return np.zeros((roi_h, roi_w), dtype=np.uint8)

        if proc_w != roi_w or proc_h != roi_h:
            mask_full = cv2.resize(mask_proc, (roi_w, roi_h), interpolation=cv2.INTER_LINEAR)
            _, mask_full = cv2.threshold(mask_full, 64, 255, cv2.THRESH_BINARY)
            return mask_full
        return mask_proc

    @classmethod
    def _detect_dark_outline_on_bright_proc(
        cls,
        gray: np.ndarray,
        s_ch: np.ndarray,
        v_ch: np.ndarray,
    ) -> np.ndarray:
        """
        Nhánh 2: Phát hiện phụ đề chữ trắng có viền tối nằm trên nền sáng
        (áo blouse trắng, áo len kem, vest xanh nhạt, chăn trắng...).
        - Dùng MORPH_BLACKHAT (9x9) kết hợp kiểm tra vùng kề sáng (V >= 175, S thấp).
        - Lọc connected components theo tỷ lệ kích thước ký tự chuẩn (loại đường kẻ áo, cúc áo, cổ áo).
        - Chạy MORPH_CLOSE (7x7) đóng kín phần ruột chữ trắng bên trong viền đen.
        """
        proc_h, proc_w = gray.shape[:2]
        bright_bg_u8 = np.where((v_ch >= 175) & (s_ch <= 75), np.uint8(255), np.uint8(0))
        if int(cv2.countNonZero(bright_bg_u8)) < 80:
            return np.zeros((proc_h, proc_w), dtype=np.uint8)

        blackhat = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, cls._K_BLACKHAT)
        dark_outline_cand = np.where((blackhat >= 32) & (gray <= 185), np.uint8(255), np.uint8(0))
        if int(cv2.countNonZero(dark_outline_cand)) < 12:
            return np.zeros((proc_h, proc_w), dtype=np.uint8)

        near_bright = cv2.dilate(bright_bg_u8, cls._K_BRIGHT_ADJ, iterations=1)
        outline_on_bright = cv2.bitwise_and(dark_outline_cand, near_bright)
        if int(cv2.countNonZero(outline_on_bright)) < 12:
            return np.zeros((proc_h, proc_w), dtype=np.uint8)

        grouped = cv2.dilate(outline_on_bright, cls._K_CONNECT_X, iterations=1)
        num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(grouped, connectivity=8)
        if num_labels <= 1:
            return np.zeros((proc_h, proc_w), dtype=np.uint8)

        min_h = max(5, int(round(proc_h * 0.09)))
        max_h = max(min_h + 4, int(round(proc_h * 0.65)))
        min_w = max(3, int(round(proc_h * 0.04)))
        max_w = max(min_w + 8, int(round(proc_w * 0.35)))
        min_area = max(12, int(round(proc_h * proc_h * 0.003)))
        max_area = max(min_area + 24, int(round(proc_w * proc_h * 0.10)))

        valid_ids = []
        valid_bboxes = []
        for idx in range(1, num_labels):
            x, y, w, h, area = stats[idx]
            if h < min_h or h > max_h:
                continue
            if w < min_w or w > max_w:
                continue
            if area < min_area or area > max_area:
                continue
            # Loại bỏ đường kẻ áo / viền cổ áo kéo dài theo phương ngang hoặc dọc
            if w > h * 3.8 or h > w * 4.0:
                continue
            # Loại bỏ mảng tối đặc (cúc áo, đốm tối đặc) - viền chữ Hán có cấu trúc nét rỗng bên trong
            fill_ratio = area / float(max(1, w * h))
            if fill_ratio > 0.85:
                continue
            valid_ids.append(idx)
            valid_bboxes.append((x, y, w, h, area, fill_ratio))

        if not valid_ids:
            return np.zeros((proc_h, proc_w), dtype=np.uint8)

        if len(valid_ids) == 1:
            _, _, _, bh, barea, bfill = valid_bboxes[0]
            if bh < proc_h * 0.14 or barea < max(30, int(proc_h * proc_h * 0.010)) or bfill > 0.78:
                return np.zeros((proc_h, proc_w), dtype=np.uint8)

        valid_lookup = np.zeros(num_labels, dtype=np.uint8)
        valid_lookup[valid_ids] = 255
        outline_glyph_mask = cv2.bitwise_and(outline_on_bright, valid_lookup[labels])
        if int(cv2.countNonZero(outline_glyph_mask)) < 12:
            return np.zeros((proc_h, proc_w), dtype=np.uint8)

        # Đóng kín phần ruột chữ trắng nằm bên trong viền đen
        closed_mask = cv2.morphologyEx(outline_glyph_mask, cv2.MORPH_CLOSE, cls._K_OUTLINE_CLOSE)
        return closed_mask

    @classmethod
    def _detect_char_mask_proc(cls, proc_roi: np.ndarray) -> np.ndarray:
        """Phát hiện mask từng nét chữ ở độ phân giải tối ưu (`<= 440px` ngang)."""
        proc_h, proc_w = proc_roi.shape[:2]
        hsv = cv2.cvtColor(proc_roi, cv2.COLOR_BGR2HSV)
        h_ch = hsv[:, :, 0]
        s_ch = hsv[:, :, 1]
        v_ch = hsv[:, :, 2]

        # 1. Lọc màu chữ phụ đề: trắng sáng (V cao, S thấp) hoặc vàng/hổ phách
        white_mask = (v_ch >= 200) & (s_ch <= 62)
        yellow_mask = (h_ch >= 12) & (h_ch <= 38) & (s_ch >= 65) & (v_ch >= 180)
        bright_u8 = np.where(white_mask | yellow_mask, np.uint8(255), np.uint8(0))

        # Thoát sớm tức thì nếu hầu như không có pixel sáng tiềm năng (0ms cho frame sạch)
        bright_pixels = int(cv2.countNonZero(bright_u8))
        if bright_pixels < 10:
            return np.zeros((proc_h, proc_w), dtype=np.uint8)

        gray = cv2.cvtColor(proc_roi, cv2.COLOR_BGR2GRAY)

        # Nhánh 1: Chữ sáng trên nền tối (MORPH_TOPHAT)
        branch1_mask = np.zeros((proc_h, proc_w), dtype=np.uint8)
        tophat = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, cls._K_TOPHAT)
        dark_u8 = np.where(gray <= 105, np.uint8(255), np.uint8(0))

        stroke_cand = cv2.bitwise_and(
            bright_u8,
            np.where(tophat >= 42, np.uint8(255), np.uint8(0)),
        )
        if int(cv2.countNonZero(stroke_cand)) >= 8:
            # Chặn các mảng sáng đặc lớn (áo trắng, cửa sổ, nền trời) khỏi bị nhận nhầm mép thành chữ
            n_b, lbl_b, stats_b, _ = cv2.connectedComponentsWithStats(bright_u8, connectivity=8)
            if n_b > 1:
                big_ids = []
                for b_idx in range(1, n_b):
                    _, _, bw, bh, barea = stats_b[b_idx]
                    bfill = barea / float(max(1, bw * bh))
                    if bw > proc_w * 0.14 and bh > proc_h * 0.38 and bfill > 0.65:
                        big_ids.append(b_idx)
                if big_ids:
                    big_lookup = np.zeros(n_b, dtype=np.uint8)
                    big_lookup[big_ids] = 255
                    flat_mask = cv2.dilate(big_lookup[lbl_b], cls._K_CHAR_DILATE, iterations=1)
                    stroke_cand = cv2.bitwise_and(stroke_cand, cv2.bitwise_not(flat_mask))

        if int(cv2.countNonZero(stroke_cand)) >= 8:
            # Kết nối nhẹ theo chiều ngang để các nét rời của chữ Hán gom thành component ổn định
            grouped = cv2.dilate(stroke_cand, cls._K_CONNECT_X, iterations=1)
            num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(grouped, connectivity=8)
            if num_labels > 1:
                min_h = max(4, int(round(proc_h * 0.075)))
                max_h = max(min_h + 4, int(round(proc_h * 0.86)))
                min_w = max(2, int(round(proc_h * 0.03)))
                max_w = max(min_w + 8, int(round(proc_w * 0.42)))
                min_area = max(8, int(round(proc_h * proc_h * 0.0022)))
                max_area = max(min_area + 20, int(round(proc_w * proc_h * 0.14)))

                valid_ids = []
                valid_bboxes = []
                for idx in range(1, num_labels):
                    x, y, w, h, area = stats[idx]
                    if h < min_h or h > max_h:
                        continue
                    if w < min_w or w > max_w:
                        continue
                    if area < min_area or area > max_area:
                        continue
                    # Loại bỏ các vệt ngang bẹt hoặc đường viền khung dài
                    if w > h * 5.2 and h < proc_h * 0.12:
                        continue
                    # Mật độ đặc quá dày (> 0.90 ở component rất rộng) thường là mảng nền sáng chứ không phải chữ
                    fill_ratio = area / float(max(1, w * h))
                    if fill_ratio > 0.92 and w > proc_h * 0.60:
                        continue
                    valid_ids.append(idx)
                    valid_bboxes.append((x, y, w, h, area))

                if len(valid_ids) == 1:
                    _, _, bw, bh, barea = valid_bboxes[0]
                    if bh < proc_h * 0.14 or barea < max(24, int(proc_h * proc_h * 0.008)):
                        valid_ids = []

                if valid_ids:
                    valid_lookup = np.zeros(num_labels, dtype=np.uint8)
                    valid_lookup[valid_ids] = 255
                    char_grouped_mask = valid_lookup[labels]
                    core_glyph_mask = cv2.bitwise_and(stroke_cand, char_grouped_mask)
                    if int(cv2.countNonZero(core_glyph_mask)) >= 8:
                        # Gom viền đen bao quanh trực tiếp ký tự trắng/vàng để xóa sạch viền chữ
                        text_dilated_tight = cv2.dilate(core_glyph_mask, cls._K_DARK_HALO, iterations=1)
                        dark_outline = cv2.bitwise_and(dark_u8, text_dilated_tight)
                        branch1_mask = cv2.bitwise_or(core_glyph_mask, dark_outline)

        # Nhánh 2: Chữ trắng viền tối trên nền sáng (MORPH_BLACKHAT + MORPH_CLOSE)
        branch2_mask = cls._detect_dark_outline_on_bright_proc(gray, s_ch, v_ch)

        combined_glyph = cv2.bitwise_or(branch1_mask, branch2_mask)
        if not np.any(combined_glyph):
            return np.zeros((proc_h, proc_w), dtype=np.uint8)

        # Nở mask 3-4px bám sát quanh từng ký tự
        dilated_mask = cv2.dilate(combined_glyph, cls._K_CHAR_DILATE, iterations=1)
        return dilated_mask

    @classmethod
    def _inpaint_tight_bbox(
        cls,
        roi_bgr: np.ndarray,
        mask_u8: np.ndarray,
        inpaint_radius: int = DEFAULT_INPAINT_RADIUS,
    ) -> np.ndarray:
        """
        Inpaint Telea CHỈ trên tight bounding box bao quanh mask (+ context pad) ở độ phân giải
        tối ưu, sau đó hòa trộn Gaussian feather ở mép ngoài để giữ 100% pixel nền ngoài mask.
        """
        nz_y, nz_x = np.nonzero(mask_u8)
        if len(nz_x) == 0:
            return roi_bgr

        roi_h, roi_w = roi_bgr.shape[:2]
        pad = cls.BBOX_CONTEXT_PAD_PX
        bx0 = max(0, int(nz_x.min()) - pad)
        bx1 = min(roi_w, int(nz_x.max()) + 1 + pad)
        by0 = max(0, int(nz_y.min()) - pad)
        by1 = min(roi_h, int(nz_y.max()) + 1 + pad)

        crop_bgr = roi_bgr[by0:by1, bx0:bx1]
        crop_mask = mask_u8[by0:by1, bx0:bx1]
        crop_h, crop_w = crop_bgr.shape[:2]

        # Chạy TELEA ở chiều ngang tối ưu (<= INPAINT_MAX_WIDTH) rồi phóng khớp bbox nếu cần
        if crop_w > cls.INPAINT_MAX_WIDTH:
            sc = cls.INPAINT_MAX_WIDTH / float(crop_w)
            sw = cls.INPAINT_MAX_WIDTH
            sh = max(8, int(round(crop_h * sc)))
            small_bgr = cv2.resize(crop_bgr, (sw, sh), interpolation=cv2.INTER_AREA)
            small_mask = cv2.resize(crop_mask, (sw, sh), interpolation=cv2.INTER_NEAREST)
            small_clean = cv2.inpaint(small_bgr, small_mask, inpaint_radius, cv2.INPAINT_TELEA)
            inpainted_crop = cv2.resize(small_clean, (crop_w, crop_h), interpolation=cv2.INTER_LINEAR)
        else:
            inpainted_crop = cv2.inpaint(crop_bgr, crop_mask, inpaint_radius, cv2.INPAINT_TELEA)

        # Feather blend ở mép ngoài: tâm mask alpha=1.0, giữ nguyên tuyệt đối pixel gốc ngoài vùng feather
        soft_mask = cv2.GaussianBlur(crop_mask.astype(np.float32) * (1.0 / 255.0), (3, 3), 0)
        core_alpha = (crop_mask > 0).astype(np.float32)
        alpha_2d = np.maximum(core_alpha, soft_mask)
        alpha = alpha_2d[:, :, None]

        blended = (
            inpainted_crop.astype(np.float32) * alpha
            + crop_bgr.astype(np.float32) * (1.0 - alpha)
        ).astype(np.uint8)
        blended = np.where((alpha_2d > 0.02)[:, :, None], blended, crop_bgr)

        out_roi = roi_bgr.copy()
        out_roi[by0:by1, bx0:bx1] = blended
        return out_roi

    @classmethod
    def erase_frame(
        cls,
        frame: np.ndarray,
        y_min_norm: Optional[float],
        y_max_norm: Optional[float],
        state: Optional[_EraserTemporalState] = None,
        sample_stride: int = DEFAULT_SAMPLE_STRIDE,
        inpaint_radius: int = DEFAULT_INPAINT_RADIUS,
        copy_on_modify: bool = True,
    ) -> np.ndarray:
        """
        Xóa phụ đề bám sát từng chữ trên 1 frame BGR.
        - Nếu ROI không có phụ đề: trả về chính `frame` gốc không chạm bất kỳ pixel nào.
        - Nếu ROI có phụ đề: chỉ sửa đúng các pixel thuộc bbox quanh mask chữ trong ROI.
        """
        if frame is None or frame.size == 0:
            return frame

        frame_h, frame_w = frame.shape[:2]
        roi_box = cls.compute_roi_box(frame_w, frame_h, y_min_norm, y_max_norm)
        if roi_box is None:
            return frame

        x0, y0, x1, y1 = roi_box
        roi_bgr = frame[y0:y1, x0:x1]
        roi_h, roi_w = roi_bgr.shape[:2]

        mask_full: Optional[np.ndarray] = None

        if state is None:
            mask_full = cls.detect_char_mask_in_roi(roi_bgr)
        else:
            # Resize xuống 64x16 TRƯỚC khi chuyển xám để phát hiện chuyển cảnh ~0.015ms/frame
            tiny_gray = cv2.cvtColor(
                cv2.resize(roi_bgr, (64, 16), interpolation=cv2.INTER_NEAREST),
                cv2.COLOR_BGR2GRAY,
            )
            mean_diff = 999.0
            if state.prev_tiny is not None:
                mean_diff = float(np.mean(cv2.absdiff(tiny_gray, state.prev_tiny)))

            need_redetect = False
            if state.frame_idx == 0 or state.prev_tiny is None:
                need_redetect = True
            elif mean_diff >= 9.0:
                # Cảnh hoặc dòng phụ đề vừa đổi
                need_redetect = True
            elif state.has_sub_cached:
                if (state.frame_idx % max(1, sample_stride)) == 0 and mean_diff >= 1.5:
                    need_redetect = True
            else:
                # Frame trước không có chữ -> kiểm tra lại mỗi sample_stride trừ khi ROI đứng im (< 2.5)
                if mean_diff >= 2.5 and (state.frame_idx % max(1, sample_stride)) == 0:
                    need_redetect = True

            if need_redetect:
                fresh_mask = cls.detect_char_mask_in_roi(roi_bgr)
                has_fresh = bool(np.any(fresh_mask))
                if (
                    has_fresh
                    and state.has_sub_cached
                    and state.cached_proc_mask is not None
                    and state.cached_proc_mask.shape == fresh_mask.shape
                    and mean_diff < 9.0
                ):
                    # Ổn định giữa các frame liên tiếp nếu dòng phụ đề vẫn nằm chồng lên nhau
                    inter = int(cv2.countNonZero(cv2.bitwise_and(fresh_mask, state.cached_proc_mask)))
                    union = int(cv2.countNonZero(cv2.bitwise_or(fresh_mask, state.cached_proc_mask)))
                    if union > 0 and (inter / float(union)) >= 0.35:
                        fresh_mask = cv2.bitwise_or(fresh_mask, state.cached_proc_mask)

                state.cached_proc_mask = fresh_mask if has_fresh else None
                state.has_sub_cached = has_fresh
                state.empty_streak = 0 if has_fresh else (state.empty_streak + 1)

            state.prev_tiny = tiny_gray
            state.frame_idx += 1
            mask_full = state.cached_proc_mask if state.has_sub_cached else None

        if mask_full is None or mask_full.shape != (roi_h, roi_w) or not np.any(mask_full):
            return frame

        clean_roi = cls._inpaint_tight_bbox(roi_bgr, mask_full, inpaint_radius=inpaint_radius)
        out = frame.copy() if copy_on_modify else frame
        out[y0:y1, x0:x1] = clean_roi
        return out

    @classmethod
    def _probe_video_geometry(cls, input_path: str) -> Tuple[int, int, float]:
        """Lấy (width, height, fps) nhanh bằng OpenCV VideoCapture (không sinh tiến trình phụ nếu không cần)."""
        cap = cv2.VideoCapture(input_path)
        if not cap.isOpened():
            raise RuntimeError(f"Không thể mở clip để đọc kích thước: {input_path}")
        try:
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
            if fps <= 1.0 or fps > 120.0:
                fps = 30.0
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
            if width <= 0 or height <= 0:
                raise RuntimeError(f"Kích thước video không hợp lệ ({width}x{height}): {input_path}")
            return width, height, fps
        finally:
            cap.release()

    @classmethod
    def erase_video_clip(
        cls,
        input_path: str,
        output_path: str,
        y_min_norm: Optional[float],
        y_max_norm: Optional[float],
        ffmpeg_vf: Optional[str] = None,
        sample_stride: int = DEFAULT_SAMPLE_STRIDE,
        inpaint_radius: int = DEFAULT_INPAINT_RADIUS,
        crf: int = 22,
        preset: str = "ultrafast",
        start_sec: Optional[float] = None,
        duration_sec: Optional[float] = None,
        out_duration_sec: Optional[float] = None,
        use_ffmpeg_decoder: Optional[bool] = None,
        post_frame_fn: Optional[Callable[[np.ndarray], np.ndarray]] = None,
    ) -> Dict[str, Any]:
        """
        Đọc clip nguồn -> xóa phụ đề từng frame trong ROI -> pipe qua FFmpeg (`-vf` hoặc
        `-filter_complex` nếu `ffmpeg_vf` chứa `[v_out]`) để ghi thẳng file đầu ra trong 1 lần encode.
        Khi `start_sec` > 0 hoặc `use_ffmpeg_decoder=True`, dùng `ffmpeg -ss` decode rawvideo để
        đồng bộ từng khung hình chính xác trên mọi định dạng `.mp4`/`.ts`.
        """
        width, height, fps = cls._probe_video_geometry(input_path)
        use_ff_dec = (start_sec is not None) if use_ffmpeg_decoder is None else bool(use_ffmpeg_decoder)

        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        cmd = [
            "ffmpeg", "-nostdin", "-y",
            "-f", "rawvideo",
            "-vcodec", "rawvideo",
            "-pix_fmt", "bgr24",
            "-s", f"{width}x{height}",
            "-r", f"{fps:.6f}",
            "-i", "pipe:0",
        ]
        if ffmpeg_vf:
            if "[v_out]" in ffmpeg_vf:
                cmd.extend(["-filter_complex", ffmpeg_vf, "-map", "[v_out]"])
            else:
                cmd.extend(["-vf", ffmpeg_vf])
        if out_duration_sec is not None and out_duration_sec > 0:
            cmd.extend(["-t", f"{float(out_duration_sec):.3f}"])
        cmd.extend([
            "-c:v", "libx264",
            "-preset", preset,
            "-crf", str(crf),
            "-pix_fmt", "yuv420p",
            "-an",
            output_path,
        ])

        enc_proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        assert enc_proc.stdin is not None

        state = cls.create_state()
        frames_processed = 0
        frames_with_sub = 0
        dec_proc: Optional[subprocess.Popen] = None
        cap: Optional[cv2.VideoCapture] = None

        try:
            if use_ff_dec:
                dec_cmd = ["ffmpeg", "-nostdin", "-v", "error"]
                if start_sec is not None and float(start_sec) > 0:
                    dec_cmd.extend(["-ss", f"{float(start_sec):.3f}"])
                if duration_sec is not None and float(duration_sec) > 0:
                    dec_cmd.extend(["-t", f"{float(duration_sec):.3f}"])
                dec_cmd.extend([
                    "-i", input_path,
                    "-f", "rawvideo",
                    "-pix_fmt", "bgr24",
                    "pipe:1",
                ])
                dec_proc = subprocess.Popen(
                    dec_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                assert dec_proc.stdout is not None
                frame_bytes = width * height * 3
                buf = bytearray(frame_bytes)
                mv = memoryview(buf)
                while True:
                    read_total = 0
                    while read_total < frame_bytes:
                        n = dec_proc.stdout.readinto(mv[read_total:])
                        if not n:
                            break
                        read_total += n
                    if read_total < frame_bytes:
                        break
                    frame = np.frombuffer(buf, dtype=np.uint8).reshape((height, width, 3))
                    cleaned = cls.erase_frame(
                        frame,
                        y_min_norm=y_min_norm,
                        y_max_norm=y_max_norm,
                        state=state,
                        sample_stride=sample_stride,
                        inpaint_radius=inpaint_radius,
                        copy_on_modify=False,
                    )
                    if state.has_sub_cached:
                        frames_with_sub += 1
                    if post_frame_fn is not None:
                        cleaned = post_frame_fn(cleaned)
                    try:
                        enc_proc.stdin.write(cleaned.tobytes())
                    except (BrokenPipeError, OSError):
                        # FFmpeg có thể đóng pipe sớm khi đạt đủ -t out_duration_sec
                        break
                    frames_processed += 1
            else:
                cap = cv2.VideoCapture(input_path)
                if not cap.isOpened():
                    raise RuntimeError(f"Không thể mở clip để xóa phụ đề: {input_path}")
                max_frames: Optional[int] = None
                if duration_sec is not None and float(duration_sec) > 0:
                    max_frames = max(1, int(round(float(duration_sec) * fps)))
                while True:
                    if max_frames is not None and frames_processed >= max_frames:
                        break
                    ret, frame = cap.read()
                    if not ret:
                        break
                    cleaned = cls.erase_frame(
                        frame,
                        y_min_norm=y_min_norm,
                        y_max_norm=y_max_norm,
                        state=state,
                        sample_stride=sample_stride,
                        inpaint_radius=inpaint_radius,
                        copy_on_modify=False,
                    )
                    if state.has_sub_cached:
                        frames_with_sub += 1
                    if post_frame_fn is not None:
                        cleaned = post_frame_fn(cleaned)
                    try:
                        enc_proc.stdin.write(cleaned.tobytes())
                    except (BrokenPipeError, OSError):
                        break
                    frames_processed += 1
        finally:
            if cap is not None:
                cap.release()
            if dec_proc is not None:
                try:
                    if dec_proc.stdout:
                        dec_proc.stdout.close()
                    dec_proc.wait(timeout=10)
                except Exception:
                    try:
                        dec_proc.kill()
                    except Exception:
                        pass
            try:
                enc_proc.stdin.close()
            except Exception:
                pass

        stderr_bytes = b""
        if enc_proc.stderr:
            try:
                stderr_bytes = enc_proc.stderr.read()
            finally:
                try:
                    enc_proc.stderr.close()
                except Exception:
                    pass
        rc = enc_proc.wait()
        if rc != 0 or not os.path.exists(output_path):
            err_tail = stderr_bytes.decode("utf-8", errors="ignore")[-400:]
            raise RuntimeError(f"FFmpeg SubtitleEraser pipe lỗi (rc={rc}): {err_tail}")

        return {
            "frames_processed": frames_processed,
            "frames_with_sub": frames_with_sub,
            "fps_input": fps,
            "width": width,
            "height": height,
            "output_path": output_path,
        }
