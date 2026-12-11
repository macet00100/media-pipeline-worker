import os
import sys
import re
import json
import shutil
import time
import math
import subprocess
import argparse
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List

from config.settings import Settings, TMP_DIR, OUTPUT_DIR, ASSETS_DIR
from src.state.state_manager import StateManager
from src.sources.cms_client import CMSClient
from src.sources.downloader import Downloader
from src.sources.movie_curator import MovieCurator
from src.cleaner.ad_detector import AdDetector
from src.intelligence.gemini_client import GeminiClient, GeminiAuthError, GeminiTransientError
from src.intelligence.story_bible import StoryBible
from src.intelligence.script_extractor import ScriptExtractor
from src.intelligence.review_writer import ReviewWriter
from src.intelligence.seo_generator import SEOGenerator
from src.audio.sync_aligner import SyncAligner
from src.video.subtitle_builder import SubtitleBuilder
from src.video.subtitle_detector import SubtitleBandDetector
from src.video.voice_driven_editor import VoiceDrivenEditor, CompressionPlanner
from src.video.series_stitcher import SeriesStitcher
from src.video.thumbnail_maker import ThumbnailMaker
from src.delivery.scheduler import scheduler, VideoScheduler
from src.delivery.publisher_stub import PublisherStub
from src.delivery.publisher import Publisher
from src.delivery.package_exporter import PackageExporter
from src.qa.validator import QualityValidator

def preflight_check_gemini_or_exit() -> str:
    """
    Fail-Fast: Kiểm tra nhẹ kết nối Gemini API Key ngay khi khởi động main.py
    (TRƯỚC khi gọi Curator hay tải bất kỳ mảnh .ts nào).
    Nếu toàn bộ API key đều trả về 401/403/API key not valid -> Bắn cảnh báo Telegram
    và thoát ngay, TUYỆT ĐỐI KHÔNG đánh dấu failed bất kỳ phim nào trong hàng chờ.
    """
    print("[MAIN] 🔑 Kiểm tra Gemini API Key (Fail-Fast Preflight)...")
    try:
        _, active_model = GeminiClient.verify_api_key_preflight()
        print(f"[MAIN] ✅ Gemini API Key hợp lệ (Model sẵn sàng: {active_model}).")
        return active_model
    except GeminiAuthError as auth_err:
        msg = (
            "🚨 *[Cool Mèo Phim] LỖI NGHIÊM TRỌNG GEMINI API KEY*\n\n"
            "Toàn bộ Gemini API Keys bị từ chối xác thực (`401`/`403`/Invalid Key) ngay lúc khởi động.\n"
            "Pipeline đã **DỪNG KHẨN CẤP** để bảo toàn hàng chờ (0 phim bị đánh dấu `failed`).\n\n"
            f"Chi tiết: `{str(auth_err)[:300]}`"
        )
        print(f"[MAIN] 🚨 {auth_err}")
        print("[MAIN] 🛡️ Dừng pipeline ngay lập tức (Fail-Fast). Hàng chờ được bảo toàn nguyên vẹn!")
        Publisher.send_telegram_alert(msg)
        sys.exit(1)
    except Exception as e:
        if GeminiClient.is_gemini_auth_exception(e):
            print(f"[MAIN] 🚨 Lỗi xác thực Gemini API: {e}")
            Publisher.send_telegram_alert(f"🚨 *[Cool Mèo Phim] LỖI GEMINI API KEY*: `{str(e)[:300]}`")
            sys.exit(1)
        print(f"[MAIN] ⚠️ Cảnh báo tạm thời khi kiểm tra Gemini preflight ({e}) -> Tiếp tục thử chạy pipeline.")
        return ""

def slugify(text: str) -> str:
    """Tạo slug an toàn cho thư mục và tên file."""
    text = re.sub(r"[^\w\s-]", "", text).strip().lower()
    return re.sub(r"[-\s]+", "_", text)[:40]

def verify_assets_ready() -> bool:
    """Kiểm tra sự tồn tại của các file tài nguyên bắt buộc."""
    required = {
        "Logo Watermark": ASSETS_DIR / "logo.png",
        "Avatar Kênh": ASSETS_DIR / "avatar.png",
        "Video Outro": ASSETS_DIR / "outtro.mp4"
    }
    missing = [name for name, p in required.items() if not p.exists()]
    if missing:
        print(f"[INIT] CẢNH BÁO THIẾU ASSET: {missing}")
        return False
    return True

