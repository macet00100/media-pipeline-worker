import json
import shutil
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from config.settings import TMP_DIR
from src.sources.cms_client import CMSClient, _ResilientTLSAdapter
from src.sources.downloader import Downloader
from src.sources.movie_curator import MovieCurator
from src.state.state_manager import StateManager
import main as pipeline_main


class TestNetworkAndCMSResilience(unittest.TestCase):
    """
    Kiểm thử độ bền mạng Tor Pre-flight & CMSClient:
    (a) Pre-flight dính ts_speed_too_slow / HTTPSConnectionPool -> xoay mạch Tor (tối đa 2 lần retry),
        KHÔNG ghi failed_ids, giữ nguyên 'queued'; >= 3 phim liên tiếp lỗi mạng -> dừng sớm sys.exit(1).
    (b) http_status_404 trên 1 IP Tor thử sang IP Tor thứ 2 trước khi kết luận permanent_dead.
    (c) CMSClient tự retry (3s -> 6s -> 12s) + xoay Tor + TLS adapter chịu lỗi SSL UNEXPECTED_EOF_WHILE_READING.
    """

    def setUp(self):
        self.test_dir = TMP_DIR / "test_net_cms_resilience"
        shutil.rmtree(self.test_dir, ignore_errors=True)
        self.state_dir = self.test_dir / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_file = self.state_dir / "processed_db.json"
        self.queue_file = self.state_dir / "production_queue.json"
        self.db_file.write_text(
            json.dumps({
                "processed_ids": [],
                "failed_ids": {},
                "copyright_blocked_ids": {},
                "pending_review": {},
                "completed": {},
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.sample_queue = [
            {"id": "lz_168025", "title": "Phim 1", "source_id": "lz", "status": "queued", "m3u8_groups": ["https://cdn.example.org/1.m3u8"]},
            {"id": "lz_168023", "title": "Phim 2", "source_id": "lz", "status": "queued", "m3u8_groups": ["https://cdn.example.org/2.m3u8"]},
            {"id": "lz_168022", "title": "Phim 3", "source_id": "lz", "status": "queued", "m3u8_groups": ["https://cdn.example.org/3.m3u8"]},
            {"id": "ff_100473", "title": "Phim 4", "source_id": "ff", "status": "queued", "m3u8_groups": ["https://cdn.example.org/4.m3u8"]},
        ]
        self.queue_file.write_text(
            json.dumps({"queue": self.sample_queue, "total_items": 4}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_a_preflight_slow_or_connection_error_rotates_tor_and_preserves_queue(self):
        """(a) Pre-flight gặp ts_speed_too_slow / HTTPSConnectionPool -> xoay mạch Tor, giữ queued, dừng sớm >= 3 lỗi."""
        self.assertTrue(Downloader.is_transient_network_error("ts_speed_too_slow (17.2KB/s < 25KB/s)"))
        self.assertTrue(Downloader.is_transient_network_error("ts_segment_download_error_HTTPSConnectionPool(host='lzv34.com')"))

        # 1. Xác nhận preflight_check_with_tor_retry thử đủ 1 + 2 lần và phân loại transient_network
        ip_seq = ["193.226.78.79", "185.220.101.5", "45.66.77.88"]
        with (
            patch.object(Downloader, "get_proxy_exit_ip", side_effect=ip_seq),
            patch.object(Downloader, "reload_tor_circuit", return_value=True) as mock_reload,
            patch.object(
                MovieCurator,
                "preflight_check_m3u8",
                side_effect=[
                    (False, "ts_speed_too_slow (12.1KB/s < 25KB/s)"),
                    (False, "ts_segment_download_error_HTTPSConnectionPool(host='lzv34.com')"),
                    (False, "ts_speed_too_slow (18.4KB/s < 25KB/s)"),
                ],
            ),
        ):
            res = MovieCurator.preflight_check_with_tor_retry(["https://cdn.example.org/1.m3u8"], max_retries=2)
            self.assertFalse(res["alive"])
            self.assertEqual(res["error_kind"], "transient_network")
            self.assertEqual(res["attempts"], 3)
            self.assertEqual(mock_reload.call_count, 2)

        # 2. Trong main(): >= 3 phim liên tiếp lỗi mạng/Tor -> dừng sớm sys.exit(1), giữ nguyên queued cho cả 4 phim
        orig_open = open
        tried_process = []

        def _fake_preflight(urls, max_retries=2):
            return {
                "alive": False,
                "reason": "ts_speed_too_slow (15.0KB/s < 25KB/s)",
                "error_kind": "transient_network",
                "attempts": 3,
                "distinct_ips_tested": 3,
                "dead_ips": [],
            }

        with (
            patch("src.state.state_manager.STATE_DIR", self.state_dir),
            patch("src.state.state_manager.DB_FILE", self.db_file),
            patch("src.state.state_manager.QUEUE_FILE", self.queue_file),
            patch("main.StateManager", StateManager),
            patch("main.verify_assets_ready", return_value=True),
            patch("main.preflight_check_gemini_or_exit", return_value="gemini-3.1-flash-lite"),
            patch("main.MovieCurator.preflight_check_with_tor_retry", side_effect=_fake_preflight) as mock_pf,
            patch("main.process_drama_voice_driven", side_effect=lambda c, **kw: tried_process.append(c["id"])),
            patch("main.Publisher.send_telegram_alert") as mock_tg,
            patch.object(sys, "argv", ["main.py"]),
            patch("builtins.open", side_effect=lambda p, *a, **kw: orig_open(
                self.queue_file if str(p).replace("\\", "/").endswith("state/production_queue.json") else p, *a, **kw
            )),
        ):
            with self.assertRaises(SystemExit) as cm:
                pipeline_main.main()
            self.assertEqual(cm.exception.code, 1)

        # Dừng ngay ở phim thứ 3, KHÔNG chạm phim thứ 4 (ff_100473), KHÔNG chạy download/process
        self.assertEqual(mock_pf.call_count, 3)
        self.assertEqual(tried_process, [])
        mock_tg.assert_called_once()

        db_after = json.loads(self.db_file.read_text(encoding="utf-8"))
        q_after = json.loads(self.queue_file.read_text(encoding="utf-8"))
        self.assertEqual(db_after.get("failed_ids", {}), {})
        self.assertTrue(all(item["status"] == "queued" for item in q_after["queue"]))

    def test_b_preflight_404_verifies_second_tor_ip_before_marking_failed(self):
        """(b) 404 trên 1 IP Tor phải xoay sang IP thứ 2 trước khi quyết định; chỉ permanent_dead khi >= 2 IP xác nhận."""
        url = ["https://cdn.example.org/video.m3u8"]

        # b1. IP 1 dính 404 -> xoay sang IP 2 sống lại -> alive=True
        with (
            patch.object(Downloader, "get_proxy_exit_ip", side_effect=["193.226.78.79", "185.220.101.5"]),
            patch.object(Downloader, "reload_tor_circuit", return_value=True),
            patch.object(
                MovieCurator,
                "preflight_check_m3u8",
                side_effect=[(False, "http_status_404_at_ep_1"), (True, "ok")],
            ),
        ):
            r1 = MovieCurator.preflight_check_with_tor_retry(url, max_retries=2)
            self.assertTrue(r1["alive"])
            self.assertEqual(r1["error_kind"], "ok")
            self.assertEqual(r1["attempts"], 2)

        # b2. Đổi mạch nhưng kẹt cùng 1 IP Tor (193.226.78.79 lặp lại) -> chỉ mới 1 IP thấy 404 -> vẫn transient_network
        with (
            patch.object(Downloader, "get_proxy_exit_ip", return_value="193.226.78.79"),
            patch.object(Downloader, "reload_tor_circuit", return_value=True),
            patch.object(MovieCurator, "preflight_check_m3u8", return_value=(False, "http_status_404_at_ep_1")),
        ):
            r2 = MovieCurator.preflight_check_with_tor_retry(url, max_retries=2)
            self.assertFalse(r2["alive"])
            self.assertEqual(r2["error_kind"], "transient_network")
            self.assertEqual(len(r2["dead_ips"]), 1)

        # b3. 2 IP Tor khác nhau đều xác nhận 404 -> permanent_dead
        with (
            patch.object(
                Downloader,
                "get_proxy_exit_ip",
                side_effect=["193.226.78.79", "185.220.101.5", "45.66.77.88"],
            ),
            patch.object(Downloader, "reload_tor_circuit", return_value=True),
            patch.object(MovieCurator, "preflight_check_m3u8", return_value=(False, "http_status_404_at_ep_1")),
        ):
            r3 = MovieCurator.preflight_check_with_tor_retry(url, max_retries=2)
            self.assertFalse(r3["alive"])
            self.assertEqual(r3["error_kind"], "permanent_dead")
            self.assertGreaterEqual(len(r3["dead_ips"]), 2)

    def test_c_cms_client_retries_ssl_unexpected_eof_with_backoff_and_tor(self):
        """(c) CMSClient tự retry 3s -> 6s -> 12s & xoay Tor khi gặp SSL: UNEXPECTED_EOF_WHILE_READING."""
        fake_ok_resp = MagicMock()
        fake_ok_resp.status_code = 200
        fake_ok_resp.json.return_value = {"list": [{"vod_id": 999, "vod_name": "Test OK"}]}

        fake_session = MagicMock()
        fake_session.proxies = {}
        fake_session.get.side_effect = [
            requests.exceptions.SSLError("EOF occurred in violation of protocol (_ssl.c:1018) UNEXPECTED_EOF_WHILE_READING"),
            requests.exceptions.SSLError("SSL: UNEXPECTED_EOF_WHILE_READING"),
            ConnectionResetError("Connection reset by peer"),
            fake_ok_resp,
        ]

        sleeps = []
        with (
            patch.object(CMSClient, "_get_proxy_url", return_value="http://127.0.0.1:9080"),
            patch.object(CMSClient, "_build_session", return_value=fake_session),
            patch("src.sources.downloader.Downloader.reload_tor_circuit", return_value=True) as mock_tor,
            patch("src.sources.cms_client.time.sleep", side_effect=lambda s: sleeps.append(s)),
        ):
            data = CMSClient._fetch_url("https://cms.example.org/api.php?ac=detail&t=46")

        self.assertIsNotNone(data)
        self.assertEqual(data["list"][0]["vod_id"], 999)
        self.assertEqual(sleeps, [3, 6, 12])
        self.assertEqual(mock_tor.call_count, 3)

        # Kiểm chứng session build thật có gắn _ResilientTLSAdapter hỗ trợ OP_IGNORE_UNEXPECTED_EOF
        real_session = CMSClient._build_session(relaxed_tls=True)
        try:
            adapter = real_session.get_adapter("https://cms.example.org")
            self.assertIsInstance(adapter, _ResilientTLSAdapter)
        finally:
            real_session.close()


if __name__ == "__main__":
    unittest.main()
