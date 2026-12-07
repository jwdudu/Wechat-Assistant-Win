# -*- coding: utf-8 -*-
"""W02：从运行中的 Windows 微信（4.x）只读提取各数据库密钥，产出项目可导入的凭据文件。

原理：微信把每个库的密钥以 "x'<64位hex密钥><32位hex盐值>'" 字面量保存在
WCDB 的 Cipher 配置对象里，但该字符串经过 25/36 字节固定掩码异或混淆。
本脚本在已登录进程的内存中定位该配置对象，还原字面量，再用 SQLCipher 4 的
page1 HMAC-SHA512 校验逐一确认归属，最后写成 "数据库文件名=密钥" 的文本。

只读保证：OpenProcess 仅申请 PROCESS_VM_READ，不写入目标内存、不注入、不改
注册表、不修改任何数据库文件（page1 以共享读方式打开）。

用法（需微信处于登录状态，普通权限即可）：
    python extract_wechat_keys.py                       # 自动发现账号目录并取钥
    python extract_wechat_keys.py --account-dir "D:\\...\\db_storage"
    python extract_wechat_keys.py --out "D:\\keys.txt"

输出文件可直接喂给项目：
    .\\wechat.cmd --account-dir "<账号目录>\\db_storage" --keys-file "<输出的 keys.txt>" init
    .\\wechat.cmd verify

限制：只能取到当前已登录账号的密钥；未登录账号的库不在内存中。图片解密密钥
（image_aes_key / image_xor_key）不在该配置对象内，本脚本不提供。
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import hmac as hmac_mod
import json
import re
import struct
import subprocess
import sys
from ctypes import wintypes as w
from pathlib import Path

PAGE_SZ = 4096
RESERVE_SZ = 80
CONFIG_CIPHER_NAME = b"com.Tencent.WCDB.Config.Cipher"
CONFIG_XOR_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)
HEX_LITERAL_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")
REQUIRED = ("session.db", "contact.db", "message_0.db")

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
MEM_COMMIT = 0x1000
PAGE_GUARD = 0x100
PAGE_NOACCESS = 0x01


class MBI(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", w.DWORD),
        ("__alignment1", w.DWORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", w.DWORD),
        ("Protect", w.DWORD),
        ("Type", w.DWORD),
        ("__alignment2", w.DWORD),
    ]


k32.OpenProcess.restype = w.HANDLE
k32.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
k32.VirtualQueryEx.argtypes = [w.HANDLE, ctypes.c_void_p, ctypes.POINTER(MBI), ctypes.c_size_t]
k32.VirtualQueryEx.restype = ctypes.c_size_t
k32.ReadProcessMemory.argtypes = [w.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]


def weixin_pids() -> list[int]:
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Weixin.exe", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, timeout=30).stdout
    except OSError:
        return []
    pids = []
    for line in out.splitlines():
        parts = line.strip().strip('"').split('","')
        if len(parts) >= 2 and parts[1].isdigit():
            pids.append(int(parts[1]))
    return pids


def verify_key(enc_key: bytes, page1: bytes) -> bool:
    """SQLCipher 4：用 page1 的 HMAC 判断密钥是否属于该库。"""
    if len(page1) < PAGE_SZ:
        return False
    salt = page1[:16]
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=32)
    hmac_data = page1[16: PAGE_SZ - RESERVE_SZ + 16]
    stored = page1[PAGE_SZ - 64: PAGE_SZ]
    hm = hmac_mod.new(mac_key, hmac_data, hashlib.sha512)
    hm.update(struct.pack("<I", 1))
    return hmac_mod.compare_digest(hm.digest(), stored)


def discover_account_dirs(explicit: Path | None) -> list[Path]:
    if explicit:
        return [explicit]
    root = Path(__import__("os").environ.get("WECHAT_FILES_ROOT",
                                             Path.home() / "Documents" / "xwechat_files"))
    dirs: list[Path] = []
    for candidate in (root,
                      Path(r"D:\We Chat-Data\xwechat_files"),
                      Path(r"D:\WeChat Files")):
        if candidate.is_dir():
            dirs.extend(sorted(p / "db_storage" for p in candidate.glob("wxid_*")
                               if (p / "db_storage").is_dir()))
    seen, uniq = set(), []
    for d in dirs:
        r = d.resolve()
        if r not in seen:
            seen.add(r)
            uniq.append(d)
    return uniq


def collect_dbs(account_dir: Path) -> list[tuple[Path, bytes]]:
    out = []
    for path in sorted(account_dir.rglob("*.db")):
        try:
            if path.stat().st_size < PAGE_SZ:
                continue
            with open(path, "rb") as f:          # 共享读，不影响微信
                page1 = f.read(PAGE_SZ)
        except OSError:
            continue
        if len(page1) == PAGE_SZ:
            out.append((path, page1))
    return out


class Proc:
    def __init__(self, pid: int):
        self.pid = pid
        self.h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)

    def read(self, addr: int, size: int) -> bytes | None:
        if not self.h:
            return None
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t(0)
        if k32.ReadProcessMemory(self.h, ctypes.c_void_p(addr), buf, size,
                                 ctypes.byref(got)) and got.value:
            return buf.raw[: got.value]
        return None

    def find(self, needle: bytes, limit: int = 5000) -> list[int]:
        hits: list[int] = []
        mbi = MBI()
        addr = 0
        while addr < 0x7FFFFFFF0000:
            if not k32.VirtualQueryEx(self.h, ctypes.c_void_p(addr), ctypes.byref(mbi),
                                      ctypes.sizeof(mbi)):
                break
            base = mbi.BaseAddress or 0
            addr = base + mbi.RegionSize
            if mbi.State != MEM_COMMIT or mbi.Protect & PAGE_GUARD:
                continue
            if (mbi.Protect & 0xFF) in (0, PAGE_NOACCESS):
                continue
            if not (0 < mbi.RegionSize < 0x10000000):
                continue
            data = self.read(base, mbi.RegionSize)
            if not data:
                continue
            i = data.find(needle)
            while i != -1:
                hits.append(base + i)
                if len(hits) >= limit:
                    return hits
                i = data.find(needle, i + 1)
        return hits

    def close(self) -> None:
        if self.h:
            k32.CloseHandle(self.h)


def decode_config_blob(proc: Proc) -> list[bytes]:
    """定位 Cipher 配置对象，返回解码后的明文字节串。"""
    blobs: list[bytes] = []
    for name_addr in proc.find(CONFIG_CIPHER_NAME):
        pair = struct.pack("<Q", name_addr) + struct.pack("<Q", len(CONFIG_CIPHER_NAME))
        for qaddr in proc.find(pair):
            node = proc.read(qaddr - 0x10, 0x50)
            if not node or len(node) < 0x40:
                continue
            if struct.unpack_from("<Q", node, 0x10)[0] != name_addr:
                continue
            config_ptr = struct.unpack_from("<Q", node, 0x28)[0]
            if not (0x10000 <= config_ptr < 0x800000000000):
                continue
            obj = proc.read(config_ptr + 0x88, 0x28)
            if not obj or len(obj) < 0x18:
                continue
            data_ptr = struct.unpack_from("<Q", obj, 0x8)[0]
            data_len = struct.unpack_from("<Q", obj, 0x10)[0]
            if not (0 < data_len <= PAGE_SZ) or not (0x10000 <= data_ptr < 0x800000000000):
                continue
            raw = proc.read(data_ptr, int(data_len))
            if not raw or len(raw) != data_len:
                continue
            blobs.append(bytes(v ^ CONFIG_XOR_MASK[i % len(CONFIG_XOR_MASK)]
                               for i, v in enumerate(raw)))
    return blobs


def extract(account_dir: Path) -> dict[str, str]:
    dbs = collect_dbs(account_dir)
    if not dbs:
        raise SystemExit(f"账号目录下没有可读的 .db：{account_dir}")
    found: dict[str, str] = {}
    tested: set[bytes] = set()
    for pid in weixin_pids():
        proc = Proc(pid)
        try:
            if not proc.h:
                continue
            for blob in decode_config_blob(proc):
                for m in HEX_LITERAL_RE.finditer(blob):
                    run = m.group(1).decode().lower()
                    starts = [0]
                    if len(run) > 96:
                        starts += list(range(0, len(run) - 63, 32)) + [len(run) - 64]
                    for s in dict.fromkeys(starts):
                        if s + 64 > len(run):
                            continue
                        cand = bytes.fromhex(run[s:s + 64])
                        if cand in tested:
                            continue
                        tested.add(cand)
                        if len(set(cand)) < 15:
                            continue
                        for path, page1 in dbs:
                            if path.name in found:
                                continue
                            if verify_key(cand, page1):
                                found[path.name] = cand.hex()
                                print(f"  ok  {path.name}", file=sys.stderr)
        finally:
            proc.close()
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description="只读提取 Windows 微信 4.x 数据库密钥")
    ap.add_argument("--account-dir", type=Path, default=None, help="账号的 db_storage 目录")
    ap.add_argument("--out", type=Path, default=None, help="输出的凭据文件（每行 库名=密钥）")
    args = ap.parse_args()

    if not weixin_pids():
        print("未发现 Weixin.exe 进程，请先登录微信后重试。", file=sys.stderr)
        return 2

    dirs = discover_account_dirs(args.account_dir)
    if not dirs:
        print("没找到账号目录，请用 --account-dir 指定。", file=sys.stderr)
        return 2

    for account_dir in dirs:
        print(f"账号目录: {account_dir}", file=sys.stderr)
        try:
            found = extract(account_dir)
        except SystemExit as exc:
            print(f"  跳过：{exc}", file=sys.stderr)
            continue
        if not found:
            print("  未取到密钥（该账号可能未登录，或版本结构不匹配）。", file=sys.stderr)
            continue
        missing = [n for n in REQUIRED if n not in found]
        order = [n for n in REQUIRED if n in found] + \
                [n for n in found if n not in REQUIRED]
        out = args.out or (account_dir.parent / f"keys_{account_dir.parent.name}.txt")
        out.write_text("\n".join(f"{n}={found[n]}" for n in order) + "\n", encoding="utf-8")
        print(json.dumps({"account_dir": str(account_dir), "keys_file": str(out),
                          "matched": len(found), "missing_required": missing},
                         ensure_ascii=False, indent=2))
        if missing:
            print(f"  注意：缺少必需库密钥 {missing}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())