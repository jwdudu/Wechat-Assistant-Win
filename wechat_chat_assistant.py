#!/usr/bin/env python3
from __future__ import annotations

import argparse
import atexit
from contextlib import closing
import binascii
import hashlib
import html
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import wave
import xml.etree.ElementTree as ET

import win32crypt
import pywintypes
from sqlcipher3 import dbapi2 as cipher
from win32com.shell import shell, shellcon
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

try:  # Python 3.14+
    from compression import zstd as _stdlib_zstd
except ImportError:
    _stdlib_zstd = None
try:
    import zstandard as _zstandard
except ImportError:
    _zstandard = None


DOCUMENTS = Path(shell.SHGetFolderPath(0, shellcon.CSIDL_PERSONAL, None, 0))
DEFAULT_KEYS_FILE = DOCUMENTS / "wechat_keys.txt"
DEFAULT_EXPORT_DIR = DOCUMENTS / "wechat_chat_exports"
REQUIRED_DBS = ("session.db", "contact.db", "message_0.db")


CONFIG_DIR_NAME = "wechat-chat-assistant-windows"
CONFIG_FILE_NAME = "config.dpapi"


def config_candidates() -> list[tuple[Path, str]]:
    """Every place config.dpapi may live, in priority order.

    A sandboxed or packaged host rewrites LOCALAPPDATA to
    %LOCALAPPDATA%\\Packages\\<package>\\AC\\#!sandbox.{guid}. The config written
    from a normal terminal sits in the real profile, so keep looking there
    instead of reporting the tool as not initialized.
    """
    items: list[tuple[Path, str]] = []
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        items.append((Path(local) / CONFIG_DIR_NAME / CONFIG_FILE_NAME, "LOCALAPPDATA default"))
    profile = os.environ.get("USERPROFILE", "")
    if profile:
        items.append((Path(profile) / "AppData" / "Local" / CONFIG_DIR_NAME / CONFIG_FILE_NAME,
                      "USERPROFILE fallback (sandboxed or empty LOCALAPPDATA)"))
    items.append((Path(__file__).resolve().parent / CONFIG_FILE_NAME, "project directory"))
    return items


def default_config_file() -> Path:
    override = os.environ.get("WECHAT_CHAT_CONFIG")
    if override:
        return Path(override)
    candidates = config_candidates()
    for candidate, _ in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0][0]


def config_source_label(path: Path) -> str:
    if os.environ.get("WECHAT_CHAT_CONFIG"):
        return "WECHAT_CHAT_CONFIG"
    for candidate, label in config_candidates():
        if candidate == path:
            return label
    return "explicit --config"


def data_roots() -> list[Path]:
    override = os.environ.get("WECHAT_FILES_ROOT")
    if override:
        return [Path(override)]
    roots = [DOCUMENTS / "xwechat_files"]
    folder = Path(os.environ["APPDATA"]) / "Tencent" / "xwechat" / "config"
    for item in folder.glob("*.ini"):
        try:
            if item.stat().st_size > 4096:
                continue
            raw = item.read_bytes()
            encoding = "utf-16" if raw.startswith((bytes.fromhex("fffe"), bytes.fromhex("feff"))) else "utf-8-sig"
            value = raw.decode(encoding).strip()
        except (OSError, UnicodeError):
            continue
        if not re.match(r"^[a-zA-Z]:[\\/]", value) or any(char in value for char in "\r\n\x00"):
            continue
        root = Path(value)
        roots.append(root if root.name.lower() == "xwechat_files" else root / "xwechat_files")
    return list(dict.fromkeys(roots))


@dataclass(frozen=True)
class Database:
    logical_name: str
    path: Path
    key: str


def parse_keys(path: Path) -> dict[str, str]:
    keys: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, key = line.split("=", 1)
        keys[name.strip()] = key.strip()
    return keys


def detect_account_dirs(root: Path | None = None) -> list[Path]:
    roots = [root] if root is not None else data_roots()
    return sorted({directory for folder in roots for directory in folder.glob("*/db_storage")
                   if all(db_path(directory, name).is_file() for name in REQUIRED_DBS)})


def display_path(path: Path, show_paths: bool = False) -> str:
    if show_paths:
        return str(path)
    if path.name == "db_storage":
        return "<account>/db_storage"
    return path.name


def secure_write_config(
    config_path: Path, account_dir: Path, keys: dict[str, str], extra: dict | None = None
) -> None:
    missing = [name for name in REQUIRED_DBS if name not in keys]
    if missing:
        raise SystemExit(f"Key file is missing required DB keys: {', '.join(missing)}")
    stored_keys = {name: keys[name] for name in keys if name.endswith(".db")}

    config_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "account_dir": str(account_dir),
        "keys": stored_keys,
    }
    payload.update(extra or {})
    if keys.get("master_key"):
        payload["master_key"] = keys["master_key"]
    write_private_json(config_path, payload)


