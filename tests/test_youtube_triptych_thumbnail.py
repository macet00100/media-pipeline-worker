import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import TMP_DIR
from src.video.subtitle_eraser import SubtitleEraser
from src.video.thumbnail_maker import ThumbnailMaker


class TestYouTubeTriptychThumbnail(unittest.TestCase):
    def setUp(self):
        self.test_dir = TMP_DIR / "test_yt_triptych_thumb"
        shutil.rmtree(self.test_dir, ignore_errors=True)
        self.test_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def _create_three_scene_video(self, out_path: str, width: int, height: int, fps: int = 10, duration_sec: int = 12):
        """Tạo video gồm 3 khoảng cảnh màu sắc & họa tiết khác nhau rõ rệt ở 0-4s, 4-8s, 8-12s."""
        writer = cv2.VideoWriter(out_path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
        total_frames = fps * duration_sec
        try:
            for i in range(total_frames):
                img = np.zeros((height, width, 3), dtype=np.uint8)
                if i < total_frames // 3:
                    # Khoảng 1 (Trái): nền xanh dương đậm + họa tiết sắc nét
                    img[:, :] = (180, 90, 40)
                    cv2.rectangle(img, (width // 6, height // 5), (width * 5 // 6, height // 2), (220, 140, 70), 6)
                elif i < (total_frames * 2) // 3:
                    # Khoảng 2 (Giữa): nền xanh lá + vòng tròn sáng
                    img[:, :] = (55, 165, 60)
                    cv2.circle(img, (width // 2, height // 3), min(width, height) // 5, (110, 220, 120), 6)
                else:
                    # Khoảng 3 (Phải): nền đỏ/cam + đường chéo
                    img[:, :] = (45, 85, 195)
                    cv2.line(img, (width // 6, height // 5), (width * 5 // 6, height // 2), (90, 170, 240), 6)
                # Vẽ phụ đề trắng viền đen giả lập ở dải y ~ 78%
                sub_y = int(height * 0.78)
                cv2.putText(img, "SUBTITLE TEST", (width // 5, sub_y), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 0), 6)
                cv2.putText(img, "SUBTITLE TEST", (width // 5, sub_y), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2)
                writer.write(img)
        finally:
            writer.release()

    # ------------------------------------------------------------------
    # (a) Video ngang (1280x720) giữ nguyên luồng tạo thumbnail cũ (không chia 3 cột)
    # ------------------------------------------------------------------
    def test_a_horizontal_video_keeps_legacy_thumbnail_pipeline(self):
        horiz_vid = str(self.test_dir / "raw_horiz.mp4")
        self._create_three_scene_video(horiz_vid, width=1280, height=720, fps=10, duration_sec=6)

        thumb_v = str(self.test_dir / "thumb_v.jpg")
        thumb_h = str(self.test_dir / "thumb_h.jpg")

        with patch.object(ThumbnailMaker, "select_three_highlight_frames") as mock_three, \
             patch.object(ThumbnailMaker, "render_triptych_youtube_thumbnail") as mock_triptych, \
             patch.object(ThumbnailMaker, "select_best_frame_with_ai") as mock_ai:
            # Trích 1 frame tĩnh làm mock AI frame để tránh gọi Gemini mạng
            frame_p = str(self.test_dir / "h_frame.jpg")
            cap = cv2.VideoCapture(horiz_vid)
            ret, fr = cap.read()
            cap.release()
            self.assertTrue(ret)
            cv2.imwrite(frame_p, fr)
            mock_ai.return_value = (frame_p, 0.5)

            ThumbnailMaker.generate_thumbnails(
                video_path=horiz_vid,
                catchy_title="SỰ THẬT KINH HOÀNG",
                output_vertical_path=thumb_v,
                output_horizontal_path=thumb_h,
                tmp_dir=str(self.test_dir),
                sub_detection={"has_sub": True, "y_min_norm": 0.72, "y_max_norm": 0.84},
            )

        mock_three.assert_not_called()
        mock_triptych.assert_not_called()
        self.assertTrue(os.path.exists(thumb_h))
        with Image.open(thumb_h) as im_h:
            self.assertEqual(im_h.size, (1280, 720))

    # ------------------------------------------------------------------
    # (b) Video dọc (720x1280) xuất Thumbnail YouTube 3 cột 16:9 (1280x720),
    #     gọi SubtitleEraser xóa sub trên cả 3 khung, tách biệt với FB 720x1280
    # ------------------------------------------------------------------
    def test_b_vertical_video_generates_3panel_16_9_youtube_thumbnail_and_erases_subs(self):
        vert_vid = str(self.test_dir / "raw_ep_001.mp4")
        self._create_three_scene_video(vert_vid, width=720, height=1280, fps=10, duration_sec=12)

        thumb_fb = str(self.test_dir / "thumbnail.jpg")
        thumb_yt = str(self.test_dir / "thumbnail_horizontal.jpg")

        frame_p = str(self.test_dir / "v_frame.jpg")
        cap = cv2.VideoCapture(vert_vid)
        ret, fr = cap.read()
        cap.release()
        self.assertTrue(ret)
        cv2.imwrite(frame_p, fr)

        with patch.object(ThumbnailMaker, "select_best_frame_with_ai", return_value=(frame_p, 0.5)), \
             patch.object(SubtitleEraser, "erase_frame", wraps=SubtitleEraser.erase_frame) as spy_erase:
            ThumbnailMaker.generate_thumbnails(
                video_path=vert_vid,
                catchy_title="BÍ MẬT HÀO MÔN",
                output_vertical_path=thumb_fb,
                output_horizontal_path=thumb_yt,
                tmp_dir=str(self.test_dir),
                sub_detection={"has_sub": True, "y_min_norm": 0.72, "y_max_norm": 0.84},
            )

        # 1. Đã gọi SubtitleEraser trên cả 3 khung hình
        self.assertEqual(spy_erase.call_count, 3, f"Phải gọi SubtitleEraser đúng 3 lần cho 3 khung (thực tế: {spy_erase.call_count})")

        # 2. Tách biệt 2 file: YouTube 1280x720 (< 2MB) và Facebook 720x1280
        self.assertTrue(os.path.exists(thumb_yt))
        self.assertTrue(os.path.exists(thumb_fb))
        self.assertLess(os.path.getsize(thumb_yt), 2 * 1024 * 1024)
        with Image.open(thumb_yt) as im_yt:
            self.assertEqual(im_yt.size, (1280, 720))
            arr = np.array(im_yt)
        with Image.open(thumb_fb) as im_fb:
            self.assertEqual(im_fb.size, (720, 1280))

        # 3. Kiểm tra 3 cột có 3 màu cảnh khác nhau rõ rệt ở vùng trên (không trùng cảnh)
        # Cột 1 (x=150..300): xanh dương (B > R), Cột 2 (x=560..710): xanh lá (G > R, G > B), Cột 3 (x=960..1120): đỏ/cam (R > B)
        p1 = arr[120:260, 150:300].mean(axis=(0, 1))  # RGB
        p2 = arr[120:260, 560:710].mean(axis=(0, 1))
        p3 = arr[120:260, 960:1120].mean(axis=(0, 1))
        self.assertGreater(p1[2], p1[0] + 50, f"Cột 1 phải là cảnh xanh dương: RGB={p1}")
        self.assertGreater(p2[1], p2[0] + 40, f"Cột 2 phải là cảnh xanh lá: RGB={p2}")
        self.assertGreater(p3[0], p3[2] + 50, f"Cột 3 phải là cảnh đỏ/cam: RGB={p3}")

        # 4. Kiểm tra 2 đường viền ngăn cách mảnh tại x=425 và x=853
        self.assertGreater(float(arr[150:300, 425].mean()), 200.0)
        self.assertGreater(float(arr[150:300, 853].mean()), 200.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
