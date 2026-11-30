import os
import ssl
import time
import json
import urllib.request
import urllib.parse
import urllib.error
from typing import Dict, Any, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter

from config.settings import Settings
from src.state.state_manager import StateManager


class _ResilientTLSAdapter(HTTPAdapter):
    """HTTPAdapter với SSLContext chịu lỗi ngắt TLS thiếu close_notify (OpenSSL 3 UNEXPECTED_EOF_WHILE_READING)."""

    def __init__(self, ssl_context: ssl.SSLContext, *args, **kwargs):
        self._ssl_context = ssl_context
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs["ssl_context"] = self._ssl_context
        return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        proxy_kwargs["ssl_context"] = self._ssl_context
        return super().proxy_manager_for(proxy, **proxy_kwargs)


class CMSClient:
    """
    Client kết nối chuẩn MacCMS API (Lượng Tử & Phi Phàm)
    có cơ chế retry TLS/Tor (3s -> 6s -> 12s), tự động chuyển đổi dự phòng (failover) và lọc danh sách đen.
    """

    RETRY_BACKOFF_SECONDS: Tuple[int, ...] = (3, 6, 12)

    VIRAL_KEYWORDS = [
        "打脸", "豪门", "总裁", "婆媳", "千金", "真假千金", "重回", "重生",
        "逆袭", "清醒", "战神", "神医", "分家", "背叛", "大权", "首富", "闪婚"
    ]

    @classmethod
    def get_sources_config(cls) -> List[Dict[str, Any]]:
        return [
            {
                "id": "lz",
                "name": "Lượng Tử (Quantum)",
                "api_url": Settings.LZ_API_URL,
                "type_id": 46
            },
            {
                "id": "ff",
                "name": "Phi Phàm (FFZY)",
                "api_url": Settings.FF_API_URL,
                "type_id": 36
            }
        ]

    @classmethod
    def _create_request(cls, url: str) -> urllib.request.Request:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*"
        }
        return urllib.request.Request(url, headers=headers)

    @classmethod
    def _get_proxy_url(cls) -> Optional[str]:
        proxy = (
            getattr(Settings, "HTTP_PROXY", None)
            or os.getenv("http_proxy")
            or os.getenv("HTTP_PROXY")
            or os.getenv("https_proxy")
            or os.getenv("HTTPS_PROXY")
        )
        if proxy and str(proxy).strip():
            return str(proxy).strip()
        return None

    @classmethod
    def _build_session(cls, relaxed_tls: bool = False) -> requests.Session:
        """Khởi tạo requests.Session với TLS adapter ổn định qua Tor/CDN."""
        ctx = ssl.create_default_context()
        # Chống lỗi OpenSSL 3 STRICT EOF khi server Trung Quốc/Tor đóng kết nối thiếu close_notify
        ctx.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        if relaxed_tls:
            try:
                ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
            except ssl.SSLError:
                pass

        session = requests.Session()
        adapter = _ResilientTLSAdapter(ctx)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        return session

    @classmethod
    def _fetch_url(cls, url: str, timeout: int = 15) -> Optional[Dict[str, Any]]:
        """
        Tải JSON từ MacCMS API qua requests.Session + TLS fallback adapter,
        tự động xoay mạch Tor (nếu đi qua proxy) và retry tối đa 3 lần (backoff 3s -> 6s -> 12s).
        """
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Connection": "close",
        }
        proxy_url = cls._get_proxy_url()
        proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
        max_retries = len(cls.RETRY_BACKOFF_SECONDS)

        for attempt in range(max_retries + 1):
            session = cls._build_session(relaxed_tls=(attempt >= 2))
            if proxies:
                session.proxies.update(proxies)
            try:
                resp = session.get(url, headers=headers, timeout=timeout)
                if resp.status_code in (403, 429) or resp.status_code >= 500:
                    raise requests.exceptions.ConnectionError(f"http_status_{resp.status_code}")
                resp.raise_for_status()
                return resp.json()
            except (
                requests.exceptions.SSLError,
                requests.exceptions.ProxyError,
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                ssl.SSLError,
                urllib.error.URLError,
                ConnectionResetError,
                OSError,
                json.JSONDecodeError,
                ValueError,
            ) as e:
                print(f"[CMSClient] Lỗi kết nối {url} (lần {attempt + 1}/{max_retries + 1}): {e}")
                if attempt < max_retries:
                    delay = cls.RETRY_BACKOFF_SECONDS[attempt]
                    if proxy_url:
                        try:
                            from src.sources.downloader import Downloader
                            Downloader.reload_tor_circuit()
                        except Exception:
                            pass
                    print(f"[CMSClient] ⏳ Đợi {delay}s rồi thử lại kết nối CMS API...")
                    time.sleep(delay)
                    continue
                return None
            finally:
                try:
                    session.close()
                except Exception:
                    pass
        return None

    @classmethod
    def fetch_candidates(cls, limit: int = 10, preferred_source: Optional[str] = None) -> List[Dict[str, Any]]:
        """Quét tìm các ứng viên phim vi kịch mới nhất với cơ chế failover."""
        ignored_ids = StateManager.get_ignored_ids()
        blacklist = Settings.load_blacklist()
        copyright_risks = [k.lower() for k in blacklist.get("copyright_high_risk", [])]

        sources = cls.get_sources_config()
        if preferred_source:
            sources.sort(key=lambda s: 0 if s["id"] == preferred_source else 1)

        candidates = []

        for src in sources:
            src_id = src["id"]
            src_name = src["name"]
            api_url = src["api_url"]
            print(f"[CMSClient] Đang quét trạm [{src_name}]...")

            data = cls._fetch_url(api_url)
            if not data or "list" not in data:
                print(f"[CMSClient] Trạm [{src_name}] không phản hồi -> Chuyển sang trạm dự phòng tiếp theo.")
                continue

            items = data.get("list", [])
            print(f"[CMSClient] Nhận {len(items)} phim từ [{src_name}].")

            for item in items:
                vod_id = str(item.get("vod_id", "")).strip()
                vod_name = item.get("vod_name", "").strip()
                vod_pic = item.get("vod_pic", "").strip()
                play_url = item.get("vod_play_url", "").strip()
                vod_time = item.get("vod_time", "")

                if not vod_id or not vod_name:
                    continue

                movie_id = f"{src_id}_{vod_id}"
                if movie_id in ignored_ids:
                    continue

                # Kiểm tra danh sách đen bản quyền
                title_lower = vod_name.lower()
                if any(risk in title_lower for risk in copyright_risks):
                    print(f"[CMSClient] Bỏ qua [{vod_name}] do nằm trong danh sách đen bản quyền.")
                    StateManager.mark_failed(movie_id, "copyright_blacklisted", vod_name)
                    continue

                # Bóc tách link m3u8 direct (ưu tiên lzm3u8, loại bỏ 100% link /share/)
                play_from = item.get("vod_play_from", "") or ""
                m3u8_groups = cls._extract_m3u8_groups(play_url, play_from)
                if not m3u8_groups:
                    continue

                # Tính điểm viral kịch tính
                score = 0
                for kw in cls.VIRAL_KEYWORDS:
                    if kw in vod_name:
                        score += 15

                candidates.append({
                    "id": movie_id,
                    "vod_id": vod_id,
                    "source_id": src_id,
                    "source_name": src_name,
                    "title": vod_name,
                    "poster_url": vod_pic,
                    "m3u8_groups": m3u8_groups,
                    "updated_time": vod_time,
                    "score": score
                })

            if len(candidates) >= limit:
                break

        # Sắp xếp điểm cao lên đầu
        candidates.sort(key=lambda x: x["score"], reverse=True)
        return candidates[:limit]

    @classmethod
    def _extract_m3u8_groups(cls, play_url: str, play_from: str = "") -> List[str]:
        """
        Trích xuất danh sách link phát chuẩn direct .m3u8 từ chuỗi vod_play_url và vod_play_from.
        - Ưu tiên nhóm player 'lzm3u8' (Lượng Tử direct m3u8) hoặc player có 'm3u8'.
        - Tuyệt đối loại bỏ mọi URL chứa '/share/' hoặc không có '.m3u8'.
        """
        if not play_url:
            return []

        from_list = [f.strip() for f in play_from.split("$$$")] if play_from else []
        url_groups_raw = play_url.split("$$$")

        parsed_groups: List[Tuple[str, List[str]]] = []

        for idx, grp in enumerate(url_groups_raw):
            player_name = from_list[idx].lower() if idx < len(from_list) else ""
            urls = []
            for ep in grp.split("#"):
                # Tuyệt đối loại bỏ URL dạng /share/...
                if "/share/" in ep.lower():
                    continue
                if ".m3u8" in ep.lower():
                    for part in ep.split("$"):
                        part = part.strip()
                        if part.startswith("http") and ".m3u8" in part.lower() and "/share/" not in part.lower():
                            urls.append(part)
                            break
            if urls:
                parsed_groups.append((player_name, urls))

        if not parsed_groups:
            return []

        # 1. Ưu tiên player có tên 'lzm3u8' (Lượng Tử direct m3u8 chuẩn nhất)
        for p_name, urls in parsed_groups:
            if "lzm3u8" in p_name:
                return urls

        # 2. Ưu tiên player có chữ 'm3u8' trong tên
        for p_name, urls in parsed_groups:
            if "m3u8" in p_name:
                return urls

        # 3. Ưu tiên nhóm có link chứa index.m3u8 hoặc /202...
        for _, urls in parsed_groups:
            if any("/202" in u or "index.m3u8" in u or "mixed" in u for u in urls):
                return urls

        # 4. Trả về nhóm đầu tiên còn lại (đều đã được lọc sạch .m3u8, không có /share/)
        return parsed_groups[0][1]