def write_private_json(path: Path, data: dict) -> None:
    # DPAPI binds this payload to the current Windows user before the first disk write.
    protected = win32crypt.CryptProtectData(json.dumps(data, ensure_ascii=False).encode("utf-8"),
                                            "WeChat chat assistant", None, None, None, 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(protected)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def read_private_json(path: Path) -> dict:
    protected = path.read_bytes()
    try:
        _, raw = win32crypt.CryptUnprotectData(protected, None, None, None, 1)
    except pywintypes.error as exc:
        raise ValueError("无法用当前 Windows 用户解开本地配置或缓存。") from exc
    return json.loads(raw.decode("utf-8"))


def update_config(config_path: Path, data: dict) -> None:
    """Rewrite the DPAPI config in place, keeping every existing field."""
    write_private_json(config_path, data)


def load_config(config_path: Path) -> dict:
    if not config_path.is_file():
        raise SystemExit("尚未初始化。请通过 init 导入该账号已有的本地密钥文件。")
    data = read_private_json(config_path)
    if not isinstance(data.get("keys"), dict) or not data.get("account_dir"):
        raise ValueError("本地配置缺少账号目录或数据库凭据。")
    return data


def choose_account_dir(explicit: Path | None, show_paths: bool = False) -> Path:
    if explicit:
        return explicit.expanduser()
    candidates = detect_account_dirs()
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise SystemExit("未检测到微信数据目录，可用 --account-dir 指定账号的 db_storage 文件夹。")


    print("Multiple WeChat accounts found. Pass --account-dir with one of these:", file=sys.stderr)
    for candidate in candidates:
        print(f"  {display_path(candidate, show_paths)}", file=sys.stderr)
    if not show_paths:
        print("Rerun with --show-paths to reveal full local paths.", file=sys.stderr)
    raise SystemExit(2)


def load_or_init_config(args: argparse.Namespace) -> dict:
    config_path = args.config.expanduser()
    if config_path.exists():
        config = load_config(config_path)
        config["keys"] = derive_missing_keys(config_path, config)
        return config

    raise SystemExit("尚未初始化。请通过 init 导入该账号已有的本地密钥文件。")


MESSAGE_SHARD_RE = re.compile(r"^message_(\d+)\.db$")
MEDIA_SHARD_RE = re.compile(r"^media_(\d+)\.db$")
FTS_DB_NAME = "message_fts"
KDF_ITER = 256000


def derive_db_key(master_key: str, path: Path) -> str:
    """SQLCipher key for one DB: PBKDF2-HMAC-SHA512(master passphrase, first 16 bytes of the file)."""
    match = re.fullmatch(r"x'([0-9a-fA-F]+)'", master_key.strip())
    if not match:
        raise ValueError("master_key must look like x'<hex>'")
    with path.open("rb") as handle:
        salt = handle.read(16)
    return "x'" + hashlib.pbkdf2_hmac("sha512", bytes.fromhex(match.group(1)), salt, KDF_ITER, 32).hex() + "'"


def key_opens(path: Path, key: str) -> bool:
    try:
        rows = run_sql(Database(logical_name=path.name, path=path, key=key), "SELECT count(*) AS n FROM sqlite_master;")
    except (RuntimeError, SystemExit, ValueError, OSError):
        return False
    return bool(rows) and to_int(rows[0].get("n")) > 0


def db_files(account_dir: Path) -> list[Path]:
    """Every non-empty DB under db_storage (the stray empty message_0.db at the root is skipped)."""
    return sorted(path for path in account_dir.rglob("*.db") if path.is_file() and path.stat().st_size >= 16)


def file_salt(path: Path) -> str:
    with path.open("rb") as handle:
        return handle.read(16).hex()


def derive_missing_keys(config_path: Path, config: dict, recheck: bool = False) -> dict[str, str]:
    """WeChat keeps adding shards (message_N.db, media_N.db). With the master passphrase saved, derive
    their keys locally, verify, and save them so later runs skip the KDF. recheck=True also re-derives
    saved keys that stopped working (a DB rebuilt with a new salt)."""
    keys = dict(config["keys"])
    master = config.get("master_key")
    account_dir = Path(config["account_dir"]).expanduser()
    if not master or not account_dir.exists():
        return keys
    failed = config.get("derive_failed", {})
    added: dict[str, str] = {}
    new_failed: dict[str, str] = {}
    for path in db_files(account_dir):
        if path.name in keys and not (recheck and not key_opens(path, keys[path.name])):
            continue
        salt = file_salt(path)
        if failed.get(path.name) == salt:
            continue
        key = derive_db_key(master, path)
        if key_opens(path, key):
            added[path.name] = key
        else:
            new_failed[path.name] = salt
    if added or new_failed:
        latest = load_config(config_path)  # re-read so a parallel run's additions survive
        latest["keys"].update(added)
        latest_failed = {k: v for k, v in latest.get("derive_failed", {}).items() if k not in added}
        latest_failed.update(new_failed)
        latest["derive_failed"] = latest_failed
        write_private_json(config_path, latest)
        keys.update(added)
        if added:
            print("Derived keys from master passphrase: " + ", ".join(sorted(added)), file=sys.stderr)
    return keys


def db_path(account_dir: Path, logical_name: str) -> Path:
    if MESSAGE_SHARD_RE.match(logical_name) or MEDIA_SHARD_RE.match(logical_name):
        return account_dir / "message" / logical_name
    groups = {
        "message_0.db": "message",
        "message_1.db": "message",
        "message_fts.db": "message",
        "message_resource.db": "message",
        "media_0.db": "message",
        "session.db": "session",
        "contact.db": "contact",
    }
    if logical_name in groups:
        return account_dir / groups[logical_name] / logical_name
    found = [path for path in account_dir.glob(f"*/{logical_name}") if path.stat().st_size >= 16]
    return found[0] if found else account_dir / logical_name


def load_db(account_dir: Path, keys: dict[str, str], logical_name: str) -> Database:
    if logical_name not in keys:
        raise SystemExit(f"Missing key for {logical_name} in key file")
    path = db_path(account_dir, logical_name)
    if not path.exists():
        raise SystemExit(f"Database not found: {path}")
    return Database(logical_name=logical_name, path=path, key=keys[logical_name])


def load_optional_db(account_dir: Path, keys: dict[str, str], logical_name: str) -> Database | None:
    if logical_name not in keys:
        return None
    path = db_path(account_dir, logical_name)
    if not path.exists():
        return None
    return Database(logical_name=logical_name, path=path, key=keys[logical_name])


def _query_readonly(path: Path, key: str, sql: str, parameters: tuple, suffix: str) -> list[dict]:
    with closing(cipher.connect(path.resolve().as_uri() + suffix, uri=True)) as con:
        con.execute(f'PRAGMA key="{key}"')
        con.execute("PRAGMA cipher_compatibility=4")
        con.execute("PRAGMA query_only=ON")
        con.text_factory = lambda value: value.decode("utf-8", errors="replace")
        con.row_factory = cipher.Row
        return [dict(row) for row in con.execute(sql, parameters)]


_READONLY_COPIES: dict[str, Path] = {}
_COPY_ROOT: Path | None = None


def _readonly_copy(db: Database) -> Path:
    """Copy a database (plus WAL sidecars) to a private temp folder for reading."""
    global _COPY_ROOT
    source_key = str(db.path.resolve())
    cached = _READONLY_COPIES.get(source_key)
    if cached is not None and cached.exists():
        return cached
    if _COPY_ROOT is None:
        _COPY_ROOT = Path(tempfile.mkdtemp(prefix="wechat-readonly-"))
        atexit.register(shutil.rmtree, _COPY_ROOT, ignore_errors=True)
    folder = _COPY_ROOT / hashlib.md5(source_key.encode("utf-8")).hexdigest()[:12]
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / db.path.name
    shutil.copy2(db.path, target)
    for sidecar in ("-wal", "-shm"):
        side = db.path.with_name(db.path.name + sidecar)
        if side.is_file():
            try:
                shutil.copy2(side, target.with_name(target.name + sidecar))
            except OSError:
                pass
    _READONLY_COPIES[source_key] = target
    return target


def run_sql(db: Database, sql: str, parameters: tuple = ()) -> list[dict]:
    """Read with decreasing privilege: read-only, immutable snapshot, then a temp copy.

    The fallbacks matter because a read-only open still needs write access to the WAL
    sidecar folder; sandboxed, elevated, or read-only-volume processes fail there with
    "unable to open database file" even though the key and the file are fine.
    """
    key = db.key
    if re.fullmatch(r"[0-9a-fA-F]{64}(?:[0-9a-fA-F]{32})?", key):
        key = f"x'{key}'"
    if not re.fullmatch(r"x'[0-9a-fA-F]{64}(?:[0-9a-fA-F]{32})?'", key):
        raise ValueError(f"{db.logical_name} 的凭据格式无效。")
    errors: list[str] = []
    for suffix in ("?mode=ro", "?immutable=1"):
        try:
            return _query_readonly(db.path, key, sql, parameters, suffix)
        except cipher.DatabaseError as exc:
            errors.append(f"{suffix}: {exc}")
    try:
        return _query_readonly(_readonly_copy(db), key, sql, parameters, "?mode=ro")
    except (cipher.DatabaseError, OSError) as exc:
        errors.append(f"copy: {exc}")
    raise RuntimeError(
        f"读取 {db.logical_name} 失败（已依次尝试只读、immutable 快照、临时副本）。"
        f"请核对账号、凭据和数据库结构。原始错误: {errors[-1]}"
    )


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def msg_table_name(username: str) -> str:
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def normalize_text(value: object, keep_newlines: bool = False) -> str:
    if value is None:
        return ""
    text = str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not keep_newlines:
        text = re.sub(r"\s+", " ", text).strip()
    return text.strip()


def text_from_hex(value: object) -> str:
    if not value:
        return ""
    try:
        raw = binascii.unhexlify(str(value))
    except (binascii.Error, ValueError):
        return ""
    return raw.decode("utf-8", errors="ignore")


def clean_extracted_text(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(
        ch if ord(ch) >= 32 or ch in "\n\t" else " "
        for ch in text
    )
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if cjk_text_score(text) < 3:
        return text

    meaningful_start = [
        idx
        for idx, ch in enumerate(text)
        if "\u4e00" <= ch <= "\u9fff"
        or ch.isalnum()
    ]
    meaningful_end = [
        idx
        for idx, ch in enumerate(text)
        if "\u4e00" <= ch <= "\u9fff"
        or ch in "，。！？、；：）】》」』"
    ]
    if not meaningful_start or not meaningful_end:
        return text
    start = next(
        (idx for idx, ch in enumerate(text) if "\u4e00" <= ch <= "\u9fff"),
        meaningful_start[0],
    )
    end = meaningful_end[-1] + 1
    return text[start:end].strip()


def is_readable_text(text: str) -> bool:
    if not text:
        return False
    bad = sum(1 for ch in text if ord(ch) < 32 and ch not in "\n\t")
    return bad <= max(2, len(text) // 20)


def cjk_text_score(text: str) -> int:
    return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")


def cjk_text_density(text: str) -> float:
    visible = [ch for ch in text if not ch.isspace()]
    if not visible:
        return 0.0
    return cjk_text_score(text) / len(visible)


def is_plain_text(text: str) -> bool:
    if not is_readable_text(text):
        return False
    suspicious = sum(1 for ch in text if 127 <= ord(ch) <= 255)
    return suspicious <= max(2, len(text) // 20)


def best_message_text(row: dict) -> str:
    plain_candidates = [
        normalize_text(row.get("_fts_text"), keep_newlines=True),
        normalize_text(row.get("message_content"), keep_newlines=True),
        normalize_text(row.get("compress_content"), keep_newlines=True),
    ]
    byte_candidates = [
        clean_extracted_text(text_from_hex(row.get("message_content_hex"))),
        clean_extracted_text(text_from_hex(row.get("compress_content_hex"))),
        clean_extracted_text(text_from_hex(row.get("source_hex"))),
    ]
    candidates = [
        clean_extracted_text(text)
        for text in (*plain_candidates, *byte_candidates)
    ]
    textual = [
        text
        for text in candidates
        if cjk_text_score(text) >= 3 and cjk_text_density(text) >= 0.2
    ]
    if textual:
        return max(textual, key=lambda text: (cjk_text_score(text), len(text)))

    plain = [
        clean_extracted_text(text)
        for text in plain_candidates
        if is_plain_text(clean_extracted_text(text))
    ]
    if plain:
        return max(plain, key=len)
    return ""


def format_time(ts: object) -> str:
    try:
        value = int(ts)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")


def load_contacts(contact_db: Database) -> dict[str, dict[str, str]]:
    rows = run_sql(
        contact_db,
        """
        SELECT username, nick_name, remark
        FROM contact
        """,
    )
    contacts: dict[str, dict[str, str]] = {}
    for row in rows:
        username = normalize_text(row.get("username"))
        if not username:
            continue
        nick = normalize_text(row.get("nick_name"))
        remark = normalize_text(row.get("remark"))
        display = remark or nick or username
        contacts[username] = {"display": display, "nick_name": nick, "remark": remark}
    return contacts


def load_sessions(session_db: Database) -> list[dict]:
    return run_sql(
        session_db,
        """
        SELECT username, summary, last_timestamp, sort_timestamp, last_msg_type,
               last_msg_sub_type, last_msg_sender, last_sender_display_name, unread_count
        FROM SessionTable
        WHERE is_hidden = 0
        ORDER BY sort_timestamp DESC
        """,
    )


def list_msg_tables(message_dbs: list[Database]) -> dict[str, list[str]]:
    table_map: dict[str, list[str]] = {}
    for db in message_dbs:
        rows = run_sql(
            db,
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table' AND name LIKE 'Msg_%'
            """,
        )
        for row in rows:
            name = normalize_text(row.get("name"))
            if name:
                table_map.setdefault(name, []).append(db.logical_name)
    return table_map


def attach_fts_text(rows: list[dict], fts_db: Database | None, username: str) -> None:
    if not rows or not fts_db:
        return
    wanted = {
        (int(row.get("local_id") or 0), int(row.get("create_time") or 0))
        for row in rows
    }
    times = [create_time for _, create_time in wanted if create_time > 0]
    if not times:
        return
    min_time, max_time = min(times), max(times)
    for index in range(4):
        table = f"message_fts_v4_{index}"
        try:
            fts_rows = run_sql(
                fts_db,
                f"""
                SELECT acontent, message_local_id, create_time
                FROM {quote_identifier(table)}
                WHERE session_id IN (SELECT rowid FROM name2id WHERE username = ?)
                  AND create_time BETWEEN ? AND ?
                """,
                (username, min_time, max_time),
            )
        except RuntimeError:
            continue
        fts_by_key = {
            (int(row.get("message_local_id") or 0), int(row.get("create_time") or 0)):
            clean_extracted_text(normalize_text(row.get("acontent"), keep_newlines=True))
            for row in fts_rows
        }
        for row in rows:
            key = (int(row.get("local_id") or 0), int(row.get("create_time") or 0))
            text = fts_by_key.get(key)
            if text:
                row["_fts_text"] = text


def resolve_display(username: str, contacts: dict[str, dict[str, str]]) -> str:
    if username.endswith("@chatroom"):
        return contacts.get(username, {}).get("display") or username
    return contacts.get(username, {}).get("display") or username


def build_session_rows(
    sessions: list[dict],
    contacts: dict[str, dict[str, str]],
    table_map: dict[str, list[str]],
    include_empty: bool,
) -> list[dict]:
    rows: list[dict] = []
    for session in sessions:
        username = normalize_text(session.get("username"))
        if not username:
            continue
        table = msg_table_name(username)
        message_dbs = table_map.get(table, [])
        if not include_empty and not message_dbs:
            continue
        rows.append(
            {
                "time": format_time(session.get("sort_timestamp") or session.get("last_timestamp")),
                "display": resolve_display(username, contacts),
                "username": username,
                "message_db": ",".join(message_dbs),
                "summary": normalize_text(session.get("summary")),
                "unread": session.get("unread_count", 0),
            }
        )
    return rows


def normalize_query(text: str) -> str:
    """Fold a name for matching: NFKC, drop spaces and symbols, ignore case."""
    folded = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return "".join(char for char in folded if char.isalnum())


def keyword_variants(keyword: str, limit: int = 5) -> list[str]:
    """Shorter probes tried when a phrase has no literal match in the history.

    A chat says 「你发情感类的更好」, not 「情感博主」; probing the two-character
    pieces finds the conversation without asking the caller to guess the wording.
    """
    compact = "".join(char for char in keyword if char.isalnum())
    if len(compact) < 4:
        return []
    probes: list[str] = []
    for size in (2, 3):
        for index in range(0, len(compact) - size + 1):
            piece = compact[index:index + size]
            if piece not in probes:
                probes.append(piece)
    return probes[:limit]


def find_session(
    query: str,
    session_rows: list[dict],
) -> dict:
    exact = [row for row in session_rows if row["username"] == query]
    if len(exact) == 1:
        return exact[0]

    needle = normalize_query(query)
    if needle:
        same = [
            row
            for row in session_rows
            if needle in (normalize_query(row["username"]), normalize_query(row["display"]))
        ]
        if len(same) == 1:
            return same[0]
        matches = [
            row
            for row in session_rows
            if needle in normalize_query(row["username"]) or needle in normalize_query(row["display"])
        ]
    else:
        matches = [row for row in session_rows if query.strip().lower() in row["display"].lower()]

    if not matches:
        raise SystemExit(f"No session matched: {query}")
    if len(matches) == 1:
        return matches[0]

    print("Multiple sessions matched. Repeat the command with the username column:\n", file=sys.stderr)
    print_table(matches[:20], ["time", "display", "username", "message_db", "summary"], file=sys.stderr)
    raise SystemExit(2)


def extract_group_sender(username: str, content: str) -> tuple[str, str]:
    if not username.endswith("@chatroom"):
        return "", content
    prefix, sep, rest = content.partition(":\n")
    if sep and prefix:
        return prefix, rest
    return "", content


ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
SENDER_PREFIX_RE = re.compile(r"^([A-Za-z0-9_@.\-]{3,80}):\n")
# packed_info_data is protobuf; the media file hash is stored as an ASCII hex string.
PACKED_HASH_RE = re.compile(rb"(?<![0-9a-f])(?:[0-9a-f]{32}|[0-9a-f]{16})(?![0-9a-f])")
MEDIA_VARIANT_RE = re.compile(r"((?:_[A-Za-z]+)*)(\.[A-Za-z0-9]+)?")
VARIANT_ORDER = {"hd": 0, "original": 1, "thumb": 2}
FILE_SIGNATURES = (
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG", "png"),
    (b"GIF8", "gif"),
    (b"wxgf", "wxgf"),
    (b"\x07\x08V2", "wechat-v2-encrypted"),
    (b"\x07\x08V1", "wechat-v1-encrypted"),
)
HEIF_BRANDS = {b"heic", b"heix", b"mif1", b"msf1"}
VIEWABLE_IMAGE_FORMATS = ("jpg", "png", "gif", "webp", "heic")
V2_IMAGE_MAGIC = b"\x07\x08V2"
APPMSG_LABELS = {
    3: "音乐", 4: "链接", 5: "链接", 6: "文件", 8: "表情", 19: "聊天记录", 33: "小程序",
    36: "小程序", 51: "视频号", 53: "接龙", 57: "引用", 62: "拍一拍", 87: "群公告",
    2000: "转账", 2001: "红包",
}
REFER_LABELS = {3: "[图片]", 34: "[语音]", 43: "[视频]", 47: "[表情]", 48: "[位置]", 42: "[名片]", 50: "[通话]"}
RECORD_LABELS = {2: "[图片]", 3: "[语音]", 4: "[视频]", 5: "[链接]", 8: "[文件]", 17: "[聊天记录]", 19: "[小程序]"}
RECORD_MEDIA_TYPES = {2, 4, 5, 8}


def to_int(value: object) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def zstd_decompress(data: bytes) -> bytes | None:
    try:
        if _stdlib_zstd is not None:
            return _stdlib_zstd.decompress(data)
        if _zstandard is not None:
            decoder = _zstandard.ZstdDecompressor().decompressobj()
            decoded = decoder.decompress(data)
            return decoded if decoder.eof else None
    except Exception:
        return None
    cli = shutil.which("zstd")
    if not cli:
        return None
    result = subprocess.run([cli, "-dcq"], input=data, capture_output=True, check=False)
    return result.stdout if result.returncode == 0 else None


def raw_message_content(row: dict) -> str | None:
    """Keep an empty body distinct from one that failed to decode."""
    try:
        data = binascii.unhexlify(str(row.get("message_content_hex") or ""))
    except (binascii.Error, ValueError):
        return None
    if data.startswith(ZSTD_MAGIC):
        data = zstd_decompress(data)
        if data is None:
            return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text if not text or is_readable_text(text) else None


def split_group_sender(username: str, content: str) -> tuple[str, str]:
    if not username.endswith("@chatroom"):
        return "", content
    match = SENDER_PREFIX_RE.match(content)
    if match:
        return match.group(1), content[match.end():]
    return "", content


def parse_xml(content: str) -> ET.Element | None:
    start = content.find("<")
    if start < 0:
        return None
    try:
        return ET.fromstring(content[start:].strip().encode("utf-8"))
    except ET.ParseError:
        return None


def xml_text(node: ET.Element | None, path: str) -> str:
    if node is None:
        return ""
    return normalize_text(node.findtext(path), keep_newlines=True)


def join_lines(lines: list[str]) -> str:
    return "\n".join(line.strip() for line in lines if line and line.strip())


def truncate(text: str, limit: int = 80) -> str:
    text = normalize_text(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}GB"


def message_month(row: dict) -> str:
    try:
        return datetime.fromtimestamp(to_int(row.get("create_time"))).strftime("%Y-%m")
    except (OverflowError, OSError, ValueError):
        return ""


def packed_hashes(row: dict) -> list[str]:
    try:
        data = binascii.unhexlify(str(row.get("packed_info_hex") or ""))
    except (binascii.Error, ValueError):
        return []
    return [match.decode("ascii") for match in PACKED_HASH_RE.findall(data)]


def detect_bytes_format(head: bytes) -> str:
    for signature, name in FILE_SIGNATURES:
        if head.startswith(signature):
            return name
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp":
        return "heic" if head[8:12] in HEIF_BRANDS else "mp4"
    return ""


def sniff_format(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            head = handle.read(12)
    except OSError:
        return "unreadable"
    return detect_bytes_format(head) or path.suffix.lstrip(".").lower() or "unknown"


def media_attachment(path: Path, variant: str) -> dict:
    return {"path": str(path), "variant": variant, "format": sniff_format(path)}


def label_with_path(label: str, attachments: list[dict], missing: str = "本地未找到") -> str:
    if attachments:
        return f"{label} {attachments[0]['path']}"
    return f"{label} ({missing})"


class MediaIndex:
    """Map messages of one session to files under xwechat_files/<account>/msg.

    Layout (macOS WeChat 4.x):
      attach/<md5(session)>/<YYYY-MM>/Img/<hash>[_h|_t][_M].dat      images
      attach/<md5(session)>/<YYYY-MM>/Rec/<record>/{Img,V,F}/<index>  forwarded-record media
      video/<YYYY-MM>/<hash>.mp4, <hash>_thumb.jpg                    videos
      file/<YYYY-MM>/<title>[(n)].<ext>                               downloaded files
    """

    def __init__(self, account_dir: Path, session_username: str) -> None:
        self.msg_root = account_dir.parent / "msg"
        self.session_hash = hashlib.md5(session_username.encode("utf-8")).hexdigest()
        self._listings: dict[Path, list[str]] = {}

    def _list(self, directory: Path) -> list[str]:
        if directory not in self._listings:
            try:
                self._listings[directory] = sorted(os.listdir(directory))
            except OSError:
                self._listings[directory] = []
        return self._listings[directory]

    def _variants(self, directory: Path, stem: str) -> list[dict]:
        if not stem:
            return []
        found = []
        for name in self._list(directory):
            if not name.startswith(stem):
                continue
            match = MEDIA_VARIANT_RE.fullmatch(name[len(stem):])
            if not match:
                continue
            tokens = set(match.group(1).split("_")[1:])
            if tokens & {"t", "thumb"}:
                variant = "thumb"
            elif "h" in tokens:
                variant = "hd"
            else:
                variant = "original"
            found.append(media_attachment(directory / name, variant))
        found.sort(key=lambda item: VARIANT_ORDER[item["variant"]])
        return found

    def image(self, month: str, file_hash: str) -> list[dict]:
        return self._variants(self.msg_root / "attach" / self.session_hash / month / "Img", file_hash)

    def video(self, month: str, file_hash: str) -> list[dict]:
        found = self._variants(self.msg_root / "video" / month, file_hash)
        # <hash>.jpg next to <hash>.mp4 is the cover image, not the video.
        for item in found:
            if item["format"] != "mp4":
                item["variant"] = "thumb"
        found.sort(key=lambda item: VARIANT_ORDER[item["variant"]])
        return found

    def file(self, month: str, title: str, size: int) -> list[dict]:
        directory = self.msg_root / "file" / month
        stem, ext = os.path.splitext(os.path.basename(title))
        if not stem:
            return []
        # Duplicate names are saved as "name(1).ext"; total length disambiguates them.
        pattern = re.compile(re.escape(stem) + r"(?:\(\d+\))?" + re.escape(ext))
        candidates = [name for name in self._list(directory) if pattern.fullmatch(name)]
        if not candidates:
            return []

        def size_mismatch(name: str) -> bool:
            try:
                return bool(size) and (directory / name).stat().st_size != size
            except OSError:
                return True

        candidates.sort(key=lambda name: (size_mismatch(name), name != stem + ext))
        return [media_attachment(directory / candidates[0], "original")]

    def record(self, month: str, record_id: str, index_path: list[int]) -> list[dict]:
        if not record_id:
            return []
        base = self.msg_root / "attach" / self.session_hash / month / "Rec" / record_id
        stem = "_".join(str(index) for index in index_path)
        found = self._variants(base / "Img", stem) + self._variants(base / "V", stem)
        file_dir = base / "F" / stem
        found += [
            media_attachment(file_dir / name, "original")
            for name in self._list(file_dir)
            if not name.startswith(".")
        ]
        return found


def aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError:
        pass
    else:
        decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        return decryptor.update(data) + decryptor.finalize()
    try:
        from Crypto.Cipher import AES
    except ImportError:
        pass
    else:
        return AES.new(key, AES.MODE_ECB).decrypt(data)
    openssl = shutil.which("openssl")
    if not openssl:
        raise RuntimeError("image decryption needs cryptography, pycryptodome, or openssl")
    result = subprocess.run(
        [openssl, "enc", "-d", "-aes-128-ecb", "-nopad", "-K", key.hex()],
        input=data,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError("openssl AES decryption failed")
    return result.stdout


IMAGE_TRAILERS = {"jpg": b"\xff\xd9", "png": b"IEND\xaeB`\x82"}


def kvcomm_codes() -> list[str]:
    """WeChat keeps the numeric image seed in its local kvcomm file names."""
    root = Path(os.environ.get("APPDATA", "")) / "Tencent" / "xwechat"
    names: list[str] = []
    for folder in root.glob("*/kvcomm"):
        try:
            names += os.listdir(folder)
        except OSError:
            continue
    return sorted({code for name in names for code in re.findall(r"\d{5,}", name)})


class ImageDecryptor:
    """Read compatible V2 images, deriving the account key from local config when it is not saved."""

    def __init__(self, account_dir: Path, image_key: dict | None = None) -> None:
        account_root = account_dir.parent
        self.attach_root = account_root / "msg" / "attach"
        self.wxid = re.sub(r"_[0-9a-f]{4}$", "", account_root.name)
        self.codes = kvcomm_codes()
        self.stored = bool(image_key)
        self.aes_key: bytes | None = bytes.fromhex(image_key["aes_key"]) if image_key else None
        self.xor_key: int | None = int(image_key["xor_key"]) if image_key else None
        self._derive_failed = False

    def _aes_key(self, code: str) -> bytes:
        return hashlib.md5((code + self.wxid).encode("utf-8")).hexdigest()[:16].encode("ascii")

    def _detect(self, first_block: bytes) -> None:
        for code in self.codes:
            key = self._aes_key(code)
            if detect_bytes_format(aes_ecb_decrypt(key, first_block)) in (*VIEWABLE_IMAGE_FORMATS, "wxgf"):
                self.aes_key, self.xor_key = key, int(code) & 0xFF
                return
        self._derive_failed = True

    def decrypt(self, data: bytes) -> bytes:
        if not data.startswith(V2_IMAGE_MAGIC):
            raise ValueError("not a WeChat V2 image")
        aes_len, xor_len = struct.unpack_from("<II", data, 6)
        enc_len = (aes_len // 16 + 1) * 16
        body = data[15:]
        if enc_len + xor_len > len(body):
            raise ValueError("truncated WeChat V2 image")
        if self.aes_key is None and not self._derive_failed:
            self._detect(body[:16])
        if self.aes_key is None or self.xor_key is None:
            raise RuntimeError("未能从本机微信配置推导图片凭据（kvcomm 中未找到可用种子）。")
        plain = aes_ecb_decrypt(self.aes_key, body[:enc_len])
        if 0 < plain[-1] <= 16:
            plain = plain[: -plain[-1]]
        if not detect_bytes_format(plain[:12]):
            hint = "; rerun image-key --force" if self.stored else ""
            raise RuntimeError("该图片与已导入的图片凭据不匹配" + hint + "。")
        xor_table = bytes(value ^ self.xor_key for value in range(256))
        tail = body[len(body) - xor_len:].translate(xor_table) if xor_len else b""
        return plain + body[enc_len: len(body) - xor_len] + tail

    def sample_files(self, per_month: int = 2) -> list[Path]:
        """Pick encrypted images spread across every month for key verification."""
        by_month: dict[str, list[Path]] = {}
        for path in sorted(self.attach_root.glob("*/*/Img/*.dat")):
            month = path.parent.parent.name
            bucket = by_month.setdefault(month, [])
            if len(bucket) >= per_month:
                continue
            try:
                with path.open("rb") as handle:
                    if handle.read(4) == V2_IMAGE_MAGIC:
                        bucket.append(path)
            except OSError:
                continue
        return [path for bucket in by_month.values() for path in bucket]

    def verify(self, samples: list[Path]) -> dict:
        """Decrypt samples; the XOR key is checked through JPEG/PNG end markers."""
        decrypted = trailer_checked = trailer_ok = 0
        months = set()
        for path in samples:
            data = path.read_bytes()
            plain = self.decrypt(data)
            decrypted += 1
            months.add(path.parent.parent.name)
            trailer = IMAGE_TRAILERS.get(detect_bytes_format(plain[:12]))
            _, xor_len = struct.unpack_from("<II", data, 6)
            if trailer and xor_len >= len(trailer):
                trailer_checked += 1
                trailer_ok += plain.rstrip(b"\x00").endswith(trailer)
        return {
            "decrypted": decrypted,
            "months": sorted(months),
            "trailer_checked": trailer_checked,
            "trailer_ok": trailer_ok,
        }


def wxgf_to_jpg(data: bytes) -> bytes:
    """wxgf wraps an HEVC stream; render its first frame to JPEG via ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ValueError("wxgf 图片转换需要在 PATH 中提供 ffmpeg。")
    start = data.find(b"\x00\x00\x00\x01")
    if start < 0:
        raise ValueError("wxgf image has no HEVC stream")
    result = subprocess.run(
        [ffmpeg, "-v", "error", "-f", "hevc", "-i", "-", "-frames:v", "1",
         "-q:v", "2", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
        input=data[start:],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.startswith(b"\xff\xd8\xff"):
        raise ValueError("ffmpeg could not convert wxgf image")
    return result.stdout


def export_image(attachment: dict, decryptor: ImageDecryptor, out_dir: Path, stem: str) -> None:
    """Write a viewable copy of an image attachment and record it as decrypted_path."""
    existing = next(
        (out_dir / f"{stem}.{ext}" for ext in VIEWABLE_IMAGE_FORMATS if (out_dir / f"{stem}.{ext}").exists()),
        None,
    )
    if existing:
        attachment["decrypted_path"] = str(existing)
        return
    try:
        data = Path(attachment["path"]).read_bytes()
        if data.startswith(V2_IMAGE_MAGIC):
            data = decryptor.decrypt(data)
        image_format = detect_bytes_format(data[:12])
        if image_format == "wxgf":
            data, image_format = wxgf_to_jpg(data), "jpg"
        if image_format not in VIEWABLE_IMAGE_FORMATS:
            raise ValueError(f"unsupported image format: {image_format or 'unknown'}")
        target = out_dir / f"{stem}.{image_format}"
        target.write_bytes(data)
        attachment["decrypted_path"] = str(target)
    except (OSError, ValueError, RuntimeError) as exc:
        attachment["decrypt_error"] = str(exc)


def walk_record_items(items: list[dict]):
    for item in items:
        yield item
        yield from walk_record_items(item.get("items", []))


def image_attachments(message: dict) -> list[dict]:
    """Every picture inside one message: the image itself, or images inside a forwarded record."""
    detail = message.get("detail", {})
    targets = []
    if message["kind"] == "image" and detail.get("attachments"):
        targets.append(detail["attachments"][0])
    targets += [
        item["attachments"][0]
        for item in walk_record_items(detail.get("items", []))
        if item["datatype"] == 2 and item.get("attachments")
    ]
    return targets


def export_message_images(
    messages: list[dict], decryptor: ImageDecryptor, out_dir: Path, limit: int = 0
) -> tuple[int, int]:
    """Decrypt pictures to viewable files. The text keeps a bare [图片]; paths go to JSON."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dir = out_dir.resolve()  # 相对目录也要落成绝对路径，聊天里的预览才显示得出来
    done = failed = 0
    budget = int(limit) if limit and limit > 0 else None
    for message in messages:
        targets = image_attachments(message)
        if not targets:
            continue
        if budget is not None:
            if budget <= 0:
                continue
            targets = targets[:budget]
            budget -= len(targets)
        digits = re.sub(r"\D", "", message.get("time") or "") or "00000000000000"
        stem = f"{digits[:8]}_{digits[8:]}_{message['local_id']}"
        for index, attachment in enumerate(targets):
            suffix = f"_{index}" if message["kind"] == "forward" else ""
            export_image(attachment, decryptor, out_dir, stem + suffix)
            if "decrypted_path" in attachment:
                done += 1
            else:
                failed += 1
    return done, failed


DEFAULT_ASR_URL = "http://127.0.0.1:8003/speech-to-text"
# In-process ASR: sherpa-onnx SenseVoiceSmall sitting next to the project, no port, no daemon.
DEFAULT_ASR_MODEL = (
    Path(__file__).resolve().parent.parent
    / "sensevoice-local"
    / "models"
    / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
)
# SenseVoice appends emotion/event tags as emoji (😊 😔 🎼 👏 ...).
ASR_TAG_RE = re.compile(r"[☀-➿\U0001f300-\U0001faff️]+")


def silk_to_wav(data: bytes, sample_rate: int = 16000) -> bytes:
    """WeChat voice = 0x02 + SILK v3; decode with pilk and wrap as 16-bit mono WAV."""
    try:
        import pilk
    except ImportError as exc:
        raise RuntimeError("voice decoding needs pilk: python3 -m pip install pilk==0.2.4") from exc
    if data[:1] == b"\x02":
        data = data[1:]
    if not data.startswith(b"#!SILK_V3"):
        raise ValueError("voice data is not SILK v3")
    with tempfile.TemporaryDirectory() as tmp:
        source, pcm = Path(tmp) / "voice.silk", Path(tmp) / "voice.pcm"
        source.write_bytes(data)
        pilk.decode(str(source), str(pcm), pcm_rate=sample_rate)
        frames = pcm.read_bytes()
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(sample_rate)
        out.writeframes(frames)
    return buffer.getvalue()


def post_multipart(url: str, fields: dict[str, str], filename: str, payload: bytes, timeout: int = 120) -> dict:
    boundary = "----wechat" + os.urandom(8).hex()
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: audio/wav\r\n\r\n".encode() + payload + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    request = urllib.request.Request(
        url, data=b"".join(parts), headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def load_voice_blobs(media_dbs: list[Database], session_username: str, server_ids: list[str]) -> dict[str, bytes]:
    """SILK payloads for the given messages; every media shard keeps its own Name2Id."""
    name = session_username.replace("'", "''")
    blobs: dict[str, bytes] = {}
    for media_db in media_dbs:
        wanted = [sid for sid in server_ids if sid not in blobs]
        if not wanted:
            break
        found = run_sql(media_db, f"SELECT rowid FROM Name2Id WHERE user_name='{name}'")
        if not found:
            continue
        chat_id = to_int(found[0].get("rowid"))
        for start in range(0, len(wanted), 200):
            chunk = ",".join(str(int(value)) for value in wanted[start:start + 200])
            for row in run_sql(
                media_db,
                f"SELECT svr_id, hex(voice_data) AS data FROM VoiceInfo "
                f"WHERE chat_name_id={chat_id} AND svr_id IN ({chunk})",
            ):
                blobs[str(row["svr_id"])] = bytes.fromhex(row.get("data") or "")
    return blobs


def export_message_voices(
    messages: list[dict], media_dbs: list[Database], session_username: str, out_dir: Path
) -> tuple[int, int]:
    """Decode SILK voice samples to WAV files the user can play, and link them in the text."""
    voices = [m for m in messages if m["kind"] == "voice" and to_int(m.get("server_id"))]
    if not voices:
        return 0, 0
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dir = out_dir.resolve()  # 相对目录也要落成绝对路径，聊天里的链接才点得开
    blobs = load_voice_blobs(media_dbs, session_username, [str(m["server_id"]) for m in voices])
    done = failed = saved = 0
    for message in voices:
        detail = message.setdefault("detail", {})
        digits = re.sub(r"\D", "", message.get("time") or "") or "00000000000000"
        target = out_dir / f"{digits[:8]}_{digits[8:]}_{message['local_id']}.wav"
        if not (target.exists() and target.stat().st_size > 44):
            data = blobs.get(str(message["server_id"]))
            if not data:
                detail["voice_error"] = "voice data not in media db"
                failed += 1
                continue
            try:
                target.write_bytes(silk_to_wav(data))
            except (OSError, ValueError, RuntimeError) as exc:
                detail["voice_error"] = str(exc)
                failed += 1
                continue
        detail["voice_path"] = str(target)
        saved += 1
        done += 1
    return done, failed


def message_numbers(messages: list[dict]) -> dict[int, int]:
    """序号 = 当天第几条，按时间从早到晚，和展示方向无关。

    正文里写成 `7. 21:47:09`，末尾「语音原声」「图片」用 `#7` 指回来；同一天只有一套编号，
    不会像跨天连续的全局编号那样跳号。
    """
    numbers: dict[int, int] = {}
    by_day: dict[str, list[dict]] = {}
    for message in messages:
        by_day.setdefault((message.get("time") or "")[:10], []).append(message)
    for items in by_day.values():
        ordered = sorted(items, key=lambda item: (item.get("time") or "", to_int(item.get("local_id"))))
        for index, message in enumerate(ordered, start=1):
            numbers[id(message)] = index
    return numbers


def voice_rows(messages: list[dict]) -> list[dict]:
    """Flat list for the '语音原声' section: every saved clip with its day number and transcript."""
    numbers = message_numbers(messages)
    return [
        {
            "index": numbers.get(id(message), 0),
            "day": (message.get("time") or "")[:10],
            "time": message.get("time") or "",
            "sender": message.get("sender") or "",
            "duration_ms": message["detail"].get("duration_ms"),
            "path": message["detail"]["voice_path"],
            "transcript": message["detail"].get("transcript") or "",
        }
        for message in messages
        if message.get("kind") == "voice"
        and message.get("detail", {}).get("voice_path")
    ]


def image_rows(messages: list[dict]) -> list[dict]:
    """Flat list for the '图片' section: every decrypted picture with its day number."""
    numbers = message_numbers(messages)
    rows = []
    for message in messages:
        for attachment in image_attachments(message):
            path = attachment.get("decrypted_path")
            if not path:
                continue
            rows.append(
                {
                    "index": numbers.get(id(message), 0),
                    "day": (message.get("time") or "")[:10],
                    "time": message.get("time") or "",
                    "sender": message.get("sender") or "",
                    "path": path,
                    "bytes": Path(path).stat().st_size if Path(path).exists() else 0,
                }
            )
    return rows


class LocalSenseVoice:
    """In-process SenseVoice: no port, no daemon, memory released when this run exits."""

    def __init__(self, model_dir: Path) -> None:
        self.model_dir = Path(model_dir)
        self._recognizer = None
        self._lock = threading.Lock()

    def model_file(self) -> Path:
        for name in ("model.int8.onnx", "model.onnx"):
            candidate = self.model_dir / name
            if candidate.exists():
                return candidate
        raise RuntimeError(f"local ASR model not found in {self.model_dir}")

    def ready(self) -> bool:
        try:
            self.model_file()
        except RuntimeError:
            return False
        return (self.model_dir / "tokens.txt").exists()

    def _engine(self):
        if self._recognizer is None:
            try:
                import sherpa_onnx
            except ImportError as exc:
                raise RuntimeError(
                    "in-process ASR needs sherpa-onnx: .venv\\Scripts\\python -m pip install sherpa-onnx numpy"
                ) from exc
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(self.model_file()),
                tokens=str(self.model_dir / "tokens.txt"),
                num_threads=2,
                use_itn=True,
                language="auto",
                debug=False,
            )
        return self._recognizer

    def transcribe(self, wav: bytes) -> str:
        try:
            import numpy as np
        except ImportError as exc:
            raise RuntimeError(
                "in-process ASR needs numpy: .venv\\Scripts\\python -m pip install sherpa-onnx numpy"
            ) from exc
        with wave.open(io.BytesIO(wav)) as handle:
            rate = handle.getframerate()
            frames = handle.readframes(handle.getnframes())
        samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
        if rate != 16000:
            moved = np.linspace(0, len(samples) - 1, num=int(len(samples) * 16000 / rate))
            samples = np.interp(moved, np.arange(len(samples)), samples).astype(np.float32)
        with self._lock:  # sherpa 识别器不是线程安全的，转写线程排队
            engine = self._engine()
            stream = engine.create_stream()
            stream.accept_waveform(16000, samples)
            engine.decode_stream(stream)
            return str(stream.result.text or "")


class VoiceTranscriber:
    """Transcribe voice messages from media_N.db, either in-process or via a local SenseVoice API."""

    def __init__(
        self,
        media_dbs: list[Database],
        session_username: str,
        cache_path: Path,
        asr_url: str,
        asr_mode: str = "http",
        asr_model: Path | None = None,
    ) -> None:
        self.media_dbs = media_dbs
        self.session_username = session_username
        self.cache_path = cache_path
        self.asr_url = asr_url
        self.asr_mode = asr_mode or "http"
        self.local = LocalSenseVoice(asr_model or DEFAULT_ASR_MODEL)
        self.backend = self._pick_backend()
        self.cache = read_private_json(cache_path) if cache_path.exists() else {}

    def _pick_backend(self) -> str:
        if self.asr_mode == "http":
            return "http"
        if self.asr_mode == "local":
            return "local"
        return "local" if self.local.ready() else "http"

    def _key(self, server_id: object) -> str:
        return f"{self.session_username}:{server_id}"

    def _save(self) -> None:
        # 多个 CLI 并行转写时，先合并别人刚写进去的结果，再各用各的临时文件原子替换
        on_disk = read_private_json(self.cache_path) if self.cache_path.exists() else {}
        self.cache = {**on_disk, **self.cache}
        write_private_json(self.cache_path, self.cache)


    def _needs_work(self, server_id: object) -> bool:
        # 之前因为分片没密钥没找到音频的，这次重试
        cached = self.cache.get(self._key(server_id))
        return cached is None or str(cached.get("error") or "").startswith("voice data not in")

    def _voice_blobs(self, server_ids: list[str]) -> dict[str, bytes]:
        return load_voice_blobs(self.media_dbs, self.session_username, server_ids)

    def _transcribe(self, data: bytes) -> dict:
        try:
            wav = silk_to_wav(data)
            if self.backend == "local":
                text = ASR_TAG_RE.sub("", self.local.transcribe(wav)).strip()
                return {"text": text}
            result = post_multipart(
                self.asr_url, {"language": "auto", "use_itn": "true"}, "voice.wav", wav
            )
            text = ASR_TAG_RE.sub("", str(result.get("text") or "")).strip()
            return {"text": text} if result.get("status", "success") in ("success", "ok", True) else {
                "error": str(result.get("detail") or result.get("status"))}
        except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
            return {"error": str(exc)}

    def check(self) -> None:
        if self.backend == "local":
            if not self.local.ready():
                raise RuntimeError(f"local ASR model not found in {self.local.model_dir}")
            return
        parts = urllib.parse.urlsplit(self.asr_url)
        health = f"{parts.scheme}://{parts.netloc}/health"
        try:
            with urllib.request.urlopen(health, timeout=5):
                pass
        except (OSError, urllib.error.URLError) as exc:
            raise RuntimeError(
                f"ASR service not reachable at {health}: {exc}"
                " (in Codex sandbox use --asr-mode local; ports are blocked there)"
            ) from exc

    def apply(self, messages: list[dict], workers: int = 4) -> tuple[int, int]:
        voices = [m for m in messages if m["kind"] == "voice" and to_int(m.get("server_id"))]
        pending = [str(m["server_id"]) for m in voices if self._needs_work(m["server_id"])]
        if pending:
            self.check()
            blobs = self._voice_blobs(pending)
            missing = [sid for sid in pending if sid not in blobs]
            for sid in missing:
                self.cache[self._key(sid)] = {"error": "voice data not in media db"}
            todo = [sid for sid in pending if sid in blobs]
            if todo:  # first request warms the model up; then run in parallel
                self.cache[self._key(todo[0])] = self._transcribe(blobs[todo[0]])
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for start in range(1, len(todo), 50):
                    chunk = todo[start:start + 50]
                    for sid, result in zip(chunk, pool.map(lambda s: self._transcribe(blobs[s]), chunk)):
                        self.cache[self._key(sid)] = result
                    self._save()
            self._save()
        done = failed = 0
        for message in voices:
            result = self.cache.get(self._key(message["server_id"]), {})
            detail = message.setdefault("detail", {})
            if result.get("text"):
                detail["transcript"] = result["text"]
                done += 1
            else:
                detail["transcript_error"] = result.get("error") or "empty transcript"
                failed += 1
        return done, failed


MP_ARTICLE_RE = re.compile(r"^https?://mp\.weixin\.qq\.com/", re.I)
ARTICLE_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
ARTICLE_GONE_MARKERS = {
    "已被发布者删除": "deleted",
    "此内容因违规无法查看": "blocked",
    "该内容已被发布者删除": "deleted",
    "此内容被多人投诉": "blocked",
    "环境异常": "captcha",
}


def html_to_text(fragment: str) -> str:
    fragment = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", fragment)
    fragment = re.sub(r"(?i)<img\b[^>]*?data-src=\"([^\"]+)\"[^>]*>", r"\n![](\1)\n", fragment)
    fragment = re.sub(r"(?i)<br\s*/?>", "\n", fragment)
    fragment = re.sub(r"(?i)</(p|section|h[1-6]|li|blockquote|div)>", "\n", fragment)
    text = html.unescape(re.sub(r"<[^>]+>", "", fragment)).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n\n".join(line for line in lines if line)


def fetch_mp_article(url: str) -> dict:
    """Fetch a public 公众号 article page; returns {status, title, account, published, text}."""
    request = urllib.request.Request(
        re.sub(r"^http://", "https://", html.unescape(url)),
        headers={"User-Agent": ARTICLE_UA, "Accept-Language": "zh-CN,zh;q=0.9"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        final_url = response.geturl()
        page = response.read().decode("utf-8", "replace")
    if "wappoc_appmsgcaptcha" in final_url or ("weui-msg" in page and "环境异常" in page):
        return {"status": "captcha"}

    def meta(pattern: str) -> str:
        found = re.search(pattern, page, re.S)
        return html.unescape(found.group(1)).strip() if found else ""

    body = re.search(r'id="js_content"[^>]*>(.*?)</div>\s*<script', page, re.S)
    if body:
        text = html_to_text(body.group(1))
    else:
        # 图片/文字分享 (item_show_type 8/10) keep the body in a JS string literal.
        literal = re.search(r"content_noencode:\s*'((?:[^'\\]|\\.)*)'", page)
        text = js_unescape(literal.group(1)).strip() if literal else ""
        images = dict.fromkeys(re.findall(r"cdn_url:\s*'(https?://mmbiz\.qpic\.cn/[^']+)'", page))
        if text or images:
            text = "\n\n".join([text] + [f"![]({src})" for src in images]).strip()
    if not text:
        notice = meta(r'class="weui-msg__title[^"]*"[^>]*>(.*?)<')
        status = next((value for marker, value in ARTICLE_GONE_MARKERS.items() if marker in page), "")
        return {"status": status or (f"unavailable: {notice}" if notice else "unparsed")}

    published = meta(r"var\s+ct\s*=\s*\"(\d+)\"")
    return {
        "status": "ok",
        "title": meta(r'<meta property="og:title" content="([^"]*)"'),
        "account": meta(r'id="js_name"[^>]*>\s*([^<]+?)\s*<') or meta(r"nick_name:\s*'([^']*)'"),
        "published": format_time(published) if published else "",
        "text": text,
    }


def js_unescape(value: str) -> str:
    value = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), value)
    value = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), value)
    value = re.sub(r"\\(.)", r"\1", value)
    return html.unescape(value)


def fetch_message_articles(messages: list[dict], out_dir: Path) -> tuple[int, int]:
    """Save public 公众号 article bodies as Markdown, keyed by URL hash; reuses saved files."""
    out_dir.mkdir(parents=True, exist_ok=True)
    done = failed = 0
    fetched: dict[str, dict] = {}
    for message in messages:
        detail = message.get("detail", {})
        url = detail.get("url") or ""
        if message["kind"] != "link" or not MP_ARTICLE_RE.match(url):
            continue
        target = out_dir / f"{hashlib.md5(html.unescape(url).encode()).hexdigest()[:16]}.md"
        if url not in fetched:
            source_line = f"- 原文: {html.unescape(url)}"
            if target.exists():
                text = target.read_text(encoding="utf-8")
                body = text.partition(f"\n{source_line}\n\n")[2].removesuffix("\n")
                if body.strip():
                    fetched[url] = {"status": "ok", "path": str(target), "chars": len(body)}
                else:
                    fetched[url] = {"status": "invalid_cache", "path": str(target)}
            else:
                article = {"status": "captcha"}
                for delay in (0, 10):  # mp.weixin rate-limits bursts with a captcha page
                    time.sleep(delay)
                    try:
                        article = fetch_mp_article(url)
                    except (OSError, urllib.error.URLError, ValueError) as exc:
                        article = {"status": f"error: {exc}"}
                    if article["status"] != "captcha":
                        break
                time.sleep(1.5)
                if article["status"] == "ok" and article["text"]:
                    header = [f"# {article['title'] or detail.get('title', '')}", ""]
                    header += [f"- 公众号: {article['account']}"] if article["account"] else []
                    header += [f"- 发布时间: {article['published']}"] if article["published"] else []
                    header += [source_line, ""]
                    target.write_text("\n".join(header) + "\n" + article["text"] + "\n", encoding="utf-8")
                    fetched[url] = {"status": "ok", "path": str(target), "chars": len(article["text"])}
                else:
                    fetched[url] = {"status": article["status"]}
        result = fetched[url]
        detail["article"] = result
        if result["status"] == "ok":
            message["text"] += f"\n正文: {result['path']} ({result['chars']}字)"
            done += 1
        else:
            message["text"] += f"\n正文: 未获取 ({result['status']})"
            failed += 1
    return done, failed


def describe_system(body: str) -> str:
    root = parse_xml(body) if body.lstrip().startswith("<") else None
    if root is None:
        return normalize_text(re.sub(r"<[^>]+>", "", body), keep_newlines=True)
    revoke = xml_text(root, ".//revokemsg/content") or xml_text(root, ".//revokemsg")
    if revoke:
        return revoke
    template = root.find(".//sysmsgtemplate/content_template")
    if template is not None:
        text = xml_text(template, "template")
        for link in template.iterfind("./link_list/link"):
            names = [xml_text(member, "nickname") for member in link.iterfind(".//member")]
            replacement = "、".join(name for name in names if name) or xml_text(link, "plain")
            text = text.replace(f"${link.get('name')}$", replacement)
        return text
    return normalize_text(" ".join(root.itertext()))


def describe_refer(refer: ET.Element) -> dict:
    refer_type = to_int(refer.findtext("type"))
    content = xml_text(refer, "content")
    if refer_type == 1:
        text = content
    elif refer_type == 49:
        nested = parse_xml(content)
        nested_app = nested.find("appmsg") if nested is not None else None
        nested_type = to_int(nested_app.findtext("type")) if nested_app is not None else 0
        nested_title = xml_text(nested_app, "title")
        if nested_type == 57:
            text = nested_title
        else:
            text = f"[{APPMSG_LABELS.get(nested_type, '应用消息')}] {nested_title}".strip()
    else:
        text = REFER_LABELS.get(refer_type, f"[type={refer_type}]")
    sender_username = xml_text(refer, "chatusr") or xml_text(refer, "fromusr")
    if sender_username.endswith("@chatroom"):
        sender_username = ""
    return {
        "sender": xml_text(refer, "displayname"),
        "sender_username": sender_username,
        "type": refer_type,
        "text": text,
        "server_id": xml_text(refer, "svrid"),
    }


def record_root(node: ET.Element) -> ET.Element | None:
    holder = node.find("recordxml")
    if holder is None:
        return None
    inner = holder.find("recordinfo")
    if inner is not None:
        return inner
    return parse_xml(holder.text or "")


def parse_record_items(
    record: ET.Element,
    media: MediaIndex | None,
    month: str,
    record_id: str,
    index_path: list[int],
) -> list[dict]:
    items = []
    for index, node in enumerate(record.findall("./datalist/dataitem")):
        datatype = to_int(node.get("datatype"))
        path = [*index_path, index]
        title = xml_text(node, "datatitle")
        desc = xml_text(node, "datadesc")
        item: dict = {
            "sender": xml_text(node, "sourcename"),
            "time": xml_text(node, "sourcetime"),
            "datatype": datatype,
        }
        if datatype == 1:
            item["text"] = desc
        elif datatype == 5:
            item["text"] = join_lines([f"[链接] {title}", xml_text(node, "link")]).replace("\n", " ")
        elif datatype == 17:
            item["text"] = f"[聊天记录] {title}".strip()
            nested = record_root(node)
            item["items"] = parse_record_items(nested, media, month, record_id, path) if nested is not None else []
        elif datatype == 22:
            feed = node.find("finderFeed")
            item["text"] = f"[视频号] {xml_text(feed, 'nickname')}: {xml_text(feed, 'desc') or title}"
        else:
            label = RECORD_LABELS.get(datatype, f"[datatype={datatype}]")
            item["text"] = f"{label} {title}".strip() if datatype in (8, 19) else (label if datatype in (2, 3, 4) else desc or title or label)
        if datatype in RECORD_MEDIA_TYPES and media:
            attachments = media.record(month, record_id, path)
            if attachments:
                item["attachments"] = attachments
        items.append(item)
    return items


def render_record_items(items: list[dict], depth: int) -> list[str]:
    lines = []
    indent = "  " * depth
    for item in items:
        head = " ".join(part for part in (item["sender"], item["time"]) if part)
        body = item["text"]
        if item.get("attachments"):
            body += f" {item['attachments'][0]['path']}"
        lines.append(f"{indent}{head}: {body}".replace("\n", "\n" + indent + "  "))
        lines += render_record_items(item.get("items", []), depth + 1)
    return lines


def describe_appmsg(
    root: ET.Element | None,
    sub_type: int,
    media: MediaIndex | None,
    month: str,
    hashes: list[str],
) -> tuple[str, str, dict] | None:
    appmsg = root.find("appmsg") if root is not None else None
    if appmsg is None:
        return None
    app_type = to_int(appmsg.findtext("type")) or sub_type
    title = xml_text(appmsg, "title")
    des = xml_text(appmsg, "des")
    url = xml_text(appmsg, "url")

    if app_type in (4, 5):
        source = xml_text(appmsg, "sourcedisplayname") or xml_text(root, "appinfo/appname")
        text = join_lines([f"[链接] {title}", des, url, f"来源: {source}" if source else ""])
        return "link", text, {"title": title, "description": des, "url": url, "source": source}
    if app_type == 3:
        return "music", join_lines([f"[音乐] {title} - {des}", url]), {"title": title, "artist": des, "url": url}
    if app_type == 6:
        size = to_int(appmsg.findtext("appattach/totallen"))
        attachments = media.file(month, title, size) if media and title else []
        head = f"[文件] {title}" + (f" ({format_size(size)})" if size else "")
        detail = {
            "title": title,
            "size": size,
            "ext": xml_text(appmsg, "appattach/fileext"),
            "md5": xml_text(appmsg, "md5"),
            "attachments": attachments,
        }
        return "file", label_with_path(head, attachments, "未下载到本地"), detail
    if app_type == 19:
        record = parse_xml(appmsg.findtext("recorditem") or "")
        record_id = next((value for value in hashes if len(value) == 16), "")
        items = parse_record_items(record, media, month, record_id, []) if record is not None else []
        body = render_record_items(items, 1) if items else [des]
        return "forward", join_lines([f"[聊天记录] {title}", *body]), {"title": title, "items": items}
    if app_type == 51:
        feed = appmsg.find("finderFeed")
        nickname, desc = xml_text(feed, "nickname"), xml_text(feed, "desc")
        detail = {
            "nickname": nickname,
            "description": desc,
            "object_id": xml_text(feed, "objectId"),
            "duration_s": to_int(feed.findtext("mediaList/media/videoPlayDuration")) if feed is not None else 0,
        }
        return "channel_video", f"[视频号] {nickname}: {desc}", detail
    if app_type == 57:
        refer = appmsg.find("refermsg")
        quote = describe_refer(refer) if refer is not None else {}
        lines = [title]
        if quote:
            lines.append(f"> {quote['sender']}: {truncate(quote['text'])}")
        return "quote", join_lines(lines), ({"quote": quote} if quote else {})
    if app_type in (33, 36):
        app_name = xml_text(appmsg, "sourcedisplayname")
        detail = {"title": title, "app": app_name, "page": xml_text(appmsg, "weappinfo/pagepath")}
        return "mini_program", f"[小程序] {app_name}: {title}", detail
    if app_type == 62:
        return "pat", title, {}
    if app_type == 2000:
        fee, memo = xml_text(appmsg, "wcpayinfo/feedesc"), xml_text(appmsg, "wcpayinfo/pay_memo")
        return "transfer", " ".join(part for part in ("[转账]", fee, memo) if part), {"amount": fee, "memo": memo}
    if app_type == 2001:
        return "red_packet", f"[红包] {xml_text(appmsg, 'wcpayinfo/sendertitle') or title}", {}
    if app_type == 8:
        return "emoji", "[表情]", {}
    if app_type == 87:
        return "announcement", f"[群公告] {xml_text(appmsg, 'textannouncement') or title}", {}
    label = APPMSG_LABELS.get(app_type, f"应用消息 type={app_type}")
    return "appmsg", join_lines([f"[{label}] {title}", url]), {"app_type": app_type, "title": title, "url": url}


def describe_message(
    base_type: int,
    sub_type: int,
    body: str,
    row: dict,
    media: MediaIndex | None,
) -> tuple[str, str, dict] | None:
    """Return (kind, text, detail) for a decoded body, or None to use the legacy heuristic."""
    if base_type == 1:
        return ("text", body, {}) if body.strip() else None
    month = message_month(row)
    hashes = packed_hashes(row)
    root = parse_xml(body) if body else None
    media_hash = next((value for value in hashes if len(value) == 32), "")

    if base_type == 3:
        attachments = media.image(month, media_hash) if media else []
        return "image", label_with_path("[图片]", attachments), {"attachments": attachments}
    if base_type == 43:
        video = root.find("videomsg") if root is not None else None
        seconds = to_int(video.get("playlength")) if video is not None else 0
        attachments = media.video(month, media_hash) if media else []
        label = f"[视频] {seconds}秒" if seconds else "[视频]"
        return "video", label_with_path(label, attachments), {"duration_s": seconds, "attachments": attachments}
    if base_type == 34:
        voice = root.find("voicemsg") if root is not None else None
        duration_ms = to_int(voice.get("voicelength")) if voice is not None else 0
        text = f"[语音] {round(duration_ms / 1000)}秒" if duration_ms else "[语音]"
        return "voice", text, ({"duration_ms": duration_ms} if duration_ms else {})
    if base_type == 47:
        return "emoji", "[表情]", {}
    if base_type == 48:
        location = root.find("location") if root is not None else None
        if location is None:
            return "location", "[位置]", {}
        name, label = location.get("poiname") or "", location.get("label") or ""
        text = " ".join(part for part in ("[位置]", name, label) if part)
        return "location", text, {"poiname": name, "label": label, "x": location.get("x"), "y": location.get("y")}
    if base_type == 42:
        nickname = root.get("nickname", "") if root is not None else ""
        return "contact_card", f"[名片] {nickname}".strip(), {"nickname": nickname}
    if base_type == 50:
        return "call", "[音视频通话]", {}
    if base_type in (10000, 10002):
        text = describe_system(body) if body else ""
        return ("system", text, {}) if text else None
    if base_type == 49:
        return describe_appmsg(root, sub_type, media, month, hashes)
    return None


def decode_message(
    row: dict,
    session_username: str,
    contacts: dict[str, dict[str, str]],
    media: MediaIndex | None = None,
) -> dict:
    local_type = to_int(row.get("local_type"))
    base_type, sub_type = local_type & 0xFFFFFFFF, local_type >> 32
    content = raw_message_content(row)
    sender_username, body = split_group_sender(session_username, content or "")
    if row.get("_fts_only"):
        # The index holds plain text: quote replies keep the reply, app messages only a title.
        if base_type == 49 and sub_type != 57:
            described = ("link" if sub_type in (4, 5, 33, 36) else "appmsg", "", {"title": body, "source": "fts"})
        else:
            described = ("text", body, {"source": "fts"})
    else:
        described = describe_message(base_type, sub_type, body, row, media)

    if content is None:
        kind, text, detail = described or ("text" if base_type == 1 else "unknown", "", {})
        detail["decode_error"] = "正文无法解码"
        text = join_lines(["[正文无法解码]", text])
        if row.get("_fts_text"):
            detail["source"] = "fts"
            text += f"\n[全文索引文本] {row['_fts_text']}"
        elif row.get("compress_content_hex"):
            alternate = raw_message_content({"message_content_hex": row["compress_content_hex"]})
            if alternate:
                detail["source"] = "compress_content"
                text += f"\n[备用字段文本] {alternate}"
    elif described is None:
        text = best_message_text(row) or f"[non-text message: local_type={local_type}]"
        fallback_sender, text = extract_group_sender(session_username, text)
        sender_username = sender_username or fallback_sender
        kind, detail = ("text" if base_type == 1 else "unknown"), {}
    else:
        kind, text, detail = described
    # Private chats and self-sent group messages carry no "wxid:\n" prefix;
    # real_sender_id (Name2Id rowid) names the sender instead.
    mapped_sender = row.get("_sender_username") or ""
    if (not sender_username and mapped_sender and base_type not in (10000, 10002)
            and not mapped_sender.endswith("@chatroom")):
        sender_username = mapped_sender
    quote = detail.get("quote")
    if quote and not quote["sender"] and quote["sender_username"]:
        quote["sender"] = resolve_display(quote["sender_username"], contacts)
        text = text.replace("\n> : ", f"\n> {quote['sender']}: ", 1)
    sender = resolve_display(sender_username, contacts) if sender_username else ""

    message = {
        "time": format_time(row.get("create_time")),
        "local_id": row.get("local_id"),
        "server_id": row.get("server_id"),
        "local_type": row.get("local_type"),
        "kind": kind,
        "sender": sender,
        "sender_username": sender_username,
        "text": normalize_text(text, keep_newlines=True),
    }
    if detail:
        message["detail"] = detail
    return message


def print_table(rows: list[dict], columns: list[str], file=sys.stdout) -> None:
    if not rows:
        print("(no rows)", file=file)
        return
    widths = {
        col: min(
            max(len(col), *(len(normalize_text(row.get(col))) for row in rows)),
            48 if col in {"display", "summary", "text"} else 32,
        )
        for col in columns
    }
    print("  ".join(col.ljust(widths[col]) for col in columns), file=file)
    print("  ".join("-" * widths[col] for col in columns), file=file)
    for row in rows:
        cells = []
        for col in columns:
            value = normalize_text(row.get(col))
            if len(value) > widths[col]:
                value = value[: widths[col] - 1] + "…"
            cells.append(value.ljust(widths[col]))
        print("  ".join(cells), file=file)


def command_init(args: argparse.Namespace) -> None:
    config_path = args.config.expanduser()
    if config_path.exists() and not (args.force or args.merge):
        print(f"Config already exists: {config_path}")
        print("Use --merge to import additional credentials, or --force to replace the config.")
        return
    keys_file = args.keys_file.expanduser()
    if not keys_file.is_file():
        raise SystemExit("本地凭据文件不存在，请用 --keys-file 指定已有文件。")
    account_dir = choose_account_dir(args.account_dir, args.show_paths)
    keys = parse_keys(keys_file)
    extra: dict = {}
    if args.merge and config_path.exists():
        previous = load_config(config_path)
        if Path(previous["account_dir"]).resolve() != account_dir.resolve():
            raise SystemExit("已有配置属于另一账号，请另选 --config 文件。")
        if previous.get("master_key"):
            keys.setdefault("master_key", previous["master_key"])
        keys = {**previous["keys"], **keys}
        extra = {k: v for k, v in previous.items()
                 if k not in ("version", "created_at", "account_dir", "keys", "master_key", "derive_failed")}
    if keys.get("master_key") and not re.fullmatch(r"x'(?:[A-Fa-f0-9]{2})+'", keys["master_key"]):
        raise SystemExit("master_key 格式无效。")
    for name in REQUIRED_DBS:
        if not db_path(account_dir, name).is_file() or name not in keys:
            raise SystemExit(f"缺少必要数据库或其凭据: {name}")
    for name, key in keys.items():
        if not re.fullmatch(r"(?:session|contact|message_fts|message_resource|(?:message|media)_[0-9]+)\.db", name):
            continue
        path = db_path(account_dir, name)
        if path.is_file() and not key_opens(path, key):
            raise SystemExit(f"凭据验证失败: {name}。已有配置已保留。")
    if "image_aes_key" in keys or "image_xor_key" in keys:
        aes = keys.get("image_aes_key", "")
        if not re.fullmatch(r"[a-fA-F0-9]{32}", aes) or not keys.get("image_xor_key", "").isdigit():
            raise SystemExit("图片凭据需要 32 位十六进制 AES 值及 0 至 255 的十进制 XOR 值。")
        xor_key = int(keys["image_xor_key"])
        if xor_key > 255:
            raise SystemExit("图片 XOR 值超出范围。")
        extra["image_key"] = {"aes_key": aes, "xor_key": xor_key}
    secure_write_config(config_path, account_dir, keys, extra)
    config = load_config(config_path)
    config["keys"] = derive_missing_keys(config_path, config, recheck=True)
    print(f"Saved secure WeChat config: {display_path(config_path, args.show_paths)}")
    print(f"Account dir: {display_path(account_dir, args.show_paths)}")
    print("Keys saved: " + ", ".join(sorted(config["keys"])))
    print("master_key: " + ("saved; new shards are derived automatically" if config.get("master_key") else "missing"))


def command_doctor(args: argparse.Namespace) -> None:
    with closing(cipher.connect(":memory:")) as con:
        print("sqlcipher:", con.execute("PRAGMA cipher_version").fetchone()[0] or "bundled sqlcipher3")
    print("platform: Windows")
    print("support_status: implemented, Windows WeChat 4.x, read-only")
    if args.account_dir and not all(db_path(args.account_dir, n).is_file() for n in REQUIRED_DBS):
        raise SystemExit("指定的账号目录缺少必要的微信数据库。")
    candidates = [args.account_dir] if args.account_dir else detect_account_dirs()
    print(f"detected_accounts: {len(candidates)}")
    for index, path in enumerate(candidates, 1):
        shards = [p for p in (path / "message").glob("message_*.db") if MESSAGE_SHARD_RE.fullmatch(p.name)]
        print(f"account {index}: {display_path(path, args.show_paths)} ({len(shards)} message shards)")
    print(f"config: {display_path(args.config.expanduser(), args.show_paths)}")
    print("config_source: " + config_source_label(args.config.expanduser()))
    print(f"local_app_data: {os.environ.get('LOCALAPPDATA', '')}")
    print(f"config_parent_exists: {args.config.expanduser().parent.exists()}")
    if args.config.expanduser().exists():
        config = load_config(args.config.expanduser())
        account_dir = Path(config["account_dir"]).expanduser()
        keys = derive_missing_keys(args.config.expanduser(), config, recheck=True)
        print(f"account_dir: {display_path(account_dir, args.show_paths)}")
        print("config_status: present (DPAPI, bound to the current Windows user)")
        print("keys_present: " + ", ".join(name for name in REQUIRED_DBS if name in keys))
        if account_dir.exists():
            readable, locked = message_shards(account_dir, keys)
            print("message_shards_readable: " + ", ".join(db.logical_name for db in readable))
            if locked:
                print("message_shards_locked: " + ", ".join(path.name for path in locked)
                      + " (read via message_fts.db, text only)")
            media_readable, media_locked = media_shards(account_dir, keys)
            print("media_shards_readable: " + ", ".join(db.logical_name for db in media_readable))
            if media_locked:
                print("media_shards_locked: " + ", ".join(media_locked)
                      + " (voice stored there cannot be transcribed)")
            all_dbs = db_files(account_dir)
            without_key = [str(p.relative_to(account_dir)) for p in all_dbs if p.name not in keys]
            print(f"db_keys: {len(all_dbs) - len(without_key)} of {len(all_dbs)} databases")
            if without_key:
                print("dbs_without_key: " + ", ".join(without_key))
        print("master_key: " + ("saved (new shards derived automatically)" if config.get("master_key")
                                else "missing (new shards need another key extraction)"))
        print("image_key: " + ("saved" if config.get("image_key") else "missing (run image-key)"))
        missing_keys = [name for name in REQUIRED_DBS if name not in keys]
        if missing_keys:
            print("keys_missing: " + ", ".join(missing_keys))
            print("next_step: regenerate keys, then run init --force")
        if not account_dir.exists():
            print("account_status: missing")
            print("next_step: log in to the Windows desktop client or rerun init with --account-dir")
    else:
        print("config_status: missing")
        print("config_hint: if the file exists elsewhere, pass --config <path>; a sandboxed or elevated process can resolve a different LOCALAPPDATA")
        if args.keys_file.expanduser().exists():
            print(f"import_candidate: {display_path(args.keys_file.expanduser(), args.show_paths)}")
            print("next_step: run init to import the local key file")
        else:
            print(f"key_file_status: missing ({display_path(args.keys_file.expanduser(), args.show_paths)})")
            print("next_step: run tools/extract_wechat_keys.py, then init with the generated key file")


def command_verify(args: argparse.Namespace) -> None:
    """Verify decryption via schema access only; never select message/contact rows."""
    config = load_config(args.config.expanduser())
    config["keys"] = derive_missing_keys(args.config.expanduser(), config)
    account_dir = Path(config["account_dir"]).expanduser()
    checks = []
    shard_names = sorted(
        p.name for p in (account_dir / "message").glob("*.db")
        if (MESSAGE_SHARD_RE.match(p.name) or MEDIA_SHARD_RE.match(p.name)) and p.name not in REQUIRED_DBS
    ) if account_dir.exists() else []
    for name in (*REQUIRED_DBS, *shard_names):
        try:
            db = load_db(account_dir, config["keys"], name)
            rows = run_sql(db, "SELECT count(*) AS table_count FROM sqlite_master;")
            ok = bool(rows) and int(rows[0].get("table_count", 0)) > 0
            checks.append({"database": name, "status": "ok" if ok else "failed"})
        except (Exception, SystemExit):
            checks.append({"database": name, "status": "failed"})
    result = {"checks": checks, "verified": all(c["status"] == "ok" for c in checks),
              "scope": "schema-only; no chat content read"}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result["verified"]:
        raise SystemExit(1)


def command_sessions(args: argparse.Namespace) -> None:
    env = load_environment(args)
    rows = build_session_rows(
        env["sessions"],
        env["contacts"],
        env["table_map"],
        include_empty=args.include_empty,
    )
    rows = rows[: args.limit]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    print_table(rows, ["time", "display", "username", "message_db", "summary"])


def collect_message_rows(env: dict, session: dict, limit: int, since: int = 0, until: int = 0) -> list[dict]:
    """Raw rows for one session, newest first, including full-text-index fallback rows."""
    message_db_names = [name for name in session["message_db"].split(",") if name]
    if not message_db_names:
        raise SystemExit(f"Session has no message table: {session['username']}")

    table = msg_table_name(session["username"])
    window = ""
    if since:
        window += f" AND create_time >= {int(since)}"
    if until:
        window += f" AND create_time <= {int(until)}"
    rows = []
    for message_db_name in message_db_names:
        if message_db_name == FTS_DB_NAME:
            continue
        db = env["message_dbs_by_name"][message_db_name]
        sender_names = {
            to_int(item.get("rowid")): item.get("user_name") or ""
            for item in run_sql(db, "SELECT rowid, user_name FROM Name2Id")
        }
        db_rows = run_sql(
            db,
            f"""
            SELECT local_id, server_id, local_type, sort_seq, create_time, real_sender_id, source,
                   message_content, compress_content,
                   hex(message_content) AS message_content_hex,
                   hex(compress_content) AS compress_content_hex,
                   hex(source) AS source_hex,
                   hex(packed_info_data) AS packed_info_hex
            FROM {quote_identifier(table)}
            WHERE 1 = 1{window}
            ORDER BY sort_seq DESC, create_time DESC
            LIMIT {int(limit)}
            """,
        )
        for row in db_rows:
            row["_message_db"] = message_db_name
            row["_sender_username"] = sender_names.get(to_int(row.get("real_sender_id")), "")
            rows.append(row)

    attach_fts_text(rows, env.get("fts_db"), session["username"])
    if FTS_DB_NAME in message_db_names:
        seen = {(to_int(row.get("local_id")), to_int(row.get("create_time"))) for row in rows}
        rows.extend(
            row
            for row in fts_message_rows(
                env["fts_db"], env["fts_sessions"][session["username"]], env["fts_since"], int(limit)
            )
            if (row["local_id"], row["create_time"]) not in seen
            and (not since or to_int(row["create_time"]) >= int(since))
            and (not until or to_int(row["create_time"]) <= int(until))
        )
    rows.sort(key=lambda row: (int(row.get("sort_seq") or 0), int(row.get("create_time") or 0)), reverse=True)
    return rows[: int(limit)]


def keep_out_of_cache(path: Path, fallback: Path, label: str) -> Path:
    """媒体一旦落进 Agent 的缓存目录（`.codex\\visualizations`、temp 之类），会话结束就可能被清掉，
    输出里的链接随即变成死链。命中这类目录就改写到默认导出目录，并说一声。"""
    for part in path.expanduser().parts:
        low = part.lower()
        if low.startswith(".codex") or low in {"visualizations", "cache", "temp", "tmp"}:
            print(f"{label}: {path} 在缓存目录里，改写到 {fallback}", file=sys.stderr)
            return fallback
    return path.expanduser()


def command_messages(args: argparse.Namespace) -> None:
    env = load_environment(args)
    session_rows = build_session_rows(
        env["sessions"],
        env["contacts"],
        env["table_map"],
        include_empty=False,
    )
    session = find_session(args.user, session_rows)
    since = int(getattr(args, "since", 0) or 0)
    until = int(getattr(args, "until", 0) or 0)
    if since and until and until < since:
        since, until = until, since
    limit = int(args.limit) if args.limit else (5000 if (since or until) else 50)
    rows = collect_message_rows(env, session, limit, since, until)
    if not rows and (since or until):
        low = format_time(since) if since else "earliest"
        high = format_time(until) if until else "now"
        print(f"No messages between {low} and {high} in {session['display']}", file=sys.stderr)
    if args.oldest_first:
        rows = list(reversed(rows))

    media = MediaIndex(env["account_dir"], session["username"])
    messages = [
        decode_message(row, session["username"], env["contacts"], media)
        for row in rows
    ]
    owner = self_username(env["account_dir"])
    safe_name = re.sub(r"[^\w.@-]+", "_", session["username"], flags=re.UNICODE).strip("_")
    if args.decrypt_images is not None and not getattr(args, "no_images", False):
        default_image_dir = DEFAULT_EXPORT_DIR / f"{safe_name}_images"
        if args.decrypt_images:
            image_dir = Path(args.decrypt_images).expanduser()
        elif args.output:
            image_dir = args.output.expanduser().with_name(args.output.stem + "_images")
        else:
            image_dir = default_image_dir
        image_dir = keep_out_of_cache(image_dir, default_image_dir, "Images")
        decryptor = ImageDecryptor(env["account_dir"], env["image_key"])
        done, failed = export_message_images(
            messages, decryptor, image_dir, getattr(args, "image_limit", 0) or 0
        )
        print(f"Images: {done} written to {image_dir}, {failed} failed", file=sys.stderr)
    if args.save_voice is None and args.transcribe_voice:
        # 只转写不落盘时，用户手里只有文字、听不到原声；默认一起存。
        args.save_voice = ""
    if args.save_voice is not None and args.save_voice is not False:
        default_voice_dir = DEFAULT_EXPORT_DIR / f"{safe_name}_voice"
        if args.save_voice:
            voice_dir = Path(args.save_voice).expanduser()
        elif args.output:
            voice_dir = args.output.expanduser().with_name(args.output.stem + "_voice")
        else:
            voice_dir = default_voice_dir
        voice_dir = keep_out_of_cache(voice_dir, default_voice_dir, "Voice files")
        if not env.get("media_dbs"):
            print("Voice files: skipped, no media_N.db key", file=sys.stderr)
        else:
            done, failed = export_message_voices(messages, env["media_dbs"], session["username"], voice_dir)
            print(f"Voice files: {done} written to {voice_dir}, {failed} failed", file=sys.stderr)
    if args.transcribe_voice:
        if env.get("locked_media"):
            print("Voice: no key for " + ", ".join(env["locked_media"]) + "; voices stored there are skipped",
                  file=sys.stderr)
        if not env.get("media_dbs"):
            print("Voice: skipped, no media_N.db key", file=sys.stderr)
        else:
            transcriber = VoiceTranscriber(
                env["media_dbs"],
                session["username"],
                Path(os.environ.get("WECHAT_VOICE_CACHE") or DEFAULT_EXPORT_DIR / "voice_transcripts.dpapi"),
                args.asr_url,
                args.asr_mode,
                Path(args.asr_model).expanduser() if args.asr_model else None,
            )
            try:
                done, failed = transcriber.apply(messages)
                print(
                    f"Voice: {done} transcribed ({transcriber.backend}), {failed} failed",
                    file=sys.stderr,
                )
            except RuntimeError as exc:
                print(f"Voice: skipped, {exc}", file=sys.stderr)
    if args.fetch_articles is not None:
        article_dir = (
            Path(args.fetch_articles).expanduser() if args.fetch_articles else DEFAULT_EXPORT_DIR / "articles"
        )
        done, failed = fetch_message_articles(messages, article_dir)
        print(f"Articles: {done} saved to {article_dir}, {failed} unavailable", file=sys.stderr)
    if args.output:
        output = args.output.expanduser()
        output.parent.mkdir(parents=True, exist_ok=True)
        if args.json:
            output.write_text(
                json.dumps(
                    {
                        "session": session,
                        "messages": messages,
                        "voices": voice_rows(messages),
                        "images": image_rows(messages),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        else:
            output.write_text(format_messages_text(session, messages, owner), encoding="utf-8")
        print(f"Wrote {len(messages)} messages to {output}")
        return

    if args.json:
        print(
            json.dumps(
                {
                    "session": session,
                    "messages": messages,
                    "voices": voice_rows(messages),
                    "images": image_rows(messages),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    print(format_messages_text(session, messages, owner), end="")


def self_username(account_dir: Path) -> str:
    """The logged-in wxid, taken from ...\\wxid_xxx_abcd\\db_storage."""
    match = re.search(r"(wxid_[0-9A-Za-z]+)", str(account_dir))
    return match.group(1) if match else ""


def trim_paths(text: str) -> str:
    """Keep local attachment paths out of printed search results."""
    return re.sub(r"[A-Za-z]:\\[^\s\n]+", "[文件]", text)


def speaker_label(message: dict, session_username: str, owner: str = "") -> str:
    username = message.get("sender_username") or ""
    if owner and username == owner:
        return "你"
    sender = message.get("sender") or ""
    if sender:
        return sender
    if username and username == session_username:
        return "对方"
    return "对方"


def search_session_hits(
    env: dict, session: dict, keyword: str, since: int, scan: int, context: int
) -> tuple[list[dict], int]:
    owner = self_username(env["account_dir"])
    """Decode recent messages of one session and keep the ones whose text holds the keyword."""
    needle = keyword.casefold()
    rows = collect_message_rows(env, session, scan)
    if since:
        rows = [row for row in rows if int(row.get("create_time") or 0) >= since]
    media = MediaIndex(env["account_dir"], session["username"])
    pairs = [(row, decode_message(row, session["username"], env["contacts"], media)) for row in rows]
    pairs.reverse()
    hits: list[dict] = []
    for index, (row, message) in enumerate(pairs):
        text = message.get("text") or ""
        if needle not in text.casefold():
            continue
        neighbours = pairs[max(0, index - context): index] + pairs[index + 1: index + 1 + context]
        hits.append(
            {
                "session": session["display"],
                "username": session["username"],
                "time": message.get("time"),
                "create_time": to_int(row.get("create_time")),
                "local_id": to_int(row.get("local_id")),
                "speaker": speaker_label(message, session["username"], owner),
                "text": text,
                "source": "message table",
                "context": [
                    {
                        "time": neighbour.get("time"),
                        "speaker": speaker_label(neighbour, session["username"], owner),
                        "text": neighbour.get("text") or "",
                    }
                    for _, neighbour in neighbours
                ],
            }
        )
    return hits, len(pairs)


def search_index(
    env: dict, keyword: str, since: int, limit: int, usernames: set[str] | None = None
) -> dict[str, list[dict]]:
    """Keyword hits from the full-text index, grouped by session.

    One query per index table: every extra SQLCipher connection re-derives the key
    (PBKDF2, 256000 rounds), so per-session queries made a full scan take a minute.
    """
    fts_db = env.get("fts_db")
    if fts_db is None:
        return {}
    names = {
        to_int(row.get("rowid")): normalize_text(row.get("username"))
        for row in run_sql(fts_db, "SELECT rowid, username FROM name2id")
    }
    owner = self_username(env["account_dir"])
    filter_sql = ""
    extra: tuple = ()
    if usernames:
        filter_sql = " AND n.username IN (" + ",".join("?" for _ in usernames) + ")"
        extra = tuple(sorted(usernames))
    results: dict[str, list[dict]] = {}
    for index in range(4):
        try:
            rows = run_sql(
                fts_db,
                f"""
                SELECT f.acontent, f.message_local_id, f.create_time, f.sender_id, n.username AS username
                FROM message_fts_v4_{index} f
                JOIN name2id n ON n.rowid = f.session_id
                WHERE f.create_time >= ? AND f.acontent LIKE ?{filter_sql}
                ORDER BY f.create_time DESC
                LIMIT {int(limit)}
                """,
                (int(since), f"%{keyword}%") + extra,
            )
        except RuntimeError:
            continue
        for row in rows:
            username = normalize_text(row.get("username"))
            sender_username = names.get(to_int(row.get("sender_id")), "")
            if owner and sender_username == owner:
                speaker = "你"
            elif sender_username:
                speaker = resolve_display(sender_username, env["contacts"])
            else:
                speaker = "对方"
            results.setdefault(username, []).append(
                {
                    "session": "",
                    "username": username,
                    "time": format_time(row.get("create_time")),
                    "create_time": to_int(row.get("create_time")),
                    "local_id": to_int(row.get("message_local_id")),
                    "speaker": speaker,
                    "text": normalize_text(row.get("acontent"), keep_newlines=True),
                    "source": "full-text index",
                    "context": [],
                }
            )
    return results


def context_around(env: dict, session: dict, center_time: int, context: int) -> list[dict]:
    """Decode a small window around one indexed hit, for neighbours only."""
    if context <= 0 or not center_time:
        return []
    message_db_names = [name for name in session["message_db"].split(",") if name]
    db = next((env["message_dbs_by_name"][name] for name in message_db_names
               if name != FTS_DB_NAME and name in env["message_dbs_by_name"]), None)
    if db is None:
        return []
    table = msg_table_name(session["username"])
    span = 6 * 3600
    try:
        rows = run_sql(
            db,
            f"""
            SELECT local_id, server_id, local_type, sort_seq, create_time, real_sender_id, source,
                   message_content, compress_content,
                   hex(message_content) AS message_content_hex,
                   hex(compress_content) AS compress_content_hex,
                   hex(source) AS source_hex,
                   hex(packed_info_data) AS packed_info_hex
            FROM {quote_identifier(table)}
            WHERE create_time BETWEEN ? AND ?
            ORDER BY create_time ASC, sort_seq ASC
            LIMIT 400
            """,
            (int(center_time) - span, int(center_time) + span),
        )
    except RuntimeError:
        return []
    if not rows:
        return []
    media = MediaIndex(env["account_dir"], session["username"])
    owner = self_username(env["account_dir"])
    decoded = [(row, decode_message(row, session["username"], env["contacts"], media)) for row in rows]
    best = min(range(len(decoded)), key=lambda index: abs(int(decoded[index][0].get("create_time") or 0) - int(center_time)))
    window = decoded[max(0, best - context): best] + decoded[best + 1: best + 1 + context]
    return [
        {
            "time": message.get("time"),
            "speaker": speaker_label(message, session["username"], owner),
            "text": message.get("text") or "",
        }
        for _, message in window
    ]


def session_by_username(sessions: list[dict], username: str) -> dict:
    for session in sessions:
        if session["username"] == username:
            return session
    return {"display": username, "username": username, "message_db": ""}


def command_search(args: argparse.Namespace) -> None:
    """Find a conversation by what was said, not by when it happened."""
    keyword = normalize_text(args.keyword)
    if not keyword:
        raise SystemExit("Keyword is empty")
    env = load_environment(args)
    session_rows = build_session_rows(
        env["sessions"],
        env["contacts"],
        env["table_map"],
        include_empty=False,
    )
    sessions = [find_session(args.user, session_rows)] if args.user else session_rows
    since = int(time.time()) - int(args.days) * 86400 if args.days else 0
    if getattr(args, "since", 0):
        since = max(since, int(args.since))
    until = int(getattr(args, "until", 0) or 0)
    if since and until and until < since:
        since, until = until, since
    if args.scan:
        scan = int(args.scan)
    elif args.deep:
        scan = 2000
    elif args.user:
        scan = 150
    else:
        scan = 0
    index_hits = search_index(
        env,
        keyword,
        since,
        max(int(args.limit) * 3, 50),
        {session["username"] for session in sessions} if args.user else None,
    )
    hits: list[dict] = []
    scanned_sessions = 0
    scanned_messages = 0
    for session in sessions:
        if not session["message_db"]:
            continue
        scanned_sessions += 1
        found, count = ([], 0)
        if scan:
            found, count = search_session_hits(
                env, session, keyword, since, scan, max(0, int(args.context))
            )
        scanned_messages += count
        seen = {(hit["create_time"], hit["local_id"]) for hit in found}
        for hit in index_hits.get(session["username"], []):
            if (hit["create_time"], hit["local_id"]) not in seen:
                found.append(hit)
        found.sort(key=lambda hit: hit["create_time"], reverse=True)
        hits.extend(found[: int(args.limit)])
    hits.sort(key=lambda hit: hit["create_time"], reverse=True)
    if until:
        hits = [hit for hit in hits if int(hit["create_time"]) <= until]
    hits = hits[: int(args.limit)]
    expanded_terms: list[str] = []
    if len(hits) <= 2:
        # A topic is rarely stated in the caller's own words: 「情感博主」 shows up
        # once, while the conversation said 「情感类的更好」. Probe the pieces so a
        # memory of the topic still reaches the whole exchange.
        scope_users = {session["username"] for session in sessions} if args.user else None
        seen = {(hit["create_time"], hit["local_id"]) for hit in hits}
        extra: list[dict] = []
        for variant in keyword_variants(keyword, 4):
            probe = search_index(env, variant, since, max(int(args.limit), 10), scope_users)
            fresh = [item for group in probe.values() for item in group
                     if (item["create_time"], item["local_id"]) not in seen]
            if not fresh:
                continue
            for item in fresh:
                item["matched"] = variant
                seen.add((item["create_time"], item["local_id"]))
            extra.extend(fresh)
            expanded_terms.append(variant)
            if len(hits) + len(extra) >= int(args.limit):
                break
        if extra:
            hits.extend(extra)
            hits.sort(key=lambda item: item["create_time"], reverse=True)
            hits = hits[: int(args.limit)]
    display_by_username = {row["username"]: row["display"] for row in session_rows}
    for hit in hits:
        hit["session"] = display_by_username.get(hit["username"], hit["username"] or "")
        if not hit["context"] and hit["source"] == "full-text index":
            hit["context"] = context_around(env, session_by_username(sessions, hit["username"]),
                                            hit["create_time"], max(0, int(args.context)))

    payload = {
        "keyword": keyword,
        "expanded_terms": expanded_terms or None,
        "since": format_time(since) if since else None,
        "searched_sessions": scanned_sessions,
        "scanned_messages": scanned_messages,
        "hits": hits,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    scope = f"；时间范围自 {format_time(since)}" if since else "；时间范围为全文索引覆盖的全部历史"
    note = f"（另用「{ '」「'.join(expanded_terms) }」补充检索）" if expanded_terms else ""
    print(f"关键词「{keyword}」命中 {len(hits)} 条{note}；扫描 {scanned_sessions} 个会话 / {scanned_messages} 条消息{scope}")
    if not hits:
        print("没有命中。可以换更短的词、用 --deep 解码全部消息，或用 --days 放宽时间范围。")
        return
    for number, hit in enumerate(hits, 1):
        label = ""
        if hit["source"] == "full-text index":
            label = "（全文索引）" if hit["context"] else "（仅全文索引，无上下文）"
        print(f"\n{number}. {hit['session']} · {hit['time']} · {hit['speaker']}{label}")
        print("   " + trim_paths(hit["text"]).replace("\n", "\n   "))
        for neighbour in hit["context"]:
            print(f"   - {neighbour['time']} {neighbour['speaker']}: "
                  + trim_paths(neighbour["text"]).replace("\n", " ")[:120])


QUOTE_LINE_RE = re.compile(r"^>\s*(.+)$")


def day_label(stamp: str) -> str:
    """`2026-12-07 21:44:40` -> `12 月 7 日`."""
    try:
        _, month, day = stamp[:10].split("-")
        return f"{int(month)} 月 {int(day)} 日"
    except (ValueError, IndexError):
        return "时间未知"


def split_quote(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Pull the `> 某人: 原话` tail out of a quoted reply."""
    body: list[str] = []
    raw: list[str] = []
    for line in (text or "").splitlines():
        match = QUOTE_LINE_RE.match(line.strip())
        if match:
            raw.append(match.group(1).strip())
        else:
            body.append(line)
    quotes: list[tuple[str, str]] = []
    for piece in raw:
        head, _, said = piece.partition(":")
        if not said and "：" in piece:
            head, _, said = piece.partition("：")
        quotes.append((head.strip(), said.strip()) if said else ("", piece))
    return "\n".join(body).strip(), quotes


TRAILING_PUNCT_RE = re.compile(r"[，,、；;]+[。.]?$")


def tidy_transcript(text: str) -> str:
    """SenseVoice 收尾常多一个「，。」，只收标点，不改词。"""
    cleaned = TRAILING_PUNCT_RE.sub("。", (text or "").strip())
    return re.sub(r"[。.]{2,}$", "。", cleaned)


def render_body(message: dict, body: str) -> str:
    """What the reader sees in the code block: no ids, no type codes, no machine paths."""
    if message.get("kind") == "voice":
        detail = message.get("detail", {})
        seconds = round(to_int(detail.get("duration_ms")) / 1000)
        head = f"[语音 {seconds} 秒]" if seconds else "[语音]"
        transcript = tidy_transcript(detail.get("transcript") or "")
        return f"{head} {transcript}" if transcript else head
    if message.get("kind") == "pat":
        # 名称列已经是「你」，正文再带「我」就重复了
        cleaned = re.sub(r"^我(?=拍了拍)", "", body or "").strip()
        return cleaned or "[拍一拍]"
    # 附件路径可能带空格（`D:\We Chat-Data\...`），所以从盘符一路吃到行尾
    cleaned = re.sub(r"(?m)\s*[A-Za-z]:\\.*$", "", body or "").strip()
    return cleaned or "[空消息]"


def format_messages_text(session: dict, messages: list[dict], owner: str = "") -> str:
    """Human layout: date headings, one line per message, day-local numbering.

    `#N` in the 语音原声 / 图片 sections points back at line N of that same day, so a long
    history stays easy to scan without leaking local_id, local_type or attachment paths.
    """
    numbers = message_numbers(messages)
    username = session.get("username") or ""
    # 引用串里带的是显示名：引用自己的话时也写成「你」，和行首保持一致
    self_names = {
        (message.get("sender") or "").strip()
        for message in messages
        if owner and (message.get("sender_username") or "") == owner
    }
    # 引用一条语音时正文只有 `[语音]`，用 svr_id 回查被引用的那条，补回时长
    # 库里的 svr_id 是整数、引用 XML 里是字符串，统一按字符串比
    voice_seconds = {
        str(message.get("server_id")): round(to_int((message.get("detail") or {}).get("duration_ms")) / 1000)
        for message in messages
        if message.get("kind") == "voice" and message.get("server_id")
    }
    lines: list[str] = []
    current_day = ""
    for message in messages:
        stamp = message.get("time") or ""
        label = day_label(stamp) if stamp else (message.get("time_label") or "时间未知")
        if label != current_day:
            if lines:
                lines.append("")
            lines.append(label)
            current_day = label
        clock = stamp[11:19] if len(stamp) >= 19 else (message.get("time_label") or "时间未知")
        name = speaker_label(message, username, owner)
        # 拍一拍/系统提示本身没有发言人，正文里已经写了谁对谁，名称列留空比写「对方」干净
        if not (message.get("sender") or "") and message.get("kind") in {"pat", "system", "call"}:
            name = ""
        body, quotes = split_quote(message.get("text") or "")
        body = render_body(message, body).replace("\n", "\n   ")
        head = f"{numbers.get(id(message), 0)}. {clock}"
        lines.append(f"{head}  {name}  {body}" if name else f"{head}  {body}")
        for who, said in quotes:
            if who and who in self_names:
                who = "你"
            if said == "[语音]":
                quoted_id = str(((message.get("detail") or {}).get("quote") or {}).get("server_id") or "")
                seconds = voice_seconds.get(quoted_id)
                if seconds:
                    said = f"[语音 {seconds} 秒]"
            lines.append(f"   └ 引用 {who}：{said}")
    return "\n".join(lines) + "\n"


def export_window(display: str, messages: list[dict], out_dir: Path) -> None:
    """Save messages already verified on screen, in the supplied order."""
    session = {"display": display, "source": "wechat_window"}
    rows = [dict(msg, time=None, local_id=None, server_id=None) for msg in messages]
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_dir.parent) as temporary:
        folder = Path(temporary) / "export"
        folder.mkdir()
        (folder / "messages.txt").write_text(format_messages_text(session, rows), encoding="utf-8")
        (folder / "messages.json").write_text(
            json.dumps({"session": session, "messages": rows}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        folder.rename(out_dir)


def command_export(args: argparse.Namespace) -> None:
    if not args.output:
        safe_name = re.sub(r"[^\w.@-]+", "_", args.user, flags=re.UNICODE).strip("_") or "wechat"
        suffix = "json" if args.json else "txt"
        args.output = DEFAULT_EXPORT_DIR / f"{safe_name}_messages.{suffix}"
    args.oldest_first = True
    command_messages(args)


def command_image_key(args: argparse.Namespace) -> None:
    """Derive the image key from local WeChat config, verify it across months, and save it."""
    config_path = args.config.expanduser()
    config = load_or_init_config(args)
    account_dir = Path(config["account_dir"]).expanduser()
    stored = config.get("image_key")
    decryptor = ImageDecryptor(account_dir, None if args.force else stored)
    samples = decryptor.sample_files()
    if not samples:
        raise SystemExit("No encrypted WeChat images found under msg/attach; open a chat image in WeChat first.")
    try:
        report = decryptor.verify(samples)
    except RuntimeError as exc:
        print(json.dumps({"status": "failed", "error": str(exc), "samples": len(samples)}, ensure_ascii=False, indent=2))
        raise SystemExit(1)
    # A few images carry data past their end marker; require a clear majority.
    if report["trailer_checked"] and report["trailer_ok"] < report["trailer_checked"] * 0.9:
        print(json.dumps({"status": "failed", "error": "XOR key check failed", **report}, ensure_ascii=False, indent=2))
        raise SystemExit(1)

    saved = False
    if not stored or args.force:
        config["image_key"] = {
            "aes_key": decryptor.aes_key.hex(),
            "xor_key": decryptor.xor_key,
            "verified_at": datetime.now(timezone.utc).isoformat(),
        }
        update_config(config_path, config)
        saved = True
    print(json.dumps({
        "status": "saved" if saved else "already_saved",
        "config": display_path(config_path, args.show_paths),
        "samples_decrypted": report["decrypted"],
        "months_covered": f"{report['months'][0]} .. {report['months'][-1]} ({len(report['months'])})",
        "xor_trailer_check": f"{report['trailer_ok']}/{report['trailer_checked']}",
        "scope": "key values are stored in the DPAPI config and not printed",
    }, ensure_ascii=False, indent=2))


def command_decrypt_image(args: argparse.Namespace) -> None:
    config = load_or_init_config(args)
    decryptor = ImageDecryptor(Path(config["account_dir"]).expanduser(), config.get("image_key"))
    out_dir = args.out_dir.expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for path in args.paths:
        source = path.expanduser()
        attachment = {"path": str(source)}
        export_image(attachment, decryptor, out_dir, source.name.split(".")[0])
        results.append(attachment)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return
    for item in results:
        print(f"{item['path']} -> {item.get('decrypted_path') or 'FAILED: ' + item['decrypt_error']}")


def message_shards(account_dir: Path, keys: dict[str, str]) -> tuple[list[Database], list[Path]]:
    """WeChat adds message_N.db over time; each shard has its own key.
    Returns (readable shards, shards present on disk without a saved key)."""
    readable: list[Database] = []
    locked: list[Path] = []
    shards = sorted(
        (path for path in (account_dir / "message").glob("message_*.db") if MESSAGE_SHARD_RE.match(path.name)),
        key=lambda path: int(MESSAGE_SHARD_RE.match(path.name).group(1)),
    )
    for path in shards:
        if path.name in keys:
            readable.append(Database(logical_name=path.name, path=path, key=keys[path.name]))
        else:
            locked.append(path)
    if not any(db.logical_name == "message_0.db" for db in readable):
        raise SystemExit("未找到可读取的 message_0.db。")


    return readable, locked


def media_shards(account_dir: Path, keys: dict[str, str]) -> tuple[list[Database], list[str]]:
    """Voice blobs live in media_N.db; WeChat opens a new shard over time, each with its own key."""
    shards = sorted(
        (path for path in (account_dir / "message").glob("media_*.db") if MEDIA_SHARD_RE.match(path.name)),
        key=lambda path: int(MEDIA_SHARD_RE.match(path.name).group(1)),
    )
    readable = [Database(logical_name=p.name, path=p, key=keys[p.name]) for p in shards if p.name in keys]
    return readable, [p.name for p in shards if p.name not in keys]


def shard_created_at(path: Path) -> int:
    stat = path.stat()
    return int(getattr(stat, "st_birthtime", stat.st_mtime))


def fts_fallback_sessions(fts_db: Database, since: int) -> dict[str, int]:
    """username -> FTS session_id for sessions with indexed messages since `since`."""
    ids: set[int] = set()
    for index in range(4):
        try:
            rows = run_sql(
                fts_db,
                f"SELECT DISTINCT session_id FROM message_fts_v4_{index} WHERE create_time >= {int(since)}",
            )
        except RuntimeError:
            continue
        ids.update(to_int(row.get("session_id")) for row in rows)
    if not ids:
        return {}
    rows = run_sql(fts_db, f"SELECT rowid, username FROM name2id WHERE rowid IN ({','.join(map(str, sorted(ids)))})")
    return {normalize_text(row.get("username")): to_int(row.get("rowid")) for row in rows if row.get("username")}


def fts_message_rows(fts_db: Database, session_id: int, since: int, limit: int) -> list[dict]:
    """Rebuild message rows from the full-text index for shards we cannot decrypt.
    Text and quote replies keep their text; links and files keep only the indexed title."""
    names = {
        to_int(row.get("rowid")): normalize_text(row.get("username"))
        for row in run_sql(fts_db, "SELECT rowid, username FROM name2id")
    }
    rows: list[dict] = []
    for index in range(4):
        try:
            fts_rows = run_sql(
                fts_db,
                f"""
                SELECT acontent, message_local_id, sort_seq, local_type, sender_id, create_time
                FROM message_fts_v4_{index}
                WHERE session_id = {int(session_id)} AND create_time >= {int(since)}
                ORDER BY create_time DESC
                LIMIT {int(limit)}
                """,
            )
        except RuntimeError:
            continue
        for row in fts_rows:
            text = normalize_text(row.get("acontent"), keep_newlines=True)
            rows.append(
                {
                    "local_id": to_int(row.get("message_local_id")),
                    "server_id": None,
                    "local_type": to_int(row.get("local_type")),
                    "sort_seq": to_int(row.get("sort_seq")),
                    "create_time": to_int(row.get("create_time")),
                    "message_content_hex": text.encode("utf-8").hex(),
                    "_fts_only": True,
                    "_fts_text": text,
                    "_message_db": FTS_DB_NAME,
                    "_sender_username": names.get(to_int(row.get("sender_id")), ""),
                }
            )
    return rows


def load_environment(args: argparse.Namespace) -> dict:
    config = load_or_init_config(args)
    keys = config["keys"]
    account_dir = Path(config["account_dir"]).expanduser()
    session_db = load_db(account_dir, keys, "session.db")
    contact_db = load_db(account_dir, keys, "contact.db")
    message_dbs, locked_shards = message_shards(account_dir, keys)
    fts_db = load_optional_db(account_dir, keys, "message_fts.db")
    media_dbs, locked_media = media_shards(account_dir, keys)
    table_map = list_msg_tables(message_dbs)
    fts_since = min((shard_created_at(path) for path in locked_shards), default=0)
    fts_sessions: dict[str, int] = {}
    if locked_shards and fts_db is None:
        print("Warning: missing message shards: " + ", ".join(p.name for p in locked_shards)
              + "; no readable text index configured. Results are incomplete.", file=sys.stderr)
    if locked_shards and fts_db is not None:
        print(
            "Warning: no key for " + ", ".join(path.name for path in locked_shards)
            + "; messages since that shard was created are read from the full-text index (text only)",
            file=sys.stderr,
        )
        fts_sessions = fts_fallback_sessions(fts_db, fts_since)
        for username in fts_sessions:
            table_map.setdefault(msg_table_name(username), []).append(FTS_DB_NAME)
    return {
        "account_dir": account_dir,
        "image_key": config.get("image_key"),
        "contacts": load_contacts(contact_db),
        "sessions": load_sessions(session_db),
        "table_map": table_map,
        "message_dbs_by_name": {db.logical_name: db for db in message_dbs},
        "locked_shards": locked_shards,
        "fts_since": fts_since,
        "fts_sessions": fts_sessions,
        "fts_db": fts_db,
        "media_dbs": media_dbs,
        "locked_media": locked_media,
    }


def parse_day(value: str) -> int:
    """Turn 2026-11-23 or 2026-11-23 12:46 into a local timestamp."""
    text = str(value).strip().replace("/", "-")
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(time.mktime(time.strptime(text, pattern)))
        except ValueError:
            continue
    raise argparse.ArgumentTypeError(f"unrecognized date: {value} (use 2026-11-23 or 2026-11-23 12:46)")


def positive_limit(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("limit must be greater than zero")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read local Windows WeChat 4.x databases with an existing account credential.")
    parser.add_argument("--config", type=Path, default=default_config_file())
    parser.add_argument("--keys-file", type=Path, default=DEFAULT_KEYS_FILE)
    parser.add_argument("--account-dir", type=Path, default=None)
    parser.add_argument("--show-paths", action="store_true", help="Show full local account paths in diagnostics")
    parser.add_argument("--json", action="store_true", help="Output JSON")

    subparsers = parser.add_subparsers(dest="command", required=True)

    init = subparsers.add_parser("init", help="Import and verify account credentials into Windows user-protected storage")
    init.add_argument("--force", action="store_true", help="Replace existing config")
    init.add_argument("--merge", action="store_true", help="Import additional credentials into the existing config")
    init.set_defaults(func=command_init)

    doctor = subparsers.add_parser("doctor", help="Check dependencies, account paths, and secret config")
    doctor.set_defaults(func=command_doctor)

    verify = subparsers.add_parser("verify", help="Verify decryption without reading chat content")
    verify.set_defaults(func=command_verify)

    sessions = subparsers.add_parser("sessions", help="List recent sessions")
    sessions.add_argument("--limit", type=positive_limit, default=20)
    sessions.add_argument("--include-empty", action="store_true", help="Include sessions without message table")
    sessions.set_defaults(func=command_sessions)

    messages = subparsers.add_parser("messages", help="Show recent messages from one session")
    messages.add_argument("--user", required=True, help="Username or unique display-name fragment")
    messages.add_argument("--limit", type=positive_limit, default=None,
                          help="How many messages; defaults to 20, or 5000 when --since/--until is given")
    messages.add_argument("--since", type=parse_day, default=0, help="Start of the window: 2026-11-23 [12:46]")
    messages.add_argument("--until", type=parse_day, default=0, help="End of the window: 2026-11-23 [23:59]")
    messages.add_argument("--oldest-first", action="store_true")
    messages.add_argument("--output", type=Path, help="Write output to a file")
    messages.set_defaults(func=command_messages)

    read = subparsers.add_parser("read", help="Alias for messages")
    read.add_argument("--user", required=True, help="Username or unique display-name fragment")
    read.add_argument("--limit", type=positive_limit, default=None,
                      help="How many messages; defaults to 50, or 5000 when --since/--until is given")
    read.add_argument("--since", type=parse_day, default=0, help="Start of the window: 2026-11-23 [12:46]")
    read.add_argument("--until", type=parse_day, default=0, help="End of the window: 2026-11-23 [23:59]")
    read.add_argument("--oldest-first", action="store_true")
    read.add_argument("--output", type=Path, help="Write output to a file")
    read.set_defaults(func=command_messages)

    search = subparsers.add_parser("search", help="Search message text by keyword, across older history")
    search.add_argument("--keyword", required=True, help="Text to look for (case-insensitive)")
    search.add_argument("--user", help="Limit to one session: username or display-name fragment")
    search.add_argument("--days", type=int, default=0, help="Only the last N days (default: all history)")
    search.add_argument("--since", type=parse_day, default=0, help="Start of the window: 2026-11-23 [12:46]")
    search.add_argument("--until", type=parse_day, default=0, help="End of the window: 2026-11-23 [23:59]")
    search.add_argument("--limit", type=positive_limit, default=50, help="Maximum hits to return")
    search.add_argument("--deep", action="store_true",
                        help="Decode every message of each session instead of the indexed history plus a recent tail")
    search.add_argument("--scan", type=positive_limit, default=0,
                        help="Messages per session to decode on top of the index (default: 150 with --user, else 0)")
    search.add_argument("--context", type=int, default=2, help="Messages before and after each hit")
    search.set_defaults(func=command_search)
    export = subparsers.add_parser("export", help="Export one session to a text or JSON file")
    export.add_argument("--user", required=True, help="Username or unique display-name fragment")
    export.add_argument("--limit", type=positive_limit, default=10000)
    export.add_argument("--since", type=parse_day, default=0, help="Start of the window: 2026-11-23 [12:46]")
    export.add_argument("--until", type=parse_day, default=0, help="End of the window: 2026-11-23 [23:59]")
    export.add_argument("--output", type=Path, help="Destination file")
    export.set_defaults(func=command_export)

    for subparser in (messages, read, export):
        subparser.add_argument(
            "--decrypt-images",
            nargs="?",
            const="",
            default="",
            metavar="DIR",
            help="Write viewable copies of images (default: <output>_images next to the output)",
        )
        subparser.add_argument(
            "--no-images",
            action="store_true",
            help="Skip image copies (text keeps a bare [图片])",
        )
        subparser.add_argument(
            "--image-limit",
            type=positive_limit,
            default=20,
            help="Decrypt at most N images per run (default: 20, 0 = no cap)",
        )
        subparser.add_argument(
            "--transcribe-voice",
            action="store_true",
            help="Transcribe voice messages via local SenseVoice ASR (cached)",
        )
        subparser.add_argument("--asr-url", default=DEFAULT_ASR_URL, help="SenseVoice /speech-to-text endpoint")
        subparser.add_argument(
            "--asr-mode",
            choices=("auto", "local", "http"),
            default="auto",
            help="auto: in-process sherpa-onnx when the model exists, else the HTTP endpoint; "
            "local: force in-process (works inside sandboxes that block 127.0.0.1); http: force the endpoint",
        )
        subparser.add_argument(
            "--asr-model",
            default=None,
            metavar="DIR",
            help=f"In-process SenseVoice model directory (default: {DEFAULT_ASR_MODEL})",
        )
        subparser.add_argument(
            "--save-voice",
            nargs="?",
            const="",
            default=None,
            metavar="DIR",
            help="Save voice messages as playable WAV files (default: <output>_voice next to the output; "
            "on by default whenever --transcribe-voice is used)",
        )
        subparser.add_argument(
            "--no-save-voice",
            dest="save_voice",
            action="store_const",
            const=False,
            help="Do not write WAV files even when transcribing",
        )
        subparser.add_argument(
            "--fetch-articles",
            nargs="?",
            const="",
            default=None,
            metavar="DIR",
            help="Download public 公众号 article bodies as Markdown (sends article URLs to mp.weixin.qq.com)",
        )

    image_key = subparsers.add_parser("image-key", help="Derive, verify, and save the image decryption key")
    image_key.add_argument("--force", action="store_true", help="Re-derive and replace a saved image key")
    image_key.set_defaults(func=command_image_key)

    decrypt = subparsers.add_parser("decrypt-image", help="Decrypt WeChat image .dat files")
    decrypt.add_argument("paths", type=Path, nargs="+")
    decrypt.add_argument("--out-dir", type=Path, default=DEFAULT_EXPORT_DIR / "decrypted_images")
    decrypt.set_defaults(func=command_decrypt_image)

    return parser


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except BrokenPipeError:
        return 0
    except (OSError, ValueError, RuntimeError, pywintypes.error) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
