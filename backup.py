#!/usr/bin/env python3
"""
tele-backup — tự động gửi file mới trong máy lên Telegram (chat riêng với bot của bạn)
để không bao giờ mất file.

Lệnh:
  python backup.py                    chạy liên tục, quét mỗi scan_interval giây
  python backup.py --once             quét 1 lần rồi thoát
  python backup.py --get-chat-id      in chat_id (nhắn /start cho bot trước)
  python backup.py --test             gửi tin nhắn thử
  python backup.py --status           xem đã backup những gì
  python backup.py --upload-existing  thư mục chưa quét lần nào: gửi luôn cả file có sẵn

Chỉ dùng thư viện chuẩn của Python 3.8+, không cần pip install gì.
"""
from __future__ import annotations

import argparse
import configparser
import fnmatch
import hashlib
import http.client
import json
import logging
import os
import re
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

if sys.version_info < (3, 8):
    sys.exit("Cần Python 3.8 trở lên.")

BASE_DIR = Path(__file__).resolve().parent
STATE_DB = BASE_DIR / "state.db"
LOG_FILE = BASE_DIR / "tele-backup.log"
LOCK_FILE = BASE_DIR / ".tele-backup.lock"
HOST = socket.gethostname()
MB = 1_000_000
MAX_FAILS = 5      # Telegram từ chối 1 file bao nhiêu lần thì bỏ qua (tới khi file đổi)
SEND_GAP = 1.1     # giây tối thiểu giữa 2 lần gọi Telegram (tránh bị giới hạn tốc độ)

