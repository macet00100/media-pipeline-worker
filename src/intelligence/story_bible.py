import os
import re
import json
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional
from config.settings import STATE_DIR, Settings

def slugify(text: str) -> str:
    """Tạo slug an toàn cho đường dẫn thư mục."""
    text = re.sub(r"[^\w\s-]", "", text).strip().lower()
    return re.sub(r"[-\s]+", "_", text)[:50] or "unnamed_series"

class StoryBible:
    """
    Quản trị Hồ Sơ Mạch Truyện (Story Bible) cho từng bộ phim/series:
    - Lưu trữ tại: state/active_series/<series_id>/story_bible.json
    - character_glossary: Khóa cứng tên Hán-Việt nhân vật xuyên suốt các tập
    - rolling_summary: Tóm tắt mạch truyện gần nhất, tránh mâu thuẫn cốt truyện
    - episodes_record: Lịch sử diễn biến từng tập đã xử lý
    """

    def __init__(
        self,
        series_id: str,
        series_title: str = "",
        character_glossary: Optional[Dict[str, Any]] = None,
        rolling_summary: str = "",
        episode_history: Optional[List[Dict[str, Any]]] = None,
        key_relationships: Optional[Dict[str, str]] = None,
        metadata: Optional[Dict[str, Any]] = None
    ):
        self.series_id = slugify(series_id)
        self.series_title = series_title or series_id
        self.character_glossary: Dict[str, Dict[str, Any]] = character_glossary or {}
        self.chinese_name_registry: Dict[str, str] = metadata.get("chinese_name_registry", {}) if metadata else {}
        self.character_registry: Dict[str, Dict[str, str]] = (
            metadata.get("character_registry", {}) if metadata else {}
        ) or {}
        # Khôi phục từ character_glossary nếu đã có
        for k, v in self.character_glossary.items():
            if re.search(r"[\u4e00-\u9fff]", k) and isinstance(v, dict):
                hv = v.get("han_viet", "")
                if hv and k not in self.chinese_name_registry:
                    self.chinese_name_registry[k] = hv
        self.rolling_summary: str = rolling_summary or ""
        self.episode_history: List[Dict[str, Any]] = episode_history or []
        self.key_relationships: Dict[str, str] = key_relationships or {}
        self.metadata: Dict[str, Any] = metadata or {}
        self.metadata["chinese_name_registry"] = self.chinese_name_registry
        self.metadata["character_registry"] = self.character_registry
        self.created_at = datetime.now().isoformat()
        self.last_updated = self.created_at

    @property
    def series_dir(self) -> Path:
        """Thư mục lưu trữ active series."""
        path = STATE_DIR / "active_series" / self.series_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def file_path(self) -> Path:
        """Đường dẫn file story_bible.json."""
        return self.series_dir / "story_bible.json"

    @classmethod
    def load_or_create(cls, series_id: str, series_title: str = "") -> "StoryBible":
        """
        Tải Story Bible hiện có hoặc khởi tạo mới nếu chưa tồn tại.
        """
        safe_id = slugify(series_id)
        target_file = STATE_DIR / "active_series" / safe_id / "story_bible.json"

        if target_file.exists():
            try:
                with open(target_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    bible = cls(
                        series_id=data.get("series_id", safe_id),
                        series_title=data.get("series_title", series_title),
                        character_glossary=data.get("character_glossary", {}),
                        rolling_summary=data.get("rolling_summary", ""),
                        episode_history=data.get("episode_history", []),
                        key_relationships=data.get("key_relationships", {}),
                        metadata=data.get("metadata", {})
                    )
                    bible.created_at = data.get("created_at", bible.created_at)
                    bible.last_updated = data.get("last_updated", bible.last_updated)
                    return bible
            except Exception as e:
                print(f"[StoryBible] Cảnh báo lỗi đọc story_bible.json ({e}), khởi tạo lại.")

        new_bible = cls(series_id=safe_id, series_title=series_title)
        new_bible.save()
        return new_bible

    def save(self) -> str:
        """Ghi dữ liệu nguyên tử (atomic write) vào story_bible.json."""
        self.last_updated = datetime.now().isoformat()
        self.metadata["character_registry"] = self.character_registry
        data = {
            "series_id": self.series_id,
            "series_title": self.series_title,
            "character_glossary": self.character_glossary,
            "character_registry": self.character_registry,
            "rolling_summary": self.rolling_summary,
            "episode_history": self.episode_history,
            "key_relationships": self.key_relationships,
            "metadata": self.metadata,
            "created_at": self.created_at,
            "last_updated": self.last_updated
        }

        temp_path = self.file_path.with_suffix(".tmp")
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        temp_path.replace(self.file_path)
        return str(self.file_path)

    @staticmethod
    def _normalize_gender_and_pronoun(
        gender: str = "",
        pronoun: str = "",
        role: str = ""
    ) -> tuple[str, str]:
        """Chuẩn hóa giới tính (nam/nữ) và đại từ bắt buộc (anh/cô) để khóa cứng xuyên suốt các chương."""
        g_raw = (gender or "").strip().lower()
        p_raw = (pronoun or "").strip().lower()
        r_raw = (role or "").strip().lower()

        if any(k in g_raw for k in ("nữ", "nu", "female", "woman", "girl", "f")) or p_raw in ("cô", "nàng", "bà", "chị", "mẹ", "em gái"):
            g_norm = "nữ"
        elif any(k in g_raw for k in ("nam", "male", "man", "boy", "m")) or p_raw in ("anh", "hắn", "ông", "chàng", "gã", "bố", "cha"):
            g_norm = "nam"
        elif any(k in r_raw for k in ("nữ", "tiểu thư", "mẹ", "vợ", "công chúa", "hoàng hậu", "vương phi", "phu nhân", "chị", "em gái")):
            g_norm = "nữ"
        elif any(k in r_raw for k in ("nam", "tổng tài", "thiếu gia", "chồng", "hoàng đế", "vương gia", "thái tử", "cha", "bố", "ông")):
            g_norm = "nam"
        else:
            g_norm = ""

        if g_norm == "nữ":
            p_norm = p_raw if p_raw in ("cô", "bà", "nàng", "chị", "cô ta", "cô ấy") else "cô"
        elif g_norm == "nam":
            p_norm = p_raw if p_raw in ("anh", "ông", "hắn", "chàng", "anh ta", "anh ấy") else "anh"
        else:
            p_norm = p_raw
        return g_norm, p_norm

    def lock_character(
        self,
        char_key: str,
        han_viet: str,
        role: str = "",
        aliases: Optional[List[str]] = None,
        gender: str = "",
        pronoun: str = ""
    ) -> Dict[str, Any]:
        """
        Khóa cứng tên Hán-Việt, giới tính (nam/nữ), đại từ bắt buộc (anh/cô) và vai trò vào hồ sơ:
        - Khi nhân vật đã được chốt tên/giới tính ở chương trước, KHÓA CỨNG không cho phép đổi ở chương sau.
        """
        char_key_clean = (char_key or "").strip()
        han_viet_clean = (han_viet or "").strip()
        if not char_key_clean and not han_viet_clean:
            return {}
        if not han_viet_clean:
            han_viet_clean = char_key_clean
        if not char_key_clean:
            char_key_clean = han_viet_clean

        g_norm, p_norm = self._normalize_gender_and_pronoun(gender=gender, pronoun=pronoun, role=role)
        is_chinese = bool(re.search(r"[\u4e00-\u9fff]", char_key_clean))

        if is_chinese and char_key_clean in self.chinese_name_registry:
            canonical_name = self.chinese_name_registry[char_key_clean]
            entry = self.character_glossary.get(canonical_name, {
                "han_viet": canonical_name,
                "role": role.strip(),
                "aliases": [char_key_clean]
            })
            if han_viet_clean and han_viet_clean != canonical_name:
                entry.setdefault("aliases", [])
                if han_viet_clean not in entry["aliases"]:
                    entry["aliases"].append(han_viet_clean)
                self.character_glossary[han_viet_clean] = entry
            if not entry.get("role") and role.strip():
                entry["role"] = role.strip()
            if not entry.get("gender") and g_norm:
                entry["gender"] = g_norm
            if not entry.get("pronoun") and p_norm:
                entry["pronoun"] = p_norm
            self.character_glossary[canonical_name] = entry
            self._sync_registry_entry(canonical_name, entry.get("gender", g_norm), entry.get("pronoun", p_norm), entry.get("role", role.strip()))
            self.save()
            return entry

        # Nếu tên tiếng Việt đã tồn tại trong character_registry -> giữ nguyên giới tính/đại từ đã khóa trước đó
        existing_reg = self.character_registry.get(han_viet_clean, {})
        locked_gender = existing_reg.get("gender") or g_norm
        locked_pronoun = existing_reg.get("pronoun") or p_norm
        locked_role = existing_reg.get("role") or role.strip()

        if is_chinese:
            self.chinese_name_registry[char_key_clean] = han_viet_clean

        all_aliases = set(aliases or [])
        all_aliases.add(char_key_clean)

        entry = {
            "han_viet": han_viet_clean,
            "role": locked_role,
            "gender": locked_gender,
            "pronoun": locked_pronoun,
            "aliases": sorted(list(all_aliases))
        }
        self.character_glossary[han_viet_clean] = entry
        if char_key_clean != han_viet_clean:
            self.character_glossary[char_key_clean] = entry

        self._sync_registry_entry(han_viet_clean, locked_gender, locked_pronoun, locked_role)
        self.save()
        print(f"[StoryBible] Đã khóa cứng nhân vật: {char_key_clean} -> {han_viet_clean} (giới tính={locked_gender or '?'}, đại từ={locked_pronoun or '?'}, vai trò={locked_role})")
        return entry

    def _sync_registry_entry(self, name: str, gender: str = "", pronoun: str = "", role: str = "") -> None:
        clean_name = (name or "").strip()
        if not clean_name or re.search(r"[\u4e00-\u9fff]", clean_name):
            return
        cur = self.character_registry.get(clean_name, {})
        g_new = cur.get("gender") or gender
        p_new = cur.get("pronoun") or pronoun
        r_new = cur.get("role") or role
        if not g_new or not p_new:
            g_inf, p_inf = self._normalize_gender_and_pronoun(gender=g_new, pronoun=p_new, role=r_new)
            g_new = g_new or g_inf
            p_new = p_new or p_inf
        self.character_registry[clean_name] = {
            "name": clean_name,
            "gender": g_new,
            "pronoun": p_new,
            "role": r_new,
        }

    def add_character_mapping(self, orig: str, han_viet: Any, role: str = "", gender: str = "", pronoun: str = ""):
        """Alias cho lock_character (hỗ trợ cả value dạng string hoặc dict có gender/pronoun/role)."""
        if isinstance(han_viet, dict):
            hv_name = han_viet.get("han_viet") or han_viet.get("name") or orig
            return self.lock_character(
                char_key=orig,
                han_viet=str(hv_name),
                role=han_viet.get("role", role),
                aliases=han_viet.get("aliases"),
                gender=han_viet.get("gender", gender),
                pronoun=han_viet.get("pronoun", pronoun),
            )
        return self.lock_character(char_key=orig, han_viet=str(han_viet), role=role, gender=gender, pronoun=pronoun)

    def batch_lock_character_registry(self, registry_data: Any) -> Dict[str, Dict[str, str]]:
        """Khóa cứng bảng hồ sơ character_registry dạng {tên: {gender, pronoun, role}} từ kết quả Gemini."""
        if isinstance(registry_data, dict):
            for name_key, info in registry_data.items():
                if isinstance(info, dict):
                    hv = str(info.get("name") or info.get("han_viet") or name_key).strip()
                    self.lock_character(
                        char_key=str(name_key),
                        han_viet=hv,
                        role=str(info.get("role", "")),
                        gender=str(info.get("gender", "")),
                        pronoun=str(info.get("pronoun", "")),
                    )
                elif isinstance(info, str):
                    self.lock_character(char_key=str(name_key), han_viet=str(name_key), role=info)
        elif isinstance(registry_data, list):
            for info in registry_data:
                if not isinstance(info, dict):
                    continue
                hv = str(info.get("name") or info.get("han_viet") or "").strip()
                if hv:
                    self.lock_character(
                        char_key=hv,
                        han_viet=hv,
                        role=str(info.get("role", "")),
                        gender=str(info.get("gender", "")),
                        pronoun=str(info.get("pronoun", "")),
                    )
        return self.character_registry

    def batch_lock_characters(self, glossary_data: Dict[str, Any]):
        """Khóa cứng danh sách nhiều nhân vật cùng lúc."""
        for key, val in glossary_data.items():
            if isinstance(val, dict):
                han_viet = val.get("han_viet", key)
                role = val.get("role", "")
                aliases = val.get("aliases", [])
                gender = val.get("gender", "")
                pronoun = val.get("pronoun", "")
            else:
                han_viet = str(val)
                role = ""
                aliases = [key]
                gender = ""
                pronoun = ""
            self.lock_character(key, han_viet, role, aliases, gender=gender, pronoun=pronoun)

    def apply_glossary_to_text(self, text: str) -> str:
        """
        Chuẩn hóa văn bản kịch bản: Thay thế mọi tên biến thể/pinyin/dịch lệch
        thành tên Hán-Việt đã được khóa cứng (Canonical Replace).
        """
        if not text or not self.character_glossary:
            return text

        result = text
        replacement_pairs = []

        # 1. Từ chinese_name_registry sang tên đã khóa
        for zh, canonical in self.chinese_name_registry.items():
            replacement_pairs.append((zh, canonical))

        # 2. Từ các alias sang canonical
        for primary_name, info in self.character_glossary.items():
            han_viet = info.get("han_viet", primary_name)
            for alias in info.get("aliases", []):
                if alias and alias != han_viet:
                    replacement_pairs.append((alias, han_viet))

        # Ưu tiên chuỗi dài thay thế trước
        replacement_pairs.sort(key=lambda x: len(x[0]), reverse=True)
        seen = set()
        dedup_pairs = []
        for a, b in replacement_pairs:
            if (a, b) not in seen:
                seen.add((a, b))
                dedup_pairs.append((a, b))

        for alias, locked_name in dedup_pairs:
            if not alias or not locked_name:
                continue
            if re.search(r"[\u4e00-\u9fff]", alias):
                result = result.replace(alias, locked_name)
            else:
                pattern = r"(?<!\w)" + re.escape(alias) + r"(?!\w)"
                result = re.sub(pattern, locked_name, result, flags=re.IGNORECASE)

        return result

    def canonical_replace(self, text: str) -> str:
        """Alias cho apply_glossary_to_text."""
        return self.apply_glossary_to_text(text)

    def update_rolling_summary(
        self,
        new_events: str,
        episode_index: Optional[int] = None,
        max_words: int = 350
    ):
        """
        Cập nhật rolling summary tóm tắt mạch truyện gần nhất.
        Nếu quá dài, cô đọng lại để giữ đúng bối cảnh then chốt.
        """
        timestamp = datetime.now().isoformat()
        ep_label = f"Tập {episode_index}" if episode_index is not None else "Diễn biến mới"

        # Ghi log tập vào history
        self.episode_history.append({
            "episode": episode_index,
            "summary": new_events.strip(),
            "timestamp": timestamp
        })

        if not self.rolling_summary:
            self.rolling_summary = f"[{ep_label}]: {new_events.strip()}"
        else:
            self.rolling_summary += f"\n[{ep_label}]: {new_events.strip()}"

        # Kiểm tra độ dài từ
        words = self.rolling_summary.split()
        if len(words) > max_words:
            # Giữ lại các đoạn gần nhất
            lines = [l for l in self.rolling_summary.split("\n") if l.strip()]
            while len(" ".join(lines).split()) > max_words and len(lines) > 2:
                lines.pop(0)
            self.rolling_summary = "\n".join(lines)

        self.save()
        print(f"[StoryBible] Đã cập nhật rolling_summary cho series [{self.series_title}]")

    def format_prompt_context(self) -> str:
        """
        Xuất context Story Bible dạng markdown để nhúng vào prompt của Gemini,
        gồm bảng character_registry khóa cứng giới tính (nam/nữ), đại từ (anh/cô) và vai trò.
        """
        lines = [
            f"### [HỒ SƠ MẠCH TRUYỆN - STORY BIBLE: {self.series_title}]",
            "🔒 BẢNG HỒ SƠ NHÂN VẬT & GIỚI TÍNH ĐÃ KHÓA CỨNG (character_registry - BẮT BUỘC TUÂN THỦ 100%, CẤM ĐỔI TÊN/GIỚI TÍNH/XƯNG HÔ):"
        ]

        if self.character_registry:
            for name, reg in self.character_registry.items():
                gender_s = reg.get("gender") or "chưa rõ"
                pronoun_s = reg.get("pronoun") or ("cô" if gender_s == "nữ" else ("anh" if gender_s == "nam" else "tên riêng"))
                role_s = reg.get("role") or "Nhân vật"
                lines.append(f"- **{name}**: giới tính `{gender_s}` | đại từ bắt buộc: **`{pronoun_s}`** | vai trò: {role_s}")

        if self.chinese_name_registry:
            for zh, canonical in self.chinese_name_registry.items():
                info = self.character_glossary.get(canonical, {})
                reg = self.character_registry.get(canonical, {})
                role = reg.get("role") or info.get("role", "Nhân vật")
                gender_s = reg.get("gender") or info.get("gender", "")
                pronoun_s = reg.get("pronoun") or info.get("pronoun", "")
                extra = f" | {gender_s} | gọi bằng '{pronoun_s}'" if gender_s and pronoun_s else ""
                lines.append(f"- **{zh}** ➔ **{canonical}** ({role}{extra})")
        elif not self.character_registry:
            unique_chars = {}
            for k, v in self.character_glossary.items():
                hv = v.get("han_viet", k) if isinstance(v, dict) else str(v)
                if hv not in unique_chars:
                    unique_chars[hv] = v

            if unique_chars:
                for hv, info in unique_chars.items():
                    role = info.get("role", "Nhân vật") if isinstance(info, dict) else "Nhân vật"
                    lines.append(f"- **{hv}** [{role}]")
            else:
                lines.append("- (Chưa có nhân vật nào bị khóa, hãy dịch chuẩn Hán-Việt kèm character_registry rõ nam/nữ ở tập đầu tiên)")

        lines.append(
            "- ⚠️ QUY TẮC XƯNG HÔ BẮT BUỘC: Nhân vật đã khóa giới tính `nữ` chỉ dùng đại từ `'cô'`/`'nàng'`/`'bà'`, nhân vật `nam` chỉ dùng `'anh'`/`'ông'`/`'hắn'`. "
            "CẤM tuyệt đối gọi nữ thành 'anh' hoặc lặp tên cùng một người kiểu 'A và A', 'A nói với A'!"
        )

        lines.append("\n### [MẠCH TRUYỆN GẦN NHẤT (ROLLING SUMMARY)]:")
        if self.rolling_summary:
            lines.append(self.rolling_summary)
        else:
            lines.append("(Bắt đầu tập đầu tiên)")

        return "\n".join(lines)

    def extract_and_lock_with_gemini(self, synopsis: str) -> Dict[str, Any]:
        """
        Sử dụng Gemini API để tự động trích xuất danh sách nhân vật,
        dịch sang tên Hán-Việt chuẩn kèm giới tính (nam/nữ) & đại từ (anh/cô) và khóa cứng vào glossary.
        """
        if not synopsis:
            return self.character_glossary

        prompt = (
            f"Bạn là chuyên gia chuyển ngữ phim truyền hình và đoản kịch Trung Quốc.\n"
            f"Hãy đọc nội dung sau và trích xuất danh sách nhân vật chính, "
            f"dịch chính xác sang tên Hán-Việt chuẩn mực kèm giới tính ('nam' hoặc 'nữ') và đại từ bắt buộc ('anh' hoặc 'cô'):\n\n"
            f"'{synopsis}'\n\n"
            "Trả về JSON định dạng:\n"
            "{\n"
            "  \"characters\": [\n"
            "    {\"han_viet\": \"Tên Hán-Việt chuẩn\", \"gender\": \"nữ\", \"pronoun\": \"cô\", \"role\": \"Vai trò chính\", \"aliases\": [\"tên gốc\", \"biệt danh\"]}\n"
            "  ]\n"
            "}"
        )

        try:
            from src.intelligence.review_writer import ReviewWriter
            data = ReviewWriter._call_gemini_json(prompt)
            if data and "characters" in data:
                for c in data["characters"]:
                    self.lock_character(
                        char_key=c.get("han_viet", ""),
                        han_viet=c.get("han_viet", ""),
                        role=c.get("role", ""),
                        aliases=c.get("aliases", []),
                        gender=c.get("gender", ""),
                        pronoun=c.get("pronoun", "")
                    )
                return self.character_glossary
        except Exception as e:
            print(f"[StoryBible] Không thể gọi Gemini trích xuất nhân vật: {e}")

        # Fallback heuristic: Tách các cụm từ phổ biến
        return self.character_glossary
