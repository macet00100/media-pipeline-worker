import os
import re
import json
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple, Union
from config.settings import STATE_DIR, Settings

# Các cặp âm Hán-Việt hay bị phiên âm/trôi lệch giữa các chương
_HAN_VIET_CONFUSION_PAIRS = {
    frozenset(("chu", "chau")),
    frozenset(("trieu", "trieu")),
    frozenset(("quat", "khoat")),
    frozenset(("quat", "khac")),
    frozenset(("khoat", "khac")),
    frozenset(("tham", "tham")),
    frozenset(("ngon", "nguyen")),
    frozenset(("van", "van")),
    frozenset(("to", "to")),
    frozenset(("lam", "lam")),
    frozenset(("tran", "tram")),
    frozenset(("ly", "li")),
    frozenset(("duong", "duong")),
    frozenset(("luc", "loc")),
    frozenset(("tieu", "tieu")),
    frozenset(("mo", "mac")),
    frozenset(("ninh", "linh")),
}

_NON_NAME_PREFIXES = {
    "khi", "sau", "trong", "nhưng", "tuy", "nếu", "vì", "lúc", "ngay", "cuối",
    "đầu", "còn", "cả", "một", "hai", "không", "chính", "người", "anh", "cô",
    "ông", "bà", "hắn", "nàng", "thư", "ký", "tổng", "tài", "bác", "sĩ",
    "cảnh", "sát", "giám", "đốc", "tiểu", "phu", "nhân", "chào", "mừng",
    "tại", "vừa", "đang", "rồi", "bỗng", "chỉ", "đến", "trước", "giữa",
}


def _strip_vi_accents(text: str) -> str:
    """Bỏ dấu tiếng Việt về ASCII thường để so sánh âm tiết Hán-Việt."""
    s = (text or "").lower().replace("đ", "d")
    s = unicodedata.normalize("NFD", s)
    return "".join(ch for ch in s if unicodedata.category(ch) != "Mn")


