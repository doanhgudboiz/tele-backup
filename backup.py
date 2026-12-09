#!/usr/bin/env python3
"""
tele-backup — tự động gửi file mới trong máy lên Telegram để không mất file,
kèm phân loại theo category do bạn tự tạo (mỗi category = 1 folder trên máy + 1 topic trên Telegram).

Luồng chính:
  • File mới trong inbox_dirs (Downloads, Desktop…):
      1. Kiểm tra file đã có sẵn ở chỗ khác trên máy chưa → có thì báo vị trí + nút mở thư mục.
      2. Khớp luật "auto" của category nào thì tự chuyển vào folder đó và gửi lên topic đó.
      3. Không thì gửi lên topic "📥 Cần phân loại" kèm nút chọn category. Bấm nút →
         file được chuyển vào folder category và bản backup được chuyển sang topic tương ứng.
  • File mới trong folder category → gửi thẳng lên topic của category.
  • File mới trong watch_dirs → gửi lên topic "🗂 Chung".

Lệnh:
  python backup.py                    chạy liên tục
  python backup.py --once             quét 1 lần (và xử lý các nút đã bấm) rồi thoát
  python backup.py --get-chat-id      in chat_id của nhóm/chat
  python backup.py --test             tạo topic + gửi tin thử vào từng topic
  python backup.py --status           xem đã backup những gì
  python backup.py --upload-existing  thư mục chưa quét lần nào: gửi luôn cả file có sẵn

Chỉ dùng thư viện chuẩn của Python 3.8+, không cần pip install gì.
"""
from __future__ import annotations

import argparse
import configparser
import fnmatch
import glob
import hashlib
import http.client
import json
import logging
import math
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace

if sys.version_info < (3, 8):
    sys.exit("Cần Python 3.8 trở lên.")

BASE_DIR = Path(__file__).resolve().parent
STATE_DB = BASE_DIR / "state.db"
LOG_FILE = BASE_DIR / "tele-backup.log"
LOCK_FILE = BASE_DIR / ".tele-backup.lock"
HOST = socket.gethostname()
MB = 1_000_000
MAX_FAILS = 5      # Telegram từ chối 1 file bao nhiêu lần thì bỏ qua (tới khi file đổi)
SEND_GAP = 1.1     # giây tối thiểu giữa 2 lần gọi Telegram
POLL_MAX = 25      # long-polling chờ nút bấm tối đa bao nhiêu giây
INDEX_EVERY = 10   # index_dirs được quét lại sau mỗi bao nhiêu lần quét
MAX_SENDS_PER_SCAN = 30   # gửi tối đa bấy nhiêu file mỗi lượt quét, để nút bấm vẫn phản hồi nhanh
MAX_EXAMPLES_PER_GROUP = 30   # dọn file cũ: mỗi nhóm chỉ học tối đa bấy nhiêu mẫu

TOPIC_INBOX = "📥 Cần phân loại"
TOPIC_GENERAL = "🗂 Chung"
ASK_HEADER = "📥 File mới — cho vào đâu?"

STATUS_LABELS = {
    "uploaded": "đã gửi",
    "duplicate": "trùng nội dung (không gửi lại)",
    "baseline": "có sẵn từ đầu (không gửi)",
    "indexed": "chỉ lập chỉ mục (index_dirs)",
    "asking": "đang chờ bạn chọn chỗ",
    "asked": "đã hỏi cho vào đâu",
    "asked_dup": "báo file đã có trên máy",
    "auto": "tự xếp theo luật auto",
    "auto_ml": "tự xếp nhờ học từ các lần bạn chọn",
    "auto_src": "tự xếp theo nguồn tải (nhóm chat, Moodle…)",
    "kept": "để nguyên chỗ cũ / chỉ xếp không backup",
    "ignored": "bạn chọn không backup",
    "seen": "đã sửa nhưng không gửi lại",
    "empty": "file rỗng",
    "too_big": "quá lớn, bỏ qua",
    "failed": "Telegram từ chối",
    "busy": "đang bận/đang ghi, thử lại sau",
    "error": "lỗi, thử lại sau",
    "waiting": "đang đợi ổn định",
    "offline": "mất mạng",
}

log = logging.getLogger("tele-backup")


# ─────────────────────────────── cấu hình ───────────────────────────────
@dataclass
class Category:
    name: str
    slug: str
    icon: str
    folder: Path
    auto: list
    chat_id: str

    @property
    def label(self) -> str:
        return f"{self.icon} {self.name}".strip()


@dataclass
class Config:
    token: str
    chat_id: str
    api_base: str
    silent: bool
    use_topics: bool
    inbox_dirs: list
    watch_dirs: list
    index_dirs: list
    library_dir: Path
    categories: list
    exclude: list
    exclude_dirs: list
    first_run: str
    upload_modified: bool
    auto_categories: bool
    auto_sort: bool
    auto_sort_confidence: float
    auto_sort_min_examples: int
    use_browser_history: bool
    browser_history_files: list
    scan_interval: int
    settle_seconds: int
    part_mb: float
    max_file_mb: float

    def category(self, slug):
        return next((c for c in self.categories if c.slug == slug), None)


def _lines(value: str) -> list:
    return [s.strip() for s in value.splitlines()
            if s.strip() and not s.strip().startswith(("#", ";"))]


_KNOWN_FOLDERS = {   # Windows: vị trí thật của các thư mục này (có thể đã bị OneDrive dời đi)
    "desktop": "B4BFCC3A-DB2C-424C-B029-7FE99A87C641",
    "documents": "FDD39AD0-238F-46AF-ADB4-6C85480369C7",
    "downloads": "374DE290-123F-4565-9164-39C4925E467B",
    "pictures": "33E28130-4E1E-4676-835A-98395C3BC3BB",
    "music": "4BD8D571-6D19-48D3-BE97-422220080E43",
    "videos": "18989B1D-99B5-455B-841C-AB7C74E4DDFC",
}


def _known_folder(name: str):
    if os.name != "nt" or name.lower() not in _KNOWN_FOLDERS:
        return None
    try:
        import ctypes
        import uuid
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                        ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

        u = uuid.UUID(_KNOWN_FOLDERS[name.lower()])
        guid = GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes[8:]))
        out = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out)):
            return None
        try:
            return Path(out.value)
        finally:
            ctypes.windll.ole32.CoTaskMemFree(out)
    except Exception:
        return None


def _expand_dir(raw: str) -> Path:
    m = re.fullmatch(r"~[/\\]([^/\\]+)([/\\].*)?", raw.strip())
    if m:
        kf = _known_folder(m.group(1))
        if kf:
            return Path(str(kf) + (m.group(2) or "").replace("/", "\\"))
    p = Path(os.path.abspath(os.path.expandvars(os.path.expanduser(raw))))
    if p.exists():
        return p
    # Windows 11 bật OneDrive thì Desktop/Documents bị dời vào thư mục OneDrive
    try:
        rel = p.relative_to(Path.home())
    except ValueError:
        return p
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        od = os.environ.get(var)
        if od and (Path(od) / rel).is_dir():
            return Path(od) / rel
    return p


def _browser_download_dirs() -> list:
    """Thư mục Chrome / Edge / Cốc Cốc / Brave đang lưu file tải về (đặt trong Settings của trình duyệt)."""
    if os.name == "nt":
        la = os.environ.get("LOCALAPPDATA", "")
        pats = [f"{la}/Google/Chrome/User Data/*/Preferences", f"{la}/Microsoft/Edge/User Data/*/Preferences",
                f"{la}/CocCoc/Browser/User Data/*/Preferences",
                f"{la}/BraveSoftware/Brave-Browser/User Data/*/Preferences"]
    else:
        h = str(Path.home())
        pats = [f"{h}/.config/google-chrome/*/Preferences", f"{h}/.config/chromium/*/Preferences",
                f"{h}/.config/microsoft-edge/*/Preferences",
                f"{h}/.config/BraveSoftware/Brave-Browser/*/Preferences"]
    out = []
    for f in (f for pat in pats for f in glob.glob(pat)):
        try:
            with open(f, encoding="utf-8") as fh:
                d = (json.load(fh).get("download") or {}).get("default_directory")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(d, str) and d and os.path.isdir(d):
            out.append(Path(d))
    return out


def _expand_dirs(raw: str) -> list:
    """Như _expand_dir, nhưng ~/Downloads còn gồm mọi nơi file tải về thật sự rơi vào:
    thư mục Downloads của Windows (có thể đã dời sang ổ D:), C:\\Users\\<bạn>\\Downloads,
    và thư mục tải về đặt trong Chrome / Edge / Cốc Cốc / Brave."""
    first = _expand_dir(raw)
    out = [first]
    if re.fullmatch(r"~[/\\]downloads[/\\]?", raw.strip(), re.I):
        out += [Path.home() / "Downloads"] + _browser_download_dirs()
    seen, res = set(), []
    for d in out:
        k = os.path.normcase(os.path.abspath(str(d)))
        if k not in seen and (d is first or d.is_dir()):
            seen.add(k)
            res.append(d)
    return res


def slugify(name: str) -> str:
    s = name.replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s).strip("-").lower()[:30]
    return s or hashlib.sha1(name.encode()).hexdigest()[:8]


def load_config(path: Path) -> Config:
    if not path.exists():
        sys.exit(f"Không thấy {path}\n"
                 "→ Copy config.example.ini thành config.ini rồi điền bot_token / chat_id.")
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(path, encoding="utf-8-sig")
    for sec in ("telegram", "backup"):
        if sec not in cp:
            sys.exit(f"config.ini thiếu mục [{sec}]")
    t, b = cp["telegram"], cp["backup"]

    def dirs(key):
        return list(dict.fromkeys(x for d in _lines(b.get(key, fallback="")) for x in _expand_dirs(d)))

    library = _expand_dir(b.get("library_dir", fallback="~/TeleBackup"))
    cats = []
    for sec in cp.sections():
        m = re.fullmatch(r"\s*category\s*[:\-]?\s*(.+?)\s*", sec, re.I)
        if not m:
            continue
        s, name = cp[sec], m.group(1)
        slug = base = slugify(name)
        n = 2
        while any(c.slug == slug for c in cats):
            slug, n = f"{base}-{n}", n + 1
        folder = s.get("folder", fallback="").strip()
        cats.append(Category(
            name=name, slug=slug,
            icon=s.get("icon", fallback="📁").strip(),
            folder=_expand_dir(folder) if folder else library / re.sub(r'[<>:"/\\|?*]', "_", name),
            auto=[x.lower() for x in re.split(r"[\s,;]+", s.get("auto", fallback="")) if x],
            chat_id=s.get("chat_id", fallback="").strip(),
        ))

    cfg = Config(
        token=t.get("bot_token", fallback="").strip(),
        chat_id=t.get("chat_id", fallback="").strip(),
        api_base=t.get("api_base", fallback="https://api.telegram.org").strip().rstrip("/"),
        silent=t.getboolean("silent", fallback=True),
        use_topics=t.getboolean("use_topics", fallback=bool(cats)),
        inbox_dirs=dirs("inbox_dirs"),
        watch_dirs=dirs("watch_dirs"),
        index_dirs=dirs("index_dirs"),
        library_dir=library,
        categories=cats,
        exclude=[x.lower() for x in _lines(b.get("exclude", fallback=""))],
        exclude_dirs=[x.lower() for x in _lines(b.get("exclude_dirs", fallback=""))],
        first_run=b.get("first_run", fallback="baseline").strip().lower(),
        upload_modified=b.getboolean("upload_modified", fallback=True),
        auto_categories=b.getboolean("auto_categories", fallback=True),
        auto_sort=b.getboolean("auto_sort", fallback=True),
        auto_sort_confidence=min(0.99, max(0.5, b.getfloat("auto_sort_confidence", fallback=0.9))),
        auto_sort_min_examples=max(1, b.getint("auto_sort_min_examples", fallback=5)),
        use_browser_history=b.getboolean("use_browser_history", fallback=True),
        browser_history_files=[Path(os.path.expandvars(os.path.expanduser(x)))
                               for x in _lines(b.get("browser_history_files", fallback=""))],
        scan_interval=max(5, b.getint("scan_interval", fallback=60)),
        settle_seconds=max(0, b.getint("settle_seconds", fallback=30)),
        part_mb=b.getfloat("part_mb", fallback=49),
        max_file_mb=b.getfloat("max_file_mb", fallback=1000),
    )
    if not cfg.token or cfg.token.upper().startswith("PASTE"):
        sys.exit("Chưa điền bot_token trong config.ini (lấy từ @BotFather).")
    if cfg.first_run not in ("baseline", "upload"):
        sys.exit("first_run phải là 'baseline' hoặc 'upload'.")
    if not 0 < cfg.part_mb <= 2000:
        sys.exit("part_mb phải lớn hơn 0 và không quá 2000.")
    if not (cfg.inbox_dirs or cfg.watch_dirs or cfg.categories):
        sys.exit("Chưa có thư mục nào để theo dõi (inbox_dirs / watch_dirs / category).")
    return cfg


# ─────────────────────────────── Telegram ───────────────────────────────
class TelegramError(Exception):
    """Telegram từ chối request (thử lại cũng vô ích)."""


class NetworkError(TelegramError):
    """Mất mạng / Telegram không phản hồi — để lần sau thử lại."""


class TelegramFatal(TelegramError):
    """Cấu hình sai (token, chat_id, quyền của bot) — dừng chương trình."""


