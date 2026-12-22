"""Self-contained Windows WASAPI COM audio capture (Loopback + Microphone) via pure ctypes/ole32."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

SOURCE_SYSTEM_LOOPBACK = "system_loopback"
SOURCE_MICROPHONE = "microphone"

_COINIT_MULTITHREADED = 0x0
_RPC_E_CHANGED_MODE = 0x80010106
_CLSCTX_ALL = 0x17
_E_ACCESSDENIED = 0x80070005

_EDATAFLOW_RENDER = 0
_EDATAFLOW_CAPTURE = 1
_EROLE_CONSOLE = 0
_EROLE_MULTIMEDIA = 1
_EROLE_COMMUNICATIONS = 2

_AUDCLNT_SHAREMODE_SHARED = 0
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
_AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
_AUDCLNT_BUFFERFLAGS_SILENT = 0x2

_WAVE_FORMAT_PCM = 1
_WAVE_FORMAT_IEEE_FLOAT = 3
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, s: str) -> "_GUID":
        clean = s.strip().strip("{}")
        parts = clean.split("-")
        d1 = int(parts[0], 16)
        d2 = int(parts[1], 16)
        d3 = int(parts[2], 16)
        tail = bytes.fromhex(parts[3] + parts[4])
        return cls(d1, d2, d3, (ctypes.c_ubyte * 8)(*tail))


class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", ctypes.c_uint16),
        ("nChannels", ctypes.c_uint16),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_uint16),
        ("wBitsPerSample", ctypes.c_uint16),
        ("cbSize", ctypes.c_uint16),
    ]


class _WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("Format", _WAVEFORMATEX),
        ("wValidBitsPerSample", ctypes.c_uint16),
        ("dwChannelMask", ctypes.c_uint32),
        ("SubFormat", _GUID),
    ]


_CLSID_MMDeviceEnumerator = _GUID.from_str("BCDE0395-E52F-467C-8E3D-C4579291692E")
_IID_IMMDeviceEnumerator = _GUID.from_str("A95664D2-9614-4F35-A746-DE8DB63617E6")
_IID_IAudioClient = _GUID.from_str("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")
_IID_IAudioCaptureClient = _GUID.from_str("C8ADBD64-E71E-48a0-A4DE-185C395CD317")
_SUBFORMAT_IEEE_FLOAT = _GUID.from_str("00000003-0000-0010-8000-00AA00389B71")
_SUBFORMAT_PCM = _GUID.from_str("00000001-0000-0010-8000-00AA00389B71")


def _guid_eq(a: _GUID, b: _GUID) -> bool:
    return a.Data1 == b.Data1 and a.Data2 == b.Data2 and a.Data3 == b.Data3 and bytes(a.Data4) == bytes(b.Data4)


def _com_call(ptr: ctypes.c_void_p, slot: int, restype, *argtypes):
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn_type = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return fn_type(vtable[slot])


def _com_release(ptr: Optional[ctypes.c_void_p]) -> None:
    if ptr and ptr.value:
        try:
            _com_call(ptr, 2, ctypes.c_uint32)(ptr)
        except Exception:
            pass
        ptr.value = None


def _hr_u32(hr: int) -> int:
    return int(hr) & 0xFFFFFFFF


@dataclass
class AudioEndpointStatus:
    source_key: str
    available: bool
    device_name: str = ""
    reason: str = ""


def _convert_to_mono_s16le(raw: bytes, fmt: str, channels: int, src_sr: int, dst_sr: int) -> bytes:
    """Convert raw WASAPI packet (f32le/s16le/s32le, N channels, src_sr) to 16-bit mono PCM at dst_sr."""
    if not raw or channels <= 0:
        return b""
    if fmt == "f32le":
        arr = np.frombuffer(raw, dtype=np.float32)
        if channels > 1:
            arr = arr[: (len(arr) // channels) * channels].reshape(-1, channels).mean(axis=1)
        mono_f = np.clip(arr, -1.0, 1.0)
    elif fmt == "s16le":
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if channels > 1:
            arr = arr[: (len(arr) // channels) * channels].reshape(-1, channels).mean(axis=1)
        mono_f = arr
    elif fmt == "s32le":
        arr = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
        if channels > 1:
            arr = arr[: (len(arr) // channels) * channels].reshape(-1, channels).mean(axis=1)
        mono_f = arr
    else:
        return b""

    if len(mono_f) == 0:
        return b""

    if src_sr != dst_sr and src_sr > 0 and dst_sr > 0:
        dst_len = max(1, int(round(len(mono_f) * dst_sr / src_sr)))
        x_old = np.linspace(0.0, 1.0, len(mono_f), endpoint=False)
        x_new = np.linspace(0.0, 1.0, dst_len, endpoint=False)
        mono_f = np.interp(x_new, x_old, mono_f)

    pcm16 = np.clip(mono_f * 32767.0, -32768.0, 32767.0).astype(np.int16)
    return pcm16.tobytes()


class WasapiAudioBackend:
    """Pure Windows COM WASAPI capture supporting system loopback and microphone with zero extra binaries."""

    def __init__(self, *, device_role: str = "console") -> None:
        self.device_role = device_role
        self._stop_event = threading.Event()
        self._threads: List[threading.Thread] = []

    def _roles(self) -> Tuple[int, ...]:
        if self.device_role == "communications":
            return (_EROLE_COMMUNICATIONS, _EROLE_CONSOLE, _EROLE_MULTIMEDIA)
        return (_EROLE_CONSOLE, _EROLE_COMMUNICATIONS, _EROLE_MULTIMEDIA)

    @staticmethod
    def _co_init():
        ole32 = ctypes.WinDLL("ole32")
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        ole32.CoInitializeEx.restype = ctypes.c_int32
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None
        hr = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        if hr >= 0:
            return ole32, True
        if _hr_u32(hr) == _RPC_E_CHANGED_MODE:
            return ole32, False
        raise RuntimeError(f"CoInitializeEx failed (0x{_hr_u32(hr):08X})")

    @staticmethod
    def _create_enumerator(ole32) -> ctypes.c_void_p:
        ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID),
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.c_int32
        ptr = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(_CLSID_MMDeviceEnumerator),
            None,
            _CLSCTX_ALL,
            ctypes.byref(_IID_IMMDeviceEnumerator),
            ctypes.byref(ptr),
        )
        if hr < 0 or not ptr.value:
            raise RuntimeError(f"IMMDeviceEnumerator creation failed (0x{_hr_u32(hr):08X})")
        return ptr

    def _open_client(self, enum_ptr: ctypes.c_void_p, is_loopback: bool):
        flow = _EDATAFLOW_RENDER if is_loopback else _EDATAFLOW_CAPTURE
        get_default = _com_call(
            enum_ptr, 4, ctypes.c_int32, ctypes.c_int32, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
        )
        dev_ptr = ctypes.c_void_p()
        hr = -1
        for role in self._roles():
            hr = get_default(enum_ptr, flow, role, ctypes.byref(dev_ptr))
            if hr >= 0 and dev_ptr.value:
                break
        if hr < 0 or not dev_ptr.value:
            return None, None, f"Audio device not found (0x{_hr_u32(hr):08X})"

        activate = _com_call(
            dev_ptr, 3, ctypes.c_int32, ctypes.POINTER(_GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
        )
        client_ptr = ctypes.c_void_p()
        hr_act = activate(dev_ptr, ctypes.byref(_IID_IAudioClient), _CLSCTX_ALL, None, ctypes.byref(client_ptr))
        if hr_act < 0 or not client_ptr.value:
            _com_release(dev_ptr)
            return None, None, f"IAudioClient activation failed (0x{_hr_u32(hr_act):08X})"
        return dev_ptr, client_ptr, ""

    @staticmethod
    def _parse_mix_format(pwfx_addr: int) -> Tuple[str, int, int, int]:
        wfx = _WAVEFORMATEX.from_address(pwfx_addr)
        ch = int(wfx.nChannels)
        sr = int(wfx.nSamplesPerSec)
        bits = int(wfx.wBitsPerSample)
        align = int(wfx.nBlockAlign)
        tag = int(wfx.wFormatTag)
        if tag == _WAVE_FORMAT_IEEE_FLOAT and bits == 32:
            return "f32le", ch, sr, align
        if tag == _WAVE_FORMAT_PCM and bits == 16:
            return "s16le", ch, sr, align
        if tag == _WAVE_FORMAT_PCM and bits == 32:
            return "s32le", ch, sr, align
        if tag == _WAVE_FORMAT_EXTENSIBLE:
            ext = _WAVEFORMATEXTENSIBLE.from_address(pwfx_addr)
            if _guid_eq(ext.SubFormat, _SUBFORMAT_IEEE_FLOAT) and bits == 32:
                return "f32le", ch, sr, align
            if _guid_eq(ext.SubFormat, _SUBFORMAT_PCM):
                if bits == 16:
                    return "s16le", ch, sr, align
                if bits == 32:
                    return "s32le", ch, sr, align
        return "unknown", ch, sr, align

    def _init_client(self, ole32, client_ptr: ctypes.c_void_p, is_loopback: bool, target_sr: int) -> Tuple[str, int, int, int]:
        base_flags = _AUDCLNT_STREAMFLAGS_LOOPBACK if is_loopback else 0
        hns_buf = 10_000_000  # 1 second buffer
        init_fn = _com_call(
            client_ptr, 3, ctypes.c_int32, ctypes.c_int32, ctypes.c_uint32, ctypes.c_int64, ctypes.c_int64, ctypes.c_void_p, ctypes.c_void_p
        )
        get_mix = _com_call(client_ptr, 8, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p))

        pwfx = ctypes.c_void_p()
        hr_mix = get_mix(client_ptr, ctypes.byref(pwfx))
        if hr_mix >= 0 and pwfx.value:
            try:
                fmt, ch, sr, align = self._parse_mix_format(pwfx.value)
                if fmt != "unknown" and ch > 0 and sr > 0:
                    hr = init_fn(client_ptr, _AUDCLNT_SHAREMODE_SHARED, base_flags, hns_buf, 0, pwfx, None)
                    if hr >= 0:
                        return fmt, ch, sr, align
                    if _hr_u32(hr) == _E_ACCESSDENIED:
                        raise PermissionError("Windows audio/microphone permission denied (E_ACCESSDENIED).")
            finally:
                ole32.CoTaskMemFree(pwfx)

        # Fallback: ask Windows WASAPI to autoconvert to 16-bit PCM
        auto_flags = base_flags | _AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | _AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
        for ch in (1, 2):
            align = ch * 2
            wfx = _WAVEFORMATEX(_WAVE_FORMAT_PCM, ch, target_sr, target_sr * align, align, 16, 0)
            hr = init_fn(client_ptr, _AUDCLNT_SHAREMODE_SHARED, auto_flags, hns_buf, 0, ctypes.byref(wfx), None)
            if hr >= 0:
                return "s16le", ch, target_sr, align
            if _hr_u32(hr) == _E_ACCESSDENIED:
                raise PermissionError("Windows audio/microphone permission denied (E_ACCESSDENIED).")
        raise RuntimeError(f"IAudioClient::Initialize failed (mix=0x{_hr_u32(hr_mix):08X})")

    def probe_sources(self) -> Dict[str, AudioEndpointStatus]:
        if sys.platform != "win32":
            msg = "WASAPI audio capture is supported on Windows 10/11 only."
            return {
                SOURCE_SYSTEM_LOOPBACK: AudioEndpointStatus(SOURCE_SYSTEM_LOOPBACK, False, reason=msg),
                SOURCE_MICROPHONE: AudioEndpointStatus(SOURCE_MICROPHONE, False, reason=msg),
            }
        ole32 = None
        need_uninit = False
        enum_ptr = ctypes.c_void_p()
        out: Dict[str, AudioEndpointStatus] = {}
        try:
            ole32, need_uninit = self._co_init()
            enum_ptr = self._create_enumerator(ole32)
            for is_lb in (True, False):
                key = SOURCE_SYSTEM_LOOPBACK if is_lb else SOURCE_MICROPHONE
                label = "Default Speaker (Loopback)" if is_lb else "Default Microphone"
                dev_ptr, cli_ptr, err = self._open_client(enum_ptr, is_lb)
                try:
                    if err or not cli_ptr:
                        out[key] = AudioEndpointStatus(key, False, device_name=label, reason=err)
                    else:
                        self._init_client(ole32, cli_ptr, is_lb, 16000)
                        out[key] = AudioEndpointStatus(key, True, device_name=label, reason="Ready")
                except Exception as exc:
                    out[key] = AudioEndpointStatus(key, False, device_name=label, reason=str(exc))
                finally:
                    _com_release(cli_ptr)
                    _com_release(dev_ptr)
        finally:
            _com_release(enum_ptr)
            if need_uninit and ole32:
                ole32.CoUninitialize()
        return out

    def start_capture(
        self,
        *,
        target_sample_rate: int,
        active_sources: List[str],
        on_loopback_pcm: Callable[[bytes], None],
        on_mic_pcm: Callable[[bytes], None],
        on_runtime_error: Callable[[str, str], None],
    ) -> None:
        self._stop_event.clear()
        self._threads = []
        for src in active_sources:
            is_lb = src == SOURCE_SYSTEM_LOOPBACK
            cb = on_loopback_pcm if is_lb else on_mic_pcm
            t = threading.Thread(
                target=self._capture_worker,
                args=(src, is_lb, target_sample_rate, cb, on_runtime_error),
                name=f"Wasapi_{src}",
                daemon=True,
            )
            self._threads.append(t)
            t.start()

    def stop_capture(self) -> None:
        self._stop_event.set()
        for t in self._threads:
            if t.is_alive():
                t.join(timeout=2.0)
        self._threads = []

    def _capture_worker(
        self,
        src_key: str,
        is_loopback: bool,
        target_sr: int,
        on_pcm: Callable[[bytes], None],
        on_error: Callable[[str, str], None],
    ) -> None:
        ole32 = None
        need_uninit = False
        enum_ptr = ctypes.c_void_p()
        dev_ptr = None
        cli_ptr = None
        cap_ptr = ctypes.c_void_p()
        started = False
        try:
            ole32, need_uninit = self._co_init()
            enum_ptr = self._create_enumerator(ole32)
            dev_ptr, cli_ptr, err = self._open_client(enum_ptr, is_loopback)
            if err or not cli_ptr:
                on_error(src_key, err or "Unable to open WASAPI client")
                return
            fmt, ch, sr, align = self._init_client(ole32, cli_ptr, is_loopback, target_sr)

            get_service = _com_call(cli_ptr, 14, ctypes.c_int32, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
            hr_svc = get_service(cli_ptr, ctypes.byref(_IID_IAudioCaptureClient), ctypes.byref(cap_ptr))
            if hr_svc < 0 or not cap_ptr.value:
                on_error(src_key, f"IAudioCaptureClient failed (0x{_hr_u32(hr_svc):08X})")
                return

            start_fn = _com_call(cli_ptr, 10, ctypes.c_int32)
            stop_fn = _com_call(cli_ptr, 11, ctypes.c_int32)
            get_next = _com_call(cap_ptr, 5, ctypes.c_int32, ctypes.POINTER(ctypes.c_uint32))
            get_buf = _com_call(
                cap_ptr,
                3,
                ctypes.c_int32,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint64),
                ctypes.POINTER(ctypes.c_uint64),
            )
            rel_buf = _com_call(cap_ptr, 4, ctypes.c_int32, ctypes.c_uint32)

            hr_st = start_fn(cli_ptr)
            if hr_st < 0:
                on_error(src_key, f"IAudioClient::Start failed (0x{_hr_u32(hr_st):08X})")
                return
            started = True

            while not self._stop_event.is_set():
                pkt = ctypes.c_uint32(0)
                if get_next(cap_ptr, ctypes.byref(pkt)) < 0:
                    time.sleep(0.02)
                    continue
                if pkt.value == 0:
                    time.sleep(0.015)
                    continue

                while pkt.value > 0 and not self._stop_event.is_set():
                    data_ptr = ctypes.c_void_p()
                    frames = ctypes.c_uint32(0)
                    flags = ctypes.c_uint32(0)
                    dev_pos = ctypes.c_uint64(0)
                    qpc_pos = ctypes.c_uint64(0)
                    hr_g = get_buf(
                        cap_ptr,
                        ctypes.byref(data_ptr),
                        ctypes.byref(frames),
                        ctypes.byref(flags),
                        ctypes.byref(dev_pos),
                        ctypes.byref(qpc_pos),
                    )
                    if hr_g < 0:
                        break
                    try:
                        n_frames = int(frames.value)
                        if n_frames > 0:
                            if flags.value & _AUDCLNT_BUFFERFLAGS_SILENT or not data_ptr.value:
                                out_frames = max(1, int(round(n_frames * target_sr / max(1, sr))))
                                on_pcm(b"\x00" * (out_frames * 2))
                            else:
                                raw = ctypes.string_at(data_ptr.value, n_frames * align)
                                pcm = _convert_to_mono_s16le(raw, fmt, ch, sr, target_sr)
                                if pcm:
                                    on_pcm(pcm)
                    finally:
                        rel_buf(cap_ptr, frames)

                    pkt.value = 0
                    if get_next(cap_ptr, ctypes.byref(pkt)) < 0:
                        break
        except Exception as exc:
            on_error(src_key, str(exc))
        finally:
            if started and cli_ptr:
                try:
                    _com_call(cli_ptr, 11, ctypes.c_int32)(cli_ptr)
                except Exception:
                    pass
            _com_release(cap_ptr)
            _com_release(cli_ptr)
            _com_release(dev_ptr)
            _com_release(enum_ptr)
            if need_uninit and ole32:
                ole32.CoUninitialize()
