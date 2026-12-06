# SPDX-License-Identifier: BSD-3-Clause
"""Real-time ALSA PCM sine-wave playback, WAV capture, and multi-channel VU telemetry."""

from __future__ import annotations
import array
from dataclasses import dataclass, field
import math
import os
import shlex
import subprocess
import sys
import threading
import time
from typing import Callable, List, Optional, Tuple
import wave

from .discovery import Transport


SUPPORTED_RATES: Tuple[int, ...] = (48000, 44100, 16000, 96000, 32000, 8000)
SUPPORTED_CHANNELS: Tuple[int, ...] = (1, 2, 4, 8)
SUPPORTED_FORMATS: Tuple[str, ...] = ("S16_LE", "S32_LE")
VU_FLOOR_DB: float = -60.0
_SILENT_DB: float = -96.0


def sample_width_bytes(fmt: str) -> int:
    """Return byte width per sample for supported raw ALSA PCM formats."""
    return 4 if fmt == "S32_LE" else 2


def amplitude_to_dbfs(amp_linear: float, floor_db: float = _SILENT_DB) -> float:
    """Convert normalized linear amplitude [0..1] to dBFS."""
    if amp_linear <= 1e-6:
        return floor_db
    db = 20.0 * math.log10(amp_linear)
    return max(floor_db, min(0.0, db))


def generate_sine_chunk(
    phase: float,
    n_frames: int,
    rate: int,
    channels: int,
    fmt: str,
    freq_hz: float,
    gain_db: float,
) -> Tuple[bytes, float]:
    """Generate interleaved phase-coherent sine wave PCM bytes and updated phase."""
    n_frames = max(1, int(n_frames))
    channels = max(1, int(channels))
    rate = max(8000, int(rate))
    freq_hz = max(1.0, min(float(rate) * 0.45, float(freq_hz)))

    if gain_db <= -90.0:
        amp = 0.0
    else:
        amp = min(1.0, max(0.0, 10.0 ** (float(gain_db) / 20.0)))

    step = 2.0 * math.pi * freq_hz / float(rate)
    two_pi = 2.0 * math.pi

    if fmt == "S32_LE":
        scale = 2147483647.0 * amp
        arr = array.array("i", [0]) * (n_frames * channels)
        p = phase
        for i in range(n_frames):
            val = int(round(math.sin(p) * scale))
            if val > 2147483647:
                val = 2147483647
            elif val < -2147483648:
                val = -2147483648
            base = i * channels
            for ch in range(channels):
                arr[base + ch] = val
            p += step
            if p >= two_pi:
                p %= two_pi
    else:
        scale = 32767.0 * amp
        arr = array.array("h", [0]) * (n_frames * channels)
        p = phase
        for i in range(n_frames):
            val = int(round(math.sin(p) * scale))
            if val > 32767:
                val = 32767
            elif val < -32768:
                val = -32768
            base = i * channels
            for ch in range(channels):
                arr[base + ch] = val
            p += step
            if p >= two_pi:
                p %= two_pi

    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes(), p % two_pi