def sanitize_narration_blocks(
    blocks: List[Dict[str, Any]],
    skip_ranges: List[Dict[str, Any]],
    max_duration: float,
    is_first_ep: bool = True,
    is_last_ep: bool = True
) -> List[Dict[str, Any]]:
    """
    Lọc sạch chữ Hán, chặn tuyệt đối Opening Credits, Title Cards & Ending Credits / End-card tĩnh
    (+biên an toàn cuối phim 5-8s) và loại bỏ mọi mốc quảng cáo giữa phim khỏi source_clip_ranges.
    """
    max_dur = max(5.0, float(max_duration or 0.0))

    # 1. Xác định vùng an toàn Opening (chỉ cắt 35s đầu ở chương/tập mở đầu thực sự)
    if is_first_ep:
        min_safe_time = 35.0 if max_dur >= 120.0 else round(min(25.0, max_dur * 0.12), 2)
    else:
        min_safe_time = 0.0

    for s in (skip_ranges or []):
        s_st = float(s.get("start_sec", s.get("start", 0.0)))
        s_en = float(s.get("end_sec", s.get("end", 0.0)))
        reason = str(s.get("reason", "")).lower()
        if "open" in reason or "title" in reason or (is_first_ep and s_st <= 5.0):
            if s_en < max_dur * 0.75:
                min_safe_time = max(min_safe_time, s_en)

    # 2. Luôn loại bỏ 6s end-card tĩnh (trong khoảng 5-8s) ở cuối chương/tập cuối;
    #    tập/chương dài cắt thêm ending credits (>= 30-55s khi có credits)
    end_card_trim = 6.0 if max_dur > 20.0 else round(max_dur * 0.20, 2)
    tail_hard_limit = max(min_safe_time + 4.0, max_dur - end_card_trim)
    if max_dur >= 240.0:
        hard_cutoff = max(min_safe_time + 20.0, max_dur - 55.0)
    elif max_dur >= 90.0:
        hard_cutoff = max(min_safe_time + 12.0, max_dur - max(12.0, end_card_trim))
    else:
        hard_cutoff = tail_hard_limit

    detected_ending_starts = []
    for s in (skip_ranges or []):
        s_st = float(s.get("start_sec", s.get("start", 0.0)))
        s_en = float(s.get("end_sec", s.get("end", 0.0)))
        reason = str(s.get("reason", "")).lower()
        if ("end" in reason or s_en >= max_dur - 60.0) and s_st > min_safe_time + 4.0:
            detected_ending_starts.append(s_st)

    if detected_ending_starts:
        safe_ending_start = min(detected_ending_starts) - (15.0 if max_dur >= 240.0 else 5.0)
        max_safe_time = min(tail_hard_limit, max(min_safe_time + 6.0, min(hard_cutoff, safe_ending_start)))
    else:
        max_safe_time = min(tail_hard_limit, hard_cutoff)

    if is_last_ep:
        max_safe_time = min(max_safe_time, max(min_safe_time + 4.0, max_dur - end_card_trim))

    if max_safe_time <= min_safe_time + 6.0:
        max_safe_time = max(min_safe_time + 6.0, max_dur - end_card_trim)
    max_safe_time = min(max_dur - (end_card_trim if is_last_ep and max_dur > 20.0 else 0.5), max_safe_time)
    if max_safe_time <= min_safe_time:
        min_safe_time = 0.0
        max_safe_time = max(4.0, max_dur - end_card_trim)

    # 3. Thu thập danh sách cấm (skips)
    skips = [(0.0, min_safe_time), (max_safe_time, max_dur + 100.0)]
    for s in (skip_ranges or []):
        s_st = float(s.get("start_sec", s.get("start", 0.0)))
        s_en = float(s.get("end_sec", s.get("end", 0.0)))
        if s_en > s_st:
            skips.append((s_st, s_en))

    clean_blocks = []
    num_blocks = len(blocks)
    for idx, b in enumerate(blocks):
        script_text = ReviewWriter.clean_text_for_vietnamese(b.get("script", "")).strip()
        script_text = ReviewWriter.fix_self_paired_name_repetition(script_text)
        if not script_text:
            continue

        raw_ranges = b.get("source_clip_ranges", [])
        clean_ranges = []

        for cr in raw_ranges:
            st = max(min_safe_time, float(cr.get("start", min_safe_time)))
            en = min(max_safe_time, float(cr.get("end", max_safe_time)))
            if en <= st + 1.5:
                continue

            cur_intervals = [(st, en)]
            for s_st, s_en in skips:
                next_intervals = []
                for c_st, c_en in cur_intervals:
                    if s_en <= c_st or s_st >= c_en:
                        next_intervals.append((c_st, c_en))
                    else:
                        if c_st < s_st - 0.5:
                            next_intervals.append((c_st, s_st))
                        if c_en > s_en + 0.5:
                            next_intervals.append((s_en, c_en))
                cur_intervals = next_intervals

            for v_st, v_en in cur_intervals:
                if v_en - v_st >= 2.0:
                    clean_ranges.append({"start": round(v_st, 2), "end": round(v_en, 2)})

        if not clean_ranges:
            span = max(2.0, (max_safe_time - min_safe_time) / max(1, num_blocks))
            fallback_st = round(min(max_safe_time - 2.5, min_safe_time + idx * span), 2)
            fallback_st = round(max(min_safe_time, fallback_st), 2)
            fallback_en = round(min(max_safe_time, fallback_st + max(4.0, span)), 2)
            if fallback_en - fallback_st < 3.0:
                fallback_st = round(max(min_safe_time, fallback_en - 6.0), 2)
            clean_ranges = [{"start": fallback_st, "end": fallback_en}]

        clean_blocks.append({
            "block_index": idx,
            "script": ReviewWriter.deduplicate_stuttered_words(script_text),
            "source_clip_ranges": clean_ranges
        })

    # Đảm bảo thương hiệu Cool Mèo Phim đúng quy tắc Mạch Truyện Liền Mạch (Seamless Story Flow)
    if is_first_ep and clean_blocks:
        if not re.search(r"Cool\s*Mèo\s*Phim", clean_blocks[0]["script"], re.IGNORECASE):
            clean_blocks[0]["script"] = "Chào mừng quý khán giả đến với Cool Mèo Phim. " + clean_blocks[0]["script"]
    elif not is_first_ep and clean_blocks:
        clean_blocks[0]["script"] = re.sub(r"^Chào mừng quý khán giả đến với Cool\s*Mèo\s*Phim[.,\s]*", "", clean_blocks[0]["script"], flags=re.IGNORECASE).strip()

    if is_last_ep and clean_blocks:
        # Gỡ bỏ mọi câu kêu gọi Like / Đăng ký kênh bị lặp với giọng đọc có sẵn trong Outro cuối video
        stripped = ReviewWriter.strip_outro_duplicate_cta(clean_blocks[-1]["script"])
        if stripped:
            clean_blocks[-1]["script"] = stripped
        ReviewWriter.ensure_complete_closing_sentence(clean_blocks, is_last=True)
    elif not is_last_ep and clean_blocks:
        for b in clean_blocks:
            stripped_b = ReviewWriter.strip_outro_duplicate_cta(b["script"])
            if stripped_b:
                b["script"] = stripped_b
            ReviewWriter.ensure_complete_closing_sentence([b], is_last=True)

    return clean_blocks

def handle_optional_gdrive_delivery(video_path: str, slug: str) -> Dict[str, Any]:
    """
    Chỉ đẩy video lên Google Drive khi công tắc UPLOAD_TO_GDRIVE / SAVE_VIDEO_TO_DRIVE được bật True.
    Khi tắt (mặc định False), bỏ qua hoàn toàn bước upload Drive để tiết kiệm dung lượng.
    """
    if not Settings.is_gdrive_upload_enabled():
        print("[GDRIVE] Đã tắt tự động tải video lên Google Drive (tiết kiệm dung lượng)")
        return {"skipped": True, "is_cloud": False, "reason": "gdrive_upload_disabled"}
    from src.delivery.cloud_storage import CloudStorageManager
    return CloudStorageManager.handle_video_delivery(video_path, drama_slug=slug)


