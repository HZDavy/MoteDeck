"""Read selected Chromecast HID notifications when BTHPORT omits report bytes.

The callback is private Windows code. A matching module hash or matching public
PDB is required before attaching. An adapter address match is required before
any report is delivered; this module never modifies the Windows report.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import struct
import subprocess
import threading
import uuid

from . import remote_layout, remote_selection


MODULE = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "drivers" / "umdf" / "microsoft.bluetooth.profiles.hidovergatt.dll"
_TESTED_SHA256 = "8a18571ddfa447bd590354ccdf7800b815a098806359ab195d395158f9d07cc5"
_TESTED_RVA = 0x12FCC
# 已验证构建：DLL 的 SHA256 -> 按键回调 RVA。新增适配时在这里加一行即可，
# 没有登记的构建继续走微软公开 PDB。地址必须来自该构建本身的符号或实测，
# 不能靠猜，否则可能 hook 到别的函数。
# Windows 11 26H2 的 hidovergatt.dll（文件版本 10.0.26100.1），RVA 来自该构建的公开 PDB。
_KNOWN_BUILD_RVAS = {
    _TESTED_SHA256: _TESTED_RVA,
    "63633289822aa0157adb32e0ec062bf0f3cb31db25bdfc92eb8e39cea0a5475a": 0x18DAC,
}
# 微软确认该构建没有发布符号时记住结果，避免同一进程里反复下载同一个 404。
_PDB_FAILURES = {}
SYMBOL_REASONS = frozenset({"hid_symbol_unavailable", "hid_symbol_no_public_pdb"})
_HID_SERVICE = "{00001812-0000-1000-8000-00805f9b34fb}"
# A: eight-byte reports; B: two-byte Consumer usages from the same model family.
# G9N9N 一类第三方固件会以 18D1:9451 出现，HID 服务名仍沿用同一格式。
_GOOGLE_HARDWARE = re.compile(r"dev_vid&[0-9a-f]{2}18d1_pid&945[01]_rev&[0-9a-f]{4}", re.I)
_ADDRESS_SUFFIX = re.compile(r"_([0-9a-f]{12})$", re.I)
_SYMBOL = "Microsoft::Bluetooth::Profiles::HidOverGatt::HogpGattAdapter::OnReportValueChanged"


class TapError(RuntimeError):
    pass


def selected_host_and_address(entity: str) -> tuple[int, str]:
    """Resolve exactly one selected Google HID service from Windows PnP."""
    import winreg

    if not remote_selection.valid_key(entity):
        raise TapError("hid_source_unconfirmed")
    found = set()
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\BTHLEDevice") as root:
            count = winreg.QueryInfoKey(root)[0]
            for index in range(count):
                name = winreg.EnumKey(root, index)
                folded = name.casefold()
                if not folded.startswith(_HID_SERVICE) or _GOOGLE_HARDWARE.search(folded) is None:
                    continue
                address = _ADDRESS_SUFFIX.search(name)
                if address is None:
                    continue
                with winreg.OpenKey(root, name) as service:
                    for member in range(winreg.QueryInfoKey(service)[0]):
                        instance = winreg.EnumKey(service, member)
                        with winreg.OpenKey(service, instance) as key:
                            try:
                                container, _ = winreg.QueryValueEx(key, "ContainerID")
                            except OSError:
                                continue
                            if remote_selection.container_key(container) != entity:
                                continue
                            with winreg.OpenKey(key, r"Device Parameters\WUDFDiagnosticInfo") as info:
                                pid, _ = winreg.QueryValueEx(info, "HostPid")
                            if type(pid) is int and pid > 0:
                                found.add((pid, address.group(1).lower()))
    except (OSError, ValueError) as exc:
        raise TapError("hid_source_unconfirmed") from exc
    if len(found) != 1:
        raise TapError("hid_source_unconfirmed")
    return found.pop()


def _pdb_identity(path: Path) -> tuple[str, str]:
    import pefile

    image = pefile.PE(str(path), fast_load=False)
    try:
        entries = [entry for entry in image.DIRECTORY_ENTRY_DEBUG if entry.struct.Type == 2]
        if len(entries) != 1:
            raise TapError("hid_symbol_unavailable")
        entry = entries[0]
        with path.open("rb") as stream:
            stream.seek(entry.struct.PointerToRawData)
            record = stream.read(entry.struct.SizeOfData)
        if record[:4] != b"RSDS" or len(record) < 28:
            raise TapError("hid_symbol_unavailable")
        name = record[24:].split(b"\0", 1)[0].decode("ascii")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.pdb", name, re.I):
            raise TapError("hid_symbol_unavailable")
        index = uuid.UUID(bytes_le=record[4:20]).hex.upper() + f"{struct.unpack_from('<I', record, 20)[0]:X}"
        return name, index
    finally:
        image.close()


def _symbol_cache() -> Path:
    root = os.environ.get("LOCALAPPDATA")
    if not root:
        raise TapError("hid_symbol_unavailable")
    return Path(root) / "RemoteMic" / "HidSymbols"


def _record_symbol(record, state, sha256, pdb_index="", http_status=-1, pdb_bytes=-1):
    """把符号解析结果交给调用方写进诊断日志；只接受合法格式，避免污染证据。"""
    if record is None or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        return
    try:
        record(state=state, sha256=sha256, pdb_index=pdb_index,
               http_status=http_status, pdb_bytes=pdb_bytes)
    except Exception:
        pass


def _system_proxy() -> str:
    """返回已启用的 Windows 系统 HTTP 代理（curl --proxy 参数格式）。

    curl 不读取 WinINET 系统代理，代理软件只开「系统代理」时直连照样超时。
    只读当前用户的 Internet Settings，不解析 PAC（AutoConfigURL）。
    """
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except OSError:
        return ""
    if type(enabled) is not int or not enabled or not isinstance(server, str):
        return ""
    server = server.strip()
    if not server:
        return ""
    if "=" in server:
        # 形如 "http=127.0.0.1:7890;https=127.0.0.1:7890"；curl 的单个 --proxy
        # 对所有协议生效，优先取 http 条目，拿不到再退回 https 条目。
        entries = {}
        for part in server.split(";"):
            scheme, separator, value = part.partition("=")
            if separator:
                entries[scheme.strip().lower()] = value.strip()
        server = entries.get("http") or entries.get("https") or ""
        if not server:
            return ""
    if "://" not in server:
        server = "http://" + server
    return server


def _fetch_pdb(url: str, temporary: Path, proxy: str) -> tuple[int, bool]:
    """执行一次 curl 下载；返回 (HTTP 状态码, 是否拿到完整 PDB)。"""
    curl = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "curl.exe"
    command = [str(curl), "--location", "--silent", "--show-error",
               "--connect-timeout", "4", "--max-time", "12",
               "--max-filesize", "2097152", "--write-out", "%{http_code}",
               "--output", str(temporary), url]
    if proxy:
        command[1:1] = ["--proxy", proxy]
    try:
        result = subprocess.run(
            command, capture_output=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return -1, False
    text = result.stdout.decode("ascii", "ignore").strip()
    status = int(text) if text.isdigit() else -1
    complete = (
        result.returncode == 0
        and temporary.is_file()
        and 100_000 <= temporary.stat().st_size <= 2_097_152
        and temporary.read_bytes()[:32].startswith(b"Microsoft C/C++ MSF 7.00")
    )
    return status, complete


def _ensure_pdb(module: Path, digest: str, record=None) -> tuple[Path, str]:
    try:
        name, index = _pdb_identity(module)
    except TapError:
        _record_symbol(record, "download_failed", digest)
        raise
    cached = _PDB_FAILURES.get(digest)
    if cached is not None:
        _record_symbol(record, "no_public_pdb", digest, index, 404)
        raise TapError(cached)
    target = _symbol_cache() / name / index / name
    if target.is_file() and target.stat().st_size <= 2_097_152 and target.read_bytes()[:32].startswith(b"Microsoft C/C++ MSF 7.00"):
        return target, index
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f"{name}.{os.getpid()}.{threading.get_ident()}.tmp")
    url = f"https://msdl.microsoft.com/download/symbols/{name}/{index}/{name}"
    # 代理软件通常只开系统代理：先走系统代理（成功就不用等直连超时），
    # 再直连兜底。下载失败不写入进程内的 404 备忘，下一次启动和后台预取
    # 都会重新尝试；只有微软明确返回 404 才记成「没有公开符号」。
    proxy = _system_proxy()
    status = -1
    for attempt_proxy in ([proxy] if proxy else []) + [""]:
        status, complete = _fetch_pdb(url, temporary, attempt_proxy)
        if status == 404:
            _PDB_FAILURES[digest] = "hid_symbol_no_public_pdb"
            _record_symbol(record, "no_public_pdb", digest, index, status)
            raise TapError("hid_symbol_no_public_pdb")
        if complete:
            os.replace(temporary, target)
            return target, index
        temporary.unlink(missing_ok=True)
    _record_symbol(record, "download_failed", digest, index, status)
    raise TapError("hid_symbol_unavailable")


class _SymbolInfo(ctypes.Structure):
    _fields_ = [("SizeOfStruct", wintypes.ULONG), ("TypeIndex", wintypes.ULONG),
                ("Reserved", ctypes.c_ulonglong * 2), ("Index", wintypes.ULONG),
                ("Size", wintypes.ULONG), ("ModBase", ctypes.c_ulonglong),
                ("Flags", wintypes.ULONG), ("Value", ctypes.c_ulonglong),
                ("Address", ctypes.c_ulonglong), ("Register", wintypes.ULONG),
                ("Scope", wintypes.ULONG), ("Tag", wintypes.ULONG),
                ("NameLen", wintypes.ULONG), ("MaxNameLen", wintypes.ULONG),
                ("Name", wintypes.WCHAR * 1)]


def _resolve_pdb_symbol(module: Path, digest: str, record=None) -> int:
    target, index = _ensure_pdb(module, digest, record)
    size = target.stat().st_size
    dbghelp = ctypes.WinDLL("dbghelp", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    process = kernel32.GetCurrentProcess()
    dbghelp.SymInitializeW.argtypes = (wintypes.HANDLE, wintypes.LPCWSTR, wintypes.BOOL)
    dbghelp.SymInitializeW.restype = wintypes.BOOL
    dbghelp.SymLoadModuleExW.argtypes = (wintypes.HANDLE, wintypes.HANDLE, wintypes.LPCWSTR,
        wintypes.LPCWSTR, ctypes.c_ulonglong, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD)
    dbghelp.SymLoadModuleExW.restype = ctypes.c_ulonglong
    dbghelp.SymEnumSymbolsW.argtypes = (wintypes.HANDLE, ctypes.c_ulonglong, wintypes.LPCWSTR,
                                       ctypes.c_void_p, wintypes.LPVOID)
    dbghelp.SymEnumSymbolsW.restype = wintypes.BOOL
    dbghelp.SymCleanup.argtypes = (wintypes.HANDLE,)
    dbghelp.SymCleanup.restype = wintypes.BOOL
    if not dbghelp.SymInitializeW(process, str(_symbol_cache()), False):
        _record_symbol(record, "symbol_missing", digest, index, 200, size)
        raise TapError("hid_symbol_unavailable")
    try:
        base = dbghelp.SymLoadModuleExW(process, None, str(module), None, 0, 0, None, 0)
        if not base:
            _record_symbol(record, "symbol_missing", digest, index, 200, size)
            raise TapError("hid_symbol_unavailable")
        matches = []
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.POINTER(_SymbolInfo), wintypes.ULONG, wintypes.LPVOID)

        def collect(pointer, _size, _context):
            item = pointer.contents
            name = ctypes.wstring_at(ctypes.addressof(item) + _SymbolInfo.Name.offset, item.NameLen).rstrip("\0")
            if name == _SYMBOL:
                matches.append(item.Address - base)
            return True

        callback = callback_type(collect)
        if not dbghelp.SymEnumSymbolsW(process, base, "*", callback, None) or len(matches) != 1:
            _record_symbol(record, "symbol_missing", digest, index, 200, size)
            raise TapError("hid_symbol_unavailable")
        _record_symbol(record, "resolved", digest, index, 200, size)
        return matches[0]
    finally:
        dbghelp.SymCleanup(process)


def callback_rva(module: Path = MODULE, record=None) -> int:
    try:
        digest = hashlib.sha256(module.read_bytes()).hexdigest()
    except OSError as exc:
        raise TapError("hid_symbol_unavailable") from exc
    rva = _KNOWN_BUILD_RVAS.get(digest)
    if rva is None:
        rva = _resolve_pdb_symbol(module, digest, record)
    else:
        _record_symbol(record, "match", digest)
    import pefile

    image = pefile.PE(str(module), fast_load=True)
    try:
        executable = [section for section in image.sections if section.Characteristics & 0x20000000
                      and section.VirtualAddress <= rva < section.VirtualAddress + max(section.Misc_VirtualSize, section.SizeOfRawData)]
        if len(executable) != 1:
            raise TapError("hid_symbol_unavailable")
    finally:
        image.close()
    return rva


_SCRIPT = r"""
const expectedPath = __PATH__;
const expectedAddress = __ADDRESS__;
const consumerCodes = __CONSUMER_CODES__;
const directCodes = __DIRECT_CODES__;
const module = Process.findModuleByName("microsoft.bluetooth.profiles.hidovergatt.dll");
if (module === null || module.path.toLowerCase().replace(/\\/g, "/") !== expectedPath)
  throw new Error("module_mismatch");