def analyze_pcm_chunk(
    data: bytes,
    fmt: str,
    channels: int,
    floor_db: float = _SILENT_DB,
) -> List[Tuple[float, float, bool]]:
    """Compute per-channel (rms_dbfs, peak_dbfs, clipped) from raw little-endian PCM bytes."""
    channels = max(1, int(channels))
    samp_bytes = sample_width_bytes(fmt)
    frame_bytes = samp_bytes * channels
    usable = (len(data) // frame_bytes) * frame_bytes
    if usable <= 0:
        return [(floor_db, floor_db, False)] * channels

    typecode = "i" if fmt == "S32_LE" else "h"
    arr = array.array(typecode)
    arr.frombytes(memoryview(data)[:usable])
    if sys.byteorder != "little":
        arr.byteswap()

    full_scale = 2147483648.0 if fmt == "S32_LE" else 32768.0
    clip_thresh = 2147000000 if fmt == "S32_LE" else 32760

    results: List[Tuple[float, float, bool]] = []
    for ch in range(channels):
        ch_samples = arr[ch::channels]
        n = len(ch_samples)
        if n == 0:
            results.append((floor_db, floor_db, False))
            continue
        min_s = min(ch_samples)
        max_s = max(ch_samples)
        peak_raw = max(abs(min_s), abs(max_s))
        sq_sum = sum(x * x for x in ch_samples)
        rms_norm = math.sqrt(sq_sum / float(n)) / full_scale
        peak_norm = float(peak_raw) / full_scale
        results.append(
            (
                amplitude_to_dbfs(rms_norm, floor_db),
                amplitude_to_dbfs(peak_norm, floor_db),
                peak_raw >= clip_thresh,
            )
        )
    return results


@dataclass
class PcmAudioConfig:
    """Configuration for a PCM playback or capture stream."""
    direction: str  # "playback" | "capture"
    card_id: int
    device_id: int
    use_plughw: bool = True
    rate: int = 48000
    channels: int = 2
    fmt: str = "S16_LE"
    freq_hz: float = 440.0
    gain_db: float = -12.0
    capture_path: str = ""
    duration_s: float = 0.0  # 0.0 = continuous until stopped

    @property
    def alsa_dev(self) -> str:
        prefix = "plughw" if self.use_plughw else "hw"
        return f"{prefix}:{self.card_id},{self.device_id}"

    @property
    def node_id(self) -> str:
        return f"pcm:{self.direction}:{self.device_id}"


@dataclass
class ChannelVu:
    """Single channel meter state in dBFS."""
    rms_dbfs: float = _SILENT_DB
    peak_dbfs: float = _SILENT_DB
    peak_hold_dbfs: float = _SILENT_DB
    peak_hold_ts: float = 0.0
    clipped: bool = False


@dataclass
class VuMeterSnapshot:
    """Thread-safe snapshot of stream progress and per-channel VU telemetry."""
    active: bool = False
    direction: str = "playback"
    node_id: str = ""
    alsa_dev: str = ""
    channels: List[ChannelVu] = field(default_factory=list)
    elapsed_s: float = 0.0
    frames_processed: int = 0
    bytes_processed: int = 0
    status_text: str = "Idle"


class PcmAudioSession:
    """Background worker managing ALSA PCM playback (sine) or capture (WAV) over Transport."""

    def __init__(
        self,
        transport: Transport,
        config: PcmAudioConfig,
        on_finished: Optional[Callable[[bool, str], None]] = None,
    ):
        self.transport = transport
        self.config = config
        self.on_finished = on_finished

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._freq_hz: float = float(config.freq_hz)
        self._gain_db: float = float(config.gain_db)

        self._proc: Optional[subprocess.Popen] = None
        self._active: bool = True
        self._frames_processed: int = 0
        self._bytes_processed: int = 0
        self._start_ts: float = time.monotonic()
        self._status_text: str = (
            f"Starting {'playback' if config.direction == 'playback' else 'capture'} on {config.alsa_dev}..."
        )
        self._channels: List[ChannelVu] = [ChannelVu() for _ in range(max(1, config.channels))]
        self._last_peak_hold_Decay_ts: float = self._start_ts

        target = self._run_playback if config.direction == "playback" else self._run_capture
        self._thread = threading.Thread(target=target, daemon=True)
        self._thread.start()

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def set_playback_params(self, freq_hz: Optional[float] = None, gain_db: Optional[float] = None) -> None:
        """Update sine frequency and gain live without interrupting playback."""
        with self._lock:
            if freq_hz is not None:
                self._freq_hz = max(20.0, min(20000.0, float(freq_hz)))
            if gain_db is not None:
                self._gain_db = max(-96.0, min(0.0, float(gain_db)))

    def stop(self) -> None:
        """Request immediate non-blocking stream stop."""
        self._stop_event.set()
        with self._lock:
            proc = self._proc
        if proc is not None:
            if self.config.direction == "playback" and proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.terminate()
            except OSError:
                pass

    def wait(self, timeout: Optional[float] = None) -> None:
        self._thread.join(timeout=timeout)

    def snapshot(self) -> VuMeterSnapshot:
        """Return a consistent copy of channel VU state and stream counters."""
        now = time.monotonic()
        with self._lock:
            elapsed = (now - self._start_ts) if self._active else self._elapsed_final()
            ch_copy = [
                ChannelVu(
                    rms_dbfs=c.rms_dbfs,
                    peak_dbfs=c.peak_dbfs,
                    peak_hold_dbfs=c.peak_hold_dbfs,
                    peak_hold_ts=c.peak_hold_ts,
                    clipped=c.clipped,
                )
                for c in self._channels
            ]
            return VuMeterSnapshot(
                active=self._active,
                direction=self.config.direction,
                node_id=self.config.node_id,
                alsa_dev=self.config.alsa_dev,
                channels=ch_copy,
                elapsed_s=elapsed,
                frames_processed=self._frames_processed,
                bytes_processed=self._bytes_processed,
                status_text=self._status_text,
            )

    def _elapsed_final(self) -> float:
        rate = max(8000, self.config.rate)
        return float(self._frames_processed) / float(rate)

    def _update_meters(
        self,
        levels: List[Tuple[float, float, bool]],
        frames: int,
        nbytes: int,
        status_text: str,
    ) -> None:
        now = time.monotonic()
        with self._lock:
            self._frames_processed += frames
            self._bytes_processed += nbytes
            self._status_text = status_text
            for idx, (rms_db, peak_db, clipped) in enumerate(levels):
                if idx >= len(self._channels):
                    break
                ch = self._channels[idx]
                ch.rms_dbfs = rms_db
                ch.peak_dbfs = peak_db
                if clipped:
                    ch.clipped = True
                # Peak-hold for 0.85s, then decay smoothly at 24 dB/s
                if peak_db >= ch.peak_hold_dbfs:
                    ch.peak_hold_dbfs = peak_db
                    ch.peak_hold_ts = now
                elif now - ch.peak_hold_ts > 0.85:
                    dt = now - max(ch.peak_hold_ts + 0.85, self._last_peak_hold_Decay_ts)
                    ch.peak_hold_dbfs = max(peak_db, ch.peak_hold_dbfs - max(0.0, dt) * 24.0)
            self._last_peak_hold_Decay_ts = now

    @staticmethod
    def _finish_proc(proc: Optional[subprocess.Popen]) -> Tuple[int, str]:
        if proc is None:
            return -1, ""
        err_txt = ""
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
        if proc.stderr is not None:
            try:
                raw_err = proc.stderr.read()
                if raw_err:
                    err_txt = raw_err.decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            try:
                proc.stderr.close()
            except Exception:
                pass
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
        return proc.returncode if proc.returncode is not None else -1, err_txt

    def _notify_done(self, ok: bool, message: str) -> None:
        with self._lock:
            self._active = False
            self._status_text = message
        if self.on_finished is not None:
            self.on_finished(ok, message)

    def _run_playback(self) -> None:
        cfg = self.config
        cmd = (
            f"exec aplay -q -D {shlex.quote(cfg.alsa_dev)} "
            f"-f {shlex.quote(cfg.fmt)} -r {int(cfg.rate)} -c {int(cfg.channels)} "
            f"-t raw -B 100000 -"
        )
        proc: Optional[subprocess.Popen] = None
        ok = True
        msg = "Playback stopped."
        try:
            proc = self.transport.popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            with self._lock:
                self._proc = proc
                self._start_ts = time.monotonic()

            chunk_frames = max(256, cfg.rate // 25)  # ~40 ms per chunk
            chunk_dur = float(chunk_frames) / float(max(8000, cfg.rate))
            phase = 0.0
            t0 = self._start_ts
            frames_sent = 0
            target_frames = int(cfg.duration_s * cfg.rate) if cfg.duration_s > 0.0 else 0

            while not self._stop_event.is_set():
                if target_frames > 0 and frames_sent >= target_frames:
                    break
                cur_frames = chunk_frames
                if target_frames > 0:
                    cur_frames = min(cur_frames, target_frames - frames_sent)

                with self._lock:
                    freq = self._freq_hz
                    gain = self._gain_db

                pcm_bytes, phase = generate_sine_chunk(
                    phase, cur_frames, cfg.rate, cfg.channels, cfg.fmt, freq, gain
                )
                if proc.stdin is None:
                    raise RuntimeError("Playback stdin closed unexpectedly")
                proc.stdin.write(pcm_bytes)
                proc.stdin.flush()

                frames_sent += cur_frames
                levels = analyze_pcm_chunk(pcm_bytes, cfg.fmt, cfg.channels)
                elapsed = float(frames_sent) / float(cfg.rate)
                self._update_meters(
                    levels,
                    cur_frames,
                    len(pcm_bytes),
                    f"Playing {freq:.0f} Hz @ {gain:.0f} dBFS • {elapsed:04.1f}s",
                )

                # Pace generator close to real-time playback so VU & Stop/sliders stay responsive.
                next_due = t0 + (float(frames_sent) / float(cfg.rate)) - chunk_dur * 0.5
                wait_s = next_due - time.monotonic()
                if wait_s > 0.0:
                    self._stop_event.wait(min(wait_s, 0.2))

            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            rc, err_txt = self._finish_proc(proc)
            stopped_by_user = self._stop_event.is_set()
            elapsed_s = float(frames_sent) / float(max(8000, cfg.rate))
            if not stopped_by_user and rc != 0:
                ok = False
                msg = f"Playback error (rc={rc}): {err_txt or 'aplay failed'}"
            else:
                msg = f"Played {elapsed_s:.1f}s sine on {cfg.alsa_dev}"
        except (BrokenPipeError, OSError, RuntimeError) as exc:
            stopped_by_user = self._stop_event.is_set()
            if proc is not None and not stopped_by_user:
                try:
                    proc.terminate()
                except OSError:
                    pass
            rc, err_txt = self._finish_proc(proc)
            if stopped_by_user:
                elapsed_s = float(self._frames_processed) / float(max(8000, cfg.rate))
                msg = f"Played {elapsed_s:.1f}s sine on {cfg.alsa_dev}"
            else:
                ok = False
                detail = err_txt or str(exc)
                msg = f"Playback failed on {cfg.alsa_dev}: {detail}"
        finally:
            self._notify_done(ok, msg)

    def _run_capture(self) -> None:
        cfg = self.config
        out_path = os.path.expanduser((cfg.capture_path or "").strip())
        if not out_path:
            out_path = os.path.expanduser(f"~/sof-ucm-card{cfg.card_id}-pcm{cfg.device_id}.wav")

        parent = os.path.dirname(os.path.abspath(out_path))
        if parent:
            os.makedirs(parent, exist_ok=True)

        cmd = (
            f"exec arecord -q -D {shlex.quote(cfg.alsa_dev)} "
            f"-f {shlex.quote(cfg.fmt)} -r {int(cfg.rate)} -c {int(cfg.channels)} "
            f"-t raw -B 100000 -"
        )

        proc: Optional[subprocess.Popen] = None
        wav_file: Optional[wave.Wave_write] = None
        ok = True
        msg = "Capture stopped."
        samp_bytes = sample_width_bytes(cfg.fmt)
        frame_bytes = samp_bytes * max(1, cfg.channels)
        chunk_bytes = max(frame_bytes, (cfg.rate // 25) * frame_bytes)
        pending = bytearray()

        try:
            wav_file = wave.open(out_path, "wb")
            wav_file.setnchannels(max(1, cfg.channels))
            wav_file.setsampwidth(samp_bytes)
            wav_file.setframerate(max(8000, cfg.rate))

            proc = self.transport.popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            with self._lock:
                self._proc = proc
                self._start_ts = time.monotonic()

            target_frames = int(cfg.duration_s * cfg.rate) if cfg.duration_s > 0.0 else 0
            frames_captured = 0

            while not self._stop_event.is_set():
                if proc.stdout is None:
                    break
                if hasattr(proc.stdout, "read1"):
                    raw = proc.stdout.read1(chunk_bytes)
                else:
                    raw = proc.stdout.read(chunk_bytes)
                if not raw:
                    break
                pending.extend(raw)
                usable = (len(pending) // frame_bytes) * frame_bytes
                if usable <= 0:
                    continue
                block = bytes(pending[:usable])
                del pending[:usable]

                n_frames = usable // frame_bytes
                if target_frames > 0 and frames_captured + n_frames > target_frames:
                    keep_frames = max(0, target_frames - frames_captured)
                    block = block[: keep_frames * frame_bytes]
                    n_frames = keep_frames
                if n_frames <= 0:
                    break

                wav_file.writeframes(block)
                frames_captured += n_frames
                levels = analyze_pcm_chunk(block, cfg.fmt, cfg.channels)
                elapsed = float(frames_captured) / float(max(8000, cfg.rate))
                kb = float(self._bytes_processed + len(block)) / 1024.0
                self._update_meters(
                    levels,
                    n_frames,
                    len(block),
                    f"Capturing {elapsed:04.1f}s ({kb:.0f} KB) -> {os.path.basename(out_path)}",
                )
                if target_frames > 0 and frames_captured >= target_frames:
                    break

            target_reached = target_frames > 0 and frames_captured >= target_frames
            if (self._stop_event.is_set() or target_reached) and proc is not None:
                try:
                    proc.terminate()
                except OSError:
                    pass

            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            rc, err_txt = self._finish_proc(proc)

            stopped_cleanly = self._stop_event.is_set() or target_reached
            elapsed_s = float(frames_captured) / float(max(8000, cfg.rate))
            kb_total = float(self._bytes_processed) / 1024.0
            if frames_captured == 0 and (rc != 0 or err_txt):
                ok = False
                msg = f"Capture failed on {cfg.alsa_dev}: {err_txt or f'arecord rc={rc}'}"
            elif not stopped_cleanly and rc != 0:
                ok = False
                msg = f"Capture error (rc={rc}): {err_txt or 'arecord failed'}"
            else:
                msg = f"Captured {elapsed_s:.1f}s ({kb_total:.0f} KB) to {out_path}"
        except Exception as exc:
            stopped_by_user = self._stop_event.is_set()
            if proc is not None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            _rc, err_txt = self._finish_proc(proc)
            if not stopped_by_user:
                ok = False
                msg = f"Capture failed on {cfg.alsa_dev}: {err_txt or exc}"
        finally:
            if wav_file is not None:
                try:
                    wav_file.close()
                except Exception:
                    pass
            # Remove empty 44-byte file on fatal open error before any frames arrived
            if not ok and self._frames_processed == 0 and os.path.isfile(out_path):
                try:
                    os.unlink(out_path)
                except OSError:
                    pass
            self._notify_done(ok, msg)