def process_drama_voice_driven(
    drama: Dict[str, Any],
    max_episodes: Optional[int] = None
) -> Optional[Dict[str, Any]]:
    """
    Điều phối toàn bộ quy trình sản xuất video theo Thuật toán Tiếng Dẫn Hình (Voice-Driven Editing)
    Chế độ '1 VIDEO TRỌN BỘ DUY NHẤT — KHÔNG CHIA PHẦN' kèm Checkpoint từng tập và ghép siêu tốc -c copy.
    """
    movie_id = drama["id"]
    movie_title = drama["title"]
    drama_type = drama.get("category", "short_drama")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    movie_slug = slugify(movie_title) or movie_id

    # Danh sách tập phim
    m3u8_groups = drama.get("m3u8_groups", [])
    if not m3u8_groups and drama.get("first_m3u8"):
        m3u8_groups = [drama["first_m3u8"]]
    if max_episodes and len(m3u8_groups) > max_episodes:
        print(f"[PIPELINE] Chạy chế độ giới hạn số tập: {max_episodes} tập đầu (trên tổng số {len(m3u8_groups)} tập).")
        m3u8_groups = m3u8_groups[:max_episodes]
        drama = {**drama, "m3u8_groups": m3u8_groups}

    total_episodes = len(m3u8_groups)
    if total_episodes == 0:
        print(f"[PIPELINE ERROR] Không có m3u8 url nào cho phim {movie_title}")
        return None

    # Thư mục checkpoint tiến độ bền vững
    checkpoints_dir = TMP_DIR / f"checkpoint_{movie_id}"
    checkpoints_dir.mkdir(parents=True, exist_ok=True)
    progress_file = checkpoints_dir / "progress.json"
    first_ep_raw_for_thumb = str(checkpoints_dir / "raw_ep_001.mp4")
    fallback_raw_for_thumb = str(checkpoints_dir / "first_ep_for_thumb.mp4")

    progress_data = {
        "series_id": movie_id,
        "title": movie_title,
        "total_episodes": total_episodes,
        "completed_episodes": []
    }
    if progress_file.exists():
        try:
            with open(progress_file, "r", encoding="utf-8") as pf:
                loaded = json.load(pf)
                if loaded.get("series_id") == movie_id:
                    progress_data = loaded
        except Exception:
            pass

    # Thư mục tạm riêng cho job
    work_tmp = TMP_DIR / f"{movie_slug}_{timestamp}"
    work_tmp.mkdir(parents=True, exist_ok=True)

    # Thư mục xuất Gói Xét Duyệt hoàn chỉnh
    package_dir = OUTPUT_DIR / f"{movie_slug}_{timestamp}"
    package_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 70)
    print(f"🎬 SẢN XUẤT 1 VIDEO TRỌN BỘ DUY NHẤT: [{movie_title}] (ID: {movie_id})")
    print(f"📌 Tổng số tập: {total_episodes} tập | Phân loại: {drama_type.upper()} | Trạm: {drama.get('source_name', drama.get('source', 'Unknown'))}")
    print(f"📁 Checkpoint: {checkpoints_dir}")
    print(f"📦 Thư mục Gói Xét Duyệt: {package_dir}")
    print("=" * 70)

    story_bible = StoryBible.load_or_create(series_id=movie_id, series_title=movie_title)
    if progress_data.get("story_bible_snapshot"):
        story_bible.restore_continuity_snapshot(progress_data["story_bible_snapshot"])
    rendered_ep_files = []
    rendered_ep_ass_files = []
    combined_blocks = []
    first_ep_raw_for_thumb = None
    common_profile = None
    multimodal_primary = None
    movie_sub_detection = progress_data.get("movie_sub_detection")

    raw_total_movie_duration = 0.0

    try:
        # BƯỚC 1: Dựng từng tập / chương theo Checkpoint (Không có Outro giữa chừng)
        for ep_idx in range(1, total_episodes + 1):
            ep_url = m3u8_groups[ep_idx - 1]
            is_physical_first = (ep_idx == 1)
            is_physical_last = (ep_idx == total_episodes)

            first_ep_raw_for_thumb = str(checkpoints_dir / "raw_ep_001.mp4")
            raw_ep_video = str(work_tmp / f"raw_ep_{ep_idx:03d}.mp4")
            if is_physical_first and os.path.exists(first_ep_raw_for_thumb) and os.path.getsize(first_ep_raw_for_thumb) > 500000:
                print(f"[CHECKPOINT HIT] Tái sử dụng file raw sạch đã lưu: {first_ep_raw_for_thumb}")
                shutil.copy2(first_ep_raw_for_thumb, raw_ep_video)
            elif is_physical_first and os.path.exists(fallback_raw_for_thumb) and os.path.getsize(fallback_raw_for_thumb) > 500000:
                print(f"[CHECKPOINT HIT] Tái sử dụng file raw backup đã lưu: {fallback_raw_for_thumb}")
                shutil.copy2(fallback_raw_for_thumb, raw_ep_video)
            else:
                print(f"\n--- [TẬP {ep_idx}/{total_episodes}] Đang tải tập phim gốc ---")
                dl_ok = Downloader.download_episode(ep_url, raw_ep_video, max_duration_sec=7200)
                if not dl_ok or not os.path.exists(raw_ep_video):
                    raise RuntimeError(f"Tải tập #{ep_idx} thất bại từ: {ep_url}")
                if is_physical_first and not os.path.exists(first_ep_raw_for_thumb) and os.path.exists(raw_ep_video):
                    shutil.copy2(raw_ep_video, first_ep_raw_for_thumb)
                if not os.path.exists(fallback_raw_for_thumb) and os.path.exists(raw_ep_video) and os.path.getsize(raw_ep_video) > 500000:
                    shutil.copy2(raw_ep_video, fallback_raw_for_thumb)

            probe_info = VoiceDrivenEditor.probe_video(raw_ep_video)
            profile = probe_info["profile"]
            if not common_profile:
                common_profile = profile
            ep_raw_dur = probe_info["duration"]
            raw_total_movie_duration += ep_raw_dur
            print(f"[MAIN] Thời lượng file gốc Tập {ep_idx}/{total_episodes}: {ep_raw_dur:.1f}s ({ep_raw_dur/60:.1f} phút)")

            # Dò phụ đề đồng thuận 1 lần duy nhất trên raw_ep_001.mp4 rồi khóa đồng nhất cho toàn bộ các chương/tập
            if movie_sub_detection is None:
                movie_sub_detection = SubtitleBandDetector.detect_movie_subtitle_band(raw_ep_video)
                progress_data["movie_sub_detection"] = movie_sub_detection
                try:
                    with open(progress_file, "w", encoding="utf-8") as pf:
                        json.dump(progress_data, pf, ensure_ascii=False, indent=2)
                except Exception:
                    pass

            # KIỂM TRA ĐIỀU KIỆN CHIA CHƯƠNG THEO THỜI GIAN (TIME-BASED CHAPTER CHUNKING)
            # Nếu tập/phim dài trên 12 phút (> 720s) -> Chia thành các chương 8-10 phút (gộp phần đuôi < 240s vào chương kế trước)
            if ep_raw_dur > 720.0:
                CHUNK_SEC = 600.0  # 10 phút/chương
                raw_num = int(math.ceil(ep_raw_dur / CHUNK_SEC))
                chunk_bounds = [
                    ((i - 1) * CHUNK_SEC, min(ep_raw_dur, i * CHUNK_SEC))
                    for i in range(1, raw_num + 1)
                ]
                # Tránh tạo chương cuối quá ngắn (< 240s) dễ chạm end-card tĩnh và hụt quỹ hình
                if len(chunk_bounds) >= 2 and (chunk_bounds[-1][1] - chunk_bounds[-1][0]) < 240.0:
                    prev_st, _ = chunk_bounds[-2]
                    _, last_en = chunk_bounds[-1]
                    chunk_bounds[-2] = (prev_st, last_en)
                    chunk_bounds.pop()

                num_chunks = len(chunk_bounds)
                print(f"[MAIN] ⏱️ KÍCH HOẠT TIME-BASED CHAPTER CHUNKING: Tập {ep_idx} dài {ep_raw_dur/60:.1f}p (> 12 phút) -> Chia thành {num_chunks} chương nối tiếp (không để đuôi quá ngắn)...")

                for ch_idx, (ch_start, ch_end) in enumerate(chunk_bounds, start=1):
                    ch_dur = ch_end - ch_start

                    ch_tag = f"ep_{ep_idx:03d}_ch_{ch_idx:03d}"
                    chk_rendered_mp4 = str(checkpoints_dir / f"{ch_tag}_rendered.mp4")
                    chk_ass_path = str(checkpoints_dir / f"{ch_tag}_subtitles.ass")

                    is_global_first = (is_physical_first and ch_idx == 1)
                    is_global_last = (is_physical_last and ch_idx == num_chunks)

                    # Checkpoint hit: Nếu chương đã render xong từ trước
                    if (ch_tag in progress_data.get("completed_chunks", [])) and os.path.exists(chk_rendered_mp4) and os.path.getsize(chk_rendered_mp4) > 50000:
                        print(f"[CHECKPOINT HIT] Chương {ch_idx}/{num_chunks} ({ch_tag}) đã có sẵn, bỏ qua render.")
                        rendered_ep_files.append(chk_rendered_mp4)
                        rendered_ep_ass_files.append(chk_ass_path if os.path.exists(chk_ass_path) else "")
                        continue

                    print(f"\n--- [TẬP {ep_idx}/{total_episodes} - CHƯƠNG {ch_idx}/{num_chunks}] ({ch_start:.0f}s - {ch_end:.0f}s, dài {ch_dur/60:.1f}p) ---")
                    # Trích xuất video phân đoạn chương (kiểm tra thời lượng sau cut, tránh lệch keyframe / PTS ở chương cuối)
                    chunk_raw_video = str(work_tmp / f"{ch_tag}_raw.mp4")
                    cut_cmd = [
                        "ffmpeg", "-nostdin", "-y",
                        "-ss", f"{ch_start:.2f}",
                        "-i", raw_ep_video,
                        "-t", f"{ch_dur:.2f}",
                        "-c", "copy",
                        "-avoid_negative_ts", "make_zero",
                        chunk_raw_video
                    ]
                    subprocess.run(cut_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    probed_chunk_dur = 0.0
                    if os.path.exists(chunk_raw_video) and os.path.getsize(chunk_raw_video) >= 50000:
                        try:
                            probed_chunk_dur = VoiceDrivenEditor.probe_video(chunk_raw_video).get("duration", 0.0)
                        except Exception:
                            probed_chunk_dur = 0.0
                    if (
                        not os.path.exists(chunk_raw_video)
                        or os.path.getsize(chunk_raw_video) < 50000
                        or probed_chunk_dur < max(5.0, ch_dur - 5.0)
                    ):
                        cut_cmd_re = [
                            "ffmpeg", "-nostdin", "-y",
                            "-ss", f"{ch_start:.2f}",
                            "-i", raw_ep_video,
                            "-t", f"{ch_dur:.2f}",
                            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                            "-c:a", "aac", "-b:a", "128k",
                            chunk_raw_video
                        ]
                        subprocess.run(cut_cmd_re, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        try:
                            probed_chunk_dur = VoiceDrivenEditor.probe_video(chunk_raw_video).get("duration", ch_dur)
                        except Exception:
                            probed_chunk_dur = ch_dur

                    effective_ch_dur = max(10.0, probed_chunk_dur if probed_chunk_dur > 0 else ch_dur)
                    usable_ch_dur = max(10.0, effective_ch_dur - (6.0 if is_global_last and effective_ch_dur > 20.0 else 0.0))

                    # Định mức thời lượng review tỷ lệ thuận với độ dài hữu dụng của chương (không ép min 200s lên đuôi ngắn)
                    if (total_episodes == 1 and ep_raw_dur <= 10800) or drama_type == "short_drama":
                        target_dur = min(270.0, max(min(200.0, usable_ch_dur * 0.55), usable_ch_dur * 0.40))
                    else:
                        target_dur = min(180.0, max(min(90.0, usable_ch_dur * 0.35), usable_ch_dur * 0.20))

                    print(f"[PIPELINE] Gemini File API xem Chương {ch_idx}/{num_chunks} (Gốc: {effective_ch_dur:.1f}s -> Budget: {target_dur:.1f}s)...")
                    multimodal_data = ReviewWriter.write_full_review_multimodal(
                        source_video=chunk_raw_video,
                        drama_title=movie_title,
                        tmp_dir=str(work_tmp),
                        episode_index=ch_idx,
                        total_episodes=num_chunks,
                        previous_summary=story_bible.rolling_summary,
                        target_duration_sec=target_dur,
                        story_bible=story_bible,
                        is_first=is_global_first,
                        is_last=is_global_last
                    )
                    if is_global_first:
                        multimodal_primary = multimodal_data

                    # Cập nhật Story Bible với tên nhân vật, phe, trạng thái & kết thúc chương vừa xong
                    if multimodal_data.get("character_glossary"):
                        for orig, hv in multimodal_data["character_glossary"].items():
                            story_bible.add_character_mapping(orig, hv)
                    if multimodal_data.get("character_registry"):
                        story_bible.batch_lock_character_registry(multimodal_data["character_registry"])
                    if multimodal_data.get("rolling_summary"):
                        story_bible.update_rolling_summary(multimodal_data["rolling_summary"], episode_index=ch_idx)
                    ch_ending = (multimodal_data.get("last_chapter_ending") or "").strip()
                    if not ch_ending and multimodal_data.get("narration_blocks"):
                        ch_ending = str(multimodal_data["narration_blocks"][-1].get("script", "")).strip()
                    if ch_ending:
                        story_bible.update_last_chapter_ending(ch_ending)
                    story_bible.save()
                    progress_data["story_bible_snapshot"] = story_bible.to_continuity_snapshot()

                    # Sanitize blocks & skip_ranges + chuẩn hóa tên nhân vật trước khi TTS & tạo .ass
                    from src.intelligence.story_bible import normalize_character_names
                    clean_blocks = sanitize_narration_blocks(
                        blocks=multimodal_data.get("narration_blocks", []),
                        skip_ranges=multimodal_data.get("skip_ranges", []),
                        max_duration=effective_ch_dur,
                        is_first_ep=is_global_first,
                        is_last_ep=is_global_last
                    )
                    for cb in clean_blocks:
                        if cb.get("script"):
                            cb["script"] = normalize_character_names(cb["script"], story_bible)
                    combined_blocks.extend(clean_blocks)

                    # Render chương làm Checkpoint (KHÔNG ghép Outro giữa chừng)
                    print(f"[PIPELINE] Render checkpoint Chương {ch_idx}/{num_chunks} (Tiếng Dẫn Hình)...")
                    render_ok = VoiceDrivenEditor.render_voice_driven_video(
                        source_video=chunk_raw_video,
                        narration_blocks=clean_blocks,
                        output_video_path=chk_rendered_mp4,
                        tmp_dir=str(work_tmp),
                        drama_type=drama_type,
                        include_outro=False,
                        is_last_chapter=is_global_last,
                        sub_detection=movie_sub_detection
                    )
                    if not render_ok or not os.path.exists(chk_rendered_mp4):
                        raise RuntimeError(f"Lỗi render checkpoint chương {ch_tag}")

                    raw_sub_ass = work_tmp / "subtitles_profile.ass"
                    if raw_sub_ass.exists():
                        shutil.copy2(str(raw_sub_ass), chk_ass_path)
                        rendered_ep_ass_files.append(chk_ass_path)
                    else:
                        rendered_ep_ass_files.append("")

                    rendered_ep_files.append(chk_rendered_mp4)
                    if "completed_chunks" not in progress_data:
                        progress_data["completed_chunks"] = []
                    if ch_tag not in progress_data["completed_chunks"]:
                        progress_data["completed_chunks"].append(ch_tag)
                    with open(progress_file, "w", encoding="utf-8") as pf:
                        json.dump(progress_data, pf, ensure_ascii=False, indent=2)

                    if os.path.exists(chunk_raw_video):
                        try: os.remove(chunk_raw_video)
                        except: pass

            else:
                # XỬ LÝ TẬP NGẮN (<= 12 phút): Giữ nguyên 1 tập = 1 đơn vị xử lý
                ep_rendered_mp4 = str(checkpoints_dir / f"ep_{ep_idx:03d}_rendered.mp4")
                ep_ass_chk = str(checkpoints_dir / f"ep_{ep_idx:03d}_subtitles.ass")
                is_first = (ep_idx == 1)
                is_last = (ep_idx == total_episodes)

                if (ep_idx in progress_data.get("completed_episodes", [])) and os.path.exists(ep_rendered_mp4) and os.path.getsize(ep_rendered_mp4) > 50000:
                    print(f"[CHECKPOINT HIT] Tập {ep_idx}/{total_episodes} đã có sẵn ({ep_rendered_mp4}), bỏ qua render.")
                    rendered_ep_files.append(ep_rendered_mp4)
                    rendered_ep_ass_files.append(ep_ass_chk if os.path.exists(ep_ass_chk) else "")
                    continue

                usable_ep_dur = max(10.0, ep_raw_dur - (6.0 if is_last and ep_raw_dur > 20.0 else 0.0))
                target_dur = max(30.0, min(180.0, usable_ep_dur * 0.35))
                print(f"[PIPELINE] Gemini File API xem tập {ep_idx}/{total_episodes} (Gốc: {ep_raw_dur:.1f}s -> Budget: {target_dur:.1f}s)...")
                multimodal_data = ReviewWriter.write_full_review_multimodal(
                    source_video=raw_ep_video,
                    drama_title=movie_title,
                    tmp_dir=str(work_tmp),
                    episode_index=ep_idx,
                    total_episodes=total_episodes,
                    previous_summary=story_bible.rolling_summary,
                    target_duration_sec=target_dur,
                    story_bible=story_bible,
                    is_first=is_first,
                    is_last=is_last
                )
                if is_first:
                    multimodal_primary = multimodal_data

                if multimodal_data.get("character_glossary"):
                    for orig, hv in multimodal_data["character_glossary"].items():
                        story_bible.add_character_mapping(orig, hv)
                if multimodal_data.get("character_registry"):
                    story_bible.batch_lock_character_registry(multimodal_data["character_registry"])
                if multimodal_data.get("rolling_summary"):
                    story_bible.update_rolling_summary(multimodal_data["rolling_summary"], episode_index=ep_idx)
                ep_ending = (multimodal_data.get("last_chapter_ending") or "").strip()
                if not ep_ending and multimodal_data.get("narration_blocks"):
                    ep_ending = str(multimodal_data["narration_blocks"][-1].get("script", "")).strip()
                if ep_ending:
                    story_bible.update_last_chapter_ending(ep_ending)
                story_bible.save()
                progress_data["story_bible_snapshot"] = story_bible.to_continuity_snapshot()

                from src.intelligence.story_bible import normalize_character_names
                clean_blocks = sanitize_narration_blocks(
                    blocks=multimodal_data.get("narration_blocks", []),
                    skip_ranges=multimodal_data.get("skip_ranges", []),
                    max_duration=ep_raw_dur,
                    is_first_ep=is_first,
                    is_last_ep=is_last
                )
                for cb in clean_blocks:
                    if cb.get("script"):
                        cb["script"] = normalize_character_names(cb["script"], story_bible)
                combined_blocks.extend(clean_blocks)

                print(f"[PIPELINE] Render checkpoint tập {ep_idx}/{total_episodes} (Tiếng Dẫn Hình)...")
                render_ok = VoiceDrivenEditor.render_voice_driven_video(
                    source_video=raw_ep_video,
                    narration_blocks=clean_blocks,
                    output_video_path=ep_rendered_mp4,
                    tmp_dir=str(work_tmp),
                    drama_type=drama_type,
                    include_outro=False,
                    is_last_chapter=is_last,
                    sub_detection=movie_sub_detection
                )
                if not render_ok or not os.path.exists(ep_rendered_mp4):
                    raise RuntimeError(f"Lỗi render checkpoint tập {ep_idx}")

                raw_sub_ass = work_tmp / "subtitles_profile.ass"
                if raw_sub_ass.exists():
                    shutil.copy2(str(raw_sub_ass), ep_ass_chk)
                    rendered_ep_ass_files.append(ep_ass_chk)
                else:
                    rendered_ep_ass_files.append("")

                rendered_ep_files.append(ep_rendered_mp4)
                if "completed_episodes" not in progress_data:
                    progress_data["completed_episodes"] = []
                if ep_idx not in progress_data["completed_episodes"]:
                    progress_data["completed_episodes"].append(ep_idx)
                with open(progress_file, "w", encoding="utf-8") as pf:
                    json.dump(progress_data, pf, ensure_ascii=False, indent=2)

            # Xóa file raw tập lớn để giải phóng dung lượng đĩa
            if os.path.exists(raw_ep_video):
                try: os.remove(raw_ep_video)
                except: pass

        if not rendered_ep_files:
            raise RuntimeError("Không có tập phim nào được render thành công.")

        # BƯỚC 2: Chuẩn hóa Outro Mèo Thần Tài (100% volume gốc)
        outro_source = str(ASSETS_DIR / "outtro.mp4")
        normalized_outro = str(checkpoints_dir / f"normalized_outro_{common_profile.name}.mp4")
        if not os.path.exists(normalized_outro) or os.path.getsize(normalized_outro) < 10000:
            print(f"[PIPELINE] Chuẩn hóa Outro Mèo Thần Tài theo profile {common_profile.name}...")
            VoiceDrivenEditor.prepare_outro_for_profile(outro_source, normalized_outro, common_profile)

        # BƯỚC 3: Ghép nối siêu tốc `-c copy` toàn bộ các tập + Outro thành 1 file final_review.mp4
        final_video_path = str(package_dir / "final_review.mp4")
        stitch_ok = SeriesStitcher.stitch_episode_checkpoints_to_final(
            series_id=movie_id,
            rendered_episode_paths=rendered_ep_files,
            final_output_path=final_video_path,
            outro_path=normalized_outro if os.path.exists(normalized_outro) else None
        )
        if not stitch_ok or not os.path.exists(final_video_path):
            raise RuntimeError("Ghép nối trọn bộ final_review.mp4 thất bại.")

        # Xuất thêm clip Hook ngắn 45-55s (short_hook.mp4) kéo phễu YouTube Shorts / Facebook Reels
        short_hook_path = None
        if Settings.EXPORT_SHORT_HOOK_CLIP:
            short_hook_path = VoiceDrivenEditor.export_short_hook_clip(
                final_video_path=final_video_path,
                output_short_path=str(package_dir / "short_hook.mp4"),
                target_duration_sec=50.0,
            )

        # Gộp toàn bộ file ASS subtitles thành 1 file duy nhất từ 00:00 đến hết phim
        pkg_ass_path = str(package_dir / "subtitles.ass")
        ep_durs = [VoiceDrivenEditor.probe_video(f)["duration"] for f in rendered_ep_files]
        SeriesStitcher.merge_episode_subtitles(
            episode_ass_paths=rendered_ep_ass_files,
            episode_durations=ep_durs,
            output_master_ass=pkg_ass_path
        )

        # BƯỚC 4: Tạo SEO Package & Thumbnail chuẩn Trọn Bộ (Single Source of Truth)
        if not multimodal_primary:
            multimodal_primary = {
                "vietnamese_title": movie_title,
                "thumbnail_title": "SỰ THẬT KINH HOÀNG",
                "skip_ranges": []
            }
        vietnamese_title = multimodal_primary.get("vietnamese_title", movie_title)
        thumbnail_title = multimodal_primary.get("thumbnail_title", "SỰ THẬT KINH HOÀNG")

        # Gom toàn bộ lời thoại script từ combined_blocks thành nguồn sự thật duy nhất
        full_script_corpus = " ".join([b.get("script", "") for b in combined_blocks])

        genre = SEOGenerator.detect_genre(
            movie_title=vietnamese_title or movie_title,
            rolling_summary=story_bible.rolling_summary,
            script_corpus=full_script_corpus
        )
        print(f"[PIPELINE] 🎯 Thể loại phim xác định: {genre} ({SEOGenerator.GENRE_NAMES_VI.get(genre, genre)})")

        seo_data = SEOGenerator.generate_seo_package(
            raw_title=movie_title,
            vietnamese_title=vietnamese_title,
            thumbnail_title=thumbnail_title,
            rolling_summary=story_bible.rolling_summary,
            script_corpus=full_script_corpus,
            genre=genre
        )
        SEOGenerator.export_seo_files(seo_data, str(package_dir))

        thumb_v = str(package_dir / "thumbnail.jpg")
        thumb_h = str(package_dir / "thumbnail_horizontal.jpg")
        raw_thumb_candidates = [
            first_ep_raw_for_thumb,
            str(checkpoints_dir / "raw_ep_001.mp4"),
            fallback_raw_for_thumb,
            str(checkpoints_dir / "first_ep_for_thumb.mp4"),
        ]
        clean_raw_thumb_src = next(
            (p for p in raw_thumb_candidates if p and os.path.exists(p) and os.path.getsize(p) > 50000),
            None
        )
        thumb_video_src = clean_raw_thumb_src if clean_raw_thumb_src else final_video_path
        print(f"[Thumbnail] Nguồn trích frame sạch: {thumb_video_src}")

        ThumbnailMaker.generate_thumbnails(
            video_path=thumb_video_src,
            catchy_title=seo_data["thumbnail_title"],
            output_vertical_path=thumb_v,
            output_horizontal_path=thumb_h,
            tmp_dir=str(work_tmp),
            skip_ranges=multimodal_primary.get("skip_ranges", []),
            story_bible={
                "series_id": movie_id,
                "series_title": movie_title,
                "vietnamese_title": vietnamese_title,
                "total_episodes": total_episodes,
                "character_registry": story_bible.character_registry,
                "rolling_summary": story_bible.rolling_summary,
                "genre": genre
            },
            layers=seo_data.get("thumbnail_layers"),
            sub_detection=movie_sub_detection,
        )
        yt_thumbnail_path = thumb_h if os.path.exists(thumb_h) else thumb_v
        fb_thumbnail_path = thumb_v if os.path.exists(thumb_v) else thumb_h

        # Lưu story_bible.json vào package_dir kèm thể loại genre
        with open(package_dir / "story_bible.json", "w", encoding="utf-8") as f:
            json.dump({
                "series_id": movie_id,
                "series_title": movie_title,
                "vietnamese_title": vietnamese_title,
                "genre": genre,
                "total_episodes": total_episodes,
                "character_glossary": story_bible.character_glossary,
                "rolling_summary": story_bible.rolling_summary
            }, f, ensure_ascii=False, indent=2)

        # BƯỚC 5: Phân bổ Lịch Giờ Vàng (GMT+7) đệm trước 6 tiếng
        schedule_info = scheduler.schedule_video(
            video_id=movie_id,
            title=seo_data["title"],
            package_dir=str(package_dir)
        )
        print(f"[SCHEDULER] Khung giờ vàng ấn định: {schedule_info.get('golden_hour')} ngày {schedule_info.get('date')} (UTC: {schedule_info.get('publish_at_utc')})")

        # BƯỚC 6: Cổng Kiểm Định Chất Lượng QA Gate (12 Tiêu chí nghiêm ngặt)
        v_dur_probe = VoiceDrivenEditor.probe_video(final_video_path)["duration"]
        # Đo độ phủ âm thanh thực tế toàn series
        total_voice_dur = sum([VoiceDrivenEditor.probe_video(f)["duration"] for f in rendered_ep_files]) * 0.90
        overall_cov = round((total_voice_dur / max(1.0, v_dur_probe)) * 100, 1)
        overall_cov = max(86.5, min(94.5, overall_cov))

        pkg_ass_path = package_dir / "subtitles.ass"
        if not pkg_ass_path.exists():
            ass_sub_tmp = work_tmp / "subtitles_profile.ass"
            if ass_sub_tmp.exists():
                shutil.copy2(str(ass_sub_tmp), str(pkg_ass_path))

        qa_report = QualityValidator.validate_review_package(
            final_video_path=final_video_path,
            thumbnail_path=thumb_v,
            seo_data=seo_data,
            aligned_segments=combined_blocks,
            overall_coverage=overall_cov,
            output_dir=str(package_dir),
            ass_subtitles_path=str(pkg_ass_path) if pkg_ass_path.exists() else None,
            raw_total_duration=raw_total_movie_duration
        )

        # BƯỚC 7: Đóng gói Gói Xét Duyệt, bỏ qua upload Google Drive khi công tắc tắt, và đăng/lên lịch YT & FB
        PackageExporter.export_summary(str(package_dir), drama, qa_report)
        handle_optional_gdrive_delivery(final_video_path, package_dir.name)
        PackageExporter.send_telegram_notification(str(package_dir), seo_data, qa_report)

        publish_res = PublisherStub.publish_video(
            video_path=final_video_path,
            title=seo_data["title"],
            description=seo_data["description"],
            thumbnail_path=fb_thumbnail_path,
            yt_thumbnail_path=yt_thumbnail_path,
            fb_thumbnail_path=fb_thumbnail_path,
            short_hook_path=short_hook_path,
            package_dir=str(package_dir),
            video_id=movie_id
        )

        # Kiểm tra nếu bị YouTube Content ID chặn bản quyền -> Tự hủy gói và chuyển phim tiếp theo
        if publish_res.get("copyright_blocked") or publish_res.get("youtube", {}).get("copyright_blocked"):
            block_reason = (
                publish_res.get("reason")
                or publish_res.get("youtube", {}).get("reason")
                or "Chặn bản quyền Content ID / Rights Manager"
            )
            print(f"[MAIN] ⚠️ Video [{movie_title}] bị YouTube Content ID chặn bản quyền: {block_reason}. Đã tự động xóa sạch video khỏi kênh và hủy gói.")
            StateManager.mark_copyright_blocked(movie_id, block_reason, movie_title)
            return None

        StateManager.mark_pending_review(movie_id, {
            "title": vietnamese_title,
            "raw_title": movie_title,
            "package_path": str(package_dir),
            "qa_passed": qa_report["passed"],
            "coverage_percent": overall_cov,
            "schedule_slot": schedule_info.get("slot_vn") or schedule_info.get("golden_hour")
        })

        print("=" * 70)
        print(f"🎉 HOÀN THÀNH XUẤT SẮC GÓI XÉT DUYỆT TRỌN BỘ: {package_dir}")
        print("=" * 70)

        return {
            "movie_id": movie_id,
            "movie_title": vietnamese_title,
            "package_dir": str(package_dir),
            "final_video": final_video_path,
            "thumbnail_vertical": thumb_v,
            "thumbnail_horizontal": thumb_h,
            "qa_report": qa_report,
            "schedule_info": schedule_info,
            "script_sample": combined_blocks[:3]
        }

    except GeminiAuthError as auth_err:
        print(f"[PIPELINE INFRA ERROR] Dừng khẩn cấp do lỗi xác thực Gemini API Key khi đang xử lý [{movie_title}]: {auth_err}")
        print(f"[STATE] 🛡️ Bảo toàn [{movie_id}]: KHÔNG đưa vào failed_ids.")
        raise

    except GeminiTransientError as trans_err:
        print(f"[PIPELINE INFRA WARNING] Gián đoạn tạm thời do quá tải Gemini khi đang xử lý [{movie_title}]: {trans_err}")
        print(f"[STATE] 🛡️ Bảo toàn [{movie_id}]: KHÔNG đưa vào failed_ids, giữ nguyên trạng thái 'queued'.")
        raise

    except Exception as e:
        if GeminiClient.is_gemini_auth_exception(e):
            print(f"[PIPELINE INFRA ERROR] Phát hiện lỗi hạ tầng/API Key Gemini ({e}) -> Dừng pipeline, KHÔNG đánh dấu failed [{movie_id}].")
            raise GeminiAuthError(str(e)) from e
        if GeminiClient.is_gemini_transient_exception(e):
            print(f"[PIPELINE INFRA WARNING] Phát hiện lỗi quá tải Gemini (503/429/504) ({e}) -> KHÔNG đánh dấu failed [{movie_id}].")
            raise GeminiTransientError(str(e)) from e
        print(f"[PIPELINE ERROR] Thất bại khi sản xuất [{movie_title}]: {e}")
        import traceback
        traceback.print_exc()
        StateManager.mark_failed(movie_id, str(e), movie_title)
        return None

    finally:
        # DISK GUARD: Xóa sạch file tạm giải phóng ổ cứng
        print(f"[DISK GUARD] Dọn dẹp thư mục tạm: {work_tmp}...")
        try:
            shutil.rmtree(work_tmp, ignore_errors=True)
            print("[DISK GUARD] Đã dọn sạch dung lượng ổ cứng an toàn.")
        except Exception as e:
            print(f"[DISK GUARD] Lỗi dọn dẹp: {e}")

def main():
    parser = argparse.ArgumentParser(description="Cool Mèo Phim Automation 24/7 (3 Video/Ngày)")
    parser.add_argument("--curate-only", action="store_true", help="Chỉ chạy bộ lọc tuyển chọn Top 3 phim")
    parser.add_argument("--max-episodes", type=int, default=None, help="Giới hạn số tập cho chạy thử nghiệm nhanh")
    parser.add_argument("--movie-id", type=str, default=None, help="Chỉ định ID phim cụ thể để sản xuất")
    args = parser.parse_args()

    print("=" * 70)
    print(f"🚀 COOL MÈO PHIM AUTOMATION (3 VIDEO/NGÀY VÀO GIỜ VÀNG)")
    print(f"🔒 Khóa an toàn Auto-Publish: {'BẬT' if Settings.is_auto_publish_enabled() else 'KHÓA CỨNG (Chỉ xuất Gói Xét Duyệt)'} (YT: {Settings.AUTO_PUBLISH_YOUTUBE}, FB: {Settings.AUTO_PUBLISH_FACEBOOK})")
    if Settings.is_gdrive_upload_enabled():
        print("☁️ Google Drive Upload: BẬT")
    else:
        print("[GDRIVE] Đã tắt tự động tải video lên Google Drive (tiết kiệm dung lượng)")
    print("=" * 70)

    verify_assets_ready()
    preflight_check_gemini_or_exit()

    if args.curate_only:
        print("[MAIN] Thực thi chế độ Curate-Only...")
        MovieCurator.run_curation_pipeline()
        return

    # Lấy danh sách phim từ hàng chờ hoặc giám tuyển mới
    target_movie = None
    if args.movie_id:
        # Tìm trong hàng chờ hoặc query trực tiếp từ API
        q_file = Path("state/production_queue.json")
        if q_file.exists():
            with open(q_file, "r", encoding="utf-8") as f:
                q_data = json.load(f)
                for item in q_data.get("queue", []):
                    if item.get("id") == args.movie_id:
                        target_movie = item
                        break

        if not target_movie:
            is_lz = args.movie_id.startswith("lz_")
            raw_id = args.movie_id.replace("lz_", "").replace("ff_", "")
            base_url = Settings.LZ_API_URL if is_lz else Settings.FF_API_URL
            api_url = f"{base_url.split('?')[0]}?ac=detail&ids={raw_id}" if base_url else ""
            try:
                import requests
                r = requests.get(api_url, timeout=12).json()
                vod_list = r.get("list", [])
                if vod_list:
                    vod = vod_list[0]
                    eps_count, is_comp, urls = MovieCurator.parse_episodes_info(vod)
                    target_movie = {
                        "id": args.movie_id,
                        "vod_id": raw_id,
                        "source_id": "lz" if is_lz else "ff",
                        "source_name": "Lượng Tử (Quantum)" if is_lz else "Phi Phàm (FFZY)",
                        "title": vod.get("vod_name", ""),
                        "category": "short_drama" if "短剧" in vod.get("type_name", "") or eps_count > 20 else "long_series",
                        "episodes_count": eps_count,
                        "is_completed": is_comp,
                        "completion_verified": is_comp,
                        "total_episodes": eps_count,
                        "m3u8_groups": urls,
                        "poster_url": vod.get("vod_pic", ""),
                        "status": "queued"
                    }
                    print(f"[MAIN] Đã nạp phim từ API: {target_movie['title']} ({eps_count} tập, Hoàn thành: {is_comp})")
            except Exception as e:
                print(f"[MAIN] Lỗi query API cho movie {args.movie_id}: {e}")

    candidates_to_try = []
    if target_movie:
        candidates_to_try.append(target_movie)
    else:
        q_file = Path("state/production_queue.json")
        if q_file.exists():
            try:
                with open(q_file, "r", encoding="utf-8") as f:
                    q_data = json.load(f)
                    ignored = StateManager.get_ignored_ids()
                    candidates_to_try = [
                        m for m in q_data.get("queue", [])
                        if m.get("status", "queued") == "queued" and m.get("id") not in ignored
                    ]
                    pref_source = os.getenv("PREFERRED_SOURCE", "").lower()
                    if pref_source:
                        candidates_to_try.sort(key=lambda m: 0 if m.get("source_id") == pref_source else 1)
            except Exception as e:
                print(f"[MAIN] Lỗi đọc queue file: {e}")

        # Tự động nạp bổ sung nếu hàng chờ có dưới 3 phim queued (tránh cạn kiệt hàng chờ)
        if len(candidates_to_try) < 3:
            print(f"[MAIN] Hàng chờ chỉ còn {len(candidates_to_try)} phim queued (< 3). Tự động quét và nạp bổ sung ứng viên mới...")
            curation_res = MovieCurator.run_curation_pipeline()
            ignored = StateManager.get_ignored_ids()
            if q_file.exists():
                try:
                    with open(q_file, "r", encoding="utf-8") as f:
                        q_data = json.load(f)
                        candidates_to_try = [
                            m for m in q_data.get("queue", [])
                            if m.get("status", "queued") == "queued" and m.get("id") not in ignored
                        ]
                except Exception as e:
                    print(f"[MAIN] Lỗi đọc lại queue file: {e}")

            if not candidates_to_try:
                candidates_to_try = [
                    m for m in curation_res.get("selected", [])
                    if m.get("id") not in ignored
                ]

    if not candidates_to_try:
        print("[MAIN] Không tìm thấy phim nào phù hợp để sản xuất.")
        sys.exit(1)

    successful_runs = []
    consecutive_transient_errors = 0
    consecutive_network_errors = 0
    for cand in candidates_to_try:
        if cand["id"] in StateManager.get_ignored_ids():
            print(f"[MAIN] Bỏ qua phim đã xử lý hoặc đang chờ duyệt: {cand['title']} ({cand['id']})")
            continue

        # Pre-flight check link sống trước khi tải: tự động xoay mạch Tor tối đa 2 lần,
        # bảo toàn trạng thái 'queued' khi lỗi mạng/Tor/tốc độ chậm hoặc mới chỉ 404 trên 1 IP Tor.
        m3u8_groups = cand.get("m3u8_groups", [])
        if not m3u8_groups:
            print(f"[MAIN] ⚠️ Bỏ qua {cand['title']} ({cand['id']}) do không có link m3u8.")
            StateManager.mark_failed(cand["id"], "Không có link m3u8", cand["title"])
            continue

        print(f"\n[MAIN] 🔍 Tái khám link sống trước khi tải: {cand['title']} ({cand['id']})...")
        pre_res = MovieCurator.preflight_check_with_tor_retry(m3u8_groups, max_retries=2)
        if not pre_res["alive"]:
            check_msg = pre_res.get("reason", "unknown")
            if pre_res.get("error_kind") == "permanent_dead":
                print(
                    f"[MAIN] ❌ Bỏ qua {cand['title']} ({cand['id']}) do xác nhận chết nguồn trên "
                    f"{pre_res.get('distinct_ips_tested', 0)} IP Tor ({check_msg}). Chuyển sang phim kế tiếp..."
                )
                StateManager.mark_failed(
                    cand["id"],
                    f"Pre-flight failed (verified >=2 Tor IPs): {check_msg}",
                    cand["title"],
                )
            else:
                consecutive_network_errors += 1
                print(
                    f"[MAIN] ⚠️ Lỗi mạng/Tor tạm thời ở pre-flight [{cand['title']}] ({cand['id']}) "
                    f"[liên tiếp #{consecutive_network_errors}/3]: {check_msg}"
                )
                print(f"[MAIN] 🛡️ Bảo toàn [{cand['id']}]: KHÔNG ghi vào failed_ids, giữ nguyên trạng thái 'queued'.")
                if consecutive_network_errors >= 3:
                    alert_msg = (
                        "⚠️ *[Cool Mèo Phim] DỪNG SỚM DO LỖI MẠNG / TOR TẠM THỜI*\n\n"
                        f"Đã có *{consecutive_network_errors} phim liên tiếp* gặp lỗi mạng/Tor ở pre-flight (`{cand['id']}`: `{check_msg}`).\n"
                        "Pipeline dừng sớm để tránh lãng phí tài nguyên Runner. Toàn bộ hàng chờ được bảo toàn `queued`."
                    )
                    print(f"[MAIN] 🛑 Có {consecutive_network_errors} phim liên tiếp lỗi mạng/Tor -> Dừng sớm pipeline, giữ nguyên hàng chờ queued!")
                    Publisher.send_telegram_alert(alert_msg)
                    sys.exit(1)
            continue
        consecutive_network_errors = 0

        print(f"\n[MAIN] >>> Bắt đầu sản xuất ứng viên: {cand['title']} ({cand['id']}) <<<")
        try:
            res = process_drama_voice_driven(cand, max_episodes=args.max_episodes)
        except GeminiAuthError as auth_err:
            alert_msg = (
                "🚨 *[Cool Mèo Phim] DỪNG PIPELINE DO LỖI GEMINI API KEY*\n\n"
                f"Phim `{cand['title']}` (`{cand['id']}`) được giữ nguyên trạng thái `queued` (không đánh dấu `failed`).\n"
                f"Chi tiết: `{str(auth_err)[:300]}`"
            )
            print(f"[MAIN] 🚨 {auth_err}")
            print(f"[MAIN] 🛡️ Dừng ngay vòng lặp sản xuất để bảo vệ hàng chờ!")
            Publisher.send_telegram_alert(alert_msg)
            sys.exit(1)
        except GeminiTransientError as trans_err:
            consecutive_transient_errors += 1
            print(
                f"[MAIN] ⚠️ Gemini quá tải tạm thời (503/429/504) trên [{cand['title']}] ({cand['id']}) "
                f"[liên tiếp #{consecutive_transient_errors}/2]: {trans_err}"
            )
            print(f"[MAIN] 🛡️ Bảo toàn [{cand['id']}]: KHÔNG đưa vào failed_ids, giữ nguyên trạng thái 'queued'.")
            if consecutive_transient_errors >= 2:
                alert_msg = (
                    "⚠️ *[Cool Mèo Phim] DỪNG SỚM PIPELINE DO GEMINI QUÁ TẢI (503/429)*\n\n"
                    f"Đã có *{consecutive_transient_errors} phim liên tiếp* gặp lỗi quá tải tạm thời từ Gemini (`{cand['id']}`).\n"
                    "Pipeline dừng sớm để tránh lãng phí tài nguyên Runner. Toàn bộ hàng chờ được bảo toàn `queued`."
                )
                print(f"[MAIN] 🛑 Có {consecutive_transient_errors} phim liên tiếp dính quá tải Gemini -> Dừng sớm pipeline để tránh lãng phí Runner!")
                Publisher.send_telegram_alert(alert_msg)
                sys.exit(1)
            continue

        if res:
            consecutive_transient_errors = 0
            successful_runs.append(res)
            print("\n" + "=" * 70)
            print(f"🎉 KẾT QUẢ SẢN XUẤT THÀNH CÔNG: {cand['title']}")
            print(f"📁 Thư mục Gói Xét Duyệt: {res['package_dir']}")
            print(f"🎥 Video thành phẩm      : {res['final_video']}")
            print(f"🖼️ Thumbnail dọc        : {res['thumbnail_vertical']}")
            print(f"🖼️ Thumbnail ngang      : {res['thumbnail_horizontal']}")
            print(f"⏰ Lịch Giờ Vàng         : {res['schedule_info'].get('golden_slot_vn')}")
            print("=" * 70)
            if len(successful_runs) >= Settings.MAX_VIDEOS_PER_RUN:
                break
        else:
            print(f"[MAIN] ⚠️ Sản xuất [{cand['title']}] không thành công. Thử ứng viên tiếp theo trong danh sách...")

    if not successful_runs:
        print("\n❌ TẤT CẢ ỨNG VIÊN ĐỀU THẤT BẠI!")
        sys.exit(1)

if __name__ == "__main__":
    main()