def _edit_distance_le1(a: str, b: str) -> bool:
    """Kiểm tra khoảng cách Levenshtein <= 1 giữa 2 chuỗi ASCII."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        return sum(1 for x, y in zip(a, b) if x != y) <= 1
    short_s, long_s = (a, b) if la < lb else (b, a)
    i = j = diffs = 0
    while i < len(short_s) and j < len(long_s):
        if short_s[i] == long_s[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
    return True


def _syllable_drift_distance(w1: str, w2: str) -> float:
    """Đo độ lệch giữa 2 âm tiết tên riêng Hán-Việt (0.0 = trùng khớp, <= 0.8 = biến thể gần)."""
    if w1.lower() == w2.lower():
        return 0.0
    b1 = _strip_vi_accents(w1)
    b2 = _strip_vi_accents(w2)
    if b1 == b2:
        return 0.5
    if frozenset((b1, b2)) in _HAN_VIET_CONFUSION_PAIRS:
        return 0.6
    if len(b1) >= 3 and len(b2) >= 3 and b1[0] == b2[0] and _edit_distance_le1(b1, b2):
        return 0.8
    return 2.0


def normalize_character_names(
    text: str,
    story_bible_or_names: Any,
) -> str:
    """
    Hậu xử lý chuẩn hóa tên nhân vật Hán-Việt trong kịch bản trước khi đưa sang TTS & .ass:
    - Đối chiếu các cụm tên riêng (2-4 từ viết hoa) với danh sách tên chuẩn đã khóa.
    - Sửa tự động biến thể lệch nhẹ 1 âm/dấu hoặc nhầm cặp Hán-Việt phổ biến
      (VD: 'Châu Lan' -> 'Chu Lan', 'Triệu Khoát'/'Triệu Khắc' -> 'Triệu Quát',
      'Cố Ngôn Thầm'/'Cố Ngôn Thăm' -> 'Cố Ngôn Thâm').
    - An toàn tuyệt đối: không sửa từ thường hoặc tên nhân vật hoàn toàn khác.
    """
    if not text or not story_bible_or_names:
        return text

    canonical_names: List[str] = []
    if isinstance(story_bible_or_names, list):
        for item in story_bible_or_names:
            if isinstance(item, dict) and item.get("name"):
                canonical_names.append(str(item["name"]).strip())
            elif isinstance(item, str) and item.strip():
                canonical_names.append(item.strip())
    elif isinstance(story_bible_or_names, dict):
        chars = story_bible_or_names.get("characters")
        if isinstance(chars, list):
            for c in chars:
                if isinstance(c, dict) and c.get("name"):
                    canonical_names.append(str(c["name"]).strip())
        reg = story_bible_or_names.get("character_registry")
        if isinstance(reg, dict):
            for k in reg.keys():
                if str(k).strip():
                    canonical_names.append(str(k).strip())
    else:
        reg = getattr(story_bible_or_names, "character_registry", None)
        if isinstance(reg, dict):
            for k in reg.keys():
                if str(k).strip():
                    canonical_names.append(str(k).strip())
        chars = getattr(story_bible_or_names, "characters", None)
        if isinstance(chars, list):
            for c in chars:
                if isinstance(c, dict) and c.get("name"):
                    canonical_names.append(str(c["name"]).strip())

    # Lọc tên chuẩn hợp lệ (2-4 từ, không chứa chữ Hán), bỏ trùng
    seen_c = set()
    valid_canonicals: List[Tuple[str, List[str]]] = []
    for nm in canonical_names:
        if not nm or nm in seen_c or re.search(r"[\u4e00-\u9fff]", nm):
            continue
        parts = nm.split()
        if 2 <= len(parts) <= 4:
            seen_c.add(nm)
            valid_canonicals.append((nm, parts))

    if not valid_canonicals:
        return text

    canonical_exact_set = {nm for nm, _ in valid_canonicals}
    by_len: Dict[int, List[Tuple[str, List[str]]]] = {}
    for nm, parts in valid_canonicals:
        by_len.setdefault(len(parts), []).append((nm, parts))

    # Tìm mọi chuỗi từ viết hoa liền nhau trong văn bản
    cap_word = r"[A-ZÀÁÂÃÈÉÊÌÍÒÓÔÕÙÚĂĐĨŨƠƯẠẢẤẦẨẪẬẮẰẲẴẶẸẺẼẾỀỂỄỆỈỊỌỎỐỒỔỖỘỚỜỞỠỢỤỦỨỪỬỮỰỲỴÝỶỸ][a-zàáâãèéêìíòóôõùúăđĩũơưạảấầẨẪẬắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵýỷỹ]+"
    span_pattern = re.compile(rf"(?<!\w)({cap_word}(?:\s+{cap_word}){{1,4}})(?!\w)")

    def _match_best_canonical(words: List[str]) -> Optional[str]:
        n = len(words)
        phrase = " ".join(words)
        if phrase in canonical_exact_set:
            return None
        candidates = by_len.get(n, [])
        if not candidates:
            return None

        best_name: Optional[str] = None
        best_score = 999.0
        tie = False

        for cname, cparts in candidates:
            dists = [_syllable_drift_distance(w, cw) for w, cw in zip(words, cparts)]
            if any(d >= 2.0 for d in dists):
                continue
            exact_cnt = sum(1 for d in dists if d == 0.0)
            total_d = sum(dists)
            if n == 2:
                # Tên 2 từ: bắt buộc trùng khớp ít nhất 1 âm tiết và âm còn lại lệch <= 0.8
                if exact_cnt < 1 or max(dists) > 0.8:
                    continue
            else:
                # Tên 3-4 từ: họ (từ đầu) khớp gần <= 0.6, ít nhất n-1 âm khớp gần, tổng lệch <= 1.0
                if dists[0] > 0.6 or exact_cnt < n - 1 or total_d > 1.0:
                    continue

            if total_d < best_score - 1e-6:
                best_score = total_d
                best_name = cname
                tie = False
            elif abs(total_d - best_score) <= 1e-6:
                tie = True

        return None if tie else best_name

    def _replace_span(match: re.Match) -> str:
        raw_span = match.group(1)
        words = raw_span.split()
        # Thử khớp từ cửa sổ dài nhất (4 -> 2) để không bị tiền tố đầu câu/chức danh che mất tên
        i = 0
        out_words: List[str] = []
        while i < len(words):
            matched = False
            for win in (4, 3, 2):
                if i + win > len(words):
                    continue
                sub = words[i:i + win]
                # Nếu toàn bộ cụm bắt đầu bằng từ chức năng/chức danh mà không phải tên đã khóa -> bỏ qua cửa sổ này
                if sub[0].lower() in _NON_NAME_PREFIXES and " ".join(sub) not in canonical_exact_set:
                    # Vẫn cho phép nếu từ đầu nằm trong danh sách họ của canonical
                    first_low = sub[0].lower()
                    if not any(cp[0].lower() == first_low for _, cp in by_len.get(win, [])):
                        continue
                rep = _match_best_canonical(sub)
                if rep:
                    out_words.append(rep)
                    i += win
                    matched = True
                    break
                if " ".join(sub) in canonical_exact_set:
                    out_words.extend(sub)
                    i += win
                    matched = True
                    break
            if not matched:
                out_words.append(words[i])
                i += 1
        return " ".join(out_words)

    return span_pattern.sub(_replace_span, text)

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
        self.last_chapter_ending: str = (
            metadata.get("last_chapter_ending", "") if metadata else ""
        ) or ""
        self.episode_history: List[Dict[str, Any]] = episode_history or []
        self.key_relationships: Dict[str, str] = key_relationships or {}
        self.metadata: Dict[str, Any] = metadata or {}
        self.metadata["chinese_name_registry"] = self.chinese_name_registry
        self.metadata["character_registry"] = self.character_registry
        self.metadata["last_chapter_ending"] = self.last_chapter_ending
        self.created_at = datetime.now().isoformat()
        self.last_updated = self.created_at

    @property
    def characters(self) -> List[Dict[str, str]]:
        """Danh sách nhân vật chuẩn hóa {name, gender_pronoun, role, alignment, status}."""
        out: List[Dict[str, str]] = []
        for name, reg in self.character_registry.items():
            out.append({
                "name": reg.get("name") or name,
                "gender_pronoun": reg.get("gender_pronoun") or reg.get("pronoun") or "",
                "role": reg.get("role") or "",
                "alignment": reg.get("alignment") or "trung lập",
                "status": reg.get("status") or "còn sống",
            })
        return out

    @staticmethod
    def _normalize_alignment(alignment: str = "", role: str = "") -> str:
        """Chuẩn hóa phe nhân vật về 1 trong 3 giá trị: chính diện | phản diện | trung lập."""
        a_raw = (alignment or "").strip().lower()
        r_raw = (role or "").strip().lower()
        if any(k in a_raw for k in ("phản diện", "phan dien", "ác", "chủ mưu", "villain", "antagonist")):
            return "phản diện"
        if any(k in a_raw for k in ("chính diện", "chinh dien", "nạn nhân", "thiện", "protagonist", "hero")):
            return "chính diện"
        if any(k in a_raw for k in ("trung lập", "trung lap", "neutral")):
            return "trung lập"
        if any(k in r_raw for k in ("phản diện", "ác nữ", "kẻ thù", "chủ mưu", "tiểu tam", "trà xanh", "kẻ hại")):
            return "phản diện"
        if any(k in r_raw for k in ("nữ chính", "nam chính", "vợ hiền", "nạn nhân", "chính diện")):
            return "chính diện"
        return ""

    @staticmethod
    def _normalize_status(status: str = "") -> str:
        s_raw = (status or "").strip().lower()
        if not s_raw:
            return ""
        if any(k in s_raw for k in ("đã chết", "da chet", "qua đời", "tử vong", "chết", "dead")):
            return "đã chết"
        if any(k in s_raw for k in ("mất tích", "mat tich", "missing")):
            return "mất tích"
        if any(k in s_raw for k in ("bị bắt", "bi bat", "vào tù", "arrested")):
            return "bị bắt"
        if any(k in s_raw for k in ("còn sống", "con song", "sống", "alive")):
            return "còn sống"
        return status.strip()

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
        self.metadata["last_chapter_ending"] = self.last_chapter_ending
        data = {
            "series_id": self.series_id,
            "series_title": self.series_title,
            "character_glossary": self.character_glossary,
            "character_registry": self.character_registry,
            "characters": self.characters,
            "rolling_summary": self.rolling_summary,
            "last_chapter_ending": self.last_chapter_ending,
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
        pronoun: str = "",
        alignment: str = "",
        status: str = "",
    ) -> Dict[str, Any]:
        """
        Khóa cứng tên Hán-Việt, giới tính (nam/nữ), đại từ bắt buộc (anh/cô), vai trò và phe (alignment):
        - Khi nhân vật đã được chốt ở chương trước, KHÓA CỨNG tên chuẩn, giới tính, đại từ, role và alignment.
        - Từ chương 2+, chỉ cho phép cập nhật `status` (VD: 'còn sống' -> 'đã chết', không hồi sinh người đã chết).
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
        a_norm = self._normalize_alignment(alignment=alignment, role=role)
        s_norm = self._normalize_status(status=status)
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
            if not entry.get("alignment") and a_norm:
                entry["alignment"] = a_norm
            self.character_glossary[canonical_name] = entry
            self._sync_registry_entry(
                canonical_name,
                entry.get("gender", g_norm),
                entry.get("pronoun", p_norm),
                entry.get("role", role.strip()),
                alignment=a_norm,
                status=s_norm,
            )
            self.save()
            return entry

        # Nếu tên biến thể gần khớp với 1 nhân vật đã khóa -> ánh xạ về tên chuẩn đã khóa, không tạo tên trôi mới
        if not is_chinese and self.character_registry and han_viet_clean not in self.character_registry:
            norm_match = normalize_character_names(han_viet_clean, self)
            if norm_match in self.character_registry:
                canonical_name = norm_match
                entry = self.character_glossary.get(canonical_name, {"han_viet": canonical_name, "aliases": []})
                entry.setdefault("aliases", [])
                if han_viet_clean not in entry["aliases"]:
                    entry["aliases"].append(han_viet_clean)
                self.character_glossary[han_viet_clean] = entry
                self._sync_registry_entry(
                    canonical_name,
                    gender=g_norm,
                    pronoun=p_norm,
                    role=role.strip(),
                    alignment=a_norm,
                    status=s_norm,
                )
                self.save()
                return entry

        # Nếu tên tiếng Việt đã tồn tại trong character_registry -> giữ nguyên giới tính/đại từ/role/alignment đã khóa
        existing_reg = self.character_registry.get(han_viet_clean, {})
        locked_gender = existing_reg.get("gender") or g_norm
        locked_pronoun = existing_reg.get("pronoun") or p_norm
        locked_role = existing_reg.get("role") or role.strip()
        locked_alignment = existing_reg.get("alignment") or a_norm or "trung lập"

        if is_chinese:
            self.chinese_name_registry[char_key_clean] = han_viet_clean

        all_aliases = set(aliases or [])
        all_aliases.add(char_key_clean)

        entry = {
            "han_viet": han_viet_clean,
            "role": locked_role,
            "gender": locked_gender,
            "pronoun": locked_pronoun,
            "alignment": locked_alignment,
            "aliases": sorted(list(all_aliases))
        }
        self.character_glossary[han_viet_clean] = entry
        if char_key_clean != han_viet_clean:
            self.character_glossary[char_key_clean] = entry

        self._sync_registry_entry(
            han_viet_clean,
            locked_gender,
            locked_pronoun,
            locked_role,
            alignment=locked_alignment,
            status=s_norm,
        )
        self.save()
        print(
            f"[StoryBible] Đã khóa cứng nhân vật: {char_key_clean} -> {han_viet_clean} "
            f"(giới tính={locked_gender or '?'}, đại từ={locked_pronoun or '?'}, "
            f"phe={locked_alignment}, trạng thái={self.character_registry.get(han_viet_clean, {}).get('status', 'còn sống')}, vai trò={locked_role})"
        )
        return entry

    def _sync_registry_entry(
        self,
        name: str,
        gender: str = "",
        pronoun: str = "",
        role: str = "",
        alignment: str = "",
        status: str = "",
    ) -> None:
        clean_name = (name or "").strip()
        if not clean_name or re.search(r"[\u4e00-\u9fff]", clean_name):
            return
        cur = self.character_registry.get(clean_name, {})
        g_new = cur.get("gender") or gender
        p_new = cur.get("pronoun") or pronoun
        r_new = cur.get("role") or role
        # Alignment đã khóa (chính diện / phản diện) tuyệt đối không bị ghi đè đảo ngược
        cur_align = cur.get("alignment", "")
        if cur_align in ("chính diện", "phản diện"):
            a_new = cur_align
        else:
            a_new = alignment or cur_align or "trung lập"

        # Status được phép cập nhật tiến triển (VD: còn sống -> đã chết), nhưng cấm hồi sinh người đã chết
        cur_status = cur.get("status", "")
        if cur_status == "đã chết":
            s_new = "đã chết"
        else:
            s_new = status or cur_status or "còn sống"

        if not g_new or not p_new:
            g_inf, p_inf = self._normalize_gender_and_pronoun(gender=g_new, pronoun=p_new, role=r_new)
            g_new = g_new or g_inf
            p_new = p_new or p_inf
        self.character_registry[clean_name] = {
            "name": clean_name,
            "gender": g_new,
            "pronoun": p_new,
            "gender_pronoun": p_new,
            "role": r_new,
            "alignment": a_new,
            "status": s_new,
        }

    def update_last_chapter_ending(self, ending_summary: str) -> None:
        """Cập nhật tóm tắt 1-2 câu trạng thái kết thúc chính xác của chương vừa xong."""
        clean_end = (ending_summary or "").strip()
        if clean_end:
            self.last_chapter_ending = clean_end
            self.metadata["last_chapter_ending"] = clean_end
            self.save()

    def to_continuity_snapshot(self) -> Dict[str, Any]:
        """Xuất snapshot gọn nhẹ để lưu vào progress_data (resume không mất Story Bible)."""
        return {
            "characters": self.characters,
            "character_registry": self.character_registry,
            "last_chapter_ending": self.last_chapter_ending,
            "rolling_summary": self.rolling_summary,
        }

    def restore_continuity_snapshot(self, snapshot: Optional[Dict[str, Any]]) -> None:
        """Khôi phục trạng thái Story Bible từ progress_data khi resume giữa chừng."""
        if not isinstance(snapshot, dict):
            return
        if snapshot.get("character_registry"):
            self.batch_lock_character_registry(snapshot["character_registry"])
        elif snapshot.get("characters"):
            self.batch_lock_character_registry(snapshot["characters"])
        if snapshot.get("last_chapter_ending") and not self.last_chapter_ending:
            self.last_chapter_ending = str(snapshot["last_chapter_ending"]).strip()
            self.metadata["last_chapter_ending"] = self.last_chapter_ending
        if snapshot.get("rolling_summary") and not self.rolling_summary:
            self.rolling_summary = str(snapshot["rolling_summary"]).strip()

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
        """Khóa cứng bảng hồ sơ character_registry dạng {tên: {gender, pronoun, role, alignment, status}}."""
        if isinstance(registry_data, dict):
            for name_key, info in registry_data.items():
                if isinstance(info, dict):
                    hv = str(info.get("name") or info.get("han_viet") or name_key).strip()
                    self.lock_character(
                        char_key=str(name_key),
                        han_viet=hv,
                        role=str(info.get("role", "")),
                        gender=str(info.get("gender", "")),
                        pronoun=str(info.get("pronoun") or info.get("gender_pronoun") or ""),
                        alignment=str(info.get("alignment", "")),
                        status=str(info.get("status", "")),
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
                        pronoun=str(info.get("pronoun") or info.get("gender_pronoun") or ""),
                        alignment=str(info.get("alignment", "")),
                        status=str(info.get("status", "")),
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