const callback = module.base.add(__RVA__);
const iid = Memory.alloc(16);
iid.writeByteArray([0xef,0x0f,0x5a,0x90,0x53,0xbc,0xdf,0x11,0x8c,0x49,0x00,0x1e,0x4f,0xc6,0x86,0xda]);
let addressSeen = false;
function method(object, slot, result, args) {
  return new NativeFunction(object.readPointer().add(slot * Process.pointerSize).readPointer(), result, args);
}
function addressMatches(adapter) {
  // The adapter address sits at a driver-specific offset: some builds keep it
  // at +24, others at +8 (where +24 is a per-report interface pointer). Scan
  // the leading bytes for the MAC in either byte order instead of trusting one
  // fixed offset.
  const bytes = new Uint8Array(adapter.readByteArray(64));
  const reversed = expectedAddress.slice().reverse();
  for (let offset = 0; offset + 6 <= bytes.length; offset++) {
    let forward = true, backward = true;
    for (let i = 0; i < 6; i++) {
      if (bytes[offset + i] !== expectedAddress[i]) forward = false;
      if (bytes[offset + i] !== reversed[i]) backward = false;
    }
    if (forward || backward) return true;
  }
  return false;
}
function report(buffer) {
  let access = ptr(0);
  try {
    if (buffer.isNull()) return null;
    const sizeOut = Memory.alloc(4);
    if (method(buffer, 7, "int", ["pointer", "pointer"])(buffer, sizeOut) !== 0) return null;
    const size = sizeOut.readU32();
    if (size !== 8 && size !== 2) return null;
    const accessOut = Memory.alloc(Process.pointerSize);
    if (method(buffer, 0, "int", ["pointer", "pointer", "pointer"])(buffer, iid, accessOut) !== 0) return null;
    access = accessOut.readPointer();
    const bytesOut = Memory.alloc(Process.pointerSize);
    if (method(access, 3, "int", ["pointer", "pointer"])(access, bytesOut) !== 0) return null;
    const bytes = new Uint8Array(bytesOut.readPointer().readByteArray(size));
    if (size === 2) {
      // GATT omits the 0x02 report ID added by the downstream Windows copy.
      // Normalize known Consumer usages from the selected adapter.
      const usage = bytes[0] | (bytes[1] << 8);
      let code = usage === 0 ? 0 : consumerCodes[usage];
      // Third-party firmware also reports ordinary buttons as 2-byte direct
      // codes [code, 0x00]; those do not overlap any Consumer usage.
      if (code === undefined && bytes[1] === 0 && directCodes.indexOf(bytes[0]) >= 0)
        code = bytes[0];
      if (code === undefined) return null;
      return new Uint8Array([code, 0, 0, 0, 0, 0, 0, 0]);
    }
    return bytes;
  } finally {
    if (!access.isNull()) method(access, 2, "uint32", ["pointer"])(access);
  }
}
Interceptor.attach(callback, {onEnter(args) {
  try {
    if (!addressMatches(args[0])) return;
    addressSeen = true;
    const bytes = report(args[2]);
    if (bytes === null) return;
    const valid = bytes.slice(1).every(value => value === 0) &&
                  (bytes[0] === 0 || [1,3,4,5,6,7,8,10,11,12,13,14,15,17].includes(bytes[0]));
    if (!valid) return;
    // The sender interface pointer changes between reports on this driver.
    // Bind by the selected adapter address, never by that transient pointer.
    send({kind:"report", value:Array.from(bytes).map(x => x.toString(16).padStart(2,"0")).join("")});
  } catch (_) {
    if (addressSeen) send({kind:"error", reason:"hid_callback_failed"});
  }
}});
send({kind:"hook_ready"});
"""


class HidTap:
    def __init__(self, entity: str):
        self.entity = entity
        self.events = queue.Queue(maxsize=256)
        self.overflow = threading.Event()
        self.session = self.script = None
        self.pid = self.address = None
        self.symbol = None

    def _note_symbol(self, **row):
        self.symbol = row

    def _put(self, event):
        try:
            self.events.put_nowait(event)
        except queue.Full:
            # A dropped release is unsafe. Discard the backlog and stop.
            self.overflow.set()

    def start(self):
        import frida
        pid, address = selected_host_and_address(self.entity)
        self.symbol = None
        rva = callback_rva(record=self._note_symbol)
        source = (_SCRIPT.replace("__PATH__", json.dumps(str(MODULE).lower().replace("\\", "/")))
                 .replace("__ADDRESS__", json.dumps(list(bytes.fromhex(address)[::-1])))
                 .replace("__RVA__", str(rva))
                 .replace("__CONSUMER_CODES__", json.dumps({
                     usage: remote_layout.CHROMECAST_REPORT_CODES[key]
                     for key, usage in remote_layout.CHROMECAST_CONSUMER_USAGES.items()
                 }))
                 .replace("__DIRECT_CODES__", json.dumps(
                     sorted(set(remote_layout.CHROMECAST_REPORT_CODES.values())))))
        self.pid, self.address = pid, address
        try:
            self.session = frida.attach(pid)
            self.session.on("detached", lambda *_: self._put(("error", "hid_host_detached", 0.0)))
            self.script = self.session.create_script(source)

            def on_message(message, _data):
                import time
                if message.get("type") != "send":
                    self._put(("error", "hid_callback_failed", 0.0))
                    return
                item = message.get("payload", {})
                if item.get("kind") == "report":
                    self._put(("report", item.get("value"), time.monotonic()))
                elif item.get("kind") == "hook_ready":
                    self._put(("hook_ready", "", time.monotonic()))
                elif item.get("kind") == "error":
                    self._put(("error", item.get("reason", "hid_callback_failed"), 0.0))

            self.script.on("message", on_message)
            self.script.load()
            if selected_host_and_address(self.entity) != (pid, address):
                raise TapError("hid_source_unconfirmed")
        except Exception:
            self.close()
            raise

    def poll(self):
        if self.overflow.is_set():
            return [("error", "hid_queue_overflow", 0.0)]
        result = []
        for _ in range(128):
            try:
                result.append(self.events.get_nowait())
            except queue.Empty:
                break
        return result

    def source_alive(self):
        return selected_host_and_address(self.entity) == (self.pid, self.address)

    def close(self):
        if self.script is not None:
            try:
                self.script.unload()
            except Exception:
                pass
            self.script = None
        if self.session is not None:
            try:
                self.session.detach()
            except Exception:
                pass
            self.session = None


def google_remote_present() -> bool:
    """当前系统是否登记了受支持的谷歌 HID 遥控器（不要求已选中）。"""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\BTHLEDevice") as root:
            for index in range(winreg.QueryInfoKey(root)[0]):
                name = winreg.EnumKey(root, index).casefold()
                if name.startswith(_HID_SERVICE) and _GOOGLE_HARDWARE.search(name) is not None:
                    return True
    except (OSError, ValueError):
        return False
    return False


def prefetch_symbols() -> None:
    """提前把当前驱动构建的 PDB 下载进缓存，供之后启动的接收服务直接命中。

    尽力而为：没有谷歌遥控器、构建已内置在对照表里、或下载失败都直接返回，
    不改变任何状态；启动服务时仍会按同一套代理/直连逻辑再试一次。
    """
    try:
        if not MODULE.is_file() or not google_remote_present():
            return
        digest = hashlib.sha256(MODULE.read_bytes()).hexdigest()
        if digest in _KNOWN_BUILD_RVAS:
            return
        _ensure_pdb(MODULE, digest)
    except (OSError, TapError):
        return