STATUS_LABELS = {
    "uploaded": "đã gửi",
    "duplicate": "trùng nội dung (không gửi lại)",
    "baseline": "có sẵn từ đầu (không gửi)",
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
class Config:
    token: str
    chat_id: str
    api_base: str
    silent: bool
    watch_dirs: list
    exclude: list
    exclude_dirs: list
    first_run: str
    upload_modified: bool
    scan_interval: int
    settle_seconds: int
    part_mb: float
    max_file_mb: float


def _lines(value: str) -> list:
    return [s.strip() for s in value.splitlines()
            if s.strip() and not s.strip().startswith(("#", ";"))]


def _expand_dir(raw: str) -> Path:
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
    cfg = Config(
        token=t.get("bot_token", fallback="").strip(),
        chat_id=t.get("chat_id", fallback="").strip(),
        api_base=t.get("api_base", fallback="https://api.telegram.org").strip().rstrip("/"),
        silent=t.getboolean("silent", fallback=True),
        watch_dirs=list(dict.fromkeys(_expand_dir(d) for d in _lines(b.get("watch_dirs", fallback="")))),
        exclude=[x.lower() for x in _lines(b.get("exclude", fallback=""))],
        exclude_dirs=[x.lower() for x in _lines(b.get("exclude_dirs", fallback=""))],
        first_run=b.get("first_run", fallback="baseline").strip().lower(),
        upload_modified=b.getboolean("upload_modified", fallback=True),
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
    if not cfg.watch_dirs:
        sys.exit("watch_dirs đang trống — thêm ít nhất 1 thư mục cần theo dõi.")
    return cfg


# ─────────────────────────────── Telegram ───────────────────────────────
class TelegramError(Exception):
    """Telegram từ chối request (thử lại cũng vô ích)."""


class NetworkError(TelegramError):
    """Mất mạng / Telegram không phản hồi — để lần quét sau thử lại."""


class TelegramFatal(TelegramError):
    """Cấu hình sai (token, chat_id) — dừng chương trình."""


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

    def call(self, method, payload=None, *, file=None, tries=4, timeout=60):
        """Gọi Bot API, tự thử lại khi mất mạng / bị giới hạn tốc độ.
        file = (tên_field, tên_file, bytes) để upload."""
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
                if code in (400, 403) and ("chat" in desc.lower() or "blocked" in desc.lower()):
                    raise TelegramFatal(f"{err}\n→ Kiểm tra chat_id và nhớ bấm Start với bot.")
                if 400 <= code < 500:
                    raise TelegramError(err)
            if attempt < tries:
                log.warning("Gọi Telegram lỗi (%s) — thử lại sau %ds", err, delay)
                time.sleep(delay)
                delay = min(delay * 2, 60)
        raise NetworkError(err)

    def send_message(self, text: str):
        return self.call("sendMessage", {
            "chat_id": self.cfg.chat_id,
            "text": text[:4000],
            "disable_notification": self.cfg.silent,
            "link_preview_options": {"is_disabled": True},
        })

    def notify(self, text: str):
        """Gửi thông báo; lỗi mạng thì chỉ ghi log, không làm dừng việc backup."""
        try:
            self.send_message(text)
        except TelegramFatal:
            raise
        except TelegramError as e:
            log.warning("Không gửi được thông báo: %s", e)

    def send_document(self, filename: str, content: bytes, caption: str) -> int:
        fields = {
            "chat_id": self.cfg.chat_id,
            "caption": caption,
            "disable_notification": "true" if self.cfg.silent else "false",
        }
        res = self.call("sendDocument", fields, file=("document", filename, content), timeout=120)
        return res["message_id"]


# ─────────────────────────────── trạng thái ───────────────────────────────
def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class State:
    """Lưu file nào đã thấy / đã gửi trong state.db (SQLite) cạnh script."""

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
        """)

    def known(self) -> dict:
        return {p: (s, m) for p, s, m in self.db.execute("SELECT path, size, mtime_ns FROM files")}

    def mark(self, path, st, sha, status, commit=True):
        self.db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?)",
                        (str(path), st.st_size, st.st_mtime_ns, sha, status, _now()))
        if commit:
            self.db.commit()

    def has_blob(self, sha) -> bool:
        return self.db.execute("SELECT 1 FROM blobs WHERE sha256=?", (sha,)).fetchone() is not None

    def add_blob(self, sha, size, path, message_ids):
        self.db.execute("INSERT OR REPLACE INTO blobs VALUES (?,?,?,?,?)",
                        (sha, size, str(path), json.dumps(message_ids), _now()))
        self.db.commit()

    def meta(self, key):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))
        self.db.commit()

    def commit(self):
        self.db.commit()


# ─────────────────────────────── quét file ───────────────────────────────
class FileChanged(Exception):
    """File đang bị ghi / thay đổi trong lúc đọc."""


def _match(name: str, patterns: list) -> bool:
    n = name.lower()
    return any(fnmatch.fnmatchcase(n, p) for p in patterns)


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


def iter_files(cfg: Config, roots):
    """Duyệt các thư mục, trả về (root, đường_dẫn, stat) của từng file."""
    for root in roots:
        stack = [root]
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


def make_caption(shown: str, p: Path, st, sha: str, i: int, total: int) -> str:
    when = datetime.fromtimestamp(st.st_mtime).strftime("%d/%m/%Y %H:%M")
    ext = p.suffix.lstrip(".").lower()
    tag = f" #{ext}" if re.fullmatch(r"[^\W\d_]\w*", ext) else ""
    lines = [f"📄 {shown}",
             f"💾 {human(st.st_size)} · 🖥 {HOST} · 🕒 {when}",
             f"🔑 {sha[:16]}"]
    if total > 1:
        lines.append(f"🧩 Phần {i}/{total} — tải đủ {total} phần rồi chạy join_parts.py để ghép")
    lines.append("#backup" + tag)
    text = "\n".join(lines)
    over = _tg_len(text) - 1000        # caption tối đa 1024 ký tự
    if over > 0:
        lines[0] = "📄 …" + shown[over + 1:]
        text = "\n".join(lines)
    return text


class Backup:
    def __init__(self, cfg: Config, state: State, tg: Telegram, once=False, upload_existing=False):
        self.cfg, self.state, self.tg = cfg, state, tg
        self.once = once
        self.upload_existing = upload_existing
        self.pending = {}          # file mới/đổi thấy ở lần quét trước: path -> (size, mtime)
        self.fails = {}            # path -> số lần Telegram từ chối
        self.warned = set()

    def init_roots(self) -> list:
        """Trả về các thư mục đang tồn tại; thư mục mới thấy lần đầu thì ghi nhận file có sẵn."""
        roots = []
        for root in self.cfg.watch_dirs:
            if not root.is_dir():
                if root not in self.warned:
                    log.warning("Không thấy thư mục %s — bỏ qua (sẽ kiểm tra lại)", root)
                    self.warned.add(root)
                continue
            self.warned.discard(root)
            key = f"root:{root}"
            if self.state.meta(key) is None:
                if self.upload_existing or self.cfg.first_run == "upload":
                    self.state.set_meta(key, "upload")
                    log.info("Thư mục mới %s: sẽ gửi cả file đang có", root)
                else:
                    n = 0
                    for _, p, st in iter_files(self.cfg, [root]):
                        self.state.mark(p, st, None, "baseline", commit=False)
                        n += 1
                    self.state.commit()
                    self.state.set_meta(key, "baseline")
                    log.info("Thư mục mới %s: ghi nhận %d file có sẵn (không gửi)", root, n)
                    self.tg.notify(f"🟢 tele-backup ({HOST}) bắt đầu theo dõi:\n{root}\n"
                                   f"Đã ghi nhận {n} file có sẵn — từ giờ file mới hoặc vừa sửa "
                                   f"sẽ được gửi lên đây.")
            roots.append(root)
        return roots

    def scan(self) -> Counter:
        roots = self.init_roots()
        known = self.state.known()
        now = time.time()
        stats = Counter()
        pending = {}
        try:
            for root, p, st in iter_files(self.cfg, roots):
                key = str(p)
                sig = (st.st_size, st.st_mtime_ns)
                prev = known.get(key)
                if prev == sig:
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
                result = self.process(root, p, st)
                stats[result] += 1
                if result not in ("busy", "error"):
                    pending.pop(key, None)
        except NetworkError as e:
            stats["offline"] += 1
            log.warning("Không kết nối được Telegram (%s) — lần quét sau sẽ thử lại", e)
            pending = {**self.pending, **pending}
        self.pending = pending

        done = {k: v for k, v in stats.items() if k != "waiting"}
        if done:
            log.info("Quét xong — %s", ", ".join(f"{STATUS_LABELS.get(k, k)}: {v}" for k, v in done.items()))
        elif self.once:
            log.info("Quét xong — không có file mới%s",
                     f" ({stats['waiting']} file vừa ghi, đợi {self.cfg.settle_seconds}s rồi chạy lại)"
                     if stats["waiting"] else "")
        return stats

    def process(self, root: Path, p: Path, st) -> str:
        key = str(p)
        if st.st_size == 0:
            self.state.mark(p, st, None, "empty")
            return "empty"
        if st.st_size > self.cfg.max_file_mb * MB:
            self.state.mark(p, st, None, "too_big")
            log.warning("Bỏ qua file quá lớn %s (%s)", p, human(st.st_size))
            self.tg.notify(f"⚠️ Bỏ qua file quá lớn ({human(st.st_size)} > {self.cfg.max_file_mb:g} MB):\n"
                           f"{show_path(root, p)}\nTăng max_file_mb trong config.ini nếu muốn gửi.")
            return "too_big"
        try:
            sha = sha256_stable(p)
        except (OSError, FileChanged) as e:
            self._busy(p, e)
            return "busy"
        if self.state.has_blob(sha):
            self.state.mark(p, st, sha, "duplicate")
            log.info("Trùng nội dung với file đã gửi, bỏ qua: %s", p)
            return "duplicate"
        try:
            ids = self.upload(root, p, st, sha)
        except NetworkError:
            raise
        except (OSError, FileChanged) as e:
            self._busy(p, e)
            return "busy"
        except TelegramError as e:
            n = self.fails.get(key, 0) + 1
            self.fails[key] = n
            log.error("Gửi %s thất bại (lần %d): %s", p, n, e)
            if n >= MAX_FAILS:
                self.fails.pop(key, None)
                self.state.mark(p, st, sha, "failed")
                self.tg.notify(f"❌ Không gửi được (đã thử {n} lần):\n{show_path(root, p)}\n{e}")
            return "error"
        self.fails.pop(key, None)
        self.state.add_blob(sha, st.st_size, p, ids)
        self.state.mark(p, st, sha, "uploaded")
        log.info("Đã gửi %s (%s%s)", p, human(st.st_size), f", {len(ids)} phần" if len(ids) > 1 else "")
        return "uploaded"

    def _busy(self, p, err):
        level = logging.DEBUG if str(p) in self.warned else logging.INFO
        log.log(level, "Chưa đọc được %s (%s) — thử lại sau", p, err)
        self.warned.add(str(p))

    def upload(self, root: Path, p: Path, st, sha: str) -> list:
        part = int(self.cfg.part_mb * MB)
        total = max(1, -(-st.st_size // part))
        shown = show_path(root, p)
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
                ids.append(self.tg.send_document(name, chunk, make_caption(shown, p, st, sha, i, total)))
        return ids


# ─────────────────────────────── lệnh phụ ───────────────────────────────
def cmd_get_chat_id(tg: Telegram):
    updates = tg.call("getUpdates", {"timeout": 0}, tries=2) or []
    chats = {}
    for u in updates:
        msg = u.get("message") or u.get("edited_message") or u.get("channel_post") or {}
        if msg.get("chat"):
            chats[msg["chat"]["id"]] = msg["chat"]
    if not chats:
        print("Chưa thấy tin nhắn nào gửi tới bot.\n"
              "→ Mở chat với bot trên Telegram, bấm Start (hoặc gửi 1 tin bất kỳ) rồi chạy lại lệnh này.")
        return
    for cid, c in chats.items():
        name = c.get("title") or " ".join(filter(None, [c.get("first_name"), c.get("last_name")]))
        print(f"chat_id = {cid}    ({c.get('type')}: {name or c.get('username', '')})")
    print("→ Dán số chat_id vào config.ini")


def cmd_status(state: State):
    n, size = state.db.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM blobs").fetchone()
    print(f"Đã gửi lên Telegram: {n} file ({human(size)})")
    for status, cnt in state.db.execute("SELECT status, COUNT(*) FROM files GROUP BY status ORDER BY 2 DESC"):
        print(f"  • {STATUS_LABELS.get(status, status)}: {cnt}")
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
    mode.add_argument("--get-chat-id", action="store_true", help="in chat_id của bạn")
    mode.add_argument("--test", action="store_true", help="gửi tin nhắn thử")
    mode.add_argument("--status", action="store_true", help="xem đã backup những gì")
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
            sys.exit("Chưa có chat_id trong config.ini → chạy:  python backup.py --get-chat-id")
        if args.test:
            tg.send_message(f"✅ tele-backup trên {HOST} đã kết nối OK.\nĐang theo dõi:\n"
                            + "\n".join(f"• {d}" for d in cfg.watch_dirs))
            print("Đã gửi tin nhắn thử — mở Telegram kiểm tra nhé.")
            return

        lock = acquire_lock()  # noqa: F841 — giữ khóa tới khi thoát
        bk = Backup(cfg, State(STATE_DB), tg, once=args.once, upload_existing=args.upload_existing)
        if args.once:
            bk.scan()
            return
        log.info("tele-backup chạy trên %s, quét mỗi %ds: %s",
                 HOST, cfg.scan_interval, " | ".join(map(str, cfg.watch_dirs)))
        while True:
            try:
                bk.scan()
            except TelegramFatal:
                raise
            except Exception:
                log.exception("Lỗi không mong muốn khi quét — sẽ thử lại")
            time.sleep(cfg.scan_interval)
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