def _multipart(fields: dict, field_name: str, filename: str, content: bytes):
    """Tạo body multipart/form-data dạng list các mảnh (gửi từng mảnh, không copy file)."""
    boundary = "tele-backup-" + os.urandom(16).hex()
    head = bytearray()
    for k, v in fields.items():
        head += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    safe_name = re.sub(r'["\r\n\\]', "_", filename)
    head += (f'--{boundary}\r\nContent-Disposition: form-data; name="{field_name}"; '
             f'filename="{safe_name}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    view = memoryview(content)
    step = 256 * 1024
    chunks = [bytes(head)] + [view[i:i + step] for i in range(0, len(view), step)] + [tail]
    return chunks, f"multipart/form-data; boundary={boundary}", len(head) + len(content) + len(tail)


def _kb(rows):
    return {"inline_keyboard": rows or []}


class Telegram:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.url = f"{cfg.api_base}/bot{cfg.token}/"
        self._last = 0.0

    def _redact(self, text) -> str:
        return str(text).replace(self.cfg.token, "<token>")

    def _post(self, method, payload, file, timeout):
        if file is None:
            body = json.dumps(payload).encode()
            headers = {"Content-Type": "application/json"}
        else:
            body, ctype, length = _multipart(payload, *file)
            headers = {"Content-Type": ctype, "Content-Length": str(length)}
        req = urllib.request.Request(self.url + method, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return json.loads(e.read().decode("utf-8"))
            except (ValueError, OSError):
                return {"ok": False, "error_code": e.code, "description": str(e.reason)}

    def call(self, method, payload=None, *, file=None, tries=4, timeout=60, strict=True):
        """Gọi Bot API, tự thử lại khi mất mạng / bị giới hạn tốc độ.
        file = (tên_field, tên_file, bytes) để upload.
        strict=False: lỗi 'chat not found' chỉ là TelegramError thường (dùng khi dò chat)."""
        delay = 3
        err = "?"
        for attempt in range(1, tries + 1):
            wait = SEND_GAP - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            try:
                res = self._post(method, payload or {}, file, timeout)
            except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
                err = self._redact(f"{type(e).__name__}: {getattr(e, 'reason', e)}")
                res = None
            finally:
                self._last = time.monotonic()
            if res is not None:
                if res.get("ok"):
                    return res.get("result")
                code = res.get("error_code") or 0
                desc = str(res.get("description", ""))
                err = f"{code} {desc}"
                if code == 429:
                    retry = int((res.get("parameters") or {}).get("retry_after", 5)) + 1
                    log.warning("Telegram yêu cầu gửi chậm lại, đợi %ds", retry)
                    time.sleep(retry)
                    continue
                if code in (401, 404):
                    raise TelegramFatal(f"bot_token sai ({err}). Kiểm tra lại config.ini.")
                if strict and re.search(r"chat not found|bot was blocked|bot was kicked|bot is not a member",
                                        desc, re.I):
                    raise TelegramFatal(f"{err}\n→ Kiểm tra chat_id; bot phải ở trong nhóm/chat đó "
                                        f"(chat riêng thì bấm Start với bot).")
                if 400 <= code < 500:
                    raise TelegramError(err)
            if attempt < tries:      # mạng chập chờn: lần đầu thử lại im lặng, lặp lại mới cảnh báo
                (log.debug if attempt == 1 else log.warning)("Gọi Telegram lỗi (%s) — thử lại sau %ds", err, delay)
                time.sleep(delay)
                delay = min(delay * 2, 60)
        raise NetworkError(err)

    # --- các hàm tiện dụng ---
    def send_message(self, text, chat=None, thread=None, buttons=None, markup=None):
        p = {"chat_id": chat or self.cfg.chat_id, "text": text[:4000],
             "disable_notification": self.cfg.silent, "link_preview_options": {"is_disabled": True}}
        if thread:
            p["message_thread_id"] = thread
        if buttons:
            p["reply_markup"] = _kb(buttons)
        if markup:
            p["reply_markup"] = markup
        return self.call("sendMessage", p)

    def notify(self, text: str):
        """Gửi thông báo; lỗi mạng thì chỉ ghi log, không làm dừng việc backup."""
        try:
            self.send_message(text)
        except TelegramFatal:
            raise
        except TelegramError as e:
            log.warning("Không gửi được thông báo: %s", e)

    def send_document(self, filename, content, caption, chat=None, thread=None, buttons=None) -> int:
        fields = {"chat_id": chat or self.cfg.chat_id, "caption": caption,
                  "disable_notification": "true" if self.cfg.silent else "false"}
        if thread:
            fields["message_thread_id"] = str(thread)
        if buttons:
            fields["reply_markup"] = json.dumps(_kb(buttons))
        res = self.call("sendDocument", fields, file=("document", filename, content), timeout=120)
        return res["message_id"]

    def copy_message(self, from_chat, message_id, chat, thread=None, caption=None, buttons=None) -> int:
        p = {"chat_id": chat, "from_chat_id": from_chat, "message_id": message_id,
             "disable_notification": self.cfg.silent}
        if thread:
            p["message_thread_id"] = thread
        if caption is not None:
            p["caption"] = caption
        if buttons:
            p["reply_markup"] = _kb(buttons)
        return self.call("copyMessage", p)["message_id"]

    def edit(self, chat, message_id, text, buttons=None, caption=False):
        p = {"chat_id": chat, "message_id": message_id, "reply_markup": _kb(buttons)}
        if caption:
            p["caption"] = text[:1000]
            return self.call("editMessageCaption", p, tries=2)
        p["text"] = text[:4000]
        p["link_preview_options"] = {"is_disabled": True}
        return self.call("editMessageText", p, tries=2)

    def answer(self, callback_id, text):
        try:
            self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:190]}, tries=1)
        except TelegramFatal:
            raise
        except TelegramError:
            pass  # bấm đã quá lâu → Telegram không nhận câu trả lời nữa, không sao


# ─────────────────────────────── trạng thái ───────────────────────────────
def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


Q_COLS = ("id", "kind", "root", "path", "size", "mtime_ns", "sha", "shown", "dup_of",
          "chat", "thread", "ids", "q_msg", "has_file", "status", "created_at")


