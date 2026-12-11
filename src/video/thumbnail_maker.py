import os
import re
import unicodedata
import subprocess
from pathlib import Path
from typing import Optional, Tuple, List, Dict, Any
import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageFilter
from config.settings import Settings, ASSETS_DIR
from src.intelligence.gemini_client import GeminiClient
from src.video.subtitle_eraser import SubtitleEraser

class ThumbnailMaker:
    """
    Bộ thiết kế Thumbnail chuyên nghiệp:
    1. Chọn khung hình có khuôn mặt rõ nét, biểu cảm kịch tính nhất qua Gemini Vision.
    2. Render RIÊNG BIỆT 2 bố cục chuẩn tỷ lệ (1280x720 ngang và 720x1280 dọc), TUYỆT ĐỐI KHÔNG KÉO BẸP ẢNH.
    3. Che sạch 100% phụ đề tiếng Trung gốc bằng dải Gradient đen mượt (24% đáy) kết hợp feathered GaussianBlur chuyển mềm.
    4. Chèn Avatar tròn 120x120 chuẩn (viền vàng kim), Badge 'REVIEW PHIM' sắc nét và Tiêu đề 100% tiếng Việt chuẩn NFC, auto-wrap & auto-fit.
    """

    @classmethod
    def select_best_frame_with_ai(
        cls,
        video_path: str,
        tmp_dir: str,
        skip_ranges: Optional[List[Dict[str, Any]]] = None,
        story_bible: Optional[Dict[str, Any]] = None
    ) -> str:
        """
        Trích xuất 8 khung hình ứng viên từ các đoạn sạch của phim
        và dùng Gemini Vision chọn ra 1 khung hình có khuôn mặt nhân vật chính nổi bật, biểu cảm kịch tính nhất.
        """
        output_dir = os.path.join(tmp_dir, "thumb_candidates")
        os.makedirs(output_dir, exist_ok=True)

        # Lấy thời lượng video
        dur_cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", video_path]
        try:
            res = subprocess.run(dur_cmd, capture_output=True, text=True)
            duration = float(res.stdout.strip() or 300.0)
        except Exception:
            duration = 300.0

        # Lọc các mốc thời gian an toàn tránh xa opening, ending và quảng cáo
        skip_intervals = []
        if skip_ranges:
            for s in skip_ranges:
                st = float(s.get("start_sec", s.get("start", 0.0)))
                en = float(s.get("end_sec", s.get("end", 0.0)))
                skip_intervals.append((st, en))

        # Trừ thêm biên an toàn 50s cuối video cho ending credits
        skip_intervals.append((max(0.0, duration - 50.0), duration))
        skip_intervals.append((0.0, 35.0))

        def is_in_skip(t: float) -> bool:
            for st, en in skip_intervals:
                if st - 1.0 <= t <= en + 1.0:
                    return True
            return False

        # Chọn 8 mốc thời gian sạch phân bổ đều từ 12% đến 78%
        candidate_ts = []
        num_samples = 16
        for i in range(1, num_samples + 1):
            t = duration * (0.12 + (i / (num_samples + 1)) * 0.66)
            if not is_in_skip(t):
                candidate_ts.append(t)
            if len(candidate_ts) >= 8:
                break

        if not candidate_ts:
            candidate_ts = [duration * 0.25, duration * 0.45, duration * 0.65]

        candidate_frames = []
        for idx, ts in enumerate(candidate_ts):
            f_path = os.path.join(output_dir, f"candidate_{idx:02d}.jpg")
            cmd = [
                "ffmpeg", "-nostdin", "-y", "-ss", f"{ts:.2f}",
                "-i", video_path,
                "-vframes", "1",
                "-q:v", "2",
                f_path
            ]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if os.path.exists(f_path) and os.path.getsize(f_path) > 10000:
                candidate_frames.append(f_path)

        if not candidate_frames:
            raise RuntimeError("Không thể trích xuất khung hình ứng viên từ video!")

        print(f"[ThumbnailMaker] Đã trích xuất {len(candidate_frames)} khung hình ứng viên sạch.")
        try:
            if story_bible:
                try:
                    sel_res = GeminiClient.select_best_thumbnail_frame(candidate_frames, story_context=story_bible)
                except TypeError:
                    sel_res = GeminiClient.select_best_thumbnail_frame(candidate_frames)
            else:
                sel_res = GeminiClient.select_best_thumbnail_frame(candidate_frames)
            if len(sel_res) == 3:
                sel_idx, best_path, face_cx_ratio = sel_res
            else:
                sel_idx, best_path = sel_res
                face_cx_ratio = 0.5
            return best_path, face_cx_ratio
        except Exception as e:
            print(f"[ThumbnailMaker] Gemini Vision chọn ảnh gặp lỗi: {e}. Dùng khung hình đầu tiên.")
            return candidate_frames[0], 0.5

    @classmethod
    def create_circular_avatar(cls, avatar_path: str, size: int = 120) -> Image.Image:
        """Tạo Avatar kênh tròn 120x120 chuẩn tỷ lệ 1:1 với viền vàng đôi."""
        if os.path.exists(avatar_path):
            av = Image.open(avatar_path).convert("RGBA")
        else:
            av = Image.new("RGBA", (size, size), (255, 200, 0, 255))

        # Center-crop hình vuông
        w, h = av.size
        min_dim = min(w, h)
        left = (w - min_dim) // 2
        top = (h - min_dim) // 2
        av = av.crop((left, top, left + min_dim, top + min_dim))
        av = av.resize((size, size), Image.Resampling.LANCZOS)

        # Mặt nạ hình tròn
        mask = Image.new("L", (size, size), 0)
        draw = ImageDraw.Draw(mask)
        draw.ellipse((0, 0, size, size), fill=255)

        output = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        output.paste(av, (0, 0), mask=mask)

        # Viền vàng đôi
        draw_border = ImageDraw.Draw(output)
        draw_border.ellipse((1, 1, size - 2, size - 2), outline=(255, 215, 0, 255), width=4)
        draw_border.ellipse((5, 5, size - 6, size - 6), outline=(255, 255, 255, 220), width=2)
        return output

    @classmethod
    def apply_bottom_gradient_mask(cls, base_img: Image.Image, gradient_height_ratio: float = 0.24) -> Image.Image:
        """
        Tạo dải Gradient đen mượt thu gọn vùng đáy (chỉ 24% tính từ đáy ảnh)
        kết hợp GaussianBlur chuyển tiếp mềm bằng feathered mask (alpha=0 -> 255).
        Tuyệt đối không bao giờ tạo đường cắt ngang cứng qua khuôn mặt hoặc miệng nhân vật.
        """
        w, h = base_img.size
        grad_h = int(h * gradient_height_ratio)
        grad_y_start = h - grad_h

        # 1. Bản copy làm mờ toàn phần
        blurred = base_img.filter(ImageFilter.GaussianBlur(radius=12))

        # 2. Feathered alpha mask cho lớp blur (chuyển mềm mượt từ 0 đến 255)
        blur_mask = Image.new("L", (w, h), 0)
        b_draw = ImageDraw.Draw(blur_mask)
        for y in range(grad_h):
            # Tăng dần alpha theo lũy thừa 1.6 để chuyển tiếp cực kỳ êm dịu ở đỉnh
            alpha = int(255 * ((y / float(grad_h)) ** 1.6))
            b_draw.line([(0, grad_y_start + y), (w, grad_y_start + y)], fill=alpha)

        base_img.paste(blurred, (0, 0), blur_mask)

        # 3. Feathered black gradient layer (từ alpha=0 đến alpha=245)
        black_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        k_draw = ImageDraw.Draw(black_layer)
        for y in range(grad_h):
            alpha = int(245 * ((y / float(grad_h)) ** 1.3))
            k_draw.line([(0, grad_y_start + y), (w, grad_y_start + y)], fill=(0, 0, 0, alpha))

        base_img.paste(black_layer, (0, 0), black_layer)
        return base_img

    @classmethod
    def fit_and_wrap_text(
        cls,
        text: str,
        font_path: str,
        max_width: int,
        start_font_size: int = 52,
        min_font_size: int = 34
    ) -> Tuple[List[str], ImageFont.FreeTypeFont, int]:
        """
        Tự động ngắt dòng và điều chỉnh kích thước chữ (auto-wrap & auto-fit):
        - Nếu tiêu đề dài quá max_width: tự động xuống 2 dòng cân đối (2-4 từ/dòng).
        - Giảm dần cỡ chữ sao cho chữ nằm trọn trong vùng an toàn, không bao giờ bị cắt mép.
        """
        words = text.split()
        if not words:
            font = ImageFont.truetype(font_path, start_font_size)
            return [text], font, start_font_size

        # Thử 1 dòng trước
        font_size = start_font_size
        while font_size >= 40:
            font = ImageFont.truetype(font_path, font_size)
            bbox = font.getbbox(text)
            w = bbox[2] - bbox[0]
            if w <= max_width and len(words) <= 4:
                return [text], font, font_size
            font_size -= 2

        # Nếu dài hơn max_width hoặc > 4 từ -> Tự động chia 2 dòng cân đối
        mid = (len(words) + 1) // 2
        line1 = " ".join(words[:mid])
        line2 = " ".join(words[mid:])

        font_size = start_font_size - 4
        while font_size >= min_font_size:
            font = ImageFont.truetype(font_path, font_size)
            w1 = font.getbbox(line1)[2] - font.getbbox(line1)[0]
            w2 = font.getbbox(line2)[2] - font.getbbox(line2)[0]
            if max(w1, w2) <= max_width:
                return [line1, line2], font, font_size
            font_size -= 2

        font = ImageFont.truetype(font_path, min_font_size)
        return [line1, line2], font, min_font_size

    @classmethod
    def clean_catchy_title(cls, catchy_title: str) -> str:
        """Chuẩn hóa Unicode NFC, loại bỏ chữ Hán và sửa lỗi gõ sai phổ biến."""
        title = unicodedata.normalize("NFC", catchy_title or "").strip()
        title = re.sub(r"[\u4e00-\u9fff]+", "", title).strip()
        # Sửa các lỗi chính tả phổ biến
        title = re.sub(r"\bHÀM\b", "HAI", title, flags=re.IGNORECASE)
        title = re.sub(r"\bHAM\b", "HAI", title, flags=re.IGNORECASE)
        if not title:
            title = "SỰ THẬT KINH HOÀNG"
        return title.upper()

    @classmethod
    def get_display_font_path(cls) -> str:
        """Ưu tiên font Montserrat-BlackItalic hoặc BeVietnamPro-BlackItalic cho tiêu đề display."""
        candidates = [
            ASSETS_DIR / "fonts" / "Montserrat-BlackItalic.ttf",
            ASSETS_DIR / "fonts" / "BeVietnamPro-BlackItalic.ttf",
            ASSETS_DIR / "fonts" / "BeVietnamPro-ExtraBoldItalic.ttf",
            ASSETS_DIR / "fonts" / "Oswald-Bold.ttf"
        ]
        for c in candidates:
            if c.exists():
                return str(c)
        return Settings.get_font_path()

    @classmethod
    def parse_layers_from_title(cls, catchy_title: str) -> Dict[str, str]:
        """
        Tổ hợp tiêu đề 3 tầng trọn vẹn ngữ nghĩa nếu chưa có sẵn layers từ AI.
        TUYỆT ĐỐI KHÔNG chặt xé cụm từ gốc thành các mảnh 1 từ vô nghĩa.
        """
        clean = cls.clean_catchy_title(catchy_title)
        return {
            "line1_red_brush": "TRỌN BỘ FULL",
            "line2_big_yellow": clean,
            "line3_yellow_block": "KỊCH TÍNH NGHẸT THỞ!"
        }

    @classmethod
    def render_horizontal_thumbnail(
        cls,
        source_frame_path: str,
        catchy_title: str,
        output_path: str,
        face_cx_ratio: float = 0.5,
        layers: Optional[Dict[str, str]] = None,
        bg_image: Optional[Image.Image] = None
    ) -> str:
        """
        Render Thumbnail Ngang 1280x720 (chuẩn tỷ lệ 16:9).
        - Nền: Ảnh AI điện ảnh 16:9 (hoặc Cinematic Color Grading fallback).
        - Bên phải (x=52%..97%): Khối chữ 3 tầng nghiêng +5.5° (bay lên bên phải).
        - Góc dưới trái: Huy hiệu FULL đỏ viền vàng sang trọng.
        - Góc trên trái: Avatar tròn viền vàng tinh tế.
        """
        target_w, target_h = 1280, 720
        scale = 2
        sw, sh = target_w * scale, target_h * scale  # 2560 x 1440
        max_block_w = int(580 * scale)  # Tối đa 580px tại 1x (1160px tại 2x) trên nửa phải

        # 1. Chuẩn bị ảnh nền sạch 2560x1440 (chỉ cân chỉnh sáng/nét nhẹ trên ảnh gốc)
        if bg_image:
            final_bg = bg_image.convert("RGBA").resize((sw, sh), Image.Resampling.LANCZOS)
        else:
            final_bg = cls.prepare_clean_background(
                source_frame_path=source_frame_path,
                target_w=target_w,
                target_h=target_h,
                face_cx_ratio=face_cx_ratio,
                scale=scale
            )

        font_path = cls.get_display_font_path()
        avatar_path = str(ASSETS_DIR / "avatar.png")
        kit_dir = ASSETS_DIR / "thumb_kit"
        brush_red_path = str(kit_dir / "brush_red.png")
        brush_yellow_path = str(kit_dir / "brush_yellow.png")
        badge_full_path = str(kit_dir / "badge_full.png")

        # 2. Chuẩn bị nội dung 3 tầng
        if not layers:
            layers = cls.parse_layers_from_title(catchy_title)

        l1_text = layers.get("line1_red_brush", "TRỌN BỘ FULL").upper().strip()
        l2_text = layers.get("line2_big_yellow", "VẢ MẶT").upper().strip()
        l3_text = layers.get("line3_yellow_block", "CẢ NHÀ QUỲ XIN!").upper().strip()

        # Canvas tạm chứa khối chữ unrotated
        bw = max_block_w
        bh = int(600 * scale)
        block = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))

        # --- TẦNG 1: Vệt cọ đỏ + chữ trắng in nghiêng ---
        f1_size = 54 * scale
        f1 = ImageFont.truetype(font_path, f1_size)
        b1_bbox = f1.getbbox(l1_text)
        t1_w = b1_bbox[2] - b1_bbox[0]
        br1_w = int(t1_w * 1.25) + int(50 * scale)
        while (br1_w > bw - int(40 * scale)) and f1_size > 28 * scale:
            f1_size -= 2 * scale
            f1 = ImageFont.truetype(font_path, f1_size)
            b1_bbox = f1.getbbox(l1_text)
            t1_w = b1_bbox[2] - b1_bbox[0]
            br1_w = int(t1_w * 1.25) + int(50 * scale)

        t1_h = b1_bbox[3] - b1_bbox[1]
        br1_w = max(br1_w, int(350 * scale))
        br1_h = int(125 * scale)

        if os.path.exists(brush_red_path):
            brush_red = Image.open(brush_red_path).convert("RGBA").resize((br1_w, br1_h), Image.Resampling.LANCZOS)
        else:
            brush_red = Image.new("RGBA", (br1_w, br1_h), (210, 20, 30, 240))

        t1_canvas = Image.new("RGBA", (br1_w, br1_h), (0, 0, 0, 0))
        t1_canvas.paste(brush_red, (0, 0), brush_red)
        t1_draw = ImageDraw.Draw(t1_canvas)
        tx1 = (br1_w - t1_w) // 2 - b1_bbox[0]
        ty1 = (br1_h - t1_h) // 2 - b1_bbox[1] - int(4 * scale)
        t1_draw.text((tx1, ty1), l1_text, font=f1, fill=(255, 255, 255, 255),
                     stroke_width=int(4 * scale), stroke_fill=(15, 15, 15, 255))

        p1_x = max(0, (bw - br1_w) // 2)
        p1_y = int(20 * scale)
        block.paste(t1_canvas, (p1_x, p1_y), t1_canvas)

        # --- TẦNG 2: Chữ vàng chanh cực lớn + viền đen siêu dày ---
        f2_size = 95 * scale
        f2 = ImageFont.truetype(font_path, f2_size)
        b2_bbox = f2.getbbox(l2_text)
        t2_w = b2_bbox[2] - b2_bbox[0]
        while (t2_w + int(30 * scale) > bw - int(30 * scale)) and f2_size > 45 * scale:
            f2_size -= 2 * scale
            f2 = ImageFont.truetype(font_path, f2_size)
            b2_bbox = f2.getbbox(l2_text)
            t2_w = b2_bbox[2] - b2_bbox[0]
        t2_h = b2_bbox[3] - b2_bbox[1]

        t2_canvas = Image.new("RGBA", (bw, t2_h + int(50 * scale)), (0, 0, 0, 0))
        t2_draw = ImageDraw.Draw(t2_canvas)
        tx2 = (bw - t2_w) // 2 - b2_bbox[0]
        ty2 = int(12 * scale) - b2_bbox[1]

        # Đổ bóng đen sâu
        for s_dx, s_dy in [(int(6 * scale), int(8 * scale)), (int(10 * scale), int(12 * scale))]:
            t2_draw.text((tx2 + s_dx, ty2 + s_dy), l2_text, font=f2, fill=(0, 0, 0, 180),
                         stroke_width=int(12 * scale), stroke_fill=(0, 0, 0, 180))
        # Viền đen dày + màu vàng chanh rực rỡ
        t2_draw.text((tx2, ty2), l2_text, font=f2, fill=(255, 240, 0, 255),
                     stroke_width=int(10 * scale), stroke_fill=(10, 10, 10, 255))

        p2_y = p1_y + br1_h - int(10 * scale)
        block.paste(t2_canvas, (0, p2_y), t2_canvas)

        # --- TẦNG 3: Mảng cọ vàng rực + chữ đỏ thẫm viền trắng ---
        words3 = l3_text.split()
        if len(words3) >= 4 or len(l3_text) > 16:
            mid = (len(words3) + 1) // 2
            l3_lines = [" ".join(words3[:mid]), " ".join(words3[mid:])]
        else:
            l3_lines = [l3_text]

        f3_size = (54 if len(l3_lines) == 1 else 44) * scale
        f3 = ImageFont.truetype(font_path, f3_size)
        max_w3 = max([f3.getbbox(ln)[2] - f3.getbbox(ln)[0] for ln in l3_lines])
        while (max_w3 + int(60 * scale) > bw - int(30 * scale)) and f3_size > 26 * scale:
            f3_size -= 2 * scale
            f3 = ImageFont.truetype(font_path, f3_size)
            max_w3 = max([f3.getbbox(ln)[2] - f3.getbbox(ln)[0] for ln in l3_lines])

        line_h3 = int(f3_size * 1.15)
        total_h3 = len(l3_lines) * line_h3

        br3_w = min(bw - int(20 * scale), max(int(max_w3 * 1.25) + int(60 * scale), int(420 * scale)))
        br3_h = int((140 if len(l3_lines) == 1 else 210) * scale)

        if os.path.exists(brush_yellow_path):
            brush_yellow = Image.open(brush_yellow_path).convert("RGBA").resize((br3_w, br3_h), Image.Resampling.LANCZOS)
        else:
            brush_yellow = Image.new("RGBA", (br3_w, br3_h), (255, 200, 10, 240))

        t3_canvas = Image.new("RGBA", (br3_w, br3_h), (0, 0, 0, 0))
        t3_canvas.paste(brush_yellow, (0, 0), brush_yellow)
        t3_draw = ImageDraw.Draw(t3_canvas)

        start_y3 = (br3_h - total_h3) // 2
        for idx_l, line_str in enumerate(l3_lines):
            bb = f3.getbbox(line_str)
            lw = bb[2] - bb[0]
            lx = (br3_w - lw) // 2 - bb[0]
            ly = start_y3 + idx_l * line_h3 - bb[1]
            t3_draw.text((lx + int(3 * scale), ly + int(4 * scale)), line_str, font=f3, fill=(0, 0, 0, 160),
                         stroke_width=int(6 * scale), stroke_fill=(0, 0, 0, 160))
            t3_draw.text((lx, ly), line_str, font=f3, fill=(160, 0, 20, 255),
                         stroke_width=int(6 * scale), stroke_fill=(255, 255, 255, 255))

        p3_x = max(0, (bw - br3_w) // 2)
        p3_y = p2_y + t2_h + int(24 * scale)
        block.paste(t3_canvas, (p3_x, p3_y), t3_canvas)

        # 3. Cắt gọn vùng chữ và nghiêng +5.5° ngược chiều kim đồng hồ (bay lên bên phải)
        bbox = block.getbbox()
        if bbox:
            block = block.crop(bbox)

        rotated_block = block.rotate(5.5, resample=Image.Resampling.BICUBIC, expand=True)
        # Khóa chống tràn tuyệt đối 100%
        if rotated_block.width > max_block_w:
            factor = max_block_w / float(rotated_block.width)
            new_sz = (max_block_w, int(rotated_block.height * factor))
            rotated_block = rotated_block.resize(new_sz, Image.Resampling.LANCZOS)

        rb_w, rb_h = rotated_block.size
        paste_x = sw - rb_w - int(40 * scale)
        paste_y = (sh - rb_h) // 2 - int(10 * scale)
        final_bg.paste(rotated_block, (paste_x, paste_y), rotated_block)

        # 4. Huy hiệu FULL (Góc dưới trái)
        if os.path.exists(badge_full_path):
            badge = Image.open(badge_full_path).convert("RGBA")
            badge_w, badge_h = int(250 * scale), int(115 * scale)
            badge = badge.resize((badge_w, badge_h), Image.Resampling.LANCZOS)
            final_bg.paste(badge, (int(45 * scale), sh - badge_h - int(40 * scale)), badge)

        # 5. Avatar (Góc trên trái)
        if os.path.exists(avatar_path):
            av = Image.open(avatar_path).convert("RGBA")
            av_sz = int(95 * scale)
            av = av.resize((av_sz, av_sz), Image.Resampling.LANCZOS)
            av_mask = Image.new("L", (av_sz, av_sz), 0)
            ImageDraw.Draw(av_mask).ellipse((0, 0, av_sz, av_sz), fill=255)
            av_circ = Image.new("RGBA", (av_sz, av_sz), (0, 0, 0, 0))
            av_circ.paste(av, (0, 0), av_mask)
            ImageDraw.Draw(av_circ).ellipse((2, 2, av_sz - 3, av_sz - 3), outline=(255, 215, 0, 255), width=int(3 * scale))
            final_bg.paste(av_circ, (int(45 * scale), int(45 * scale)), av_circ)

        # 6. Downscale LANCZOS về kích thước chuẩn 1280x720
        out_rgb = final_bg.resize((target_w, target_h), Image.Resampling.LANCZOS).convert("RGB")
        out_rgb.save(output_path, "JPEG", quality=95)
        print(f"[ThumbnailMaker] ✅ Xuất Thumbnail ngang chuẩn 16:9 (3 tầng cọ sơn): {output_path}")
        return output_path

    @classmethod
    def resolve_clean_video_source(
        cls,
        video_path: str,
        raw_video_path: Optional[str] = None
    ) -> str:
        """
        Ưu tiên nguồn video gốc sạch chưa gắn lá chắn/logo (raw_ep_001.mp4 / first_ep_for_thumb.mp4)
        để trích frame thumbnail không dính logo góc và khung lồng 80% mờ.
        """
        candidates = []
        if raw_video_path:
            candidates.append(Path(raw_video_path))
        if video_path:
            vp = Path(video_path)
            p_dir = vp.parent
            candidates.extend([
                p_dir / "raw_ep_001.mp4",
                p_dir / "first_ep_for_thumb.mp4",
                p_dir / "clean_raw_for_thumb.mp4",
            ])
        for cand in candidates:
            try:
                if cand.exists() and cand.is_file() and cand.stat().st_size > 2048:
                    return str(cand)
            except Exception:
                continue
        return video_path

    @classmethod
    def prepare_clean_background(
        cls,
        source_frame_path: str,
        target_w: int,
        target_h: int,
        face_cx_ratio: float = 0.5,
        scale: int = 2
    ) -> Image.Image:
        """
        Chuẩn bị ảnh nền trực tiếp từ khung hình gốc sạch:
        - Crop đúng trọng tâm khuôn mặt nhân vật với độ phân giải sw x sh.
        - Chỉ cân chỉnh sáng (+4%), tương phản (+6%), màu (+8%) và độ nét (+15%) nhẹ nhàng,
          giữ nguyên ảnh gốc sắc nét để vẽ chữ 3 tầng.
        """
        from PIL import ImageEnhance, ImageOps
        sw, sh = target_w * scale, target_h * scale
        if not source_frame_path or not os.path.exists(source_frame_path):
            return Image.new("RGBA", (sw, sh), (25, 28, 38, 255))

        img = Image.open(source_frame_path).convert("RGB")
        iw, ih = img.size
        target_ratio = sw / float(sh)
        src_ratio = iw / float(ih)

        if src_ratio > target_ratio:
            # Nguồn rộng hơn đích -> crop ngang giữ quanh mặt nhân vật
            crop_h = ih
            crop_w = int(round(ih * target_ratio))
            cx = int(round(iw * max(0.15, min(0.85, face_cx_ratio))))
            x1 = max(0, min(iw - crop_w, cx - crop_w // 2))
            cropped = img.crop((x1, 0, x1 + crop_w, crop_h)).resize((sw, sh), Image.Resampling.LANCZOS)
        else:
            # Nguồn cao hơn hoặc cùng tỷ lệ -> ImageOps.fit ưu tiên giữ phần trên/khuôn mặt
            cropped = ImageOps.fit(img, (sw, sh), method=Image.Resampling.LANCZOS, centering=(face_cx_ratio, 0.28))

        # Cân chỉnh sáng / tương phản / nét nhẹ nhàng
        cropped = ImageEnhance.Brightness(cropped).enhance(1.04)
        cropped = ImageEnhance.Contrast(cropped).enhance(1.06)
        cropped = ImageEnhance.Color(cropped).enhance(1.08)
        cropped = ImageEnhance.Sharpness(cropped).enhance(1.15)
        return cropped.convert("RGBA")

    @classmethod
    def render_vertical_thumbnail(
        cls,
        source_frame_path: str,
        catchy_title: str,
        output_path: str,
        face_cx_ratio: float = 0.5,
        layers: Optional[Dict[str, str]] = None,
        bg_image: Optional[Image.Image] = None
    ) -> str:
        """
        Render Thumbnail Dọc 720x1280 (chuẩn tỷ lệ 9:16 Shorts/TikTok).
        - Nền: Ảnh gốc sạch được cân chỉnh sáng/nét nhẹ, crop quanh gương mặt nhân vật.
        - Phía dưới (y=62%..93%): Khối chữ 3 tầng nghiêng +5.5° tự động co font_size, không cắt từ.
        - Góc trên: Avatar tròn + Huy hiệu FULL sang trọng.
        """
        target_w, target_h = 720, 1280
        scale = 2
        sw, sh = target_w * scale, target_h * scale  # 1440 x 2560
        max_block_w = int(600 * scale)  # Tối đa 600px tại 1x (1200px tại 2x = 83.3% bề rộng)

        # 1. Chuẩn bị ảnh nền sạch 1440x2560 (cân chỉnh sáng/nét nhẹ từ ảnh gốc)
        if bg_image:
            final_bg = bg_image.convert("RGBA").resize((sw, sh), Image.Resampling.LANCZOS)
        else:
            final_bg = cls.prepare_clean_background(
                source_frame_path=source_frame_path,
                target_w=target_w,
                target_h=target_h,
                face_cx_ratio=face_cx_ratio,
                scale=scale
            )

        # 1b. Xóa sạch 100% vệt chữ Hán y=760..980px (59%..77% chiều cao) với feather 35px
        blur_y1 = int(760 * scale)
        blur_y2 = int(980 * scale)
        feather = int(35 * scale)
        sub_blurred = final_bg.filter(ImageFilter.GaussianBlur(radius=int(26 * scale)))
        tint_layer = Image.new("RGBA", (sw, sh), (0, 0, 0, int(255 * 0.38)))
        sub_blurred_tinted = Image.alpha_composite(sub_blurred, tint_layer)
        sub_mask = Image.new("L", (sw, sh), 0)
        s_draw = ImageDraw.Draw(sub_mask)
        for cur_y in range(blur_y1, blur_y2):
            if cur_y < blur_y1 + feather:
                m_alpha = int(255 * ((cur_y - blur_y1) / float(feather)))
            elif cur_y > blur_y2 - feather:
                m_alpha = int(255 * ((blur_y2 - cur_y) / float(feather)))
            else:
                m_alpha = 255
            s_draw.line([(0, cur_y), (sw, cur_y)], fill=m_alpha)
        final_bg.paste(sub_blurred_tinted, (0, 0), sub_mask)

        font_path = cls.get_display_font_path()
        avatar_path = str(ASSETS_DIR / "avatar.png")
        kit_dir = ASSETS_DIR / "thumb_kit"
        brush_red_path = str(kit_dir / "brush_red.png")
        brush_yellow_path = str(kit_dir / "brush_yellow.png")
        badge_full_path = str(kit_dir / "badge_full.png")

        # 2. Chuẩn bị nội dung 3 tầng
        if not layers:
            layers = cls.parse_layers_from_title(catchy_title)

        l1_text = layers.get("line1_red_brush", "TRỌN BỘ FULL").upper().strip()
        l2_text = layers.get("line2_big_yellow", "VẢ MẶT").upper().strip()
        l3_text = layers.get("line3_yellow_block", "CẢ NHÀ QUỲ XIN!").upper().strip()

        # Canvas tạm chứa khối chữ unrotated
        bw = max_block_w
        bh = int(550 * scale)
        block = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))

        # --- TẦNG 1: Vệt cọ đỏ + chữ trắng (Tự động co font_size nếu chuỗi dài, tuyệt đối không chặt từ) ---
        f1_size = 50 * scale
        f1 = ImageFont.truetype(font_path, f1_size)
        b1_bbox = f1.getbbox(l1_text)
        t1_w = b1_bbox[2] - b1_bbox[0]
        br1_w = int(t1_w * 1.25) + int(45 * scale)
        while (br1_w > bw - int(30 * scale)) and f1_size > 16 * scale:
            f1_size -= 2 * scale
            f1 = ImageFont.truetype(font_path, f1_size)
            b1_bbox = f1.getbbox(l1_text)
            t1_w = b1_bbox[2] - b1_bbox[0]
            br1_w = int(t1_w * 1.25) + int(45 * scale)

        t1_h = b1_bbox[3] - b1_bbox[1]
        br1_w = max(br1_w, int(320 * scale))
        br1_h = int(120 * scale)

        if os.path.exists(brush_red_path):
            brush_red = Image.open(brush_red_path).convert("RGBA").resize((br1_w, br1_h), Image.Resampling.LANCZOS)
        else:
            brush_red = Image.new("RGBA", (br1_w, br1_h), (210, 20, 30, 240))

        t1_canvas = Image.new("RGBA", (br1_w, br1_h), (0, 0, 0, 0))
        t1_canvas.paste(brush_red, (0, 0), brush_red)
        t1_draw = ImageDraw.Draw(t1_canvas)
        tx1 = (br1_w - t1_w) // 2 - b1_bbox[0]
        ty1 = (br1_h - t1_h) // 2 - b1_bbox[1] - int(4 * scale)
        t1_draw.text((tx1, ty1), l1_text, font=f1, fill=(255, 255, 255, 255),
                     stroke_width=int(4 * scale), stroke_fill=(15, 15, 15, 255))

        p1_x = (bw - br1_w) // 2
        p1_y = int(15 * scale)
        block.paste(t1_canvas, (p1_x, p1_y), t1_canvas)

        # --- TẦNG 2: Chữ vàng chanh cực lớn (tự co font_size để vừa khung, không cắt bỏ từ) ---
        f2_size = 85 * scale
        f2 = ImageFont.truetype(font_path, f2_size)
        b2_bbox = f2.getbbox(l2_text)
        t2_w = b2_bbox[2] - b2_bbox[0]
        while (t2_w + int(30 * scale) > bw - int(20 * scale)) and f2_size > 22 * scale:
            f2_size -= 2 * scale
            f2 = ImageFont.truetype(font_path, f2_size)
            b2_bbox = f2.getbbox(l2_text)
            t2_w = b2_bbox[2] - b2_bbox[0]
        t2_h = b2_bbox[3] - b2_bbox[1]

        t2_canvas = Image.new("RGBA", (bw, t2_h + int(50 * scale)), (0, 0, 0, 0))
        t2_draw = ImageDraw.Draw(t2_canvas)
        tx2 = (bw - t2_w) // 2 - b2_bbox[0]
        ty2 = int(10 * scale) - b2_bbox[1]
        for s_dx, s_dy in [(int(6 * scale), int(8 * scale)), (int(10 * scale), int(12 * scale))]:
            t2_draw.text((tx2 + s_dx, ty2 + s_dy), l2_text, font=f2, fill=(0, 0, 0, 180),
                         stroke_width=int(12 * scale), stroke_fill=(0, 0, 0, 180))
        t2_draw.text((tx2, ty2), l2_text, font=f2, fill=(255, 240, 0, 255),
                     stroke_width=int(10 * scale), stroke_fill=(10, 10, 10, 255))

        p2_y = p1_y + br1_h - int(10 * scale)
        block.paste(t2_canvas, (0, p2_y), t2_canvas)

        # --- TẦNG 3: Mảng cọ vàng rực + chữ đỏ thẫm viền trắng ---
        words3 = l3_text.split()
        if len(words3) >= 4 or len(l3_text) > 16:
            mid = (len(words3) + 1) // 2
            l3_lines = [" ".join(words3[:mid]), " ".join(words3[mid:])]
        else:
            l3_lines = [l3_text]

        f3_size = (48 if len(l3_lines) == 1 else 40) * scale
        f3 = ImageFont.truetype(font_path, f3_size)
        max_w3 = max([f3.getbbox(ln)[2] - f3.getbbox(ln)[0] for ln in l3_lines])
        while (max_w3 + int(50 * scale) > bw - int(20 * scale)) and f3_size > 16 * scale:
            f3_size -= 2 * scale
            f3 = ImageFont.truetype(font_path, f3_size)
            max_w3 = max([f3.getbbox(ln)[2] - f3.getbbox(ln)[0] for ln in l3_lines])

        line_h3 = int(f3_size * 1.15)
        total_h3 = len(l3_lines) * line_h3

        br3_w = min(bw - int(20 * scale), max(int(max_w3 * 1.25) + int(50 * scale), int(380 * scale)))
        br3_h = int((130 if len(l3_lines) == 1 else 195) * scale)

        if os.path.exists(brush_yellow_path):
            brush_yellow = Image.open(brush_yellow_path).convert("RGBA").resize((br3_w, br3_h), Image.Resampling.LANCZOS)
        else:
            brush_yellow = Image.new("RGBA", (br3_w, br3_h), (255, 200, 10, 240))

        t3_canvas = Image.new("RGBA", (br3_w, br3_h), (0, 0, 0, 0))
        t3_canvas.paste(brush_yellow, (0, 0), brush_yellow)
        t3_draw = ImageDraw.Draw(t3_canvas)

        start_y3 = (br3_h - total_h3) // 2
        for idx_l, line_str in enumerate(l3_lines):
            bb = f3.getbbox(line_str)
            lw = bb[2] - bb[0]
            lx = (br3_w - lw) // 2 - bb[0]
            ly = start_y3 + idx_l * line_h3 - bb[1]
            t3_draw.text((lx + int(3 * scale), ly + int(4 * scale)), line_str, font=f3, fill=(0, 0, 0, 160),
                         stroke_width=int(6 * scale), stroke_fill=(0, 0, 0, 160))
            t3_draw.text((lx, ly), line_str, font=f3, fill=(160, 0, 20, 255),
                         stroke_width=int(6 * scale), stroke_fill=(255, 255, 255, 255))

        p3_x = (bw - br3_w) // 2
        p3_y = p2_y + t2_h + int(20 * scale)
        block.paste(t3_canvas, (p3_x, p3_y), t3_canvas)

        # 3. Cắt gọn vùng chữ và nghiêng +5.5° ngược chiều kim đồng hồ (bay lên bên phải)
        bbox = block.getbbox()
        if bbox:
            block = block.crop(bbox)

        rotated_block = block.rotate(5.5, resample=Image.Resampling.BICUBIC, expand=True)
        # Khóa chống tràn tuyệt đối 100%
        if rotated_block.width > max_block_w:
            factor = max_block_w / float(rotated_block.width)
            new_sz = (max_block_w, int(rotated_block.height * factor))
            rotated_block = rotated_block.resize(new_sz, Image.Resampling.LANCZOS)

        rb_w, rb_h = rotated_block.size
        paste_x = (sw - rb_w) // 2
        paste_y = sh - rb_h - int(70 * scale)
        final_bg.paste(rotated_block, (paste_x, paste_y), rotated_block)

        # 4. Avatar (Góc trên trái)
        if os.path.exists(avatar_path):
            av = Image.open(avatar_path).convert("RGBA")
            av_sz = int(85 * scale)
            av = av.resize((av_sz, av_sz), Image.Resampling.LANCZOS)
            av_mask = Image.new("L", (av_sz, av_sz), 0)
            ImageDraw.Draw(av_mask).ellipse((0, 0, av_sz, av_sz), fill=255)
            av_circ = Image.new("RGBA", (av_sz, av_sz), (0, 0, 0, 0))
            av_circ.paste(av, (0, 0), av_mask)
            ImageDraw.Draw(av_circ).ellipse((2, 2, av_sz - 3, av_sz - 3), outline=(255, 215, 0, 255), width=int(3 * scale))
            final_bg.paste(av_circ, (int(35 * scale), int(45 * scale)), av_circ)

        # 5. Huy hiệu FULL (Góc trên phải)
        if os.path.exists(badge_full_path):
            badge = Image.open(badge_full_path).convert("RGBA")
            badge_w, badge_h = int(210 * scale), int(95 * scale)
            badge = badge.resize((badge_w, badge_h), Image.Resampling.LANCZOS)
            final_bg.paste(badge, (sw - badge_w - int(35 * scale), int(45 * scale)), badge)

        # 6. Downscale LANCZOS về kích thước chuẩn 720x1280
        out_rgb = final_bg.resize((target_w, target_h), Image.Resampling.LANCZOS).convert("RGB")
        out_rgb.save(output_path, "JPEG", quality=95)
        print(f"[ThumbnailMaker] ✅ Xuất Thumbnail dọc chuẩn 9:16 (3 tầng cọ sơn): {output_path}")
        return output_path

    _FACE_CASCADE: Optional[Any] = None
    _FACE_CASCADE_LOADED: bool = False

    @classmethod
    def _get_face_cascade(cls) -> Optional[Any]:
        """Tải Haar Cascade phát hiện khuôn mặt (cache 1 lần, an toàn nếu thiếu file)."""
        if cls._FACE_CASCADE_LOADED:
            return cls._FACE_CASCADE
        cls._FACE_CASCADE_LOADED = True
        try:
            xml_path = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
            if os.path.exists(xml_path):
                cas = cv2.CascadeClassifier(xml_path)
                if not cas.empty():
                    cls._FACE_CASCADE = cas
        except Exception:
            cls._FACE_CASCADE = None
        return cls._FACE_CASCADE

    @classmethod
    def _detect_primary_face(cls, frame_bgr: np.ndarray) -> Optional[Tuple[int, int, int, int]]:
        """Tìm khuôn mặt lớn/rõ nhất trong khung hình BGR, trả về (x, y, w, h) hoặc None."""
        cas = cls._get_face_cascade()
        if cas is None or frame_bgr is None or frame_bgr.size == 0:
            return None
        try:
            h, w = frame_bgr.shape[:2]
            scale = min(1.0, 360.0 / float(max(1, w)))
            small = cv2.resize(frame_bgr, (max(32, int(w * scale)), max(32, int(h * scale))), interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            faces = cas.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=4, minSize=(24, 24))
            if len(faces) == 0:
                return None
            # Ưu tiên mặt lớn nhất và nằm ở nửa trên khung hình
            best = max(faces, key=lambda f: f[2] * f[3])
            inv = 1.0 / scale
            return (int(best[0] * inv), int(best[1] * inv), int(best[2] * inv), int(best[3] * inv))
        except Exception:
            return None

    @classmethod
    def _probe_video_geometry(cls, video_path: str) -> Tuple[int, int, float]:
        """Trả về (width, height, duration_sec) của video gốc."""
        w, h, dur = 0, 0, 0.0
        try:
            cap = cv2.VideoCapture(video_path)
            if cap.isOpened():
                w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
                fc = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
                if fps > 0 and fc > 0:
                    dur = fc / fps
            cap.release()
        except Exception:
            pass
        if w <= 0 or h <= 0 or dur <= 0:
            try:
                res = subprocess.run(
                    [
                        "ffprobe", "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=width,height:format=duration",
                        "-of", "default=noprint_wrappers=1:nokey=1", video_path,
                    ],
                    capture_output=True, text=True, timeout=10,
                )
                lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
                if len(lines) >= 2:
                    w = w or int(float(lines[0]))
                    h = h or int(float(lines[1]))
                if len(lines) >= 3:
                    dur = dur or float(lines[2])
            except Exception:
                pass
        return (w or 720, h or 1280, dur or 60.0)

    @staticmethod
    def _compute_hsv_hist(frame_bgr: np.ndarray) -> np.ndarray:
        hsv = cv2.cvtColor(cv2.resize(frame_bgr, (160, 160), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2HSV)
        hist = cv2.calcHist([hsv], [0, 1], None, [16, 16], [0, 180, 0, 256])
        cv2.normalize(hist, hist)
        return hist

    @classmethod
    def _score_candidate_frame(cls, frame_bgr: np.ndarray) -> Tuple[float, Optional[Tuple[int, int, int, int]]]:
        """Chấm điểm 1 khung hình theo độ nét (Laplacian), sáng/tương phản và khuôn mặt."""
        gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
        mean_l = float(np.mean(gray))
        std_l = float(np.std(gray))
        lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())

        # Phạt mạnh khung quá tối (< 35) hoặc cháy sáng (> 225)
        if mean_l < 35.0 or mean_l > 225.0:
            bright_score = 0.1
        else:
            bright_score = max(0.2, 1.0 - abs(mean_l - 125.0) / 110.0)

        sharp_score = min(1.0, lap_var / 350.0)
        contrast_score = min(1.0, std_l / 65.0)
        face_box = cls._detect_primary_face(frame_bgr)
        face_bonus = 0.45 if face_box is not None else 0.0

        total = sharp_score * 0.40 + bright_score * 0.30 + contrast_score * 0.30 + face_bonus
        return total, face_box

    @classmethod
    def select_three_highlight_frames(
        cls,
        video_path: str,
        skip_ranges: Optional[List[Dict[str, Any]]] = None,
        samples_per_segment: int = 4,
    ) -> List[Dict[str, Any]]:
        """
        Chọn 3 khung hình nổi bật tách biệt từ video gốc (0% sub Việt):
        - Khung 1 (Trái): 10% - 30% thời lượng
        - Khung 2 (Giữa - điểm nhấn chính): 40% - 65% thời lượng
        - Khung 3 (Phải - cao trào): 72% - 90% thời lượng
        Kiểm tra độ nét, sáng/tương phản, khuôn mặt và độ khác biệt histogram giữa 3 khung.
        """
        _, _, duration = cls._probe_video_geometry(video_path)
        segments = [(0.10, 0.30), (0.40, 0.65), (0.72, 0.90)]

        skip_intervals = []
        for s in (skip_ranges or []):
            skip_intervals.append((float(s.get("start_sec", s.get("start", 0.0))), float(s.get("end_sec", s.get("end", 0.0)))))

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            raise RuntimeError(f"Không thể mở video nguồn để trích 3 khung hình: {video_path}")

        selected: List[Dict[str, Any]] = []
        selected_hists: List[np.ndarray] = []

        try:
            for seg_idx, (r_start, r_end) in enumerate(segments):
                t_lo = duration * r_start
                t_hi = duration * r_end
                step = (t_hi - t_lo) / float(max(1, samples_per_segment - 1)) if samples_per_segment > 1 else 0.0
                timestamps = [t_lo + i * step for i in range(max(1, samples_per_segment))]

                candidates = []
                for ts in timestamps:
                    in_skip = any((st - 0.5) <= ts <= (en + 0.5) for st, en in skip_intervals)
                    cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, ts) * 1000.0)
                    ret, frame = cap.read()
                    if not ret or frame is None or frame.size == 0:
                        continue
                    score, face_box = cls._score_candidate_frame(frame)
                    if in_skip:
                        score *= 0.4
                    hist = cls._compute_hsv_hist(frame)
                    candidates.append({
                        "frame": frame,
                        "timestamp": round(ts, 2),
                        "score": score,
                        "face_box": face_box,
                        "hist": hist,
                        "segment_index": seg_idx,
                    })

                if not candidates:
                    # Fallback đọc frame đầu nếu seek lỗi
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    ret, frame = cap.read()
                    if ret and frame is not None:
                        candidates.append({
                            "frame": frame,
                            "timestamp": 0.0,
                            "score": 0.1,
                            "face_box": None,
                            "hist": cls._compute_hsv_hist(frame),
                            "segment_index": seg_idx,
                        })

                if not candidates:
                    continue

                # Chọn ứng viên có điểm cao nhất mà không bị trùng góc quay (histogram correlation <= 0.90)
                best_cand = None
                best_adj_score = -999.0
                for cand in candidates:
                    max_corr = 0.0
                    for prev_h in selected_hists:
                        corr = float(cv2.compareHist(cand["hist"], prev_h, cv2.HISTCMP_CORREL))
                        if corr > max_corr:
                            max_corr = corr
                    adj = cand["score"] - (0.65 if max_corr > 0.90 else 0.0)
                    if adj > best_adj_score:
                        best_adj_score = adj
                        best_cand = cand

                if best_cand is not None:
                    selected.append(best_cand)
                    selected_hists.append(best_cand["hist"])
        finally:
            cap.release()

        # Đảm bảo luôn đủ 3 khung (nếu video quá ngắn)
        while selected and len(selected) < 3:
            selected.append(dict(selected[-1]))
        return selected[:3]

    @classmethod
    def _smart_crop_to_panel(
        cls,
        frame_bgr: np.ndarray,
        panel_w: int = 424,
        panel_h: int = 720,
        face_box: Optional[Tuple[int, int, int, int]] = None,
    ) -> Image.Image:
        """
        Crop/scale khung hình dọc về kích thước panel (424x720) kiểu face-aware:
        ưu tiên giữ phần đầu & mặt nhân vật ở 1/3 trên, không cắt mất trán.
        """
        src_h, src_w = frame_bgr.shape[:2]
        scale = max(panel_w / float(max(1, src_w)), panel_h / float(max(1, src_h)))
        new_w = max(panel_w, int(round(src_w * scale)))
        new_h = max(panel_h, int(round(src_h * scale)))
        resized = cv2.resize(frame_bgr, (new_w, new_h), interpolation=cv2.INTER_LANCZOS4)

        if face_box is not None:
            fx, fy, fw, fh = face_box
            face_cx = (fx + fw * 0.5) * scale
            face_top = fy * scale
            crop_x = int(round(face_cx - panel_w * 0.5))
            # Đặt đỉnh đầu/trán cách mép trên khoảng 16% chiều cao panel
            crop_y = int(round(face_top - panel_h * 0.16))
        else:
            crop_x = (new_w - panel_w) // 2
            crop_y = int(round((new_h - panel_h) * 0.25))

        crop_x = max(0, min(new_w - panel_w, crop_x))
        crop_y = max(0, min(new_h - panel_h, crop_y))
        cropped = resized[crop_y:crop_y + panel_h, crop_x:crop_x + panel_w]
        rgb = cv2.cvtColor(cropped, cv2.COLOR_BGR2RGB)
        return Image.fromarray(rgb)

    @classmethod
    def render_triptych_youtube_thumbnail(
        cls,
        panel_frames: List[Dict[str, Any]],
        catchy_title: str,
        output_path: str,
        layers: Optional[Dict[str, str]] = None,
        sub_detection: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Ghép bố cục 3 cột tỷ lệ 16:9 (1280x720) cho YouTube từ 3 khung hình dọc gốc:
        - Xóa sạch sub Trung trên từng khung qua `SubtitleEraser` nếu `sub_detection['has_sub'] == True`.
        - Mỗi ô 424x720 + 2 đường viền ngăn cách 4px sắc nét (424*3 + 4*2 = 1280px).
        - Dải gradient tối mượt ở nửa dưới để 3 dòng tiêu đề nổi bật mà không che mặt nhân vật ở 1/3 trên.
        - Xuất JPEG chất lượng cao dung lượng < 2MB.
        """
        target_w, target_h = 1280, 720
        panel_w, divider_w = 424, 4  # 424 * 3 + 4 * 2 = 1280
        has_sub = bool((sub_detection or {}).get("has_sub", False))
        y_min_norm = (sub_detection or {}).get("y_min_norm")
        y_max_norm = (sub_detection or {}).get("y_max_norm")

        canvas = Image.new("RGBA", (target_w, target_h), (18, 18, 22, 255))
        draw_bg = ImageDraw.Draw(canvas)

        for idx in range(3):
            item = panel_frames[min(idx, len(panel_frames) - 1)]
            frame_bgr = item["frame"]
            if has_sub and y_min_norm is not None and y_max_norm is not None:
                frame_bgr = SubtitleEraser.erase_frame(
                    frame_bgr,
                    y_min_norm=y_min_norm,
                    y_max_norm=y_max_norm,
                    copy_on_modify=True,
                )
            panel_img = cls._smart_crop_to_panel(
                frame_bgr,
                panel_w=panel_w,
                panel_h=target_h,
                face_box=item.get("face_box"),
            ).convert("RGBA")
            x_pos = idx * (panel_w + divider_w)
            canvas.paste(panel_img, (x_pos, 0))
            if idx < 2:
                div_x = x_pos + panel_w
                draw_bg.rectangle([div_x, 0, div_x + divider_w - 1, target_h], fill=(245, 245, 245, 255))

        # Dải gradient tối mượt nửa dưới (y=46%..100%) để 2 dòng chữ lớn nổi bật mà không che mặt ở 1/3 trên
        grad_arr = np.zeros((target_h, target_w, 4), dtype=np.uint8)
        g_start = int(target_h * 0.46)
        ramp = np.linspace(0.0, 1.0, target_h - g_start)
        alpha_vals = (np.power(ramp, 1.30) * 225.0).astype(np.uint8)
        grad_arr[g_start:, :, 3] = alpha_vals[:, None]
        grad = Image.fromarray(grad_arr, mode="RGBA")
        canvas = Image.alpha_composite(canvas, grad)

        # Rút gọn tối đa 2 dòng ngắn cực đại (tăng cỡ chữ 1.5x-1.8x, chừa trống góc dưới phải x > 1050, y > 610)
        if not layers:
            layers = cls.parse_layers_from_title(catchy_title)
        raw_l1 = (layers.get("line2_big_yellow") or layers.get("line1_red_brush") or catchy_title or "CÚ LẬT CỰC GẮT").upper().strip()
        raw_l2 = (layers.get("line3_yellow_block") or "CẢ NHÀ QUỲ XIN!").upper().strip()
        l1_words = raw_l1.split()
        l2_words = raw_l2.split()
        l1_text = " ".join(l1_words[:4]) if len(l1_words) > 4 else raw_l1
        l2_text = " ".join(l2_words[:5]) if len(l2_words) > 5 else raw_l2

        font_path = cls.get_display_font_path()
        draw = ImageDraw.Draw(canvas)
        # Vùng an toàn lệch trái nhẹ: x trong [36..1020] -> tuyệt đối chừa trống góc dưới phải (x > 1050, y > 610)
        safe_x_left = 36
        safe_x_right = 1020
        max_text_w = safe_x_right - safe_x_left
        safe_center_x = (safe_x_left + safe_x_right) // 2

        def _fit_font(txt: str, start_sz: int, min_sz: int) -> Tuple[ImageFont.FreeTypeFont, Tuple[int, int, int, int]]:
            sz = start_sz
            f = ImageFont.truetype(font_path, sz)
            bb = f.getbbox(txt)
            while (bb[2] - bb[0]) > max_text_w and sz > min_sz:
                sz -= 2
                f = ImageFont.truetype(font_path, sz)
                bb = f.getbbox(txt)
            return f, bb

        # Dòng 1: Vàng rực cực đại (116px, gấp ~1.6x cũ) + viền đen dày + đổ bóng mạnh
        f1, bb1 = _fit_font(l1_text, 116, 66)
        w1, h1 = bb1[2] - bb1[0], bb1[3] - bb1[1]
        tx1 = max(safe_x_left, safe_center_x - w1 // 2) - bb1[0]
        ty1 = 435
        # Đổ bóng sâu
        draw.text((tx1 + 7, ty1 - bb1[1] + 7), l1_text, font=f1, fill=(0, 0, 0, 225), stroke_width=10, stroke_fill=(0, 0, 0, 225))
        draw.text((tx1, ty1 - bb1[1]), l1_text, font=f1, fill=(255, 230, 0, 255), stroke_width=10, stroke_fill=(0, 0, 0, 255))

        # Dòng 2: Trắng sắc nét cực đại (88px) + viền đen dày + đổ bóng mạnh, nằm gọn trong [36..1020]
        f2, bb2 = _fit_font(l2_text, 88, 50)
        w2, h2 = bb2[2] - bb2[0], bb2[3] - bb2[1]
        tx2 = max(safe_x_left, safe_center_x - w2 // 2) - bb2[0]
        ty2 = min(target_h - h2 - 30, ty1 + h1 + 24)
        draw.text((tx2 + 6, ty2 - bb2[1] + 6), l2_text, font=f2, fill=(0, 0, 0, 225), stroke_width=8, stroke_fill=(0, 0, 0, 225))
        draw.text((tx2, ty2 - bb2[1]), l2_text, font=f2, fill=(255, 255, 255, 255), stroke_width=8, stroke_fill=(0, 0, 0, 255))

        # Huy hiệu FULL (góc trên phải) & Avatar kênh (góc trên trái)
        badge_full_path = str(ASSETS_DIR / "thumb_kit" / "badge_full.png")
        if os.path.exists(badge_full_path):
            badge = Image.open(badge_full_path).convert("RGBA").resize((190, 88), Image.Resampling.LANCZOS)
            canvas.paste(badge, (target_w - 190 - 24, 22), badge)

        avatar_path = str(ASSETS_DIR / "avatar.png")
        if os.path.exists(avatar_path):
            av = Image.open(avatar_path).convert("RGBA").resize((84, 84), Image.Resampling.LANCZOS)
            av_mask = Image.new("L", (84, 84), 0)
            ImageDraw.Draw(av_mask).ellipse((0, 0, 84, 84), fill=255)
            av_circ = Image.new("RGBA", (84, 84), (0, 0, 0, 0))
            av_circ.paste(av, (0, 0), av_mask)
            ImageDraw.Draw(av_circ).ellipse((2, 2, 81, 81), outline=(255, 215, 0, 255), width=3)
            canvas.paste(av_circ, (24, 22), av_circ)

        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        out_rgb = canvas.convert("RGB")
        for q in (93, 88, 82, 75):
            out_rgb.save(output_path, "JPEG", quality=q, optimize=True)
            if os.path.getsize(output_path) < 1_950_000:
                break

        print(f"[ThumbnailMaker] ✅ Xuất Thumbnail YouTube 3-cột 16:9 (1280x720) cho phim dọc: {output_path}")
        return output_path

    @classmethod
    def generate_thumbnails(
        cls,
        video_path: str,
        catchy_title: str,
        output_vertical_path: str,
        output_horizontal_path: str,
        tmp_dir: str,
        skip_ranges: Optional[List[Dict[str, Any]]] = None,
        story_bible: Optional[Dict[str, Any]] = None,
        layers: Optional[Dict[str, str]] = None,
        raw_video_path: Optional[str] = None,
        sub_detection: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, str]:
        """
        Tạo trọn bộ 2 phiên bản Thumbnail chất lượng cao từ video gốc sạch:
        - Phim ngang (`width >= height`): giữ nguyên 100% logic cũ cho cả 2 bản.
        - Phim dọc (`height > width`):
          + Facebook (`output_vertical_path`): giữ nguyên thumbnail dọc 720x1280.
          + YouTube (`output_horizontal_path`): ghép 3 khung hình nổi bật từ phim gốc (đã xóa sub Trung qua SubtitleEraser) thành bố cục 3 cột 16:9 (1280x720).
        """
        clean_source = cls.resolve_clean_video_source(video_path, raw_video_path=raw_video_path)
        src_w, src_h, _ = cls._probe_video_geometry(clean_source)
        is_vertical_source = src_h > src_w

        best_frame_path, face_cx_ratio = cls.select_best_frame_with_ai(
            clean_source,
            tmp_dir,
            skip_ranges=skip_ranges,
            story_bible=story_bible
        )

        # 1. Thumbnail Dọc 720x1280 (Facebook Reels / Shorts) - giữ nguyên
        bg_v = cls.prepare_clean_background(
            source_frame_path=best_frame_path,
            target_w=720,
            target_h=1280,
            face_cx_ratio=face_cx_ratio,
            scale=2
        )
        cls.render_vertical_thumbnail(
            best_frame_path,
            catchy_title,
            output_vertical_path,
            face_cx_ratio=face_cx_ratio,
            layers=layers,
            bg_image=bg_v
        )

        # 2. Thumbnail Ngang 1280x720 (YouTube)
        if is_vertical_source:
            three_frames = cls.select_three_highlight_frames(
                clean_source,
                skip_ranges=skip_ranges,
            )
            cls.render_triptych_youtube_thumbnail(
                panel_frames=three_frames,
                catchy_title=catchy_title,
                output_path=output_horizontal_path,
                layers=layers,
                sub_detection=sub_detection,
            )
        else:
            bg_h = cls.prepare_clean_background(
                source_frame_path=best_frame_path,
                target_w=1280,
                target_h=720,
                face_cx_ratio=face_cx_ratio,
                scale=2
            )
            cls.render_horizontal_thumbnail(
                best_frame_path,
                catchy_title,
                output_horizontal_path,
                face_cx_ratio=face_cx_ratio,
                layers=layers,
                bg_image=bg_h
            )

        # 3. Ghi metadata text thumbnail nếu thư mục chưa có (phục vụ QA Gate đối chiếu trực tiếp)
        out_dir = Path(output_vertical_path).parent
        meta_file = out_dir / "thumbnail_metadata.json"
        if not meta_file.exists():
            try:
                g = (story_bible.get("genre") if story_bible else "") or "modern"
                actual_layers = layers or cls.parse_layers_from_title(catchy_title)
                import json
                with open(meta_file, "w", encoding="utf-8") as f:
                    json.dump({
                        "genre": g,
                        "line1_red_brush": actual_layers.get("line1_red_brush", "TRỌN BỘ FULL"),
                        "line2_big_yellow": actual_layers.get("line2_big_yellow", catchy_title),
                        "line3_yellow_block": actual_layers.get("line3_yellow_block", "KỊCH TÍNH NGHẸT THỞ!")
                    }, f, ensure_ascii=False, indent=2)
            except Exception:
                pass

        return output_vertical_path, output_horizontal_path
