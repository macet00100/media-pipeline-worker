import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict, Any, Optional, List
from config.settings import OUTPUT_DIR, BASE_DIR, Settings


class CloudStorageManager:
    """
    Quản lý lưu trữ đám mây cho video xuất xưởng:
    - Tôn trọng công tắc `Settings.UPLOAD_TO_GDRIVE` / `Settings.SAVE_VIDEO_TO_DRIVE`
      (mặc định False để ngừng đẩy video lên Google Drive, tiết kiệm dung lượng).
    - Hỗ trợ Cloudflare R2 ('r2:') hoặc bật lại Google Drive ('gdrive:') bất cứ lúc nào.
    - Cơ chế TỰ PHỤC HỒI (Fail-Safe): Tự động fallback xuất thẳng vào thư mục output/
      nếu Drive đang tắt, rclone chưa cài đặt, chưa có remote cấu hình hoặc upload gặp sự cố.
    """

    # Ngưỡng kích hoạt lưu trữ đám mây: 2 GB (2,147,483,648 bytes)
    SIZE_THRESHOLD_BYTES: int = int(os.getenv("CLOUD_SIZE_THRESHOLD_BYTES", 2 * 1024 * 1024 * 1024))

    # Cấu hình remote
    RCLONE_REMOTE: str = os.getenv("RCLONE_REMOTE", "").strip()
    RCLONE_GDRIVE_REMOTE: str = os.getenv("RCLONE_GDRIVE_REMOTE", "gdrive:CoolMeoPhim").strip()
    RCLONE_R2_REMOTE: str = os.getenv("RCLONE_R2_REMOTE", "r2:coolmeophim").strip()

    @staticmethod
    def is_gdrive_remote(remote_name: Optional[str]) -> bool:
        """Kiểm tra xem remote rclone có trỏ về Google Drive hay không."""
        return "gdrive" in (remote_name or "").lower()

    @classmethod
    def is_rclone_installed(cls) -> bool:
        """Kiểm tra sự tồn tại của tiện ích dòng lệnh rclone."""
        rclone_path = shutil.which("rclone")
        if not rclone_path:
            return False
        try:
            res = subprocess.run(["rclone", "version"], capture_output=True, text=True, timeout=5)
            return res.returncode == 0
        except Exception:
            return False

    @classmethod
    def get_configured_remotes(cls) -> List[str]:
        """Lấy danh sách các remote đã cấu hình trong rclone."""
        if not cls.is_rclone_installed():
            return []
        try:
            res = subprocess.run(["rclone", "listremotes"], capture_output=True, text=True, timeout=5)
            if res.returncode == 0:
                return [r.strip() for r in res.stdout.strip().splitlines() if r.strip()]
        except Exception:
            pass
        return []

    @classmethod
    def get_active_remote(cls, allow_gdrive: Optional[bool] = None) -> Optional[str]:
        """
        Xác định remote phù hợp nhất.
        Khi Google Drive upload đang tắt (`allow_gdrive=False` hoặc mặc định từ Settings),
        tuyệt đối bỏ qua mọi remote Google Drive ('gdrive:').
        """
        gdrive_enabled = Settings.is_gdrive_upload_enabled() if allow_gdrive is None else bool(allow_gdrive)

        if cls.RCLONE_REMOTE:
            if (not gdrive_enabled) and cls.is_gdrive_remote(cls.RCLONE_REMOTE):
                return None
            return cls.RCLONE_REMOTE

        remotes = cls.get_configured_remotes()
        if gdrive_enabled:
            for r in remotes:
                if "gdrive" in r.lower():
                    return r
        for r in remotes:
            if "r2" in r.lower():
                return r
        for r in remotes:
            if not cls.is_gdrive_remote(r):
                return r

        return None

    @classmethod
    def handle_video_delivery(
        cls,
        source_file_path: str,
        drama_slug: Optional[str] = None,
        custom_remote: Optional[str] = None,
        allow_gdrive: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Xử lý bàn giao file video thành phẩm:
        - Nếu công tắc Google Drive đang tắt (`False`), bỏ qua hoàn toàn việc đẩy lên Google Drive
          và xuất thẳng vào `output/` không làm gián đoạn pipeline.
        - Nếu file > 2GB và remote hợp lệ được bật (ví dụ `UPLOAD_TO_GDRIVE=True` hoặc `r2:`): đẩy qua rclone.
        """
        if not os.path.exists(source_file_path):
            raise FileNotFoundError(f"File nguồn không tồn tại: {source_file_path}")

        gdrive_enabled = Settings.is_gdrive_upload_enabled() if allow_gdrive is None else bool(allow_gdrive)
        file_size = os.path.getsize(source_file_path)
        file_size_mb = file_size / (1024 * 1024)
        file_name = Path(source_file_path).name

        print(f"[CloudStorage] Kiểm tra file: {file_name} ({file_size_mb:.2f} MB)")

        # 1. TRƯỜNG HỢP FILE > 2GB: CHỈ ĐẨY CLOUD KHI REMOTE ĐƯỢC PHÉP
        if file_size > cls.SIZE_THRESHOLD_BYTES:
            print(f"[CloudStorage] Phát hiện file vượt ngưỡng 2GB (> 2GB). Kiểm tra tùy chọn Cloud Storage...")
            active_remote = custom_remote or cls.get_active_remote(allow_gdrive=gdrive_enabled)

            if (not gdrive_enabled) and (active_remote is None or cls.is_gdrive_remote(active_remote)):
                print("[GDRIVE] Đã tắt tự động tải video lên Google Drive (tiết kiệm dung lượng)")
                active_remote = None

            if active_remote and cls.is_rclone_installed():
                remote_dest = f"{active_remote}/{drama_slug or 'general'}/{file_name}".replace("//", "/")
                print(f"[CloudStorage] Đang tải lên qua rclone -> {remote_dest}...")
                try:
                    cmd = [
                        "rclone", "copyto",
                        source_file_path,
                        remote_dest,
                        "--transfers", "4",
                        "--retries", "3",
                        "--low-level-retries", "10"
                    ]
                    res = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
                    if res.returncode == 0:
                        print(f"[CloudStorage] Tải lên Cloud thành công: {remote_dest}")
                        return {
                            "status": "cloud_uploaded",
                            "is_cloud": True,
                            "remote": active_remote,
                            "remote_path": remote_dest,
                            "size_bytes": file_size,
                            "size_mb": file_size_mb,
                            "file_name": file_name
                        }
                    else:
                        print(f"[CloudStorage] Lỗi lệnh rclone ({res.stderr[:200]}). Kích hoạt Fallback.")
                except Exception as e:
                    print(f"[CloudStorage] Sự cố rclone ({e}). Kích hoạt Fallback.")
            elif active_remote is None and not gdrive_enabled:
                print("[CloudStorage] Kích hoạt Fallback xuất thẳng output/ (Google Drive đã tắt).")
            else:
                reason = "rclone chưa cài đặt" if not cls.is_rclone_installed() else "chưa cấu hình remote"
                print(f"[CloudStorage] [RCLONE STUB] Không thể đẩy lên cloud ({reason}). Kích hoạt Fallback xuất thẳng output/.")

        # 2. FALLBACK TỰ PHỤC HỒI HOẶC FILE <= 2GB: XUẤT THẲNG RA THƯ MỤC OUTPUT/
        dest_dir = OUTPUT_DIR / (drama_slug or "")
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_file = dest_dir / file_name

        # Nếu source_file khác dest_file thì copy hoặc move
        if Path(source_file_path).resolve() != dest_file.resolve():
            try:
                shutil.copy2(source_file_path, dest_file)
                print(f"[CloudStorage] Đã xuất file thành công vào: {dest_file}")
            except Exception as e:
                print(f"[CloudStorage] Lỗi copy vào output: {e}")
                dest_file = Path(source_file_path)

        is_large_file = file_size > cls.SIZE_THRESHOLD_BYTES
        return {
            "status": "fallback_local" if is_large_file else "standard_local",
            "is_cloud": False,
            "output_path": str(dest_file),
            "size_bytes": file_size,
            "size_mb": file_size_mb,
            "file_name": file_name,
            "note": "Xuất thẳng thư mục output/ (Fallback an toàn)" if is_large_file else "Xuất thẳng thư mục output/"
        }