class State:
    """Lưu file nào đã thấy / đã gửi / đang hỏi trong state.db (SQLite) cạnh script."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(str(path))
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS files(
                path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER,
                sha256 TEXT, status TEXT, updated_at TEXT);
            CREATE TABLE IF NOT EXISTS blobs(
                sha256 TEXT PRIMARY KEY, size INTEGER, path TEXT,
                message_ids TEXT, uploaded_at TEXT);
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS questions(
                id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, root TEXT, path TEXT,
                size INTEGER, mtime_ns INTEGER, sha TEXT, shown TEXT, dup_of TEXT,
                chat TEXT, thread INTEGER, ids TEXT, q_msg INTEGER, has_file INTEGER,
                status TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS examples(
                id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT, feats TEXT, path TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS backlog(
                id INTEGER PRIMARY KEY AUTOINCREMENT, status TEXT, slug TEXT, name TEXT, icon TEXT,
                files TEXT, chat TEXT, thread INTEGER, msg_id INTEGER, created_at TEXT);
            CREATE TABLE IF NOT EXISTS sources(sha TEXT PRIMARY KEY, src TEXT);
            CREATE TABLE IF NOT EXISTS source_map(key TEXT, slug TEXT, n INTEGER, PRIMARY KEY(key, slug));
            CREATE INDEX IF NOT EXISTS files_size ON files(size);
            CREATE INDEX IF NOT EXISTS files_sha ON files(sha256);
            CREATE INDEX IF NOT EXISTS questions_sha ON questions(sha, status);
        """)
        if "src" not in {r[1] for r in self.db.execute("PRAGMA table_info(backlog)")}:
            self.db.execute("ALTER TABLE backlog ADD COLUMN src TEXT")
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(blobs)")}
        if "chat" not in cols:                       # nâng cấp state.db của bản 1
            self.db.execute("ALTER TABLE blobs ADD COLUMN chat TEXT")
        if "thread" not in cols:
            self.db.execute("ALTER TABLE blobs ADD COLUMN thread INTEGER")
        self.db.commit()

    def commit(self):
        self.db.commit()

    # --- files ---
    def known(self) -> dict:
        return {p: (s, m) for p, s, m in self.db.execute("SELECT path, size, mtime_ns FROM files")}

    def mark(self, path, st, sha, status, commit=True):
        self.db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?)",
                        (str(path), st.st_size, st.st_mtime_ns, sha, status, _now()))
        if commit:
            self.db.commit()

    def status(self, path):
        r = self.db.execute("SELECT status FROM files WHERE path=?", (str(path),)).fetchone()
        return r[0] if r else None

    def forget(self, path):
        self.db.execute("DELETE FROM files WHERE path=?", (str(path),))
        self.db.commit()

    def same_size(self, size, exclude):
        return self.db.execute("SELECT path, mtime_ns, sha256 FROM files WHERE size=? AND path<>? LIMIT 200",
                               (size, str(exclude))).fetchall()

    def set_sha(self, path, sha):
        self.db.execute("UPDATE files SET sha256=? WHERE path=?", (sha, str(path)))
        self.db.commit()

    def paths_with_sha(self, prefix):
        return [r[0] for r in self.db.execute("SELECT path FROM files WHERE sha256 LIKE ?", (prefix + "%",))]

    # --- bản backup trên Telegram ---
    def blob(self, sha):
        r = self.db.execute("SELECT sha256, size, path, message_ids, chat, thread FROM blobs WHERE sha256=?",
                            (sha,)).fetchone()
        if not r:
            return None
        return SimpleNamespace(sha=r[0], size=r[1], path=r[2], ids=json.loads(r[3] or "[]"),
                               chat=r[4], thread=r[5])

    def add_blob(self, sha, size, path, ids, chat, thread):
        self.db.execute("INSERT OR REPLACE INTO blobs (sha256, size, path, message_ids, uploaded_at, chat, thread) "
                        "VALUES (?,?,?,?,?,?,?)", (sha, size, str(path), json.dumps(ids), _now(), str(chat), thread))
        self.db.commit()

    def drop_blob(self, sha):
        self.db.execute("DELETE FROM blobs WHERE sha256=?", (sha,))
        self.db.commit()

    # --- meta ---
    def meta(self, key):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))
        self.db.commit()

    def del_meta(self, key):
        self.db.execute("DELETE FROM meta WHERE key=?", (key,))
        self.db.commit()

    # --- câu hỏi "cho vào đâu?" ---
    def new_question(self, kind, root, path, st, sha, shown, dup_of=None) -> int:
        cur = self.db.execute(
            "INSERT INTO questions (kind, root, path, size, mtime_ns, sha, shown, dup_of, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,'open',?)",
            (kind, str(root), str(path), st.st_size, st.st_mtime_ns, sha, shown,
             str(dup_of) if dup_of else None, _now()))
        self.db.commit()
        return cur.lastrowid

    def set_question_msgs(self, qid, chat, thread, ids, q_msg, has_file):
        self.db.execute("UPDATE questions SET chat=?, thread=?, ids=?, q_msg=?, has_file=? WHERE id=?",
                        (str(chat), thread, json.dumps(ids), q_msg, int(has_file), qid))
        self.db.commit()

    def _q(self, row):
        if not row:
            return None
        q = SimpleNamespace(**dict(zip(Q_COLS, row)))
        q.ids = json.loads(q.ids or "[]")
        q.has_file = bool(q.has_file)
        return q

    def question(self, qid):
        return self._q(self.db.execute(f"SELECT {','.join(Q_COLS)} FROM questions WHERE id=?", (qid,)).fetchone())

    def open_question_by_sha(self, sha):
        return self._q(self.db.execute(
            f"SELECT {','.join(Q_COLS)} FROM questions WHERE sha=? AND status='open' AND kind='classify' "
            f"ORDER BY id DESC", (sha,)).fetchone())

    def close_question(self, qid, status="done"):
        self.db.execute("UPDATE questions SET status=? WHERE id=?", (status, qid))
        self.db.commit()

    def drop_question(self, qid):
        self.db.execute("DELETE FROM questions WHERE id=?", (qid,))
        self.db.commit()

    def open_classify_questions(self):
        return [self._q(r) for r in self.db.execute(
            f"SELECT {','.join(Q_COLS)} FROM questions WHERE status='open' AND kind IN ('classify','reclass')"
        ).fetchall()]

    def open_question_paths(self):
        return {r[0] for r in self.db.execute("SELECT path FROM questions WHERE status='open'")}

    # --- mẫu để học phân loại ---
    def add_example(self, slug, feats, path):
        self.db.execute("INSERT INTO examples (slug, feats, path, created_at) VALUES (?,?,?,?)",
                        (slug, json.dumps(feats), str(path), _now()))
        self.db.commit()

    def examples(self):
        return [(slug, json.loads(f)) for slug, f in self.db.execute("SELECT slug, feats FROM examples")]

    # --- nhóm file cũ (lệnh /sort) ---
    def new_group(self, g) -> int:
        cur = self.db.execute("INSERT INTO backlog (status, slug, name, icon, files, created_at) "
                              "VALUES ('open',?,?,?,?,?)",
                              (g["slug"], g["name"], g["icon"], json.dumps(g["files"]), _now()))
        self.db.commit()
        return cur.lastrowid

    def group(self, gid):
        r = self.db.execute("SELECT id, status, slug, name, icon, files, chat, thread, msg_id FROM backlog "
                            "WHERE id=?", (gid,)).fetchone()
        if not r:
            return None
        return SimpleNamespace(id=r[0], status=r[1], slug=r[2], name=r[3], icon=r[4], files=json.loads(r[5]),
                               chat=r[6], thread=r[7], msg_id=r[8])

    def update_group(self, gid, **kw):
        cols = ", ".join(f"{k}=?" for k in kw)
        self.db.execute(f"UPDATE backlog SET {cols} WHERE id=?", (*kw.values(), gid))
        self.db.commit()

    def set_group_src(self, gid, src):
        self.db.execute("UPDATE backlog SET src=? WHERE id=?", (json.dumps(src) if src else None, gid))
        self.db.commit()

    def group_src(self, gid):
        r = self.db.execute("SELECT src FROM backlog WHERE id=?", (gid,)).fetchone()
        return json.loads(r[0]) if r and r[0] else None

    # --- nguồn tải của từng nội dung + trí nhớ "nguồn → thư mục" ---
    def save_source(self, sha, src):
        self.db.execute("INSERT OR REPLACE INTO sources VALUES (?,?)", (sha, json.dumps(src or {})))
        self.db.commit()

    def get_source(self, sha):
        r = self.db.execute("SELECT src FROM sources WHERE sha=?", (sha,)).fetchone()
        return json.loads(r[0]) if r else None

    def map_add(self, key, slug):
        self.db.execute("INSERT INTO source_map VALUES (?,?,1) ON CONFLICT(key, slug) DO UPDATE SET n=n+1",
                        (key, slug))
        self.db.commit()

    def map_remove(self, key, slug):
        self.db.execute("DELETE FROM source_map WHERE key=? AND slug=?", (key, slug))
        self.db.commit()

    def map_get(self, key) -> dict:
        return dict(self.db.execute("SELECT slug, n FROM source_map WHERE key=?", (key,)).fetchall())

    def open_groups(self):
        return [self.group(r[0]) for r in self.db.execute("SELECT id FROM backlog WHERE status='open'")]

    def open_questions(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM questions WHERE status='open'").fetchone()[0]


# ─────────────────────────────── topic ───────────────────────────────
def _topic_gone(err) -> bool:
    return bool(re.search(r"thread not found|topic.{0,20}(deleted|not found|closed)|TOPIC_", str(err), re.I))


class Router:
    """Chọn chat/topic cho từng loại: 'inbox', 'general', 'cat:<slug>'. Tự tạo topic khi cần."""

    def __init__(self, cfg: Config, state: State, tg: Telegram):
        self.cfg, self.state, self.tg = cfg, state, tg

    def title(self, key) -> str:
        if key.startswith("cat:"):
            cat = self.cfg.category(key[4:])
            return cat.label if cat else key
        return TOPIC_INBOX if key == "inbox" else TOPIC_GENERAL

    def target(self, key):
        if key.startswith("cat:"):
            cat = self.cfg.category(key[4:])
            if cat and cat.chat_id:
                return cat.chat_id, None
        chat = self.cfg.chat_id
        if not self.cfg.use_topics:
            return chat, None
        mk = f"topic:{chat}:{key}"
        tid = self.state.meta(mk)
        if tid is None:
            try:
                res = self.tg.call("createForumTopic", {"chat_id": chat, "name": self.title(key)[:128]})
            except (NetworkError, TelegramFatal):
                raise
            except TelegramError as e:
                raise TelegramFatal(
                    f"Không tạo được topic «{self.title(key)}» ({e}).\n"
                    "→ chat_id phải là NHÓM đã bật Chủ đề (Topics), bot là admin có quyền 'Quản lý chủ đề'.\n"
                    "→ Không muốn dùng topic thì đặt use_topics = no trong config.ini.")
            tid = res["message_thread_id"]
            self.state.set_meta(mk, str(tid))
            log.info("Đã tạo topic %s", self.title(key))
        return chat, int(tid)

    def send(self, key, fn):
        """Gọi fn(chat, thread); topic bị xoá thì tạo lại rồi thử lại 1 lần. Trả về (chat, thread, kết quả)."""
        chat, thread = self.target(key)
        try:
            return chat, thread, fn(chat, thread)
        except TelegramError as e:
            if not thread or not _topic_gone(e) or isinstance(e, NetworkError):
                raise
            log.warning("Topic %s không còn — tạo lại", self.title(key))
            self.state.del_meta(f"topic:{chat}:{key}")
            chat, thread = self.target(key)
            return chat, thread, fn(chat, thread)


# ─────────────────────────────── quét file ───────────────────────────────
class FileChanged(Exception):
    """File đang bị ghi / thay đổi trong lúc đọc."""


@dataclass
class Root:
    path: Path
    kind: str                 # inbox | general | category | index
    cat: Category = None

    @property
    def route(self) -> str:
        return f"cat:{self.cat.slug}" if self.kind == "category" else "general"


def _match(name: str, patterns: list) -> bool:
    n = name.lower()
    return any(fnmatch.fnmatchcase(n, p) for p in patterns)


def _norm(p) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def _is_junction(entry) -> bool:
    if hasattr(entry, "is_junction"):          # Python 3.12+
        return entry.is_junction()
    if os.name == "nt":
        try:
            return getattr(os.lstat(entry.path), "st_reparse_tag", 0) == 0xA0000003
        except OSError:
            return True
    return False


def _is_tool_dir(path: Path) -> bool:
    try:
        return os.path.samefile(path, BASE_DIR)
    except OSError:
        return False


def iter_files(cfg: Config, roots, skip_dirs=frozenset()):
    """Duyệt các thư mục gốc, trả về (Root, đường_dẫn, stat) của từng file.
    Thư mục con nào cũng là 1 gốc riêng (skip_dirs) thì để gốc đó tự quét."""
    for root in roots:
        stack = [root.path]
        while stack:
            d = stack.pop()
            try:
                with os.scandir(d) as it:
                    entries = list(it)
            except OSError as e:
                log.debug("Bỏ qua %s: %s", d, e)
                continue
            for e in entries:
                try:
                    if e.is_symlink():
                        continue
                    if e.is_dir():
                        if _match(e.name, cfg.exclude_dirs) or _is_junction(e):
                            continue
                        p = Path(e.path)
                        if _norm(p) in skip_dirs:
                            continue
                        if e.name.lower() == BASE_DIR.name.lower() and _is_tool_dir(p):
                            continue  # không tự backup thư mục của tool (log, state.db)
                        stack.append(p)
                    elif e.is_file() and not _match(e.name, cfg.exclude):
                        yield root, Path(e.path), e.stat()
                except OSError:
                    continue


def sha256_stable(p: Path) -> str:
    before = os.stat(p)
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    after = os.stat(p)
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise FileChanged("file đang được ghi")
    return h.hexdigest()


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def show_path(root: Path, p: Path) -> str:
    try:
        return f"{root.name or str(root)}/{p.relative_to(root).as_posix()}"
    except ValueError:
        return str(p)


def _tg_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def make_caption(shown: str, p: Path, st, sha: str, i: int, total: int, header: str = None) -> str:
    when = datetime.fromtimestamp(st.st_mtime).strftime("%d/%m/%Y %H:%M")
    ext = p.suffix.lstrip(".").lower()
    tag = f" #{ext}" if re.fullmatch(r"[^\W\d_]\w*", ext) else ""
    lines = [header] if header else []
    lines += [f"📄 {shown}",
              f"💾 {human(st.st_size)} · 🖥 {HOST} · 🕒 {when}",
              f"🔑 {sha[:16]}"]
    if total > 1:
        lines.append(f"🧩 Phần {i}/{total} — tải đủ {total} phần rồi chạy join_parts.py để ghép")
    lines.append("#backup" + tag)
    first = 1 if header else 0
    text = "\n".join(lines)
    over = _tg_len(text) - 1000        # caption tối đa 1024 ký tự
    if over > 0:
        lines[first] = "📄 …" + shown[over + 1:]
        text = "\n".join(lines)
    return text


# ─────────────────────────────── tự phân loại ───────────────────────────────
KIND_EXT = {
    "image": "jpg jpeg png gif webp heic heif bmp tif tiff svg raw cr2 nef arw dng",
    "video": "mp4 mov mkv avi webm m4v 3gp wmv flv",
    "audio": "mp3 wav m4a aac flac ogg opus wma",
    "pdf": "pdf",
    "doc": "doc docx odt rtf txt md pages",
    "sheet": "xls xlsx xlsm ods csv numbers",
    "slide": "ppt pptx odp key",
    "archive": "zip rar 7z tar gz bz2 xz tgz",
    "installer": "exe msi dmg pkg deb rpm appimage apk iso",
    "code": "py c cpp h hpp java js ts html css ipynb json xml yml yaml sh bat ps1 m sql ino",
    "ebook": "epub mobi azw3",
    "cad": "stl step stp iges igs dwg dxf sldprt sldasm f3d ipt iam prt asm drw",
    "font": "ttf otf woff woff2",
}
EXT_KIND = {e: k for k, exts in KIND_EXT.items() for e in exts.split()}
FILE_PATTERNS = [
    ("screenshot", re.compile(r"screenshot|screen ?shot|capture d.?ecran|anh chup man hinh|snip|clip_image")),
    ("camera", re.compile(r"^(img|dsc|dscn|pxl|mvimg|vid|dcim)[_ -]?\d")),
    ("whatsapp", re.compile(r"whatsapp")),
    ("zalo", re.compile(r"zalo")),
    ("messenger", re.compile(r"^received_|fb_img|messenger")),
    ("scan", re.compile(r"scan|numerisation")),
    ("invoice", re.compile(r"facture|invoice|receipt|recu\b|hoa ?don")),
]
STOPWORDS = set("the and for with from copy final new old de la le les du des et un une en au aux pour par sur "
                "avec dans of to in on an v1 v2 v3 www com html download telechargement".split())
KIND_PROPOSAL = {
    "image": ("Ảnh", "🖼"), "video": ("Video", "🎬"), "audio": ("Âm thanh", "🎵"),
    "pdf": ("Tài liệu PDF", "📄"), "doc": ("Văn bản", "📝"), "sheet": ("Bảng tính", "📊"),
    "slide": ("Thuyết trình", "📽"), "archive": ("File nén", "🗜"), "installer": ("File cài đặt", "⚙️"),
    "code": ("Code", "💻"), "ebook": ("Sách", "📖"), "cad": ("CAO - CAD", "📐"), "font": ("Font chữ", "🔤"),
}
KEYWORD_PROPOSALS = [
    ("Ảnh chụp màn hình", "📸", {"pat:screenshot"}),
    ("Hoá đơn & giấy tờ", "🧾", {"pat:invoice"} | {f"w:{w}" for w in (
        "facture factures invoice receipt attestation contrat bail caf assurance releve rib quittance "
        "impots avis certificat passeport visa titre sejour carte identite payslip bulletin").split()}),
    ("CV & xin việc", "📋", {f"w:{w}" for w in (
        "cv resume lettre motivation cover candidature stage alternance internship entretien").split()}),
    ("Học tập", "📚", {"site:moodle"} | {f"w:{w}" for w in (
        "cours td tp exam examen exams insa chapitre chapter lecture devoir dm ds ie partiel corrige "
        "correction exercice exercices poly fimi asinsa physique chimie maths math mecanique thermo "
        "thermodynamique algebre analyse informatique rapport compte rendu cr").split()}),
]


def _ascii(s: str) -> str:
    s = s.replace("đ", "d").replace("Đ", "D")
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


def _size_bucket(n):
    return "s" if n < 100_000 else "m" if n < 5 * MB else "l" if n < 100 * MB else "xl"


def file_features(root, p: Path, size: int, src=None) -> list:
    """Đặc trưng của 1 file để học / đoán: đuôi, loại, nguồn, kích thước, mẫu tên, từ trong tên."""
    ext = p.suffix.lstrip(".").lower()
    feats = {f"ext:{ext or '-'}", f"kind:{EXT_KIND.get(ext, 'other')}", f"size:{_size_bucket(size)}"}
    if root is not None:
        feats.add(f"src:{_ascii(Path(root).name) or '-'}")
    name = _ascii(p.name)
    feats |= {f"pat:{n}" for n, rx in FILE_PATTERNS if rx.search(name)}
    for t in re.split(r"[^a-z0-9]+", _ascii(p.stem)):
        if len(t) < 2 or t in STOPWORDS or t.isdigit():
            continue
        feats.add(f"w:{t}")
        base = t.rstrip("0123456789")
        if base != t and len(base) >= 2:
            feats.add(f"w:{base}")
    if root is not None:
        try:
            for part in p.parent.relative_to(root).parts:
                feats |= {f"dir:{t}" for t in re.split(r"[^a-z0-9]+", _ascii(part)) if len(t) >= 3 and not t.isdigit()}
        except ValueError:
            pass
    feats |= set(source_features(src))
    return sorted(feats)


def propose_category(feats):
    """Đề xuất tên thư mục mới cho 1 file (dùng khi dọn file cũ)."""
    fs = set(feats)
    for name, icon, keys in KEYWORD_PROPOSALS:
        if fs & keys:
            return name, icon
    kind = next((f[5:] for f in feats if f.startswith("kind:")), "other")
    return KIND_PROPOSAL.get(kind, ("Khác", "🗃"))


class Model:
    """Naive Bayes đơn giản, học từ các lần bạn chọn thư mục cho file."""
    NONE = "__none__"       # các lần bạn chọn 'để nguyên' / 'không backup'

    def __init__(self):
        self.docs = Counter()
        self.counts = defaultdict(Counter)

    def add(self, slug, feats):
        self.docs[slug] += 1
        self.counts[slug].update(set(feats))

    def predict(self, feats, slugs):
        """Trả về (slug đoán được hoặc None, xác suất)."""
        cands = [s for s in slugs if self.docs[s]] + ([self.NONE] if self.docs[self.NONE] else [])
        if not cands:
            return None, 0.0
        total = sum(self.docs[s] for s in cands)
        scores = {}
        for s in cands:
            n = self.docs[s]
            lp = math.log((n + 1) / (total + len(cands)))
            for f in feats:
                lp += math.log((self.counts[s][f] + 0.5) / (n + 1))
            scores[s] = lp
        top = max(scores.values())
        ex = {s: math.exp(v - top) for s, v in scores.items()}
        best = max(ex, key=ex.get)
        prob = ex[best] / sum(ex.values())
        return (None if best == self.NONE else best), prob

    def evidence(self, slug, feats, min_count=2) -> bool:
        """Có đặc trưng nào gần như chỉ thấy ở thư mục này không (để tránh tự xếp / gợi ý bừa)."""
        n = self.docs[slug]
        for f in feats:
            if not f.startswith(("w:", "pat:", "dir:", "ext:", "chat:", "site:", "tw:", "host:")):
                continue
            c = self.counts[slug][f]
            if c >= max(min_count, 0.4 * n):
                other = sum(self.counts[s][f] for s in self.docs if s != slug)
                if other <= 0.2 * c:
                    return True
        return False


# ─────────────────────────────── nguồn tải ───────────────────────────────
SITE_RULES = [            # (mẫu trên địa chỉ trang / địa chỉ file, mã, tên hiển thị)
    (r"moodle", "moodle", "Moodle"),
    (r"facebook\.com/groups/", "fbgroup", "Nhóm Facebook"),
    (r"messenger\.com|facebook\.com/messages|fbcdn\.net|fbsbx\.com", "messenger", "Messenger"),
    (r"zalo|zdn\.vn|zadn\.vn", "zalo", "Zalo"),
    (r"whatsapp", "whatsapp", "WhatsApp"),
    (r"telegram|\bt\.me/", "telegram", "Telegram"),
    (r"discord(app)?\.(com|net|gg)", "discord", "Discord"),
    (r"mail\.google\.com", "gmail", "Gmail"),
    (r"drive\.google\.com|docs\.google\.com|drive\.usercontent\.google\.com", "gdrive", "Google Drive"),
    (r"outlook\.|office365|partage\.|webmail|zimbra|roundcube", "mail", "Email"),
    (r"teams\.microsoft|sharepoint\.com|onedrive\.live|1drv\.ms", "microsoft", "Teams / OneDrive"),
    (r"github\.com|githubusercontent\.com", "github", "GitHub"),
    (r"facebook\.com", "facebook", "Facebook"),
]
FOLDER_SITES = [(r"zalo", "zalo", "Zalo (máy tính)"), (r"telegram", "telegram", "Telegram (máy tính)"),
                (r"whatsapp", "whatsapp", "WhatsApp"), (r"messenger", "messenger", "Messenger")]
CHAT_RULES = [            # nhận ra từng cuộc trò chuyện / nhóm từ địa chỉ trang
    (r"(?:messenger\.com|facebook\.com/messages)/(?:e2ee/)?t/(\d+)", "messenger"),
    (r"facebook\.com/groups/([^/?#]+)", "fbgroup"),
    (r"discord\.com/channels/(\d+)", "discord"),
    (r"web\.telegram\.org/[ak]/#(-?\d+)", "telegram"),
    (r"course/view\.php\?id=(\d+)", "moodle-course"),
]
BRAND_WORDS = {"messenger", "facebook", "zalo", "whatsapp", "telegram", "discord", "gmail", "google drive",
               "moodle", "outlook", "web", "chats", "chat", "tin nhan", "messages", "inbox", "hop thu"}
SITE_NEED = {"moodle": 2}     # số môn / nhóm / trang khác nhau bạn xếp cùng 1 thư mục thì mới tự xếp cả trang (mặc định 3)
CONCEPTS = [   # (từ nhận ra thư mục, từ trong tên nhóm/trang, đủ mạnh để tự xếp?)
    (("gia dinh", "family"), ("gia dinh", "family", "nha minh", "bo me", "ba me", "ho hang"), True),
    (("ban be", "friend"), ("ban be", "friends", "friend", "hoi ban", "bff"), True),
    (("cong viec", "work", "job"), ("cong viec", "work", "team", "du an", "project", "cong ty", "nhom"), False),
    (("de thi", "nam truoc", "annales", "exam", "kiem tra"),
     ("annales", "examen", "examens", "exam", "interrogation", "interrogations", "partiel", "partiels",
      "de thi", "sujet", "sujets", "corrige", "corriges"), False),
    (("toan", "math", "maths"), ("toan", "math", "maths", "mathematiques", "analyse", "algebre"), False),
    (("hoc", "study", "cours", "school", "insa"), ("moodle", "cours", "hoc tap", "lop", "class", "insa"), False),
]
GENERIC_NAME_WORDS = {"anh", "file", "tai", "lieu", "thu", "muc", "cua", "va", "cac", "photo", "photos",
                      "docs", "my", "tu"}


def _is_study_folder(name: str) -> bool:
    """Thư mục kiểu 'Học tập' / 'Cours' / 'INSA' (đích tự nhiên của file Moodle)."""
    a = _ascii(name)
    return any(_has_phrase(a, w) for w in ("hoc", "hoc tap", "study", "studies", "cours", "school", "insa", "etudes"))


def _has_phrase(text, phrase):
    return re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", text) is not None


def _clean_title(title: str) -> str:
    """'(3) Cours : Thermo | Moodle INSA' → 'Cours : Thermo'."""
    if not title:
        return ""
    t = re.sub(r"^\(\d+\+?\)\s*", "", title.strip())
    keep = []
    for part in re.split(r"\s+[|·•–—-]\s+", t):
        part = part.strip()
        a = _ascii(part)
        if not part or a in BRAND_WORDS:
            continue
        if len(a.split()) <= 3 and any(_has_phrase(a, w) for w in BRAND_WORDS):
            continue
        keep.append(part)
    return " · ".join(keep)[:60]


def read_motw(p: Path) -> dict:
    """Windows ghi nguồn tải vào luồng phụ Zone.Identifier của file (HostUrl, ReferrerUrl)."""
    if os.name != "nt":
        return {}
    try:
        with open(str(p) + ":Zone.Identifier", "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return {}
    out = {}
    for line in text.splitlines():
        k, _, v = line.partition("=")
        if k.strip() in ("HostUrl", "ReferrerUrl") and v.strip():
            out[k.strip()] = v.strip()
    return out


class SourceIndex:
    """Lịch sử tải của Chrome / Edge / Cốc Cốc / Brave / Opera: file nào được tải từ trang nào.
    Chỉ đọc bảng downloads (và tiêu đề của chính trang đã tải), trên máy, không gửi đi đâu."""

    def __init__(self, cfg: Config):
        self.enabled = cfg.use_browser_history
        self.extra = [str(x) for x in cfg.browser_history_files]
        self.map = {}
        self.mtimes = {}
        self.checked = -1e9

    def _files(self):
        pats = []
        if self.enabled and os.name == "nt":
            la, ra = os.environ.get("LOCALAPPDATA", ""), os.environ.get("APPDATA", "")
            pats = [f"{la}/Google/Chrome/User Data/*/History", f"{la}/Microsoft/Edge/User Data/*/History",
                    f"{la}/CocCoc/Browser/User Data/*/History",
                    f"{la}/BraveSoftware/Brave-Browser/User Data/*/History",
                    f"{ra}/Opera Software/Opera Stable/History", f"{ra}/Opera Software/Opera GX Stable/History"]
        elif self.enabled:
            h = str(Path.home())
            pats = [f"{h}/.config/google-chrome/*/History", f"{h}/.config/chromium/*/History",
                    f"{h}/.config/microsoft-edge/*/History", f"{h}/.config/BraveSoftware/Brave-Browser/*/History",
                    f"{h}/Library/Application Support/Google/Chrome/*/History"]
        files = [f for pat in pats for f in glob.glob(pat)] + self.extra
        return [f for f in files if os.path.isfile(f)]

    def refresh(self, force=False):
        if not force and time.monotonic() - self.checked < 20:
            return
        self.checked = time.monotonic()
        for f in self._files():
            try:
                m = os.stat(f).st_mtime_ns
            except OSError:
                continue
            if self.mtimes.get(f) != m:
                self.mtimes[f] = m
                self._load(f)

    def _load(self, f):
        tmp = None
        try:      # trình duyệt đang mở thì file bị khoá → đọc trên bản sao
            fd, tmp = tempfile.mkstemp(suffix=".sqlite")
            os.close(fd)
            shutil.copyfile(f, tmp)
            db = sqlite3.connect(tmp)
            cols = {r[1] for r in db.execute("PRAGMA table_info(downloads)")}
            pick = [c if c in cols else "''" for c in ("tab_url", "tab_referrer_url", "referrer", "site_url")]
            rows = db.execute(f"SELECT id, target_path, {', '.join(pick)} FROM downloads").fetchall()
            chain = {}
            for did, url in db.execute("SELECT id, url FROM downloads_url_chains ORDER BY id, chain_index"):
                chain[did] = url
            tabs = list({r[2] for r in rows if r[2]})
            titles = {}
            for i in range(0, len(tabs), 500):
                part = tabs[i:i + 500]
                titles.update(db.execute(f"SELECT url, title FROM urls WHERE url IN ({','.join('?' * len(part))})",
                                         part).fetchall())
            db.close()
            for did, target, tab, tabref, ref, site in rows:
                if target:
                    self.map[_norm(target)] = {"tab_url": tab or "", "tab_ref": tabref or "", "referrer": ref or "",
                                               "url": chain.get(did) or site or "", "title": titles.get(tab) or ""}
            log.debug("Đọc lịch sử tải %s: %d file", f, len(rows))
        except (OSError, sqlite3.Error) as e:
            log.debug("Không đọc được lịch sử tải %s: %s", f, e)
        finally:
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def lookup(self, p: Path):
        self.refresh()
        return self.map.get(_norm(p))


def describe_source(p: Path, motw: dict, hist):
    """Gộp thông tin nguồn thành {site, host, chat, title, label}. Không rõ nguồn → None."""
    hist = hist or {}
    page = hist.get("tab_url") or hist.get("tab_ref") or motw.get("ReferrerUrl") or hist.get("referrer") or ""
    url = hist.get("url") or motw.get("HostUrl") or ""
    title = _clean_title(hist.get("title") or "")
    site = label = None
    for text in (page, url):
        for rx, code, name in SITE_RULES:
            if text and re.search(rx, text, re.I):
                site, label = code, name
                break
        if site:
            break
    if not site:
        folder = _ascii(str(p.parent))
        for rx, code, name in FOLDER_SITES:
            if re.search(rx, folder):
                site, label = code, name
                break
    if not (page or url or site):
        return None
    host = (urllib.parse.urlsplit(page or url).hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    chat = ""
    for rx, kind in CHAT_RULES:
        m = re.search(rx, page, re.I)
        if m:
            chat = f"{kind}/{m.group(1)}"
            break
    if not chat and site == "moodle" and " : " in title:   # 'Annales_Maths : Đề…' → môn Annales_Maths
        course = _ascii(title.split(" : ", 1)[0]).strip()
        if course and course not in ("cours", "course"):
            chat = f"moodle-course/{course[:40]}"
    lbl = label or host or "?"
    if title:
        lbl += f" · {title}"
    elif chat:
        lbl += f" (cuộc trò chuyện …{chat.split('/')[-1][-6:]})"
    return {"site": site or "", "host": host, "chat": chat, "title": title, "label": lbl}


def source_features(src) -> list:
    if not src:
        return []
    f = [f"site:{src['site']}"] if src.get("site") else []
    if src.get("host"):
        f.append(f"host:{src['host']}")
    if src.get("chat"):
        f.append(f"chat:{src['chat']}")
    f += [f"tw:{t}" for t in re.split(r"[^a-z0-9]+", _ascii(src.get("title", "")))
          if len(t) >= 2 and t not in STOPWORDS and not t.isdigit()]
    return f


def source_keys(src):
    """Các 'khoá' để nhớ nguồn → thư mục: (khoá, số lần cần, có thay thế khi bạn sửa không)."""
    if not src:
        return []
    keys = []
    if src.get("chat"):
        keys.append((f"chat:{src['chat']}", 1, True))
    if src.get("title") and len(_ascii(src["title"])) >= 3:
        keys.append((f"title:{src.get('site', '')}:{_ascii(src['title'])}", 1, True))
    if src.get("site"):
        keys.append((f"site:{src['site']}", SITE_NEED.get(src["site"], 3), False))
    return keys


def src_line(src) -> str:
    return f"🌐 Từ: {src['label']}" if src else ""


# ─────────────────────────────── thao tác trên máy ───────────────────────────────
def reveal(path: Path):
    """Mở thư mục chứa file và chọn sẵn (tô sáng) đúng file đó."""
    p = str(path)
    if os.name == "nt":
        subprocess.Popen(f'explorer /select,"{p}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", p])
    else:
        try:
            subprocess.run(["dbus-send", "--session", "--dest=org.freedesktop.FileManager1",
                            "--type=method_call", "/org/freedesktop/FileManager1",
                            "org.freedesktop.FileManager1.ShowItems",
                            f"array:string:{Path(p).as_uri()}", "string:"],
                           check=True, timeout=5, capture_output=True)
        except (OSError, subprocess.SubprocessError):
            subprocess.Popen(["xdg-open", str(Path(p).parent)])


def to_trash(path: Path):
    """Chuyển file vào Thùng rác (khôi phục lại được), không xoá vĩnh viễn."""
    p = str(path)
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT),
                        ("pFrom", wintypes.LPCWSTR), ("pTo", wintypes.LPCWSTR),
                        ("fFlags", ctypes.c_uint), ("fAnyOperationsAborted", wintypes.BOOL),
                        ("hNameMappings", ctypes.c_uint), ("lpszProgressTitle", wintypes.LPCWSTR)]

        FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 4, 16, 64, 1024
        op = SHFILEOPSTRUCTW(None, FO_DELETE, p + "\0", None,
                             FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI, False, 0, None)
        r = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if r or op.fAnyOperationsAborted:
            raise OSError(f"không chuyển được vào Thùng rác (mã {r})")
    elif sys.platform == "darwin":
        subprocess.run(["osascript", "-e", f'tell application "Finder" to delete POSIX file "{p}"'],
                       check=True, capture_output=True)
    else:
        try:
            subprocess.run(["gio", "trash", p], check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError) as e:
            raise OSError(f"không chuyển được vào Thùng rác ({e})")


def move_into(root: Path, p: Path, folder: Path) -> Path:
    """Chuyển p vào folder, giữ nguyên thư mục con tính từ root; trùng tên thì thêm (1), (2)…"""
    try:
        sub = p.parent.relative_to(root)
    except ValueError:
        sub = Path()
    target = folder / sub
    target.mkdir(parents=True, exist_ok=True)
    dest = target / p.name
    i = 1
    while dest.exists():
        dest = target / f"{p.stem} ({i}){p.suffix}"
        i += 1
    shutil.move(str(p), str(dest))
    return dest


# ─────────────────────────────── bàn phím nút bấm ───────────────────────────────
def _btn(text, data):
    return {"text": text, "callback_data": data[:64]}


def kb_open(sha):
    return [[_btn("🔄 Đổi chỗ", f"r:{sha[:24]}"), _btn("📂 Mở trên máy", f"o:{sha[:24]}")]]


def kb_classify(qid, cats, sha, suggest=None, reclassify=False):
    rows, row = [], []
    if suggest:
        rows.append([_btn(f"⭐ {suggest.label}", f"c:{qid}:{suggest.slug}")])
    for c in cats:
        if suggest and c.slug == suggest.slug:
            continue
        row.append(_btn(c.label, f"c:{qid}:{c.slug}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if reclassify:
        rows.append([_btn("↩️ Giữ chỗ cũ", f"x:{qid}")])
    else:
        rows.append([_btn("📌 Để nguyên chỗ cũ", f"k:{qid}"), _btn("🚫 Không backup", f"s:{qid}")])
    rows.append([_btn("➕ Thư mục mới", f"n:{qid}"), _btn("📂 Mở trên máy", f"o:{sha[:24]}")])
    return rows


def kb_group(gid):
    return [[_btn("✅ Xếp + backup", f"b:{gid}:ok"), _btn("📁 Chỉ xếp", f"b:{gid}:mv")],
            [_btn("↪️ Thư mục khác", f"b:{gid}:ch"), _btn("✏️ Đổi tên", f"b:{gid}:rn")],
            [_btn("⏭ Bỏ qua", f"b:{gid}:sk")]]


def kb_group_choose(gid, cats):
    rows, row = [], []
    for c in cats:
        row.append(_btn(c.label, f"b:{gid}:to:{c.slug}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([_btn("⬅️ Quay lại", f"b:{gid}:bk")])
    return rows


NAME_BAD = re.compile(r'[<>:"/\\|?*\[\]\x00-\x1f]')
DEFAULT_FOLDER_NAMES = re.compile(
    r"(?i)^(new folder|nouveau dossier|neuer ordner|nueva carpeta|nuova cartella|thư mục mới)( \(\d+\))?$")
HELP_TEXT = (
    "🤖 tele-backup — các lệnh:\n"
    "/new Tên — tạo thư mục mới (folder trên máy + topic ở đây). Muốn có icon thì gõ emoji trước, "
    "vd: /new 🏖 Du lịch\n"
    "/list — xem các thư mục đang có\n"
    "/sort — quét file cũ trong Downloads/Desktop, gom nhóm và đề xuất thư mục để xếp\n"
    "Trên máy: tạo folder mới trong thư mục TeleBackup là tự có topic mới.\n"
    "File chờ phân loại có nút ➕ Thư mục mới để tạo thư mục và xếp file vào luôn.")
BOT_COMMANDS = [{"command": "new", "description": "Tạo thư mục mới (folder trên máy + topic)"},
                {"command": "list", "description": "Xem các thư mục / category"},
                {"command": "sort", "description": "Dọn file cũ: gom nhóm + đề xuất thư mục"},
                {"command": "help", "description": "Hướng dẫn"}]


def parse_category_text(text: str):
    """'🏖 Du lịch' → ('🏖', 'Du lịch'); 'Du lịch' → ('📁', 'Du lịch')."""
    text = " ".join(text.split())
    parts = text.split(" ", 1)
    if len(parts) == 2 and not any(ch.isalnum() for ch in parts[0]):
        return parts[0], parts[1].strip()
    return "📁", text


def register_commands(tg):
    try:
        tg.call("setMyCommands", {"commands": BOT_COMMANDS}, tries=1)
    except TelegramFatal:
        raise
    except TelegramError as e:
        log.debug("Không đăng ký được lệnh bot: %s", e)


def kb_duplicate(qid, done=False):
    rows = [[_btn("📂 Mở file có sẵn", f"O:{qid}")]]
    if not done:
        rows.append([_btn("🗑 Xoá bản mới tải", f"d:{qid}"), _btn("✋ Giữ cả hai", f"g:{qid}")])
    return rows


# ─────────────────────────────── bộ não ───────────────────────────────
class Backup:
    def __init__(self, cfg: Config, state: State, tg: Telegram, once=False, upload_existing=False,
                 config_path: Path = None):
        self.cfg, self.state, self.tg = cfg, state, tg
        self.config_path = config_path
        self.new_dirs = set()      # folder mới thấy trong library_dir, chờ lần quét sau mới nhận
        self.model = Model()
        for slug, feats in state.examples():
            self.model.add(slug, feats)
        self.sources = SourceIndex(cfg)
        self.router = Router(cfg, state, tg)
        self.once = once
        self.upload_existing = upload_existing
        self.pending = {}          # file mới/đổi thấy ở lần quét trước: path -> (size, mtime)
        self.fails = {}            # path -> số lần Telegram từ chối
        self.warned = set()
        self.scan_no = 0
        self.offset = 0
        self.roots = self._build_roots()
        self.skip_dirs = {_norm(r.path) for r in self.roots}
        self.allowed_chats = {str(cfg.chat_id)} | {str(c.chat_id) for c in cfg.categories if c.chat_id}

    def _build_roots(self):
        items = [Root(c.folder, "category", c) for c in self.cfg.categories]
        items += [Root(d, "inbox" if self.cfg.categories else "general") for d in self.cfg.inbox_dirs]
        items += [Root(d, "general") for d in self.cfg.watch_dirs]
        items += [Root(d, "index") for d in self.cfg.index_dirs]
        seen = {}
        for r in items:                # trùng thư mục: category > inbox > chung > index
            seen.setdefault(_norm(r.path), r)
        return list(seen.values())

    # ---------- quét ----------
    def init_roots(self) -> list:
        self.discover_folders()
        roots, fresh = [], []
        for r in self.roots:
            if r.kind == "category" and not r.path.exists():
                try:
                    r.path.mkdir(parents=True, exist_ok=True)
                    log.info("Đã tạo folder %s", r.path)
                except OSError as e:
                    log.warning("Không tạo được folder %s: %s", r.path, e)
            if not r.path.is_dir():
                if r.path not in self.warned:
                    log.warning("Không thấy thư mục %s — bỏ qua (sẽ kiểm tra lại)", r.path)
                    self.warned.add(r.path)
                continue
            self.warned.discard(r.path)
            key = f"root:{r.path}"
            if self.state.meta(key) is None:
                if r.kind != "index" and (self.upload_existing or self.cfg.first_run == "upload"):
                    self.state.set_meta(key, "upload")
                    log.info("Thư mục mới %s: sẽ gửi cả file đang có", r.path)
                else:
                    status = "indexed" if r.kind == "index" else "baseline"
                    n = 0
                    for _, p, st in iter_files(self.cfg, [r], self.skip_dirs):
                        self.state.mark(p, st, None, status, commit=False)
                        n += 1
                    self.state.commit()
                    self.state.set_meta(key, status)
                    log.info("Thư mục mới %s (%s): ghi nhận %d file có sẵn", r.path, r.kind, n)
                    fresh.append(f"• {r.path} — {n} file có sẵn")
            roots.append(r)
        if fresh:
            self.tg.notify(f"🟢 tele-backup ({HOST}) bắt đầu theo dõi:\n" + "\n".join(fresh) +
                           "\nFile có sẵn chỉ được ghi nhận; từ giờ file mới hoặc vừa sửa sẽ được gửi lên.")
        return roots

    def scan(self) -> Counter:
        self.scan_no += 1
        roots = self.init_roots()
        do_index = self.once or self.scan_no % INDEX_EVERY == 1
        roots = [r for r in roots if r.kind != "index" or do_index]
        known = self.state.known()
        now = time.time()
        stats = Counter()
        pending = {}
        ready = []
        try:
            for root, p, st in iter_files(self.cfg, roots, self.skip_dirs):
                key = str(p)
                sig = (st.st_size, st.st_mtime_ns)
                prev = known.get(key)
                if prev == sig:
                    continue
                if root.kind == "index":
                    self.state.mark(p, st, None, "indexed", commit=False)
                    continue
                if prev is not None and not self.cfg.upload_modified:
                    self.state.mark(p, st, None, "seen")
                    continue
                pending[key] = sig
                # File còn "nóng" (mới ghi) hoặc mới thấy lần đầu → đợi lần quét sau
                if now - st.st_mtime < self.cfg.settle_seconds or (
                        not self.once and self.pending.get(key) != sig):
                    stats["waiting"] += 1
                    continue
                ready.append((root, p, st))
            # file cũ trước, file mới sau → bản tải sau mới bị coi là "bản trùng"
            for root, p, st in sorted(ready, key=lambda x: x[2].st_mtime_ns):
                key = str(p)
                if root.kind == "inbox":
                    result = self.process_inbox(root, p, st)
                else:
                    result = self.process(root, p, st)
                stats[result] += 1
                if result not in ("busy", "error"):
                    pending.pop(key, None)
                if sum(stats[k] for k in ("uploaded", "auto", "auto_ml", "asked", "asked_dup")) >= MAX_SENDS_PER_SCAN:
                    log.info("Đã gửi %d file trong lượt này — phần còn lại để lượt sau", MAX_SENDS_PER_SCAN)
                    pending = {**self.pending, **pending}
                    break
        except NetworkError as e:
            stats["offline"] += 1
            log.warning("Không kết nối được Telegram (%s) — lần sau sẽ thử lại", e)
            pending = {**self.pending, **pending}
        finally:
            self.state.commit()
        self.pending = pending

        done = {k: v for k, v in stats.items() if k != "waiting"}
        if done:
            log.info("Quét xong — %s", ", ".join(f"{STATUS_LABELS.get(k, k)}: {v}" for k, v in done.items()))
        elif self.once:
            log.info("Quét xong — không có file mới%s",
                     f" ({stats['waiting']} file vừa ghi, đợi {self.cfg.settle_seconds}s rồi chạy lại)"
                     if stats["waiting"] else "")
        return stats

    def _precheck(self, root, p, st):
        """Kiểm tra chung trước khi xử lý. Trả về (kết_quả_dừng, sha)."""
        if st.st_size == 0:
            self.state.mark(p, st, None, "empty")
            return "empty", None
        try:
            return None, sha256_stable(p)
        except (OSError, FileChanged) as e:
            self._busy(p, e)
            return "busy", None

    def _too_big(self, size) -> bool:
        return size > self.cfg.max_file_mb * MB

    def _upload_failed(self, p, st, sha, shown, e) -> str:
        key = str(p)
        n = self.fails.get(key, 0) + 1
        self.fails[key] = n
        log.error("Gửi %s thất bại (lần %d): %s", p, n, e)
        if n >= MAX_FAILS:
            self.fails.pop(key, None)
            self.state.mark(p, st, sha, "failed")
            self.tg.notify(f"❌ Không gửi được (đã thử {n} lần):\n{shown}\n{e}")
        return "error"

    def process(self, root: Root, p: Path, st) -> str:
        """File mới trong folder category / watch_dirs → gửi thẳng lên topic tương ứng."""
        shown = show_path(root.path, p)
        if self._too_big(st.st_size):
            self.state.mark(p, st, None, "too_big")
            log.warning("Bỏ qua file quá lớn %s (%s)", p, human(st.st_size))
            self.tg.notify(f"⚠️ Bỏ qua file quá lớn ({human(st.st_size)} > {self.cfg.max_file_mb:g} MB):\n"
                           f"{shown}\nTăng max_file_mb trong config.ini nếu muốn gửi.")
            return "too_big"
        stop, sha = self._precheck(root, p, st)
        if stop:
            return stop
        if self.state.blob(sha):
            q = self.state.open_question_by_sha(sha)
            if q:   # file đang chờ phân loại đã được bạn tự tay chuyển vào đây
                self._relocate(q, root.route, shown, p, st)
                self._tidy_inbox(q, f"✅ Bạn đã tự chuyển file vào {self.router.title(root.route)}")
                self.state.close_question(q.id)
                if q.path != str(p) and not os.path.exists(q.path):
                    self.state.forget(q.path)
                self.state.mark(p, st, sha, "uploaded")
                log.info("File chờ phân loại đã được chuyển tay vào %s: %s", root.path, p)
                return "uploaded"
            self.state.mark(p, st, sha, "duplicate")
            log.info("Trùng nội dung với file đã gửi, bỏ qua: %s", p)
            return "duplicate"
        try:
            chat, thread, ids = self.upload(shown, p, st, sha, root.route, buttons=kb_open(sha))
        except NetworkError:
            raise
        except (OSError, FileChanged) as e:
            self._busy(p, e)
            return "busy"
        except TelegramError as e:
            return self._upload_failed(p, st, sha, shown, e)
        self.fails.pop(str(p), None)
        was_sorted = self.state.status(p) == "sorted"
        self.state.add_blob(sha, st.st_size, p, ids, chat, thread)
        self.state.mark(p, st, sha, "uploaded")
        if root.kind == "category" and not was_sorted:     # bạn tự bỏ file vào folder này → học
            src = self.source_for(p, sha)
            self.learn(root.cat.slug, [f for f in file_features(root.path, p, st.st_size, src)
                                       if not f.startswith(("src:", "dir:"))], p)
            self.remember_source(src, root.cat.slug)
        log.info("Đã gửi %s → %s (%s)", p, self.router.title(root.route), human(st.st_size))
        return "uploaded"

    def process_inbox(self, root: Root, p: Path, st) -> str:
        """File mới trong inbox: dò trùng → luật auto → hỏi cho vào đâu."""
        shown = show_path(root.path, p)
        stop, sha = self._precheck(root, p, st)
        if stop:
            return stop
        try:
            # 1) File này đã có ở chỗ khác trên máy chưa?
            dup = self.find_local_copy(p, st.st_size, sha)
            if dup:
                self.ask_duplicate(root, p, st, sha, shown, dup)
                log.info("%s đã có sẵn trên máy tại %s — đã hỏi", p, dup)
                return "asked_dup"
            # 2) Khớp luật auto của category nào?
            cat = next((c for c in self.cfg.categories if c.auto and _match(p.name, c.auto)), None)
            if cat:
                self._auto_file(root, p, sha, cat)
                log.info("Tự xếp theo luật auto %s → %s", p, cat.label)
                return "auto"
            # 3) Tải từ nguồn đã biết (nhóm chat, Moodle…)?
            src = self.source_for(p, sha)
            scat, why = self.source_rule(src)
            if scat and self.cfg.auto_sort:
                self._auto_file(root, p, sha, scat, header=f"🤖 Tự xếp vào {scat.label} — {why}. "
                                f"Sai thì bấm 🔄 Đổi chỗ\n{src_line(src)}")
                log.info("Tự xếp (nguồn) %s → %s: %s", p, scat.label, why)
                return "auto_src"
            # 4) Đoán từ các lần bạn chọn trước
            feats = file_features(root.path, p, st.st_size, src)
            cat, prob, sure = self.guess(feats)
            if sure:
                self._auto_file(root, p, sha, cat,
                                header=f"🤖 Tự xếp vào {cat.label} ({prob:.0%} chắc) — sai thì bấm 🔄 Đổi chỗ"
                                + (f"\n{src_line(src)}" if src else ""))
                log.info("Tự xếp (học) %s → %s (%.0f%%)", p, cat.label, prob * 100)
                return "auto_ml"
            # 5) Hỏi (kèm gợi ý nếu có)
            hint, _ = self.name_hint(src)
            suggest = hint or (cat if cat and prob >= 0.5 and self.model.evidence(cat.slug, feats, 1) else None)
            self.ask_classify(root, p, st, sha, shown, suggest=suggest, src=src)
            log.info("Đã hỏi cho vào đâu: %s", p)
            return "asked"
        except NetworkError:
            raise
        except (OSError, FileChanged) as e:
            self._busy(p, e)
            return "busy"
        except TelegramError as e:
            return self._upload_failed(p, st, sha, shown, e)

    def _auto_file(self, root, p, sha, cat, header=None):
        dest = move_into(root.path, p, cat.folder)
        self.state.forget(p)
        st2 = os.stat(dest)
        res = self.ensure_backup(f"cat:{cat.slug}", show_path(cat.folder, dest), dest,
                                 st2.st_size, st2.st_mtime, sha, header=header)
        if res:
            self.state.add_blob(sha, st2.st_size, dest, res[2], res[0], res[1])
        self.state.mark(dest, st2, sha, "uploaded" if res else "too_big")
        return dest

    def _busy(self, p, err):
        level = logging.DEBUG if str(p) in self.warned else logging.INFO
        log.log(level, "Chưa đọc được %s (%s) — thử lại sau", p, err)
        self.warned.add(str(p))

    # ---------- dò file đã có trên máy ----------
    def find_local_copy(self, p: Path, size: int, sha: str):
        """Tìm file khác trên máy (trong các thư mục đang theo dõi / index) có cùng nội dung."""
        for path, mtime_ns, known_sha in self.state.same_size(size, p):
            try:
                st = os.stat(path)
            except OSError:
                self.state.forget(path)       # file đã bị xoá
                continue
            if st.st_size != size:
                continue
            s = known_sha if (known_sha and st.st_mtime_ns == mtime_ns) else None
            if s is None:
                try:
                    s = sha256_stable(Path(path))
                except (OSError, FileChanged):
                    continue
                if st.st_mtime_ns == mtime_ns:
                    self.state.set_sha(path, s)
            if s == sha:
                return Path(path)
        return None

    # ---------- gửi file ----------
    def upload(self, shown, p: Path, st, sha: str, key: str, header=None, buttons=None):
        """Gửi file (cắt nhiều phần nếu lớn) vào topic key. Trả về (chat, thread, message_ids)."""
        part = int(self.cfg.part_mb * MB)
        total = max(1, -(-st.st_size // part))

        def do(chat, thread):
            h = hashlib.sha256()
            ids = []
            with open(p, "rb") as f:
                for i in range(1, total + 1):
                    chunk = f.read(part)
                    if not chunk:
                        raise FileChanged("file bị cắt ngắn trong lúc gửi")
                    h.update(chunk)
                    if i == total and (f.read(1) or h.hexdigest() != sha):
                        raise FileChanged("nội dung đổi trong lúc gửi")
                    name = p.name if total == 1 else f"{p.name}.part{i:03d}of{total:03d}"
                    ids.append(self.tg.send_document(
                        name, chunk, make_caption(shown, p, st, sha, i, total, header),
                        chat, thread, buttons if i == total else None))
            return ids

        return self.router.send(key, do)

    def ensure_backup(self, key, shown, p: Path, size, mtime, sha, src=None, header=None):
        """Đảm bảo topic key có bản backup của nội dung sha: copy từ tin nhắn có sẵn (src hoặc blob),
        không được thì gửi lại từ file trên máy. Trả về (chat, thread, ids) hoặc None."""
        if src is None:
            blob = self.state.blob(sha)
            if blob and blob.ids:
                src = (blob.chat or self.cfg.chat_id, blob.ids)
        if src and src[1]:
            fake_st = SimpleNamespace(st_size=size, st_mtime=mtime)
            total = len(src[1])

            def do(chat, thread):
                return [self.tg.copy_message(src[0], mid, chat, thread,
                                             make_caption(shown, p, fake_st, sha, i, total, header),
                                             kb_open(sha) if i == total else None)
                        for i, mid in enumerate(src[1], 1)]
            try:
                return self.router.send(key, do)
            except (NetworkError, TelegramFatal):
                raise
            except TelegramError as e:
                log.warning("Không copy được tin nhắn cũ (%s) — gửi lại từ máy", e)
        if p and p.exists() and 0 < size and not self._too_big(size):
            return self.upload(shown, p, os.stat(p), sha, key, header=header, buttons=kb_open(sha))
        return None

    def _relocate(self, q, key, shown, p, st):
        """Chuyển bản backup của câu hỏi q (đang ở topic Cần phân loại) sang topic key."""
        src = (q.chat, q.ids) if q.has_file else None
        header = src_line(self.state.get_source(q.sha) or None) or None
        res = self.ensure_backup(key, shown, Path(p), st.st_size, st.st_mtime, q.sha, src, header=header)
        if res:
            self.state.add_blob(q.sha, st.st_size, p, res[2], res[0], res[1])
        return res

    def _tidy_inbox(self, q, done_text):
        """Xoá tin nhắn đã xử lý khỏi topic Cần phân loại (không xoá được thì đánh dấu đã xong)."""
        try:
            self.tg.call("deleteMessages", {"chat_id": q.chat, "message_ids": q.ids}, tries=2)
            return
        except (NetworkError, TelegramFatal):
            raise
        except TelegramError as e:
            log.debug("Không xoá được tin nhắn cũ: %s", e)
        try:
            self.tg.edit(q.chat, q.q_msg, f"{done_text}\n📄 {q.shown}", None, caption=q.has_file)
        except (NetworkError, TelegramFatal):
            raise
        except TelegramError:
            pass

    # ---------- hỏi ----------
    def ask_classify(self, root, p, st, sha, shown, suggest=None, src=None):
        qid = self.state.new_question("classify", root.path, p, st, sha, shown)
        kb = kb_classify(qid, self.cfg.categories, sha, suggest)
        header = ASK_HEADER + (f"\n{src_line(src)}" if src else "")
        try:
            blob = self.state.blob(sha)
            if blob or self._too_big(st.st_size):
                extra = ("☁️ Nội dung này đã có trên Telegram" if blob else
                         f"⚠️ File quá lớn để backup (> {self.cfg.max_file_mb:g} MB) — chỉ sắp xếp trên máy")
                text = f"{header}\n📄 {shown}\n💾 {human(st.st_size)} · 🖥 {HOST}\n{extra}"
                chat, thread, m = self.router.send("inbox", lambda c, t: self.tg.send_message(text, c, t, kb))
                self.state.set_question_msgs(qid, chat, thread, [m["message_id"]], m["message_id"], False)
            else:
                chat, thread, ids = self.upload(shown, p, st, sha, "inbox", header=header, buttons=kb)
                self.state.add_blob(sha, st.st_size, p, ids, chat, thread)
                self.state.set_question_msgs(qid, chat, thread, ids, ids[-1], True)
        except BaseException:
            self.state.drop_question(qid)
            raise
        self.state.mark(p, st, sha, "asking")

    def _dup_text(self, q, footer=""):
        blob = self.state.blob(q.sha)
        return ("♻️ File vừa tải đã có sẵn trên máy\n"
                f"📄 Mới: {q.shown}\n"
                f"📁 Có sẵn: {q.dup_of}\n"
                + ("☁️ Nội dung đã có trên Telegram" if blob else "⚠️ Nội dung chưa có trên Telegram")
                + (f"\n{footer}" if footer else ""))

    def ask_duplicate(self, root, p, st, sha, shown, dup):
        qid = self.state.new_question("duplicate", root.path, p, st, sha, shown, dup_of=dup)
        try:
            q = self.state.question(qid)
            chat, thread, m = self.router.send(
                "inbox", lambda c, t: self.tg.send_message(self._dup_text(q), c, t, kb_duplicate(qid)))
            self.state.set_question_msgs(qid, chat, thread, [m["message_id"]], m["message_id"], False)
        except BaseException:
            self.state.drop_question(qid)
            raise
        self.state.mark(p, st, sha, "asking")

    # ---------- học phân loại ----------
    def learn(self, slug, feats, path):
        self.model.add(slug, feats)
        self.state.add_example(slug, feats, path)

    def guess(self, feats):
        """Đoán thư mục. Trả về (category hoặc None, xác suất, đủ_chắc_để_tự_xếp)."""
        best, prob = self.model.predict(feats, [c.slug for c in self.cfg.categories])
        cat = self.cfg.category(best) if best else None
        sure = bool(cat and self.cfg.auto_sort and prob >= self.cfg.auto_sort_confidence
                    and self.model.docs[best] >= self.cfg.auto_sort_min_examples
                    and self.model.evidence(best, feats))
        return cat, prob, sure

    # ---------- nguồn tải ----------
    def source_for(self, p: Path, sha=None):
        if sha:
            cached = self.state.get_source(sha)
            if cached is not None:
                return cached or None
        src = describe_source(p, read_motw(p), self.sources.lookup(p))
        if sha:
            self.state.save_source(sha, src)
        return src

    def remember_source(self, src, slug, old_slug=None):
        keys = source_keys(src)
        # nhớ theo cả trang (vd 'Messenger nói chung', 'GitHub') thì mỗi cuộc trò chuyện / mỗi trang chỉ tính 1 lần
        chat_key = next((k for k, _, _ in keys if k.startswith("chat:")), None) or \
            next((k for k, _, _ in keys if k.startswith("title:")), None)
        new_chat = chat_key is None or not self.state.map_get(chat_key).get(slug)
        for key, _, replace in keys:
            if old_slug and replace:
                self.state.map_remove(key, old_slug)
            if key.startswith("site:") and not new_chat:
                continue
            self.state.map_add(key, slug)

    def name_hint(self, src):
        """Tên nhóm/trang khớp tên thư mục? Trả về (category, đủ_mạnh_để_tự_xếp)."""
        if not src:
            return None, False
        title = _ascii(src.get("title", ""))
        weak_text = f"{title} {src.get('site', '')} {_ascii(src.get('host', ''))}"
        weak = None
        for c in self.cfg.categories:
            cname = _ascii(c.name)
            words = [w for w in re.split(r"[^a-z0-9]+", cname) if len(w) >= 2 and w not in GENERIC_NAME_WORDS]
            if title and words and all(_has_phrase(title, w) for w in words):
                return c, True
            for anchors, terms, strong in CONCEPTS:
                if not any(_has_phrase(cname, a) for a in anchors):
                    continue
                if strong and title and any(_has_phrase(title, t) for t in terms):
                    return c, True
                if weak is None and any(_has_phrase(weak_text, t) for t in terms):
                    weak = c
        return weak, False

    def source_rule(self, src):
        """Nguồn này lần trước bạn xếp vào đâu? Trả về (category, lý do) nếu đủ chắc để tự xếp."""
        if not src:
            return None, None
        for key, need, _ in source_keys(src):
            m = self.state.map_get(key)
            if not m:
                continue
            if len(m) > 1:
                return None, None          # bạn từng xếp nguồn này vào nhiều chỗ khác nhau → hỏi
            slug, n = next(iter(m.items()))
            cat = self.cfg.category(slug)
            if slug == Model.NONE or not cat:
                return None, None
            if key == "site:moodle" and _is_study_folder(cat.name):
                need = 1                   # Moodle → thư mục Học tập: chọn 1 lần là đủ
            if n >= need:
                what = {"chat": "cùng nhóm/cuộc trò chuyện", "title": "cùng trang",
                        "site": "cùng nguồn"}[key.split(":", 1)[0]]
                return cat, f"{what} với file bạn từng xếp vào đây"
        cat, strong = self.name_hint(src)
        if cat and strong:
            return cat, f"tên «{src['title']}» khớp với thư mục"
        return None, None

    def _root_of(self, path: Path):
        k = _norm(path)
        best = None
        for r in self.roots:
            rk = _norm(r.path)
            if k.startswith(rk + os.sep) and (best is None or len(rk) > len(_norm(best.path))):
                best = r
        return best

    # ---------- thêm category ----------
    def add_category(self, name, icon="📁", folder: Path = None, upload_existing=False):
        """Tạo category mới: folder trên máy + topic Telegram + ghi vào config.ini.
        Trả về (category, lỗi, có_tạo_mới_không)."""
        name = " ".join(name.split()).rstrip(". ")
        if not name or len(name) > 40:
            return None, "Tên thư mục phải từ 1 đến 40 ký tự", False
        if NAME_BAD.search(name):
            return None, 'Tên không được chứa các ký tự  < > : " / \\ | ? * [ ]', False
        for c in self.cfg.categories:
            if c.name.casefold() == name.casefold() or (folder and _norm(c.folder) == _norm(folder)):
                return c, f"Đã có {c.label} rồi", False
        slug = base = slugify(name)
        n = 2
        while self.cfg.category(slug):
            slug, n = f"{base}-{n}", n + 1
        default_folder = self.cfg.library_dir / name
        cat = Category(name=name, slug=slug, icon=icon or "📁", folder=folder or default_folder, auto=[], chat_id="")
        cat.folder.mkdir(parents=True, exist_ok=True)
        if self.config_path:
            extra = "" if _norm(cat.folder) == _norm(default_folder) else f"folder = {cat.folder}\n"
            with open(self.config_path, "a", encoding="utf-8") as f:
                f.write(f"\n[category: {name}]\nicon = {cat.icon}\n{extra}")
        self.cfg.categories.append(cat)
        if upload_existing or self.state.meta(f"root:{cat.folder}") is None:
            # folder mới: mọi file trong đó (kể cả file vừa được xếp vào) đều cần backup
            self.state.set_meta(f"root:{cat.folder}", "upload")
        self.roots = self._build_roots()
        self.skip_dirs = {_norm(r.path) for r in self.roots}
        self.router.target(f"cat:{cat.slug}")          # tạo topic ngay
        self.refresh_keyboards()
        log.info("Đã tạo category mới %s → %s", cat.label, cat.folder)
        return cat, None, True

    def discover_folders(self):
        """Folder mới bạn tạo trong library_dir trên máy → tự thành category + topic mới."""
        lib = self.cfg.library_dir
        if not self.cfg.auto_categories or not lib.is_dir():
            return
        known = {_norm(c.folder) for c in self.cfg.categories}
        try:
            entries = list(os.scandir(lib))
        except OSError:
            return
        seen = set()
        for e in entries:
            try:
                if not e.is_dir() or e.is_symlink():
                    continue
            except OSError:
                continue
            k = _norm(e.path)
            if (e.name.startswith(".") or _match(e.name, self.cfg.exclude_dirs)
                    or DEFAULT_FOLDER_NAMES.match(e.name) or k in known):
                continue
            seen.add(k)
            if not self.once and k not in self.new_dirs:
                continue        # đợi lần quét sau: tránh lúc bạn đang gõ tên folder
            cat, err, created = self.add_category(e.name, folder=Path(e.path), upload_existing=True)
            if created:
                self.router.send(f"cat:{cat.slug}", lambda c, t: self.tg.send_message(
                    f"📁 Thấy thư mục mới trên máy {HOST}:\n{cat.folder}\n"
                    "→ Đã tạo topic này. File trong thư mục sẽ được backup lên đây.", c, t))
            elif err and k not in self.warned:
                log.warning("Không nhận folder %s làm category: %s", e.path, err)
                self.warned.add(k)
        self.new_dirs = seen

    def refresh_keyboards(self):
        """Thêm nút của category mới vào các file đang chờ phân loại."""
        for q in self.state.open_classify_questions():
            if not q.q_msg:
                continue
            try:
                self.tg.call("editMessageReplyMarkup", {
                    "chat_id": q.chat, "message_id": q.q_msg,
                    "reply_markup": _kb(kb_classify(q.id, self.cfg.categories, q.sha,
                                                    reclassify=q.kind == "reclass"))}, tries=1)
            except TelegramFatal:
                raise
            except TelegramError:
                pass

    def _reply(self, chat, thread, text):
        try:
            self.tg.send_message(text, chat, thread)
        except TelegramFatal:
            raise
        except TelegramError as e:
            log.warning("Không trả lời được: %s", e)

    def on_message(self, msg):
        """Lệnh /new, /list, /help và câu trả lời tên thư mục mới."""
        chat = str((msg.get("chat") or {}).get("id"))
        text = (msg.get("text") or "").strip()
        if chat not in self.allowed_chats or not text:
            return
        thread = msg.get("message_thread_id") if msg.get("is_topic_message") else None
        reply_id = (msg.get("reply_to_message") or {}).get("message_id")
        key = f"newcat:{chat}:{reply_id}"
        qid = self.state.meta(key) if reply_id else None
        if qid:
            return self._name_for_question(int(qid), key, chat, thread, reply_id, msg["message_id"], text)
        gkey = f"grpname:{chat}:{reply_id}"
        gid = self.state.meta(gkey) if reply_id else None
        if gid:
            return self._rename_group(int(gid), gkey, chat, thread, reply_id, msg["message_id"], text)
        m = re.match(r"^/(\w+)(?:@\w+)?\s*(.*)$", text, re.S)
        if not m:
            return
        cmd, arg = m.group(1).lower(), m.group(2).strip()
        if cmd in ("new", "them", "add", "tao"):
            if not arg:
                return self._reply(chat, thread, "Cú pháp: /new Tên thư mục   (vd: /new 🏖 Du lịch)")
            icon, name = parse_category_text(arg)
            cat, err, created = self.add_category(name, icon)
            if created:
                self._reply(chat, thread, f"✅ Đã tạo {cat.label}\n📂 Trên máy: {cat.folder}\n💬 Topic: {cat.label}")
            else:
                self._reply(chat, thread, f"⚠️ {err}")
        elif cmd in ("list", "ds"):
            lines = [f"{c.label} → {c.folder}" + (f"  (tự xếp: {' '.join(c.auto)})" if c.auto else "")
                     for c in self.cfg.categories]
            self._reply(chat, thread, "📚 Các thư mục:\n" + ("\n".join(lines) or "(chưa có)"))
        elif cmd in ("sort", "quet", "phanloai", "don"):
            self._reply(chat, thread, "🧹 Đang quét file cũ…")
            self._reply(chat, thread, self.plan_backlog())
        elif cmd in ("help", "start"):
            self._reply(chat, thread, HELP_TEXT)

    def _name_for_question(self, qid, key, chat, thread, prompt_id, msg_id, text):
        icon, name = parse_category_text(text)
        cat, err, created = self.add_category(name, icon)
        if not cat:
            return self._reply(chat, thread, f"⚠️ {err} — trả lời lại tin nhắn của bot bằng tên khác nhé")
        self.state.del_meta(key)
        q = self.state.question(qid)
        if not q or q.status != "open":
            return self._reply(chat, thread, f"✅ Đã có {cat.label} (file kia đã được xử lý trước đó)")
        try:
            result = self.act_classify(q, cat)
        except (OSError, FileChanged) as e:
            self.state.set_meta(key, str(qid))
            return self._reply(chat, thread, f"⚠️ Đã tạo {cat.label} nhưng chưa chuyển được file ({e}). "
                                             "Bấm nút trên file để thử lại.")
        try:      # dọn tin nhắn hỏi tên + câu trả lời
            self.tg.call("deleteMessages", {"chat_id": chat, "message_ids": [prompt_id, msg_id]}, tries=1)
        except TelegramFatal:
            raise
        except TelegramError:
            self._reply(chat, thread, result)
        log.info("Tạo %s và xếp file %s vào đó", cat.label, q.path)

    # ---------- nút bấm ----------
    def poll(self, timeout: int, confirm=False):
        """Nhận các lần bấm nút từ Telegram (long polling).
        Offset chỉ giữ trong bộ nhớ: Telegram tự giữ các lần bấm chưa xác nhận (tới 24h),
        nên khởi động lại vẫn nhận được mà không sợ lệch số thứ tự update."""
        updates = self.tg.call("getUpdates", {"offset": self.offset, "timeout": timeout,
                                              "allowed_updates": ["callback_query", "message"]},
                               timeout=timeout + 15, tries=2) or []
        for u in updates:
            self.offset = u["update_id"] + 1
            if u.get("message"):
                try:
                    self.on_message(u["message"])
                except (TelegramFatal, NetworkError):
                    raise
                except Exception:
                    log.exception("Lỗi khi xử lý tin nhắn")
                continue
            cq = u.get("callback_query")
            if not cq:
                continue
            try:
                self.on_callback(cq)
            except (TelegramFatal, NetworkError):
                raise
            except Exception:
                log.exception("Lỗi khi xử lý nút bấm %r", cq.get("data"))
                self.tg.answer(cq["id"], "⚠️ Có lỗi, xem tele-backup.log")
        if confirm and updates:      # báo Telegram đã xử lý xong (chế độ --once)
            self.tg.call("getUpdates", {"offset": self.offset, "timeout": 0, "limit": 1}, tries=1)

    def on_callback(self, cq):
        chat = str(((cq.get("message") or {}).get("chat") or {}).get("id"))
        if chat not in self.allowed_chats:
            log.warning("Bỏ qua nút bấm từ chat lạ %s", chat)
            return
        data = cq.get("data") or ""
        action, _, rest = data.partition(":")
        try:
            text = self.handle(action, rest)
        except PermissionError:
            text = "⚠️ File đang được mở ở chương trình khác — đóng file rồi bấm lại"
        except FileChanged:
            text = "⚠️ File đang được ghi — đợi chút rồi bấm lại"
        except OSError as e:
            text = f"⚠️ Lỗi trên máy: {e}"
        log.info("Nút %s → %s", data, text)
        self.tg.answer(cq["id"], text)

    def handle(self, action, rest) -> str:
        if action == "o":
            for path in self.state.paths_with_sha(rest):
                if os.path.exists(path):
                    reveal(Path(path))
                    return f"📂 Đã mở thư mục trên máy {HOST}"
            return "Không tìm thấy file này trên máy nữa"

        if action == "r":
            return self.act_reclassify(rest)
        if action == "b":
            return self.act_group(rest)

        qid, _, arg = rest.partition(":")
        q = self.state.question(int(qid)) if qid.isdigit() else None
        if not q:
            return "Không tìm thấy câu hỏi này"
        if action == "O":
            # file có sẵn có thể đã được xếp sang folder khác → tìm lại theo nội dung
            others = [p for p in self.state.paths_with_sha(q.sha) if _norm(p) != _norm(q.path)] if q.sha else []
            for path in [q.dup_of] + others:
                if path and os.path.exists(path):
                    reveal(Path(path))
                    return f"📂 Đã mở chỗ file có sẵn trên máy {HOST}"
            return "File có sẵn không còn ở đó nữa"
        if q.status != "open":
            return "Đã xử lý rồi"
        if action == "c":
            cat = self.cfg.category(arg)
            if not cat:
                return "Category này không còn trong config.ini"
            return self.act_classify(q, cat)
        if action == "k":
            return self.act_classify(q, None)
        if action == "n":
            m = self.tg.send_message(
                f"✏️ Trả lời tin nhắn này bằng TÊN THƯ MỤC MỚI cho:\n📄 {q.shown}\n"
                "(muốn có icon thì gõ emoji trước, vd: 🏖 Du lịch)",
                q.chat, q.thread, markup={"force_reply": True, "input_field_placeholder": "Tên thư mục mới"})
            self.state.set_meta(f"newcat:{q.chat}:{m['message_id']}", str(q.id))
            return "✏️ Gõ tên thư mục mới để trả lời bot"
        if action == "s":
            return self.act_skip(q)
        if action == "d":
            return self.act_trash_new(q)
        if action == "g":
            return self.act_keep_both(q)
        if action == "x":
            self.state.close_question(q.id)
            self._restore_open_kb(q)
            return "↩️ Giữ chỗ cũ"
        return "Nút không hợp lệ"

    def _restore_open_kb(self, q):
        try:
            self.tg.call("editMessageReplyMarkup", {"chat_id": q.chat, "message_id": q.q_msg,
                                                    "reply_markup": _kb(kb_open(q.sha))}, tries=1)
        except TelegramFatal:
            raise
        except TelegramError:
            pass

    def act_reclassify(self, prefix) -> str:
        """🔄 Đổi chỗ: hiện lại các nút thư mục ngay trên file đã backup."""
        row = self.state.db.execute("SELECT sha256 FROM blobs WHERE sha256 LIKE ?", (prefix + "%",)).fetchone()
        path = next((Path(x) for x in self.state.paths_with_sha(prefix) if os.path.exists(x)), None)
        if not row or not path:
            return "Không tìm thấy file này trên máy nữa"
        sha = row[0]
        blob = self.state.blob(sha)
        root = self._root_of(path)
        root_path = root.path if root else path.parent
        st = os.stat(path)
        qid = self.state.new_question("reclass", root_path, path, st, sha, show_path(root_path, path))
        self.state.set_question_msgs(qid, blob.chat or self.cfg.chat_id, blob.thread, blob.ids, blob.ids[-1], True)
        self.tg.call("editMessageReplyMarkup", {
            "chat_id": blob.chat or self.cfg.chat_id, "message_id": blob.ids[-1],
            "reply_markup": _kb(kb_classify(qid, self.cfg.categories, sha, reclassify=True))}, tries=2)
        return "🔄 Chọn thư mục mới ở các nút bên dưới file"

    def _same_file(self, p: Path, q) -> bool:
        try:
            st = os.stat(p)
        except OSError:
            return False
        if st.st_size != q.size:
            return False
        return st.st_mtime_ns == q.mtime_ns or sha256_stable(p) == q.sha

    def act_classify(self, q, cat) -> str:
        """cat = None nghĩa là 'Để nguyên chỗ cũ' → backup vào topic Chung."""
        p = Path(q.path)
        key = f"cat:{cat.slug}" if cat else "general"
        label = self.router.title(key)
        if q.kind == "reclass" and cat and _norm(p).startswith(_norm(cat.folder) + os.sep):
            self.state.close_question(q.id)
            self._restore_open_kb(q)
            return f"Vẫn ở {label}"
        src = self.state.get_source(q.sha) or None
        feats = file_features(Path(q.root), p, q.size, src)
        old_slug = None
        if q.kind == "reclass":
            feats = [f for f in feats if not f.startswith(("src:", "dir:"))]
            r = self._root_of(p)
            old_slug = r.cat.slug if r and r.kind == "category" else None
        note, dest = "", None
        if self._same_file(p, q):
            dest = move_into(Path(q.root), p, cat.folder) if cat else p
        elif p.exists():
            note = " (file trên máy đã bị sửa nên chỉ xếp bản backup)"
        else:
            note = " (file không còn trên máy, chỉ xếp bản backup)"
        here = dest or p
        shown = show_path(cat.folder, here) if (cat and dest) else q.shown
        fake_st = SimpleNamespace(st_size=q.size, st_mtime=q.mtime_ns / 1e9)
        self._relocate(q, key, shown, here, fake_st)
        self._tidy_inbox(q, f"✅ Đã xếp vào {label}")
        if dest and dest != p:
            self.state.forget(p)
        if dest:
            self.state.mark(dest, os.stat(dest), q.sha, "uploaded" if cat else "kept")
        self.state.close_question(q.id)
        self.learn(cat.slug if cat else Model.NONE, feats, dest or p)
        self.remember_source(src, cat.slug if cat else Model.NONE, old_slug)
        return f"✅ Đã xếp vào {label}{note}"

    def act_skip(self, q) -> str:
        if q.has_file:
            blob = self.state.blob(q.sha)
            self._tidy_inbox(q, "🚫 Không backup")
            if blob and blob.ids == q.ids:
                self.state.drop_blob(q.sha)
        else:
            self._tidy_inbox(q, "🚫 Không backup")
        p = Path(q.path)
        if p.exists():
            self.state.mark(p, os.stat(p), q.sha, "ignored")
            src = self.state.get_source(q.sha) or None
            self.learn(Model.NONE, file_features(Path(q.root), p, q.size, src), p)
            self.remember_source(src, Model.NONE)
        self.state.close_question(q.id)
        return "🚫 Đã bỏ qua, không backup file này"

    # ---------- dọn file cũ: /sort ----------
    def plan_backlog(self) -> str:
        """Gom file cũ (nằm ngay trong Downloads/Desktop…) thành nhóm, gửi đề xuất thư mục lên Telegram."""
        for g in self.state.open_groups():          # bỏ đề xuất cũ chưa xử lý
            self.state.update_group(g.id, status="expired")
            if g.msg_id:
                try:
                    self.tg.edit(g.chat, g.msg_id, "⌛ Đề xuất cũ — đã thay bằng lần /sort mới", None)
                except TelegramFatal:
                    raise
                except TelegramError:
                    pass
        status = dict(self.state.db.execute("SELECT path, status FROM files").fetchall())
        busy = self.state.open_question_paths()
        groups, roots_used, n, items = {}, [], 0, []
        self.sources.refresh(force=True)
        for r in self.roots:
            if r.kind != "inbox" or not r.path.is_dir():
                continue
            try:
                entries = list(os.scandir(r.path))
            except OSError:
                continue
            for e in entries:
                try:
                    if not e.is_file(follow_symlinks=False) or _match(e.name, self.cfg.exclude):
                        continue
                    st = e.stat()
                except OSError:
                    continue
                key = str(Path(e.path))
                if key not in status or status[key] in ("asking", "ignored", "kept") or key in busy:
                    continue
                p = Path(e.path)
                src = self.source_for(p)
                items.append((key, r, st.st_size, src, file_features(r.path, p, st.st_size, src)))
            roots_used.append(r.path.name)
        chat_count = Counter(src["chat"] for *_, src, _ in items if src and src.get("chat"))
        for key, r, size, src, feats in items:
            gsrc = None
            scat, _ = self.source_rule(src)
            hint, strong = self.name_hint(src)
            cat, prob, _ = self.guess(feats)
            if scat or (hint and strong):
                c = scat or hint
                gk, name, icon, slug = ("cat", c.slug), c.name, c.icon, c.slug
            elif (src and src.get("chat") and chat_count[src["chat"]] >= 2
                  and not src["chat"].startswith("moodle")):
                # nhiều file từ cùng 1 nhóm/cuộc trò chuyện → 1 nhóm riêng, bạn đặt tên thư mục
                gk, icon, slug = ("chat", src["chat"]), "💬", None
                name = NAME_BAD.sub(" ", src.get("title") or "").strip()[:40] or \
                    f"{src['label'].split(' (')[0]} {src['chat'].split('/')[-1][-4:]}"
                gsrc = src
            elif cat and prob >= 0.7 and self.model.docs[cat.slug] >= 2:
                gk, name, icon, slug = ("cat", cat.slug), cat.name, cat.icon, cat.slug
            else:
                name, icon = propose_category(feats)
                ex = next((c for c in self.cfg.categories if c.name.casefold() == name.casefold()), None)
                if not ex and hint:
                    ex = hint
                gk, slug = (("cat", ex.slug), ex.slug) if ex else (("new", name), None)
                if ex:
                    name, icon = ex.name, ex.icon
            g = groups.setdefault(gk, {"name": name, "icon": icon, "slug": slug, "files": [], "src": gsrc})
            g["files"].append([key, str(r.path), size])
            n += 1
        if not n:
            return "🧹 Không có file cũ nào cần xếp trong " + (", ".join(roots_used) or "inbox")
        small = [k for k, g in groups.items() if k[0] == "new" and len(g["files"]) < 3]
        if len(small) > 1:                          # gộp nhóm lẻ tẻ thành "Khác"
            other = groups.setdefault(("new", "Khác"), {"name": "Khác", "icon": "🗃", "slug": None, "files": []})
            for k in small:
                if k != ("new", "Khác"):
                    other["files"] += groups.pop(k)["files"]
        order = sorted(groups.values(), key=lambda g: (g["slug"] is None, -len(g["files"])))
        self.router.send("inbox", lambda c, t: self.tg.send_message(
            f"🧹 Dọn file cũ: {n} file trong {', '.join(roots_used)} → {len(order)} nhóm.\n"
            "Bấm nút dưới từng nhóm: ✅ xếp + backup, 📁 chỉ xếp (không backup), ↪️ chọn thư mục khác, "
            "✏️ đổi tên thư mục mới, ⏭ bỏ qua. Mỗi lần bạn xếp, tool học thêm để sau tự xếp file mới.", c, t))
        for g in order:
            gid = self.state.new_group(g)
            if g.get("src"):
                self.state.set_group_src(gid, g["src"])
            chat, thread, m = self.router.send("inbox", lambda c, t: self.tg.send_message(
                self._group_text(self.state.group(gid)), c, t, kb_group(gid)))
            self.state.update_group(gid, chat=str(chat), thread=thread, msg_id=m["message_id"])
        log.info("/sort: %d file → %d nhóm", n, len(order))
        return f"🧹 Đã gửi {len(order)} nhóm ({n} file) vào {TOPIC_INBOX}"

    def _group_text(self, g, footer=""):
        files = g.files
        size = sum(f[2] for f in files)
        names = [Path(f[0]).name for f in files[:6]]
        more = f" (+{len(files) - 6})" if len(files) > 6 else ""
        cat = self.cfg.category(g.slug) if g.slug else None
        target = f"➡️ {cat.label} (thư mục đã có)" if cat else f"🆕 {g.icon} {g.name} (sẽ tạo mới)"
        gsrc = self.state.group_src(g.id)
        if gsrc:
            target = f"💬 Cùng nhóm / cuộc trò chuyện: {gsrc['label']}\n{target}"
        tip = ""
        if g.name == "File cài đặt" and not cat:
            tip = "\n💡 File cài đặt thường không cần backup → nên chọn 📁 Chỉ xếp hoặc ⏭ Bỏ qua"
        return (f"{target}\n📦 {len(files)} file · {human(size)}\n"
                f"Ví dụ: {', '.join(names)}{more}{tip}" + (f"\n\n{footer}" if footer else ""))

    def act_group(self, rest) -> str:
        gid, _, op = rest.partition(":")
        g = self.state.group(int(gid)) if gid.isdigit() else None
        if not g:
            return "Không tìm thấy nhóm này"
        if g.status != "open":
            return "Nhóm này đã xử lý rồi"
        if op in ("ok", "mv"):
            return self._run_group(g, backup=op == "ok")
        if op == "sk":
            self.state.update_group(g.id, status="skipped")
            self.tg.edit(g.chat, g.msg_id, self._group_text(g, "⏭ Đã bỏ qua — file để nguyên"), None)
            return "⏭ Đã bỏ qua nhóm này"
        if op == "ch":
            self.tg.edit(g.chat, g.msg_id, self._group_text(g, "↪️ Chọn thư mục cho cả nhóm:"),
                         kb_group_choose(g.id, self.cfg.categories))
            return "Chọn thư mục"
        if op == "bk":
            self.tg.edit(g.chat, g.msg_id, self._group_text(g), kb_group(g.id))
            return "↩️"
        if op.startswith("to:"):
            cat = self.cfg.category(op[3:])
            if not cat:
                return "Thư mục này không còn"
            self.state.update_group(g.id, slug=cat.slug, name=cat.name, icon=cat.icon)
            self.tg.edit(g.chat, g.msg_id, self._group_text(self.state.group(g.id)), kb_group(g.id))
            return f"Nhóm sẽ vào {cat.label}"
        if op == "rn":
            m = self.tg.send_message("✏️ Trả lời tin nhắn này bằng TÊN THƯ MỤC cho nhóm "
                                     f"{g.icon} {g.name} ({len(g.files)} file)\n(có thể gõ emoji trước, vd: 📚 Học tập)",
                                     g.chat, g.thread,
                                     markup={"force_reply": True, "input_field_placeholder": "Tên thư mục"})
            self.state.set_meta(f"grpname:{g.chat}:{m['message_id']}", str(g.id))
            return "✏️ Gõ tên thư mục để trả lời bot"
        return "Nút không hợp lệ"

    def _rename_group(self, gid, key, chat, thread, prompt_id, msg_id, text):
        g = self.state.group(gid)
        self.state.del_meta(key)
        if not g or g.status != "open":
            return self._reply(chat, thread, "Nhóm này đã xử lý rồi")
        icon, name = parse_category_text(text)
        name = " ".join(name.split()).rstrip(". ")
        if not name or len(name) > 40 or NAME_BAD.search(name):
            self.state.set_meta(key, str(gid))
            return self._reply(chat, thread, '⚠️ Tên 1–40 ký tự, không chứa < > : " / \\ | ? * [ ] — trả lời lại nhé')
        ex = next((c for c in self.cfg.categories if c.name.casefold() == name.casefold()), None)
        if ex:
            self.state.update_group(gid, slug=ex.slug, name=ex.name, icon=ex.icon)
        else:
            self.state.update_group(gid, slug=None, name=name, icon=icon)
        self.tg.edit(g.chat, g.msg_id, self._group_text(self.state.group(gid)), kb_group(gid))
        try:
            self.tg.call("deleteMessages", {"chat_id": chat, "message_ids": [prompt_id, msg_id]}, tries=1)
        except TelegramFatal:
            raise
        except TelegramError:
            pass

    def _run_group(self, g, backup: bool) -> str:
        if g.slug and self.cfg.category(g.slug):
            cat = self.cfg.category(g.slug)
        else:
            cat, err, _ = self.add_category(g.name, g.icon)
            if not cat:
                return f"⚠️ {err}"
        moved, skipped, learned = 0, 0, 0
        for path, root, size in g.files:
            p, rootp = Path(path), Path(root)
            try:
                if os.stat(p).st_size != size:
                    skipped += 1
                    continue
                src = self.source_for(p)
                feats = file_features(rootp, p, size, src)
                dest = move_into(rootp, p, cat.folder)
            except OSError:
                skipped += 1
                continue
            self.state.forget(p)
            self.remember_source(src, cat.slug)
            if backup:     # mtime -1: lượt quét sau sẽ upload; 'sorted' để không học lại lần nữa
                self.state.db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?)",
                                      (str(dest), size, -1, None, "sorted", _now()))
            else:
                self.state.mark(dest, os.stat(dest), None, "kept", commit=False)
            if learned < MAX_EXAMPLES_PER_GROUP:
                self.model.add(cat.slug, feats)
                self.state.db.execute("INSERT INTO examples (slug, feats, path, created_at) VALUES (?,?,?,?)",
                                      (cat.slug, json.dumps(feats), str(dest), _now()))
                learned += 1
            moved += 1
        self.state.commit()
        self.state.update_group(g.id, status="done", slug=cat.slug)
        msg = f"✅ Đã chuyển {moved} file vào {cat.label}" + (
            " — đang backup dần lên topic" if backup else " (không backup)") + (
            f"\n⚠️ Bỏ qua {skipped} file đã bị đổi / không còn / đang mở" if skipped else "")
        self.tg.edit(g.chat, g.msg_id, self._group_text(g, msg), None)
        log.info("/sort: chuyển %d file vào %s (backup=%s, bỏ qua %d)", moved, cat.folder, backup, skipped)
        return msg.split("\n")[0]

    def act_trash_new(self, q) -> str:
        p = Path(q.path)
        if p.exists():
            if not self._same_file(p, q):
                return "File mới tải đã bị sửa — không xoá để tránh mất dữ liệu"
            to_trash(p)
        self.state.forget(p)
        self.state.close_question(q.id)
        try:
            self.tg.edit(q.chat, q.q_msg, self._dup_text(q, "🗑 Đã chuyển bản mới tải vào Thùng rác"),
                         kb_duplicate(q.id, done=True))
        except (NetworkError, TelegramFatal):
            raise
        except TelegramError:
            pass
        return "🗑 Đã chuyển bản mới tải vào Thùng rác"

    def act_keep_both(self, q) -> str:
        p = Path(q.path)
        if p.exists():
            st = os.stat(p)
            if not self.state.blob(q.sha):          # nội dung chưa có trên Telegram → backup luôn
                res = self.ensure_backup("general", q.shown, p, st.st_size, st.st_mtime, q.sha)
                if res:
                    self.state.add_blob(q.sha, st.st_size, p, res[2], res[0], res[1])
            self.state.mark(p, st, q.sha, "kept")
        self.state.close_question(q.id)
        try:
            self.tg.edit(q.chat, q.q_msg, self._dup_text(q, "✋ Đã giữ cả hai"), kb_duplicate(q.id, done=True))
        except (NetworkError, TelegramFatal):
            raise
        except TelegramError:
            pass
        return "✋ Đã giữ cả hai file"


# ─────────────────────────────── lệnh phụ ───────────────────────────────
def cmd_get_chat_id(tg: Telegram):
    updates = tg.call("getUpdates", {"timeout": 0, "allowed_updates":
                                     ["message", "my_chat_member", "callback_query"]}, tries=2) or []
    chats = {}
    for u in updates:
        msg = (u.get("message") or u.get("edited_message") or u.get("channel_post")
               or u.get("my_chat_member") or {})
        if msg.get("chat"):
            chats[msg["chat"]["id"]] = msg["chat"]
    if not chats:
        print("Chưa thấy tin nhắn nào tới bot.\n"
              "→ Nhóm: thêm bot vào nhóm (hoặc gửi /start@tên_bot trong nhóm) rồi chạy lại lệnh này.\n"
              "→ Chat riêng: bấm Start với bot rồi chạy lại.")
        return
    for cid, c in chats.items():
        name = c.get("title") or " ".join(filter(None, [c.get("first_name"), c.get("last_name")]))
        forum = "  ✅ đã bật Topics" if c.get("is_forum") else ""
        print(f"chat_id = {cid}    ({c.get('type')}: {name or c.get('username', '')}){forum}")
    print("→ Dán số chat_id vào config.ini (dùng category thì lấy id của NHÓM đã bật Topics, dạng -100…)")


def autodetect_chat_id(cfg: Config, tg: Telegram, config_path: Path) -> str:
    """chat_id để trống → tự tìm nhóm (đã bật Topics nếu dùng category) mà bot đang ở,
    rồi ghi luôn vào config.ini."""
    try:
        updates = tg.call("getUpdates", {"timeout": 0, "allowed_updates":
                                         ["message", "my_chat_member", "callback_query"]}, tries=2) or []
    except TelegramError as e:
        if "409" in str(e) or "conflict" in str(e).lower():
            sys.exit(f"Telegram báo xung đột ({e}).\n→ Bot này đang được chương trình khác dùng (webhook hoặc "
                     "một tool khác cũng đọc tin nhắn). Mỗi bot chỉ nên dùng cho tele-backup.\n"
                     "→ Hoặc tự dán chat_id vào config.ini.")
        raise
    ids = []
    for u in updates:
        for key in ("message", "edited_message", "my_chat_member"):
            obj = u.get(key) or {}
            chat = obj.get("chat") or {}
            if chat.get("type") in ("group", "supergroup", "private") and chat.get("id") not in ids:
                ids.append(chat["id"])
            if obj.get("migrate_to_chat_id") and obj["migrate_to_chat_id"] not in ids:
                ids.append(obj["migrate_to_chat_id"])     # nhóm thường → siêu nhóm khi bật Topics
    found = []
    for cid in reversed(ids):                             # mới nhất trước
        try:
            chat = tg.call("getChat", {"chat_id": cid}, tries=2, strict=False)
        except TelegramFatal:
            raise
        except TelegramError:
            continue
        if cfg.use_topics and not chat.get("is_forum"):
            continue
        found.append(chat)
    if not found:
        me = tg.call("getMe", tries=2) or {}
        sys.exit(f"Chưa có chat_id và không tự tìm được nhóm nào "
                 f"(token là của bot @{me.get('username')}, nhận {len(updates)} cập nhật, thấy {len(ids)} chat).\n"
                 + ("→ Tạo nhóm, bật Chủ đề (Topics), thêm bot làm admin rồi chạy lại.\n" if cfg.use_topics else
                    "→ Mở chat với bot, bấm Start rồi chạy lại.\n")
                 + "→ Hoặc chạy  python backup.py --get-chat-id  rồi tự dán vào config.ini.")
    chat = found[0]
    cid = str(chat["id"])
    text = config_path.read_text(encoding="utf-8-sig")
    new, n = re.subn(r"(?m)^(chat_id[ \t]*=)[ \t]*$", rf"\g<1> {cid}", text, count=1)
    if n:
        config_path.write_text(new, encoding="utf-8")
    name = chat.get("title") or chat.get("first_name") or ""
    log.info("Tự tìm được chat_id = %s (%s)%s", cid, name, " — đã ghi vào config.ini" if n else "")
    if len(found) > 1:
        log.info("Bot đang ở nhiều nhóm, đã chọn nhóm mới nhất. Các nhóm khác: %s",
                 ", ".join(f"{c['id']} ({c.get('title', '')})" for c in found[1:]))
    return cid


def cmd_test(cfg: Config, state: State, tg: Telegram):
    router = Router(cfg, state, tg)
    me = tg.call("getMe", tries=2) or {}
    print(f"Bot: @{me.get('username')}   ·   chat_id: {cfg.chat_id}")
    register_commands(tg)
    keys = ["general"]
    if cfg.categories:
        keys = ["inbox", "general"] + [f"cat:{c.slug}" for c in cfg.categories]
    if not cfg.use_topics:
        keys = keys[:1]
    for k in keys:
        router.send(k, lambda c, t: tg.send_message(
            f"✅ tele-backup trên {HOST} kết nối OK — {router.title(k)}", c, t))
        print(f"  ✔ {router.title(k)}")
    print("Đã gửi tin nhắn thử — mở Telegram kiểm tra nhé.")


def cmd_status(state: State):
    n, size = state.db.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM blobs").fetchone()
    print(f"Đã gửi lên Telegram: {n} file ({human(size)})")
    print(f"Đang chờ bạn bấm nút: {state.open_questions()} file")
    for status, cnt in state.db.execute("SELECT status, COUNT(*) FROM files GROUP BY status ORDER BY 2 DESC"):
        print(f"  • {STATUS_LABELS.get(status, status)}: {cnt}")
    nsrc = state.db.execute("SELECT COUNT(DISTINCT key) FROM source_map").fetchone()[0]
    if nsrc:
        print(f"Đã nhớ {nsrc} nguồn tải (nhóm chat, trang, Moodle…) → thư mục")
    learned = state.db.execute("SELECT slug, COUNT(*) FROM examples GROUP BY slug ORDER BY 2 DESC").fetchall()
    if learned:
        print("Đã học từ các lần bạn chọn: " + ", ".join(
            f"{'để nguyên/không backup' if s == Model.NONE else s}: {n}" for s, n in learned))
    rows = state.db.execute("SELECT path, size, uploaded_at FROM blobs ORDER BY uploaded_at DESC LIMIT 10").fetchall()
    if rows:
        print("10 file gửi gần nhất:")
        for path, sz, at in rows:
            print(f"  {at}  {human(sz):>9}  {path}")


def acquire_lock():
    f = open(LOCK_FILE, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log.error("tele-backup đang chạy rồi (có một bản khác đang chạy). Thoát.")
        sys.exit(1)
    return f


def setup_logging(verbose: bool):
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if sys.stderr is not None:            # pythonw (chạy ngầm trên Windows) không có console
        try:
            sys.stderr.reconfigure(errors="replace")
            sys.stdout.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        log.addHandler(sh)


def main():
    ap = argparse.ArgumentParser(description="Tự động gửi file mới lên Telegram để không mất file.")
    ap.add_argument("-c", "--config", type=Path, default=BASE_DIR / "config.ini",
                    help="file cấu hình (mặc định: config.ini cạnh script)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="quét 1 lần rồi thoát")
    mode.add_argument("--get-chat-id", action="store_true", help="in chat_id của bạn / nhóm")
    mode.add_argument("--test", action="store_true", help="tạo topic + gửi tin nhắn thử")
    mode.add_argument("--status", action="store_true", help="xem đã backup những gì")
    mode.add_argument("--sort", action="store_true", help="dọn file cũ: gom nhóm + gửi đề xuất thư mục lên Telegram")
    ap.add_argument("--upload-existing", action="store_true",
                    help="thư mục chưa quét lần nào: gửi luôn cả file đang có")
    ap.add_argument("-v", "--verbose", action="store_true", help="log chi tiết")
    args = ap.parse_args()

    setup_logging(args.verbose)
    cfg = load_config(args.config)
    tg = Telegram(cfg)
    try:
        if args.get_chat_id:
            return cmd_get_chat_id(tg)
        if args.status:
            return cmd_status(State(STATE_DB))
        if not cfg.chat_id:
            cfg.chat_id = autodetect_chat_id(cfg, tg, args.config)

        if args.test:
            return cmd_test(cfg, State(STATE_DB), tg)
        lock = acquire_lock()  # noqa: F841 — giữ khóa tới khi thoát
        state = State(STATE_DB)
        bk = Backup(cfg, state, tg, once=args.once, upload_existing=args.upload_existing,
                    config_path=args.config)
        register_commands(tg)
        if args.once:
            bk.poll(0, confirm=True)
            bk.scan()
            return
        if args.sort:
            bk.init_roots()
            print(bk.plan_backlog())
            return
        log.info("tele-backup chạy trên %s, quét mỗi %ds, %d category: %s",
                 HOST, cfg.scan_interval, len(cfg.categories),
                 " | ".join(f"{r.kind}:{r.path}" for r in bk.roots))
        next_scan = 0.0
        offline = None       # lúc bắt đầu mất mạng (để chỉ báo 1 lần, khỏi đầy log)
        while True:
            if time.monotonic() >= next_scan:
                try:
                    bk.scan()
                except TelegramFatal:
                    raise
                except Exception:
                    log.exception("Lỗi không mong muốn khi quét — sẽ thử lại")
                next_scan = time.monotonic() + cfg.scan_interval
            wait = max(1, int(next_scan - time.monotonic()))
            try:
                bk.poll(min(wait, POLL_MAX))
                if offline is not None:
                    log.info("Đã kết nối lại Telegram (mất %d phút)", (time.monotonic() - offline) // 60)
                    offline = None
            except TelegramFatal:
                raise
            except NetworkError as e:
                if offline is None:
                    offline = time.monotonic()
                    log.warning("Mất kết nối tới Telegram (%s) — sẽ tự thử lại", e)
                time.sleep(min(wait, 10))
            except TelegramError as e:
                log.warning("Không nhận được nút bấm (%s)", e)
                time.sleep(min(wait, 10))
            except Exception:
                log.exception("Lỗi không mong muốn khi nhận nút bấm")
                time.sleep(min(wait, 10))
    except TelegramFatal as e:
        log.error("%s", e)
        sys.exit(2)
    except TelegramError as e:
        log.error("Không gửi được tới Telegram: %s", e)
        sys.exit(1)
    except KeyboardInterrupt:
        log.info("Đã dừng.")


if __name__ == "__main__":
    main()
