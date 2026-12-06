import os
from typing import Dict, Any, List, Optional
from config.settings import Settings


class CopyrightShield:
    """
    Lá chắn bản quyền chuyên trị Visual Content ID & Meta Rights Manager:
    1. Temporal Disruption:
       - Rút ngắn lát cắt 2.0s - 2.8s (tuyệt đối không quá 3.0s).
       - Nhảy cóc thời gian thật (Non-contiguous Jump-Cut): Lát cắt kế tiếp nhảy cóc
         3.5s - 6.0s (full-bleed) hoặc 4.5s - 8.0s (legacy) để triệt tiêu chuỗi khớp 13-30s.
       - Luân phiên tốc độ (1.04x - 1.08x full-bleed / 1.16x - 1.22x legacy) và zoom (1.08x - 1.12x).
    2. Spatial Disruption:
       - Chế độ Full-Bleed (`FULL_BLEED_MODE=True`): Hiển thị tràn viền 100% (`720x1280`),
         bỏ nền mờ & khung lồng 80%; scale 108%-112% rồi crop lệch tâm nhẹ ±2% theo từng lát cắt;
         xóa phụ đề bám từng nét chữ (`per_char_inpaint`) thay cho mảng mờ ngang; giữ `eq`/`hue`/`noise`
         mịn + Logo góc trên trái an toàn + phụ đề ASS viền dày sắc nét.
       - Chế độ Legacy (`FULL_BLEED_MODE=False`): Giữ nguyên khung lồng 80% trên nền mờ `boxblur=32:4`,
         viền kép tương phản cao và dải kính mờ che sub.
    3. Audio Disruption:
       - Tắt 100% âm thanh phim gốc (volume=0.0). Chỉ dùng 100% giọng đọc TTS + BGM.
    """

    @classmethod
    def _build_crop_step(
        cls,
        width: int,
        height: int,
        zoom_w: int,
        zoom_h: int,
        crop_offset_x: float = 0.0,
        crop_offset_y: float = 0.0,
    ) -> str:
        """Tạo bước crop chẵn về đúng `width:height`, hỗ trợ lệch tâm nhẹ ±2% chống match hình."""
        if abs(crop_offset_x) < 1e-6 and abs(crop_offset_y) < 1e-6:
            return f"crop={width}:{height}"
        max_dx = max(0, zoom_w - width)
        max_dy = max(0, zoom_h - height)
        cx = max(0, min(max_dx, (int(round(max_dx * 0.5 + width * crop_offset_x)) // 2) * 2))
        cy = max(0, min(max_dy, (int(round(max_dy * 0.5 + height * crop_offset_y)) // 2) * 2))
        return f"crop={width}:{height}:{cx}:{cy}"

    @classmethod
    def get_cut_filter(
        cls,
        width: int,
        height: int,
        frosted_glass_y: int = 0,
        frosted_glass_h: int = 0,
        frosted_glass_w: int = 0,
        zoom_ratio: float = 1.08,
        speed_factor: float = 1.18,
        apply_dark_tint: bool = True,
        sub_y_min_norm: Optional[float] = None,
        sub_y_max_norm: Optional[float] = None,
        has_sub: bool = True,
        crop_offset_x: float = 0.0,
        crop_offset_y: float = 0.0,
        full_bleed: Optional[bool] = None,
        mask_mode: Optional[str] = None,
    ) -> str:
        """
        Bộ lọc xử lý từng lát cắt hình ảnh:
        - Lật gương (hflip) + đổi tốc độ (1.04x-1.08x full-bleed hoặc 1.15x-1.25x legacy)
        - Khi `mask_mode == "per_char_inpaint"` hoặc `has_sub=False`:
          KHÔNG tạo `boxblur` hay `drawbox` che ngang màn hình (sub đã được SubtitleEraser xóa từng nét).
        - Khi `mask_mode == "band_blur"` và `has_sub=True`:
          Che dải mờ tại `[sub_y_min_norm, sub_y_max_norm]` trước khi zoom & crop.
        - Phóng `zoom_ratio` và crop tâm (hoặc lệch tâm ±2%) về đúng kích thước chẵn YUV420P.
        """
        _ = Settings.FULL_BLEED_MODE if full_bleed is None else bool(full_bleed)
        active_mask_mode = (mask_mode or Settings.SUBTITLE_MASK_MODE).strip().lower()

        zoom_w = round(width * zoom_ratio / 2) * 2
        zoom_h = round(height * zoom_ratio / 2) * 2
        crop_step = cls._build_crop_step(
            width=width,
            height=height,
            zoom_w=zoom_w,
            zoom_h=zoom_h,
            crop_offset_x=crop_offset_x,
            crop_offset_y=crop_offset_y,
        )

        if (not has_sub) or (active_mask_mode == "per_char_inpaint"):
            return (
                f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},setsar=1,fps={Settings.VIDEO_FPS},"
                f"hflip,setpts=PTS/{speed_factor:.2f},"
                f"scale={zoom_w}:{zoom_h}:flags=lanczos,"
                f"{crop_step}[v_out]"
            )

        if sub_y_min_norm is not None and sub_y_max_norm is not None:
            raw_y = max(0, min(height - 2, (int(round(sub_y_min_norm * height)) // 2) * 2))
            raw_end = max(raw_y + 2, min(height, (int(round(sub_y_max_norm * height)) // 2) * 2))
            glass_y = raw_y
            glass_h = max(2, min(height - glass_y, ((raw_end - raw_y) // 2) * 2))
            glass_w = max(2, (width // 2) * 2)
        else:
            glass_y = max(0, min(height - 2, round(frosted_glass_y / 2) * 2))
            glass_h = max(2, min(height - glass_y, round(frosted_glass_h / 2) * 2))
            glass_w = max(2, min(width, round((frosted_glass_w or width) / 2) * 2))

        luma_r = max(4, min(22, min(glass_w, glass_h) // 4))
        chroma_r = max(2, min(11, min(glass_w, glass_h) // 8))
        tint_filter = (
            f",drawbox=x=0:y=0:w={glass_w}:h={glass_h}:color=black@0.35:t=fill"
            if apply_dark_tint else ""
        )

        filters = (
            f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1,fps={Settings.VIDEO_FPS},"
            f"hflip,setpts=PTS/{speed_factor:.2f}[v_hf];"
            f"[v_hf]split=2[v_base][v_sub];"
            f"[v_sub]crop={glass_w}:{glass_h}:0:{glass_y},"
            f"boxblur={luma_r}:3:{chroma_r}:3{tint_filter}[v_glass];"
            f"[v_base][v_glass]overlay=0:{glass_y}[v_masked];"
            f"[v_masked]scale={zoom_w}:{zoom_h}:flags=lanczos,"
            f"{crop_step}[v_out]"
        )
        return filters

    @classmethod
    def get_body_render_filter(
        cls,
        width: int,
        height: int,
        safe_ass_path: str,
        safe_fonts_dir: str,
        logo_size: Optional[int] = None,
        logo_x: Optional[int] = None,
        logo_y: Optional[int] = None,
        inset_ratio: float = 0.80,
        fg_glass_y: Optional[int] = None,
        fg_glass_h: Optional[int] = None,
        has_sub: bool = True,
        full_bleed: Optional[bool] = None,
        mask_mode: Optional[str] = None,
    ) -> str:
        """
        Bộ lọc ghép thân phim hoàn thiện:
        - Chế độ `full_bleed=True` (mặc định mới):
          Hiển thị tràn viền 100% (`width x height`), bỏ nền mờ & khung viền 80%.
          Giữ lá chắn màu/nhiễu mịn (`eq`, `hue`, `noise`) + Logo góc an toàn + ASS viền dày nổi bật.
          Khi `mask_mode="per_char_inpaint"`, tắt hoàn toàn `drawbox=black@0.40`/`boxblur` ngang.
        - Chế độ `full_bleed=False` (fallback legacy):
          Khung lồng 80% trên nền mờ `boxblur=32:4` + viền kép + dải kính mờ/tint.
        """
        use_full_bleed = Settings.FULL_BLEED_MODE if full_bleed is None else bool(full_bleed)
        active_mask_mode = (mask_mode or Settings.SUBTITLE_MASK_MODE).strip().lower()

        def_lx, def_ly, def_lsize = Settings.get_logo_placement(
            width, height, full_bleed=use_full_bleed
        )
        eff_logo_x = def_lx if logo_x is None else logo_x
        eff_logo_y = def_ly if logo_y is None else logo_y
        eff_logo_size = def_lsize if logo_size is None else logo_size

        if use_full_bleed:
            default_h = 112 if height > width else 92
            glass_h = (round(fg_glass_h / 2) * 2) if fg_glass_h is not None else default_h
            glass_h = max(2, min(height - 16, glass_h))
            if fg_glass_y is not None:
                glass_y = round(fg_glass_y / 2) * 2
            else:
                glass_y = round((height * 0.78 - glass_h / 2.0) / 2) * 2
            glass_y = max(8, min(height - glass_h - 8, glass_y))

            color_shield = "eq=contrast=1.08:saturation=1.14:gamma=1.03,hue=h=1.5,noise=alls=4:allf=t"
            if active_mask_mode == "band_blur" and has_sub:
                luma_r = max(4, min(18, min(width, glass_h) // 4))
                chroma_r = max(2, min(9, min(width, glass_h) // 8))
                body_chain = (
                    f"[0:v]setpts=PTS-STARTPTS,scale={width}:{height}:force_original_aspect_ratio=increase,"
                    f"crop={width}:{height},setsar=1,{color_shield},"
                    f"split=2[v_fg_base][v_fg_sub];"
                    f"[v_fg_sub]crop={width}:{glass_h}:0:{glass_y},"
                    f"boxblur={luma_r}:2:{chroma_r}:2,"
                    f"drawbox=x=0:y=0:w={width}:h={glass_h}:color=black@0.40:t=fill[v_fg_glass];"
                    f"[v_fg_base][v_fg_glass]overlay=0:{glass_y}[v_shielded];"
                )
            else:
                body_chain = (
                    f"[0:v]setpts=PTS-STARTPTS,scale={width}:{height}:force_original_aspect_ratio=increase,"
                    f"crop={width}:{height},setsar=1,{color_shield}[v_shielded];"
                )

            return (
                f"{body_chain}"
                f"[2:v]scale={eff_logo_size}:{eff_logo_size}:flags=lanczos[v_logo];"
                f"[v_shielded][v_logo]overlay={eff_logo_x}:{eff_logo_y}:shortest=1[v_with_logo];"
                f"[v_with_logo]ass='{safe_ass_path}':fontsdir='{safe_fonts_dir}'[v_out]"
            )

        inner_w = round(width * inset_ratio / 2) * 2
        inner_h = round(height * inset_ratio / 2) * 2
        inner_x = (width - inner_w) // 2
        inner_y = (height - inner_h) // 2

        default_h = 112 if height > width else 92
        glass_h = (round(fg_glass_h / 2) * 2) if fg_glass_h is not None else default_h
        glass_h = max(2, min(inner_h - 16, glass_h))

        if fg_glass_y is not None:
            glass_y = round(fg_glass_y / 2) * 2
        else:
            # Mặc định thẩm mỹ ~78% chiều cao khung lồng 80%
            glass_y = round((inner_h * 0.78 - glass_h / 2.0) / 2) * 2
        glass_y = max(8, min(inner_h - glass_h - 8, glass_y))

        luma_r = max(4, min(18, min(inner_w, glass_h) // 4))
        chroma_r = max(2, min(9, min(inner_w, glass_h) // 8))

        if active_mask_mode == "per_char_inpaint":
            fg_prefix = (
                f"[v_in_fg]scale={inner_w}:{inner_h}:flags=lanczos,"
                f"eq=contrast=1.10:saturation=1.16:gamma=1.04,noise=alls=5:allf=t,"
            )
        elif has_sub:
            glass_chain = (
                f"[v_fg_sub]crop={inner_w}:{glass_h}:0:{glass_y},"
                f"boxblur={luma_r}:2:{chroma_r}:2,"
                f"drawbox=x=0:y=0:w={inner_w}:h={glass_h}:color=black@0.40:t=fill[v_fg_glass];"
                f"[v_fg_base][v_fg_glass]overlay=0:{glass_y},"
            )
            fg_prefix = (
                f"[v_in_fg]scale={inner_w}:{inner_h}:flags=lanczos,"
                f"eq=contrast=1.10:saturation=1.16:gamma=1.04,noise=alls=5:allf=t,"
                f"split=2[v_fg_base][v_fg_sub];"
                f"{glass_chain}"
            )
        else:
            # Không có phụ đề gốc: không làm mờ khung hình, chỉ thêm lớp tint mảnh để đọc rõ chữ Việt
            fg_prefix = (
                f"[v_in_fg]scale={inner_w}:{inner_h}:flags=lanczos,"
                f"eq=contrast=1.10:saturation=1.16:gamma=1.04,noise=alls=5:allf=t,"
                f"drawbox=x=0:y={glass_y}:w={inner_w}:h={glass_h}:color=black@0.38:t=fill,"
            )

        filters = (
            f"[0:v]setpts=PTS-STARTPTS,split=2[v_in_bg][v_in_fg];"
            f"[v_in_bg]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},"
            f"boxblur=32:4,drawbox=x=0:y=0:w={width}:h={height}:color=black@0.50:t=fill[v_bg];"
            f"{fg_prefix}"
            f"drawbox=x=0:y=0:w={inner_w}:h={inner_h}:color=black@0.70:t=4,"
            f"drawbox=x=4:y=4:w={inner_w-8}:h={inner_h-8}:color=white@0.45:t=2[v_fg];"
            f"[v_bg][v_fg]overlay={inner_x}:{inner_y}[v_shielded];"
            f"[2:v]scale={eff_logo_size}:{eff_logo_size}:flags=lanczos[v_logo];"
            f"[v_shielded][v_logo]overlay={eff_logo_x}:{eff_logo_y}:shortest=1[v_with_logo];"
            f"[v_with_logo]ass='{safe_ass_path}':fontsdir='{safe_fonts_dir}'[v_out]"
        )
        return filters

    @classmethod
    def get_audio_film_filter(cls) -> str:
        """Tắt hoàn toàn 100% âm thanh phim gốc."""
        return "volume=0.0"

    @classmethod
    def get_metadata_args(cls, title: str) -> List[str]:
        """Tẩy sạch metadata cũ và gắn metadata mới của Cool Mèo Phim."""
        return [
            "-map_metadata", "-1",
            "-metadata", f"title=Review Phim - {title}",
            "-metadata", f"artist={Settings.CHANNEL_NAME}",
            "-metadata", f"author={Settings.CHANNEL_HANDLE}",
            "-metadata", "comment=Cool Meo Phim Original Commentary (Fair Use)",
            "-metadata", "copyright=Cool Meo Phim"
        ]
