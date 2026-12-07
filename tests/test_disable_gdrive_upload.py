import contextlib
import io
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import BASE_DIR, OUTPUT_DIR, Settings, TMP_DIR
from src.delivery.cloud_storage import CloudStorageManager
from src.delivery.package_exporter import PackageExporter
from src.delivery.publisher_stub import PublisherStub


class TestDisableGDriveUpload(unittest.TestCase):
    def setUp(self):
        self.test_dir = TMP_DIR / "test_disable_gdrive"
        shutil.rmtree(self.test_dir, ignore_errors=True)
        self.test_dir.mkdir(parents=True, exist_ok=True)
        self.slug = "test_gdrive_disabled_pkg"
        self.out_pkg = OUTPUT_DIR / self.slug
        shutil.rmtree(self.out_pkg, ignore_errors=True)

        self._orig_upload = Settings.UPLOAD_TO_GDRIVE
        self._orig_save = Settings.SAVE_VIDEO_TO_DRIVE
        self._orig_thresh = CloudStorageManager.SIZE_THRESHOLD_BYTES
        self._orig_remote = CloudStorageManager.RCLONE_REMOTE
        self._orig_auto_pub = Settings.AUTO_PUBLISH
        self._orig_auto_yt = Settings.AUTO_PUBLISH_YOUTUBE
        self._orig_auto_fb = Settings.AUTO_PUBLISH_FACEBOOK

    def tearDown(self):
        Settings.UPLOAD_TO_GDRIVE = self._orig_upload
        Settings.SAVE_VIDEO_TO_DRIVE = self._orig_save
        CloudStorageManager.SIZE_THRESHOLD_BYTES = self._orig_thresh
        CloudStorageManager.RCLONE_REMOTE = self._orig_remote
        Settings.AUTO_PUBLISH = self._orig_auto_pub
        Settings.AUTO_PUBLISH_YOUTUBE = self._orig_auto_yt
        Settings.AUTO_PUBLISH_FACEBOOK = self._orig_auto_fb
        shutil.rmtree(self.test_dir, ignore_errors=True)
        shutil.rmtree(self.out_pkg, ignore_errors=True)

    def test_a_default_settings_disable_gdrive_upload(self):
        """Mặc định UPLOAD_TO_GDRIVE và SAVE_VIDEO_TO_DRIVE phải là False."""
        self.assertFalse(Settings.UPLOAD_TO_GDRIVE)
        self.assertFalse(Settings.SAVE_VIDEO_TO_DRIVE)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BACKUP_TO_GDRIVE", None)
            self.assertFalse(Settings.is_gdrive_upload_enabled())

        # Bật lại bất cứ lúc nào
        Settings.UPLOAD_TO_GDRIVE = True
        self.assertTrue(Settings.is_gdrive_upload_enabled())
        Settings.UPLOAD_TO_GDRIVE = False
        Settings.SAVE_VIDEO_TO_DRIVE = True
        self.assertTrue(Settings.is_gdrive_upload_enabled())

    def test_b_cloud_storage_skips_gdrive_and_does_not_invoke_rclone(self):
        """Khi Drive tắt, kể cả có rclone & file > threshold vẫn bỏ qua gdrive: và xuất local an toàn."""
        Settings.UPLOAD_TO_GDRIVE = False
        Settings.SAVE_VIDEO_TO_DRIVE = False
        CloudStorageManager.SIZE_THRESHOLD_BYTES = 16
        CloudStorageManager.RCLONE_REMOTE = ""

        sample_mp4 = self.test_dir / "final_review.mp4"
        sample_mp4.write_bytes(b"mock_video_payload_" * 10)

        with patch.object(CloudStorageManager, "is_rclone_installed", return_value=True), \
             patch.object(CloudStorageManager, "get_configured_remotes", return_value=["gdrive:CoolMeoPhim"]), \
             patch("src.delivery.cloud_storage.subprocess.run") as mock_subproc:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), patch.dict(os.environ, {"BACKUP_TO_GDRIVE": "false"}):
                res = CloudStorageManager.handle_video_delivery(str(sample_mp4), drama_slug=self.slug)

            out_log = buf.getvalue()
            mock_subproc.assert_not_called()
            self.assertFalse(res["is_cloud"])
            self.assertEqual(res["status"], "fallback_local")
            self.assertTrue(os.path.exists(res["output_path"]))
            self.assertIn("[GDRIVE] Đã tắt tự động tải video lên Google Drive (tiết kiệm dung lượng)", out_log)

            # Nếu có đồng thời R2 và gdrive thì chỉ được chọn r2:, bỏ qua gdrive:
            with patch.object(CloudStorageManager, "get_configured_remotes", return_value=["gdrive:CoolMeoPhim", "r2:coolmeophim"]), \
                 patch.dict(os.environ, {"BACKUP_TO_GDRIVE": "false"}):
                self.assertEqual(CloudStorageManager.get_active_remote(), "r2:coolmeophim")

    def test_c_can_reenable_gdrive_upload_when_needed(self):
        """Khi bật UPLOAD_TO_GDRIVE = True, cơ chế tải lên Drive hoạt động lại bình thường."""
        Settings.UPLOAD_TO_GDRIVE = True
        CloudStorageManager.SIZE_THRESHOLD_BYTES = 16
        CloudStorageManager.RCLONE_REMOTE = ""

        sample_mp4 = self.test_dir / "final_review.mp4"
        sample_mp4.write_bytes(b"mock_video_payload_" * 10)

        fake_ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch.object(CloudStorageManager, "is_rclone_installed", return_value=True), \
             patch.object(CloudStorageManager, "get_configured_remotes", return_value=["gdrive:CoolMeoPhim"]), \
             patch("src.delivery.cloud_storage.subprocess.run", return_value=fake_ok) as mock_subproc:
            res = CloudStorageManager.handle_video_delivery(str(sample_mp4), drama_slug=self.slug)

        mock_subproc.assert_called_once()
        cmd = mock_subproc.call_args[0][0]
        self.assertEqual(cmd[0:2], ["rclone", "copyto"])
        self.assertIn("gdrive:CoolMeoPhim", cmd[3])
        self.assertTrue(res["is_cloud"])
        self.assertEqual(res["status"], "cloud_uploaded")

    def test_d_pipeline_delivery_keeps_youtube_facebook_while_skipping_gdrive(self):
        """
        Khi tắt UPLOAD_TO_GDRIVE=False, luồng đóng gói & đăng YouTube/Facebook vẫn chạy trọn vẹn
        mà không gọi bất kỳ lệnh rclone/Google Drive nào.
        """
        Settings.UPLOAD_TO_GDRIVE = False
        Settings.SAVE_VIDEO_TO_DRIVE = False
        Settings.AUTO_PUBLISH = True
        Settings.AUTO_PUBLISH_YOUTUBE = True
        Settings.AUTO_PUBLISH_FACEBOOK = True

        self.out_pkg.mkdir(parents=True, exist_ok=True)
        final_video = self.out_pkg / "final_review.mp4"
        final_video.write_bytes(b"video_bytes" * 50)
        thumb_v = self.out_pkg / "thumbnail.jpg"
        thumb_v.write_bytes(b"thumb_bytes" * 20)

        qa_report = {
            "passed": True,
            "checks": {"video_resolution_standard": True},
            "metrics": {"audio_coverage_percent": 90.0, "video_specs": {"width": 720, "height": 1280}},
        }
        drama = {"title": "Phim Test Drive Off", "source_name": "Quantum"}
        seo = {"title": "Review Phim Test", "description": "Mô tả @CoolMeoPhim"}

        fake_pub_result = {
            "published": True,
            "youtube": {"success": True, "video_id": "yt_123"},
            "facebook": {"success": True, "video_id": "fb_456"},
        }

        import main as app_main

        with patch("src.delivery.publisher.Publisher.publish_video", return_value=fake_pub_result) as mock_pub, \
             patch("src.delivery.cloud_storage.CloudStorageManager.handle_video_delivery") as mock_gdrive_call:
            PackageExporter.export_summary(str(self.out_pkg), drama, qa_report)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), patch.dict(os.environ, {"BACKUP_TO_GDRIVE": "false"}):
                gdrive_res = app_main.handle_optional_gdrive_delivery(str(final_video), self.slug)
                pub_res = PublisherStub.publish_video(
                    video_path=str(final_video),
                    title=seo["title"],
                    description=seo["description"],
                    thumbnail_path=str(thumb_v),
                    package_dir=str(self.out_pkg),
                    video_id="lz_test_drive_off",
                )

        mock_gdrive_call.assert_not_called()
        self.assertTrue(gdrive_res["skipped"])
        self.assertFalse(gdrive_res["is_cloud"])
        mock_pub.assert_called_once()
        self.assertTrue(pub_res["published"])
        self.assertTrue(pub_res["youtube"]["success"])
        self.assertTrue(pub_res["facebook"]["success"])
        self.assertTrue((self.out_pkg / "REVIEW_SUMMARY.md").exists())
        self.assertIn("[GDRIVE] Đã tắt tự động tải video lên Google Drive (tiết kiệm dung lượng)", buf.getvalue())

        # Kiểm tra main.main() --curate-only in đúng thông báo tắt Google Drive
        buf_cli = io.StringIO()
        with patch.object(sys, "argv", ["main.py", "--curate-only"]), \
             patch.object(app_main, "verify_assets_ready"), \
             patch.object(app_main, "preflight_check_gemini_or_exit"), \
             patch("main.MovieCurator.run_curation_pipeline"), \
             patch.dict(os.environ, {"BACKUP_TO_GDRIVE": "false"}), \
             contextlib.redirect_stdout(buf_cli):
            app_main.main()
        self.assertIn("[GDRIVE] Đã tắt tự động tải video lên Google Drive (tiết kiệm dung lượng)", buf_cli.getvalue())

    def test_e_workflow_disables_gdrive_backup_by_default(self):
        """Workflow GitHub Actions mặc định BACKUP_TO_GDRIVE='false' & UPLOAD_TO_GDRIVE='false'."""
        wf_path = BASE_DIR / ".github" / "workflows" / "pipeline_24_7.yml"
        wf_text = wf_path.read_text(encoding="utf-8")
        self.assertIn("vars.BACKUP_TO_GDRIVE || 'false'", wf_text)
        self.assertIn("vars.UPLOAD_TO_GDRIVE || vars.BACKUP_TO_GDRIVE || 'false'", wf_text)
        self.assertNotIn("vars.BACKUP_TO_GDRIVE || 'true'", wf_text)
        self.assertIn("[GDRIVE] Đã tắt tự động tải video lên Google Drive (tiết kiệm dung lượng)", wf_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
