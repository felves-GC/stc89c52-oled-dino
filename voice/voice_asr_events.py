#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline dino voice control: energy-event-gated SenseVoice-Small ASR.

Final public mode: ``--emit mcu``. Accepted voice events are mapped to semantic
virtual-key commands and POSTed to the local mirror server, which is the sole
owner of the serial port. The default remains a side-effect-free dry-run.

Pipeline (offline WAV replay and live MME capture share the same gate/decoder):
    MME raw input (44.1 kHz mono, 32 ms blocks -- never WASAPI shared)
      -> causal 10 ms RMS energy event gate
         threshold > -42 dBFS (configurable), merge gaps <= 80 ms,
         keep events >= 100 ms; clip = 50 ms before .. 100 ms after the event
      -> SenseVoice-Small int8 (zh, use_itn=False, CPU, 4 threads, loaded once)
      -> one decode per energy event, at most one semantic command per event
      -> default dry-run log; ``--emit key1`` explicitly injects one real
         keyboard main-row '1' via win_key1.SendInput (optional legacy test,
         not used by the desktop dino voice-control shortcut);
         ``--emit mcu`` posts one K1_TAP to the local mirror bridge, which
         writes a single 'K' byte to the MCU UART as a virtual K1 press.
         No observer hook / direct serial port / keyboard injection is used
         in mcu mode. The final project uses only ``--emit mcu``.

The gate deliberately does NOT use a time cooldown to fuse events: event
boundaries come from the audio energy only. Repeated tokens inside one event
(e.g. "跳跳" produced by the model for one short syllable) still map to at
most one command. Do not run two live voice-control instances together:
both would open the microphone.
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import os
import queue
import re
import statistics
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np
import sherpa_onnx

HERE = Path(__file__).resolve().parent
DEFAULT_SENSE_DIR = Path(os.environ.get(
    "SENSEVOICE_MODEL_DIR",
    HERE.parent / "models" / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
))
TAG_RE = re.compile(r"<\|[^|>]*\|>")


# --------------------------------------------------------------------------- logging
class Log:
    def __init__(self, path: str | None = None):
        self._fp = None
        self.quiet = False
        if path:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            self._fp = open(p, "w", encoding="utf-8", buffering=1)

    def say(self, text: str = "", console: bool | None = None) -> None:
        # In quiet console mode (live key1) only explicitly flagged lines are
        # printed; the complete diagnostic stream still goes to the log file.
        show = (not self.quiet) if console is None else bool(console)
        if show:
            print(text, flush=True)
        if self._fp is not None:
            self._fp.write(text + "\n")

    def close(self) -> None:
        if self._fp is not None:
            self._fp.close()
            self._fp = None


class Jsonl:
    def __init__(self, path: str | None = None):
        self._fp = None
        if path:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            self._fp = open(p, "w", encoding="utf-8", buffering=1)

    def write(self, obj: dict) -> None:
        if self._fp is not None:
            self._fp.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self._fp.flush()

    def close(self) -> None:
        if self._fp is not None:
            self._fp.close()
            self._fp = None


def setup_console() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def set_console_title(title: str) -> None:
    try:
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW(title)
    except Exception:
        pass


# --------------------------------------------------------------------------- audio utilities
def load_wav(path: str | Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise SystemExit("only 16-bit PCM WAV is supported: %s" % path)
        sr = w.getframerate()
        ch = w.getnchannels()
        raw = w.readframes(w.getnframes())
    x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return np.ascontiguousarray(x, dtype=np.float32), sr


def pick_input_device(requested_idx: int | None, wanted: str, exclude: str, log: Log):
    import sounddevice as sd
    devs = sd.query_devices()
    hostapis = sd.query_hostapis()
    if requested_idx is not None:
        dev = devs[requested_idx]
        if dev["max_input_channels"] < 1:
            raise SystemExit("device %d has no input channels" % requested_idx)
        return requested_idx, dev, hostapis[dev["hostapi"]]["name"]
    cands = []
    for idx, dev in enumerate(devs):
        if dev["max_input_channels"] < 1:
            continue
        name = dev["name"]
        if wanted.lower() not in name.lower():
            continue
        if exclude and exclude.lower() in name.lower():
            continue
        api = hostapis[dev["hostapi"]]["name"]
        # Real-device finding: WASAPI shared distorted speech; MME raw input worked.
        pri = 0 if api == "MME" else (1 if "DirectSound" in api else 2)
        cands.append((pri, idx, dev, api))
    if not cands:
        for idx, dev in enumerate(devs):
            if dev["max_input_channels"] > 0:
                log.say("  [%2d] %-46s api=%s" % (idx, dev["name"], hostapis[dev["hostapi"]]["name"]))
        raise SystemExit("no capture device name matches %r (excluding %r); pass --device N" % (wanted, exclude))
    cands.sort(key=lambda x: x[0])
    _, idx, dev, api = cands[0]
    return idx, dev, api


# --------------------------------------------------------------------------- causal gate
class EnergyEventGate:
    """Causal streaming version of the offline energy-event protocol.

    Frames are consecutive non-overlapping windows of ``frame_ms`` (10 ms).
    A frame is active when its RMS dBFS is strictly above ``threshold_db``.
    Active runs whose gap is <= ``merge_frames`` belong to one event.
    To finalise an event the gate waits for enough trailing inactive frames:
    max(merge_frames + 1, post_frames), i.e. it both proves the gap is too
    large to merge and has collected the post-padding samples for the clip.
    Only groups whose first-active..last-active span is >= min_dur_ms are
    decoded. One event -> one decode -> at most one command.
    """

    def __init__(self, sr: int, frame_ms: float = 10.0, threshold_db: float = -42.0,
                 merge_gap_ms: float = 80.0, min_dur_ms: float = 100.0,
                 pre_ms: float = 50.0, post_ms: float = 100.0):
        self.sr = int(sr)
        self.frame_ms = float(frame_ms)
        self.threshold_db = float(threshold_db)
        self.merge_gap_ms = float(merge_gap_ms)
        self.min_dur_ms = float(min_dur_ms)
        self.pre_ms = float(pre_ms)
        self.post_ms = float(post_ms)
        self.frame_len = int(round(self.sr * self.frame_ms / 1000.0))
        if self.frame_len <= 0:
            raise SystemExit("invalid frame length")
        self.frame_actual_ms = 1000.0 * self.frame_len / self.sr
        self.merge_frames = int(round(self.merge_gap_ms / self.frame_ms))
        self.min_frames = int(round(self.min_dur_ms / self.frame_ms))
        self.pre_frames = int(round(self.pre_ms / self.frame_ms))
        self.post_frames = int(round(self.post_ms / self.frame_ms))
        self.close_after_silent = max(self.merge_frames + 1, self.post_frames)
        if self.close_after_silent <= 0:
            raise SystemExit("gate would never close an event")
        self._pending = np.zeros(0, dtype=np.float32)
        self._history: collections.deque = collections.deque(maxlen=max(0, self.pre_frames))
        self._next_frame = 0
        self._total_input = 0
        self._open: dict | None = None
        self.groups_total = 0
        self.short_dropped = 0

    @staticmethod
    def db_from_rms(sq_mean: float) -> float:
        return -120.0 if sq_mean <= 1e-12 else 10.0 * math.log10(sq_mean)

    def feed(self, samples: np.ndarray, recv_time: float | None = None) -> list[dict]:
        """Consume any number of mono float32 samples; return newly finalised events.

        ``recv_time`` is the perf_counter() wall time at which the capture thread
        finished receiving this block. It lets the gate estimate the wall-clock
        end of each 10 ms frame for true live latency measurement. When it is
        None (offline WAV replay) frame times are simply the audio timestamps.
        """
        x = np.ascontiguousarray(samples, dtype=np.float32).reshape(-1)
        if x.size == 0:
            return []
        self._total_input += int(x.size)
        if self._pending.size:
            self._pending = np.concatenate((self._pending, x))
        else:
            self._pending = x.copy()
        out: list[dict] = []
        while self._pending.size >= self.frame_len:
            frame = self._pending[:self.frame_len].copy()
            self._pending = self._pending[self.frame_len:].copy()
            idx = self._next_frame
            self._next_frame += 1
            end_sample = (idx + 1) * self.frame_len
            if recv_time is None:
                wall_end = end_sample / float(self.sr)
            else:
                remaining = max(0, self._total_input - end_sample)
                wall_end = recv_time - remaining / float(self.sr)
            self._process_frame(frame, idx, wall_end, out)
        return out

    def _process_frame(self, frame: np.ndarray, idx: int, wall_end: float, out: list[dict]) -> None:
        seg = frame.astype(np.float64)
        db = self.db_from_rms(float(np.mean(seg * seg)))
        active = db > self.threshold_db
        o = self._open
        if o is None:
            if active:
                hist = list(self._history)
                self._open = {
                    "start_idx": idx, "last_active": idx, "last_active_wall": wall_end,
                    "frames": hist + [frame], "base_idx": idx - len(hist),
                    "trailing": 0, "peak_db": db,
                }
        else:
            gap = idx - (o["last_active"] + 1)
            if active:
                if gap <= self.merge_frames:
                    o["frames"].append(frame)
                    o["last_active"] = idx
                    o["last_active_wall"] = wall_end
                    o["trailing"] = 0
                    if db > o["peak_db"]:
                        o["peak_db"] = db
                else:
                    # A new group started after too long a gap: close previous now.
                    self._finish(out)
                    hist = list(self._history)
                    self._open = {
                        "start_idx": idx, "last_active": idx, "last_active_wall": wall_end,
                        "frames": hist + [frame], "base_idx": idx - len(hist),
                        "trailing": 0, "peak_db": db,
                    }
            else:
                o["frames"].append(frame)
                o["trailing"] += 1
                if o["trailing"] >= self.close_after_silent:
                    self._finish(out)
        # History always holds the frames strictly before the next frame to arrive.
        self._history.append(frame)

    def _finish(self, out: list[dict]) -> None:
        o = self._open
        self._open = None
        if o is None:
            return
        detected = time.perf_counter()
        self.groups_total += 1
        base = int(o["base_idx"])
        start_idx = int(o["start_idx"])
        end_excl = int(o["last_active"]) + 1
        span_frames = end_excl - start_idx
        span_ms = span_frames * self.frame_actual_ms
        valid = (span_ms + 1e-9) >= self.min_dur_ms
        pre_available = start_idx - base
        base_frames = end_excl - base
        trailing_available = len(o["frames"]) - base_frames
        wanted = base_frames + self.post_frames
        take = min(len(o["frames"]), wanted)
        clip = np.concatenate(o["frames"][:take]).astype(np.float32, copy=False) if take > 0 else np.zeros(0, dtype=np.float32)
        rec = {
            "valid": bool(valid),
            "start_frame": start_idx, "end_frame_excl": end_excl,
            "start_sec": start_idx * self.frame_len / float(self.sr),
            "end_sec": end_excl * self.frame_len / float(self.sr),
            "dur_ms": span_ms,
            "peak_db": float(o["peak_db"]),
            "peak_dbfs": float(o["peak_db"]),
            "clip_start_sec": base * self.frame_len / float(self.sr),
            "clip_end_sec": (base + take) * self.frame_len / float(self.sr),
            "clip_samples": int(clip.size),
            "clip": clip,
            "pre_frames_available": int(pre_available),
            "post_frames_available": int(trailing_available),
            "post_frames_requested": int(self.post_frames),
            "post_pad_short": bool(trailing_available < self.post_frames),
            "last_active_wall": float(o["last_active_wall"]),
            "detected_mono": float(detected),
            "trailing_at_close_ms": float(o["trailing"] * self.frame_actual_ms),
        }
        if not valid:
            self.short_dropped += 1
        out.append(rec)


# --------------------------------------------------------------------------- model
def make_sensevoice(model_dir: Path, threads: int, language: str, log: Log):
    model = model_dir / "model.int8.onnx"
    tokens = model_dir / "tokens.txt"
    if not model.is_file() or model.stat().st_size < 200_000_000 or not tokens.is_file():
        raise SystemExit("SenseVoice-Small int8 model files missing/incomplete in %s" % model_dir)
    t0 = time.perf_counter()
    rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model), tokens=str(tokens), num_threads=int(threads),
        language=language, use_itn=False, provider="cpu")
    dt = time.perf_counter() - t0
    log.say("[MODEL] SenseVoice-Small int8 | %s | language=%s use_itn=False threads=%d | loaded once in %.3fs"
            % (model_dir.name, language, threads, dt))
    return rec, dt


def decode_event(rec, clip: np.ndarray, sr: int, keyword: str) -> dict:
    t0 = time.perf_counter()
    stream = rec.create_stream()
    stream.accept_waveform(int(sr), np.ascontiguousarray(clip, dtype=np.float32))
    rec.decode_stream(stream)
    t1 = time.perf_counter()
    r = stream.result
    raw_text = str(getattr(r, "text", "") or "")
    text = TAG_RE.sub("", raw_text).strip()
    tokens = [str(t) for t in (getattr(r, "tokens", []) or [])]
    pure = bool(tokens) and all(t == keyword for t in tokens)
    exact = (text == keyword)
    contains = (keyword in text) or (keyword in tokens)
    return {"text": text, "raw_text": raw_text, "tokens": tokens, "pure": bool(pure),
            "exact": bool(exact), "contains_keyword": bool(contains),
            "infer_s": t1 - t0, "decode_t0": t0, "decode_t1": t1,
            "lang": str(getattr(r, "lang", "") or ""), "event_tag": str(getattr(r, "event", "") or "")}


KNOWN_MCU_COMMANDS = ("K1_TAP", "K1_DOUBLE_TAP", "K2_PULSE", "K4_TOGGLE", "AUTO_OFF")
DEFAULT_DOUBLE_GAP_MS = 80.0


def parse_strict_keywords(spec: str | None) -> set[str]:
    """Comma-separated aliases that accept only pure or exact whole-event transcripts."""
    if not spec:
        return set()
    return {part.strip() for part in str(spec).replace("，", ",").split(",") if part.strip()}


def parse_command_map(spec: str | None, keyword: str, command: str) -> list[tuple[str, str]]:
    """Parse optional --command-map "跳=K1_TAP,飞=K1_DOUBLE_TAP".

    Without a map, keep the original single --keyword/--command behavior.
    Order is priority when one transcript contains more than one keyword.
    """
    if not spec:
        return [(keyword, command)]
    items: list[tuple[str, str]] = []
    seen = set()
    for part in str(spec).replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        sep = "=" if "=" in part else ("：" if "：" in part else (":" if ":" in part else None))
        if sep is None:
            raise ValueError("bad entry %r (expected 关键词=命令)" % part)
        kw, cmd = part.split(sep, 1)
        kw, cmd = kw.strip(), cmd.strip()
        if not kw or not cmd:
            raise ValueError("bad entry %r (empty keyword or command)" % part)
        if kw in seen:
            raise ValueError("duplicate keyword %r" % kw)
        seen.add(kw)
        items.append((kw, cmd))
    if not items:
        raise ValueError("empty command map")
    return items


# --------------------------------------------------------------------------- runner
class Runner:
    def __init__(self, args, gate: EnergyEventGate, recognizer, mode: str, log: Log, jsonl: Jsonl):
        self.args = args
        self.gate = gate
        self.rec = recognizer
        self.mode = mode  # "wav" | "live"
        self.log = log
        self.jsonl = jsonl
        self.emit = args.emit
        self.keyword = args.keyword
        self.command = args.command
        self.commands = parse_command_map(getattr(args, "command_map", None), args.keyword, args.command)
        self.strict_keywords = parse_strict_keywords(getattr(args, "strict_keywords", None))
        unknown_strict = self.strict_keywords - {kw for kw, _cmd in self.commands}
        if unknown_strict:
            raise ValueError("strict keyword(s) not in command map: %s" % ", ".join(sorted(unknown_strict)))
        self.rule = args.accept_rule
        self.seq = 0
        self.stats = {"decoded": 0, "nonempty": 0, "contains": 0, "pure": 0, "exact": 0, "accepted": 0,
                      "sent_requests": 0, "send_ok": 0, "send_fail": 0, "infer": [], "latency": [],
                      "decision_latency": [], "detect_latency": []}

    def _accepted(self, res: dict) -> bool:
        if self.rule == "loose":
            return res["contains_keyword"]
        if self.rule == "pure":
            return res["pure"]
        return res["exact"]

    def _keyword_results(self, res: dict) -> list[dict]:
        """Evaluate every configured keyword against one decoded transcript."""
        text = res.get("text", "")
        tokens = res.get("tokens") or []
        out = []
        for kw, cmd in self.commands:
            pure = bool(tokens) and all(t == kw for t in tokens)
            exact = (text == kw)
            contains = (kw in text) or (kw in tokens)
            strict = kw in self.strict_keywords
            if strict:
                # Homophone fallback aliases (掉/调/废/非) only fire when the
                # whole sound event is that single character, so normal words
                # like 空调/调整/非常/忘掉 do not trigger jumps or flight.
                ok = bool(pure or exact)
            elif self.rule == "loose":
                ok = contains
            elif self.rule == "pure":
                ok = pure
            else:
                ok = exact
            out.append({"keyword": kw, "command": cmd, "strict": bool(strict), "pure": bool(pure), "exact": bool(exact),
                        "contains_keyword": bool(contains), "accepted": bool(ok)})
        return out

    def handle(self, ev: dict) -> None:
        if not ev["valid"]:
            self.log.say("[SHORT] audio %.3f-%.3fs dur=%.1fms < min_dur=%.1fms -> dropped before ASR"
                         % (ev["start_sec"], ev["end_sec"], ev["dur_ms"], self.args.min_dur_ms))
            self.jsonl.write({"kind": "short_dropped", "mode": self.mode, "audio_start_s": round(ev["start_sec"], 4),
                              "audio_end_s": round(ev["end_sec"], 4), "dur_ms": round(ev["dur_ms"], 2)})
            return
        self.seq += 1
        seq = self.seq
        st = self.stats
        st["decoded"] += 1
        self.log.say("[GATE #%02d] audio %.3f-%.3fs | dur=%.0fms peak=%.1fdBFS | clip %.3f-%.3fs (%d samples)%s"
                     % (seq, ev["start_sec"], ev["end_sec"], ev["dur_ms"], ev["peak_db"], ev["clip_start_sec"],
                        ev["clip_end_sec"], ev["clip_samples"],
                        " | WARN post padding shorter than requested" if ev["post_pad_short"] else ""))
        res = decode_event(self.rec, ev["clip"], self.gate.sr, self.keyword)
        keyword_results = self._keyword_results(res)
        matched = [k for k in keyword_results if k["accepted"]]
        accepted = bool(matched)
        chosen = matched[0] if accepted else None
        chosen_keyword = chosen["keyword"] if chosen else self.keyword
        chosen_command = chosen["command"] if chosen else None
        # For one keyword these are identical to decode_event's legacy values;
        # with a map they mean "any configured keyword matched".
        res["pure"] = any(k["pure"] for k in keyword_results)
        res["exact"] = any(k["exact"] for k in keyword_results)
        res["contains_keyword"] = any(k["contains_keyword"] for k in keyword_results)
        st["infer"].append(res["infer_s"])
        if res["text"]:
            st["nonempty"] += 1
        if res["contains_keyword"]:
            st["contains"] += 1
        if res["pure"]:
            st["pure"] += 1
        if res["exact"]:
            st["exact"] += 1
        tokens_disp = " ".join(res["tokens"]) if res["tokens"] else "-"
        rec = {
            "kind": "event", "seq": seq, "mode": self.mode, "emit": self.emit,
            "audio_start_s": round(ev["start_sec"], 4), "audio_end_s": round(ev["end_sec"], 4),
            "dur_ms": round(ev["dur_ms"], 2), "peak_dbfs": round(ev["peak_db"], 2),
            "clip_start_s": round(ev["clip_start_sec"], 4), "clip_end_s": round(ev["clip_end_sec"], 4),
            "post_frames_available": ev["post_frames_available"], "post_pad_short": ev["post_pad_short"],
            "text": res["text"], "raw_text": res["raw_text"], "tokens": res["tokens"],
            "pure": res["pure"], "exact": res["exact"], "contains_keyword": res["contains_keyword"],
            "accept_rule": self.rule, "keyword": chosen_keyword,
            "keywords": [kw for kw, _cmd in self.commands],
            "strict_keywords": sorted(self.strict_keywords),
            "command_map": [{"keyword": kw, "command": cmd} for kw, cmd in self.commands],
            "matched_keywords": [k["keyword"] for k in matched],
            "keyword_results": keyword_results,
            "accepted": bool(accepted),
            "command": chosen_command,
            "infer_ms": round(res["infer_s"] * 1000.0, 3),
            "lang": res["lang"], "event_tag": res["event_tag"],
        }
        if self.mode == "wav":
            # Offline virtual clock: event end + post padding + measured model time.
            offline_at = ev["end_sec"] + self.args.post_ms / 1000.0 + res["infer_s"]
            offline_ms = (offline_at - ev["end_sec"]) * 1000.0
            rec["offline_emit_at_s"] = round(offline_at, 4)
            rec["offline_est_end_to_emit_ms"] = round(offline_ms, 2)
            tag = "ACCEPT" if accepted else "REJECT"
            self.log.say("[%s #%02d] %s | infer=%.1fms | tokens=[%s] pure=%s exact=%s | offline_est_end->emit=%.1fms%s"
                         % (tag, seq, repr(res["text"]), res["infer_s"] * 1000.0, tokens_disp, res["pure"],
                            res["exact"], offline_ms, "" if accepted else " | reason=" + (
                                "empty transcript" if not res["text"] else "rule %s not met" % self.rule)))
            if accepted:
                st["accepted"] += 1
                self.log.say("    -> command=%s keyword=%s [dry-run / WAV replay never injects keys]" % (chosen_command, chosen_keyword))
        else:
            # ---- live output path
            t_emit0 = time.perf_counter()
            sent = 0
            ok = None
            mcu_detail = None
            mcu_ms = None
            mcu_endpoint = getattr(self.args, "mcu_url", None)
            if accepted:
                if self.emit == "key1":
                    sent = int(win_key1.send_key_one())
                    ok = (sent == 2)
                    st["sent_requests"] += 1
                    if ok:
                        st["send_ok"] += 1
                    else:
                        st["send_fail"] += 1
                elif self.emit == "mcu":
                    # One accepted voice event -> one semantic command. K1_TAP = one
                    # K POST; K1_DOUBLE_TAP = two K POSTs ~double_gap_ms apart;
                    # K2_PULSE = one C POST (firmware auto-releases K2 after ~1 s);
                    # K4_TOGGLE = one A POST (firmware toggles auto_mode like K4);
                    # AUTO_OFF = one M POST (firmware forces auto_mode=0, idempotent).
                    # No path retries an uncertain/failed request.
                    if chosen_command == "K1_DOUBLE_TAP":
                        gap_ms = getattr(self.args, "double_gap_ms", mcu_k1.DEFAULT_DOUBLE_GAP_MS)
                        ok, sent, mcu_detail, mcu_ms = mcu_k1.send_double_tap(mcu_endpoint, gap_ms=gap_ms)
                    elif chosen_command == "K1_TAP":
                        ok, mcu_detail, mcu_ms = mcu_k1.send_k1(mcu_endpoint)
                        sent = 1 if ok else 0
                    elif chosen_command == "K2_PULSE":
                        mcu_endpoint = getattr(self.args, "mcu_k2_url", mcu_k1.DEFAULT_K2_URL)
                        ok, mcu_detail, mcu_ms = mcu_k1.send_k2(mcu_endpoint)
                        sent = 1 if ok else 0
                    elif chosen_command == "K4_TOGGLE":
                        mcu_endpoint = getattr(self.args, "mcu_k4_url", mcu_k1.DEFAULT_K4_URL)
                        ok, mcu_detail, mcu_ms = mcu_k1.send_k4(mcu_endpoint)
                        sent = 1 if ok else 0
                    elif chosen_command == "AUTO_OFF":
                        mcu_endpoint = getattr(self.args, "mcu_manual_url", mcu_k1.DEFAULT_MANUAL_URL)
                        ok, mcu_detail, mcu_ms = mcu_k1.send_manual(mcu_endpoint)
                        sent = 1 if ok else 0
                    else:
                        ok, sent, mcu_detail, mcu_ms = False, 0, "unknown_command", 0.0
                    st["sent_requests"] += 1
                    if ok:
                        st["send_ok"] += 1
                    else:
                        st["send_fail"] += 1
            t_emit1 = time.perf_counter()
            end_to_output_ms = (t_emit1 - ev["last_active_wall"]) * 1000.0
            detect_to_output_ms = (t_emit1 - ev["detected_mono"]) * 1000.0
            end_to_detect_ms = (ev["detected_mono"] - ev["last_active_wall"]) * 1000.0
            rec["end_to_detect_ms"] = round(end_to_detect_ms, 2)
            rec["detect_to_output_ms"] = round(detect_to_output_ms, 2)
            rec["end_to_output_ms"] = round(end_to_output_ms, 2)
            rec["send_count"] = sent
            rec["send_ok"] = ok
            if self.emit == "mcu" and accepted:
                rec["mcu_bridge_ms"] = round(mcu_ms, 3)
                rec["mcu_detail"] = mcu_detail
                rec["mcu_url"] = mcu_endpoint
            if accepted:
                st["accepted"] += 1
                st["latency"].append(end_to_output_ms)
                st["detect_latency"].append(end_to_detect_ms)
                self.log.say("[RESULT #%02d] ACCEPT text=%r tokens=[%s] pure=%s exact=%s contains=%s rule=%s | infer=%.1fms"
                             % (seq, res["text"], tokens_disp, res["pure"], res["exact"], res["contains_keyword"],
                                self.rule, res["infer_s"] * 1000.0))
                if self.emit == "key1":
                    self.log.say("[VOICE->KEY1 #%02d] keyword=%s command=%s | end->key=%.1fms (last_voiced->detected=%.1fms, detected->sent=%.1fms) | infer=%.1fms | SendInput sent=%d ok=%s | send_ok=%d/%d"
                                 % (seq, chosen_keyword, chosen_command, end_to_output_ms, end_to_detect_ms,
                                    detect_to_output_ms, res["infer_s"] * 1000.0, sent, ok, st["send_ok"], st["sent_requests"]),
                                 console=True)
                elif self.emit == "mcu":
                    self.log.say("[VOICE->MCU #%02d] keyword=%s command=%s | end->mcu=%.1fms (last_voiced->detected=%.1fms, detected->sent=%.1fms) | infer=%.1fms | bridge ok=%s detail=%s taps=%d http=%.2fms | mcu_ok=%d/%d"
                                 % (seq, chosen_keyword, chosen_command, end_to_output_ms, end_to_detect_ms,
                                    detect_to_output_ms, res["infer_s"] * 1000.0, bool(ok), mcu_detail,
                                    sent, mcu_ms if mcu_ms is not None else -1.0, st["send_ok"], st["sent_requests"]),
                                 console=True)
                else:
                    self.log.say("[VOICE->DRY-RUN #%02d] keyword=%s command=%s | end->decision=%.1fms (last_voiced->detected=%.1fms, detected->logged=%.1fms) | infer=%.1fms"
                                 % (seq, chosen_keyword, chosen_command, end_to_output_ms, end_to_detect_ms,
                                    detect_to_output_ms, res["infer_s"] * 1000.0))
            else:
                st["decision_latency"].append(end_to_output_ms)
                reason = "empty transcript" if not res["text"] else ("rule %s not met" % self.rule)
                self.log.say("[RESULT #%02d] REJECT text=%r tokens=[%s] pure=%s exact=%s contains=%s rule=%s | reason=%s | infer=%.1fms | end->decision=%.1fms"
                             % (seq, res["text"], tokens_disp, res["pure"], res["exact"], res["contains_keyword"],
                                self.rule, reason, res["infer_s"] * 1000.0, end_to_output_ms))
        self.jsonl.write(rec)

    def summary(self, extra: dict | None = None) -> dict:
        st = self.stats
        inf = st["infer"]
        summary = {"kind": "summary", "mode": self.mode, "emit": self.emit, "accept_rule": self.rule,
                   "keyword": self.keyword, "command": self.command,
                   "strict_keywords": sorted(self.strict_keywords),
                   "command_map": [{"keyword": kw, "command": cmd} for kw, cmd in self.commands],
                   "config": {"threshold_db": self.args.threshold_db, "frame_ms": self.args.frame_ms,
                              "merge_gap_ms": self.args.merge_gap_ms, "min_dur_ms": self.args.min_dur_ms,
                              "pre_ms": self.args.pre_ms, "post_ms": self.args.post_ms,
                              "threads": self.args.threads, "language": self.args.language,
                              "double_gap_ms": getattr(self.args, "double_gap_ms", DEFAULT_DOUBLE_GAP_MS)},
                   "groups_total": self.gate.groups_total, "short_dropped": self.gate.short_dropped,
                   "events_decoded": st["decoded"], "nonempty": st["nonempty"], "contains_keyword": st["contains"],
                   "pure": st["pure"], "exact": st["exact"], "accepted": st["accepted"],
                   "sent_requests": st["sent_requests"], "send_ok": st["send_ok"], "send_fail": st["send_fail"]}
        if inf:
            summary["infer_ms"] = {"total": round(sum(inf) * 1000.0, 2), "mean": round(statistics.mean(inf) * 1000.0, 2),
                                   "median": round(statistics.median(inf) * 1000.0, 2), "max": round(max(inf) * 1000.0, 2)}
        if self.mode == "live":
            lat = st["latency"]
            if lat:
                sl = sorted(lat)
                summary["latency_end_to_output_ms"] = {
                    "n": len(lat), "min": round(min(lat), 2), "mean": round(statistics.mean(lat), 2),
                    "median": round(statistics.median(lat), 2), "max": round(max(lat), 2),
                    "p95": round(sl[min(len(sl) - 1, int(math.ceil(0.95 * len(sl))) - 1)], 2),
                }
            det = st["detect_latency"]
            if det:
                summary["end_to_detected_ms"] = {"mean": round(statistics.mean(det), 2), "min": round(min(det), 2), "max": round(max(det), 2)}
        if extra:
            summary.update(extra)
        self.jsonl.write(summary)
        return summary


def print_summary(log: Log, s: dict) -> None:
    log.say("[SUMMARY] groups=%d short_dropped=%d decoded=%d | nonempty=%d contains_keyword=%d pure=%d exact=%d accepted=%d | send_ok=%d/%d"
            % (s["groups_total"], s["short_dropped"], s["events_decoded"], s["nonempty"], s["contains_keyword"],
               s["pure"], s["exact"], s["accepted"], s["send_ok"], s["sent_requests"]))
    if "infer_ms" in s:
        x = s["infer_ms"]
        log.say("[SUMMARY] model decode only: total=%.2fms mean=%.2fms median=%.2fms max=%.2fms"
                % (x["total"], x["mean"], x["median"], x["max"]))
    if "latency_end_to_output_ms" in s:
        x = s["latency_end_to_output_ms"]
        output_label = {"key1": "SendInput returned", "mcu": "MCU bridge POST returned"}.get(s["emit"], "decision")
        log.say("[SUMMARY] LIVE measured end(last voiced frame)->%s ms: n=%d min=%.1f mean=%.1f median=%.1f max=%.1f p95=%.1f"
                % (output_label, x["n"], x["min"], x["mean"], x["median"], x["max"], x["p95"]))
    if "capture" in s:
        c = s["capture"]
        log.say("[SUMMARY] capture blocks=%d samples=%d short_reads=%d overflows=%d queue_dropped=%d errors=%s capture_wall=%.3fs stream_audio=%.3fs"
                % (c["blocks_recv"], c["samples_recv"], c["short_reads"], c["overflows"], c.get("put_dropped", 0), c["errors"],
                   c.get("wall_s", 0.0), c["samples_recv"] / float(c["rate"]) if c.get("rate") else 0.0))
        log.say("[SUMMARY] capture continuity: drift_vs_wall=%.1fms max_block_gap=%.1fms late_gaps=%d est_missing_blocks=%d continuity_ok=%s"
                % (c.get("continuity_drift_ms", 0.0), c.get("max_gap_ms", 0.0), c.get("gaps_over", 0),
                   c.get("missing_est", 0), c.get("continuity_ok", False)))


# --------------------------------------------------------------------------- WAV replay
def run_wav(args, log: Log, jsonl: Jsonl) -> dict:
    x, sr = load_wav(args.wav)
    gate = EnergyEventGate(sr, frame_ms=args.frame_ms, threshold_db=args.threshold_db,
                           merge_gap_ms=args.merge_gap_ms, min_dur_ms=args.min_dur_ms,
                           pre_ms=args.pre_ms, post_ms=args.post_ms)
    log.say("[WAV] %s | %.2fs | %d Hz mono | offline replay clock = audio seconds | emit forced dry-run"
            % (Path(args.wav).name, len(x) / sr, sr))
    log.say("[GATE] frame=%.2fms (%d samples @ %dHz) active if RMS > %.1f dBFS | merge gaps <= %.0fms (%d frames) | min span >= %.0fms (%d frames) | pre=%.0fms (%d frames) post=%.0fms (%d frames) | close after %d silent frames | NO cooldown"
            % (gate.frame_actual_ms, gate.frame_len, sr, args.threshold_db, args.merge_gap_ms, gate.merge_frames,
               args.min_dur_ms, gate.min_frames, args.pre_ms, gate.pre_frames, args.post_ms, gate.post_frames, gate.close_after_silent))
    log.say("[RULE] accept_rule=%s commands=[%s] strict_whole_event_only=[%s] | one decode + max one command per energy event (first match in map wins)"
            % (args.accept_rule, ", ".join("%s->%s" % pair for pair in parse_command_map(args.command_map, args.keyword, args.command)),
               ", ".join(sorted(parse_strict_keywords(args.strict_keywords)))))
    rec, _ = make_sensevoice(Path(args.model_dir), args.threads, args.language, log)
    runner = Runner(args, gate, rec, "wav", log, jsonl)
    # Feed through the same streaming gate in production-sized blocks, then
    # enough digital silence to flush the causal trailing-silence window.
    block = max(160, int(sr * args.block_ms / 1000.0))
    t_infer0 = time.perf_counter()
    for pos in range(0, len(x), block):
        for ev in gate.feed(x[pos:pos + block]):
            runner.handle(ev)
    tail_frames = gate.close_after_silent + 2
    tail = np.zeros(tail_frames * gate.frame_len, dtype=np.float32)
    for ev in gate.feed(tail):
        runner.handle(ev)
    wall = time.perf_counter() - t_infer0
    summary = runner.summary({"wav": str(Path(args.wav).resolve()), "offline_wall_s": round(wall, 3)})
    print_summary(log, summary)
    return summary


# --------------------------------------------------------------------------- live MME
def run_live(args, log: Log, jsonl: Jsonl) -> dict:
    idx, dev, api = pick_input_device(args.device, args.device_name, args.exclude_name, log)
    rate = int(args.rate or dev["default_samplerate"])
    block = max(160, int(rate * args.block_ms / 1000.0))
    gate = EnergyEventGate(rate, frame_ms=args.frame_ms, threshold_db=args.threshold_db,
                           merge_gap_ms=args.merge_gap_ms, min_dur_ms=args.min_dur_ms,
                           pre_ms=args.pre_ms, post_ms=args.post_ms)
    log.say("[GATE] frame=%.2fms (%d samples @ %dHz) active if RMS > %.1f dBFS | merge gaps <= %.0fms (%d frames) | min span >= %.0fms (%d frames) | pre=%.0fms (%d frames) post=%.0fms (%d frames) | close after %d silent frames | NO cooldown"
            % (gate.frame_actual_ms, gate.frame_len, rate, args.threshold_db, args.merge_gap_ms, gate.merge_frames,
               args.min_dur_ms, gate.min_frames, args.pre_ms, gate.pre_frames, args.post_ms, gate.post_frames, gate.close_after_silent))
    log.say("[RULE] accept_rule=%s commands=[%s] strict_whole_event_only=[%s] | one decode + max one command per energy event (first match in map wins)"
            % (args.accept_rule, ", ".join("%s->%s" % pair for pair in parse_command_map(args.command_map, args.keyword, args.command)),
               ", ".join(sorted(parse_strict_keywords(args.strict_keywords)))))
    rec, _ = make_sensevoice(Path(args.model_dir), args.threads, args.language, log)
    if args.emit == "key1":
        global win_key1
        import win_key1 as _win_key1_module
        win_key1 = _win_key1_module
        log.say("[OUTPUT] emit=key1 -> win_key1.SendInput main-row '1' (VK_1). Observer hook is NOT installed by this script.")
    elif args.emit == "mcu":
        global mcu_k1
        import mcu_k1 as _mcu_k1_module
        mcu_k1 = _mcu_k1_module
        log.say("[OUTPUT] emit=mcu -> one semantic command per accepted event via local mirror bridge: K1_TAP=1 tap POST %s, K1_DOUBLE_TAP=2 taps gap=%.0fms, K2_PULSE=1 crouch pulse POST %s, K4_TOGGLE=1 auto toggle POST %s, AUTO_OFF=1 force-manual POST %s (no keyboard injection, no direct COM port access)"
                % (args.mcu_url, args.double_gap_ms, args.mcu_k2_url, args.mcu_k4_url, args.mcu_manual_url))
    else:
        log.say("[OUTPUT] emit=dry-run -> print only, no key is injected.")
    log.say("[INPUT] [%d] %s | %s | %d Hz mono | block %d samples (%.1fms) | latency=low"
            % (idx, dev["name"], api, rate, block, 1000.0 * block / rate))
    if api != "MME":
        log.say("[WARN] selected host API is %s, not MME; real-device tests require MME raw input." % api)

    recorder = None
    if args.record:
        rp = Path(args.record)
        rp.parent.mkdir(parents=True, exist_ok=True)
        recorder = wave.open(str(rp), "wb")
        recorder.setnchannels(1)
        recorder.setsampwidth(2)
        recorder.setframerate(rate)
        log.say("[REC] %s (exactly the MME float samples heard by the gate)" % rp)

    import sounddevice as sd
    q: queue.Queue = queue.Queue()
    stop = threading.Event()
    ready = threading.Event()
    cap = {"rate": rate, "block": block, "blocks_recv": 0, "samples_recv": 0, "short_reads": 0, "overflows": 0,
           "errors": [], "first_recv_mono": None, "last_recv_mono": None, "put_dropped": 0,
           "max_gap_s": 0.0, "gaps_over": 0, "missing_est": 0, "gap_excess_s": 0.0}

    def capture_loop() -> None:
        try:
            with sd.InputStream(device=idx, channels=1, samplerate=rate, dtype="float32",
                                blocksize=block, latency="low") as mic:
                ready.set()
                while not stop.is_set():
                    data, overflowed = mic.read(block)
                    t_recv = time.perf_counter()
                    raw = np.ascontiguousarray(np.asarray(data, dtype=np.float32).reshape(-1))
                    if overflowed:
                        cap["overflows"] += 1
                    if raw.size != block:
                        cap["short_reads"] += 1
                    if recorder is not None:
                        recorder.writeframes((np.clip(raw, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())
                    cap["blocks_recv"] += 1
                    cap["samples_recv"] += int(raw.size)
                    if cap["first_recv_mono"] is None:
                        cap["first_recv_mono"] = t_recv
                    else:
                        dt = t_recv - cap["last_recv_mono"]
                        if dt > cap["max_gap_s"]:
                            cap["max_gap_s"] = dt
                        expected = block / float(rate)
                        if dt > expected * 1.5:
                            cap["gaps_over"] += 1
                            cap["gap_excess_s"] += dt - expected
                            cap["missing_est"] += max(0, int(round(dt / expected)) - 1)
                    cap["last_recv_mono"] = t_recv
                    try:
                        q.put_nowait((t_recv, raw))
                    except queue.Full:
                        cap["put_dropped"] += 1
        except Exception as exc:  # surfaced in main thread below
            cap["errors"].append(repr(exc))
            ready.set()
        finally:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass

    runner = Runner(args, gate, rec, "live", log, jsonl)
    thread = threading.Thread(target=capture_loop, name="mme-capture", daemon=True)
    thread.start()
    if not ready.wait(5.0):
        log.say("[ERROR] audio stream did not become ready in 5s")
    if cap["errors"]:
        if recorder is not None:
            recorder.close()
        raise SystemExit("audio capture failed: %s" % "; ".join(cap["errors"]))
    log.say("[READY] listening... keyword=%s | threshold %.1f dBFS | frames 10ms | pre/post %.0f/%.0fms | emit=%s | Ctrl+C to stop"
            % (args.keyword, args.threshold_db, args.pre_ms, args.post_ms, args.emit))
    if args.emit in ("key1", "mcu") and not args.verbose_console:
        # Normal use: console reports ONLY accepted keyword -> key events.
        # SHORT spikes / rejected noise still go to --log and --jsonl silently.
        log.quiet = True
    started = time.perf_counter()
    wall_start = time.strftime("%Y-%m-%d %H:%M:%S")
    interrupted = False
    try:
        while True:
            if args.run_seconds and (time.perf_counter() - started) >= args.run_seconds:
                break
            if not thread.is_alive() and q.empty():
                break
            try:
                item = q.get(timeout=0.05)
            except queue.Empty:
                continue
            if item is None:
                break
            t_recv, raw = item
            for ev in gate.feed(raw, recv_time=t_recv):
                runner.handle(ev)
    except KeyboardInterrupt:
        interrupted = True
        log.say("\n[STOP] Ctrl+C received; closing stream...", console=True)
    finally:
        stop.set()
        thread.join(timeout=3.0)
        if recorder is not None:
            recorder.close()
            log.say("[REC] closed %s" % args.record)
    wall_s = time.perf_counter() - started
    if cap["first_recv_mono"] is not None and cap["last_recv_mono"] is not None:
        cap["wall_s"] = round(cap["last_recv_mono"] - cap["first_recv_mono"], 3)
    stream_s = cap["samples_recv"] / float(rate)
    cap["stream_audio_s"] = round(stream_s, 3)
    cap["elapsed_wall_s"] = round(wall_s, 3)
    expected_block_s = block / float(rate)
    # Stream time should equal wall time from first to last block + one block.
    # A significant negative drift means the device starved/dropped samples even
    # if PortAudio did not raise its per-read overflow flag.
    drift_s = (cap.get("wall_s", 0.0) + expected_block_s) - stream_s
    cap["continuity_drift_ms"] = round(drift_s * 1000.0, 1)
    cap["max_gap_ms"] = round(cap["max_gap_s"] * 1000.0, 1)
    cap["continuity_ok"] = bool(cap["errors"] == [] and cap["overflows"] == 0 and cap["short_reads"] == 0
                                and cap["put_dropped"] == 0 and cap["gaps_over"] == 0 and abs(drift_s) <= 0.080
                                and cap["blocks_recv"] > 0)
    for k in ("max_gap_s", "gap_excess_s"):
        cap.pop(k, None)
    cap["put_dropped"] = cap.get("put_dropped", 0)
    if cap["errors"]:
        log.say("[ERROR] capture thread error: %s" % "; ".join(cap["errors"]), console=True)
    log.quiet = False
    summary = runner.summary({"wall_start": wall_start, "wall_stop": time.strftime("%Y-%m-%d %H:%M:%S"),
                              "elapsed_s": round(wall_s, 3), "interrupted": interrupted, "capture": cap})
    print_summary(log, summary)
    if cap["errors"]:
        raise SystemExit(2)
    return summary


# --------------------------------------------------------------------------- CLI
def main() -> None:
    setup_console()
    set_console_title("小恐龙语音控制")
    ap = argparse.ArgumentParser(
        description="Energy-event-gated offline SenseVoice-Small ASR for dino voice control. "
                    "Default dry-run; use --emit mcu for the final voice-to-MCU bridge.")
    ap.add_argument("--emit", choices=("dry-run", "key1", "mcu"), default="dry-run",
                    help="dry-run (default, print only), key1 (old P1 keyboard main-row 1 via SendInput), or mcu (one semantic K1_TAP/K1_DOUBLE_TAP/K2_PULSE command via local mirror bridge)")
    ap.add_argument("--mcu-url", default="http://127.0.0.1:8765/api/virtual-key/k1",
                    help="local mirror-server virtual K1 endpoint used by --emit mcu (default 127.0.0.1:8765)")
    ap.add_argument("--mcu-k2-url", default="http://127.0.0.1:8765/api/virtual-key/k2",
                    help="local mirror-server virtual K2 crouch endpoint used by --emit mcu (default 127.0.0.1:8765)")
    ap.add_argument("--mcu-k4-url", default="http://127.0.0.1:8765/api/virtual-key/k4",
                    help="local mirror-server virtual K4 toggle endpoint used by --emit mcu (default 127.0.0.1:8765)")
    ap.add_argument("--mcu-manual-url", default="http://127.0.0.1:8765/api/virtual-key/manual",
                    help="local mirror-server force-manual endpoint used by --emit mcu (default 127.0.0.1:8765)")
    ap.add_argument("--command-map", default=None,
                    help="optional comma list 关键词=命令, e.g. 跳跃=K1_TAP,起飞=K1_DOUBLE_TAP,缩小=K2_PULSE,无敌=K4_TOGGLE,手动=AUTO_OFF; without it the old single --keyword/--command pair is used")
    ap.add_argument("--strict-keywords", default=None,
                    help="optional comma list of mapped keywords that fire only when the whole event is pure/exact (homophone fallbacks like 掉,调,废,非)")
    ap.add_argument("--double-gap-ms", type=float, default=80.0,
                    help="gap between the two virtual K1 taps for K1_DOUBLE_TAP (default 80 ms, allowed 20..250)")
    ap.add_argument("--verbose-console", action="store_true",
                    help="with --emit key1|mcu, also print SHORT/REJECT/GATE diagnostics to console (default: only accepted keyword->output lines; full diagnostics still go to --log/--jsonl)")
    ap.add_argument("--record", default=None, help="optional WAV path: save raw MME float samples heard by the gate (live only)")
    ap.add_argument("--wav", default=None, help="offline replay a 16-bit PCM WAV through the same streaming gate; read-only dry-run")
    ap.add_argument("--model-dir", default=str(DEFAULT_SENSE_DIR))
    ap.add_argument("--threads", type=int, default=4, help="SenseVoice CPU threads (default 4; 1 also fast enough)")
    ap.add_argument("--language", default="zh")
    ap.add_argument("--keyword", default="跳", help="target keyword (default 跳)")
    ap.add_argument("--accept-rule", choices=("loose", "pure", "exact"), default="loose",
                    help="loose=transcript/tokens contain keyword (recommended); pure=all tokens are keyword; exact=text==keyword. pure/exact are always logged.")
    ap.add_argument("--command", default="K1_TAP")
    ap.add_argument("--threshold-db", type=float, default=-42.0, help="active frame if RMS dBFS > threshold (default -42.0; calibrated for current MME noise floor)")
    ap.add_argument("--frame-ms", type=float, default=10.0)
    ap.add_argument("--merge-gap-ms", type=float, default=80.0)
    ap.add_argument("--min-dur-ms", type=float, default=100.0)
    ap.add_argument("--pre-ms", type=float, default=50.0, help="audio kept before event start (default 50ms)")
    ap.add_argument("--post-ms", type=float, default=100.0, help="audio required after last active frame (default 100ms)")
    ap.add_argument("--block-ms", type=float, default=32.0, help="capture block (default 32ms, same as accepted baseline)")
    ap.add_argument("--device", type=int, default=None)
    ap.add_argument("--device-name", default="Microphone (Realtek")
    ap.add_argument("--exclude-name", default="Array")
    ap.add_argument("--rate", type=int, default=0)
    ap.add_argument("--run-seconds", type=float, default=0.0, help="optional auto-stop after N seconds (0 = run until Ctrl+C); useful for scripted live tests")
    ap.add_argument("--log", default=None, help="optional UTF-8 text log file (same lines as console)")
    ap.add_argument("--jsonl", default=None, help="optional JSONL file with one record per energy event + final summary")
    ap.add_argument("--list-devices", action="store_true")
    args = ap.parse_args()

    if args.list_devices:
        import sounddevice as sd
        print("[DEVICES] capture-capable PortAudio devices:")
        for idx, dev in enumerate(sd.query_devices()):
            if dev["max_input_channels"] > 0:
                print("  [%2d] %-46s in=%d sr=%s api=%s" % (idx, dev["name"], dev["max_input_channels"],
                                                              int(dev["default_samplerate"]), sd.query_hostapis(dev["hostapi"])["name"]))
        return
    if args.threads < 1:
        raise SystemExit("--threads must be >= 1")
    try:
        parsed_commands = parse_command_map(args.command_map, args.keyword, args.command)
    except ValueError as exc:
        raise SystemExit("--command-map invalid: %s" % exc)
    strict_keywords = parse_strict_keywords(args.strict_keywords)
    unknown_strict = strict_keywords - {kw for kw, _cmd in parsed_commands}
    if unknown_strict:
        raise SystemExit("--strict-keywords not present in command map: %s" % ", ".join(sorted(unknown_strict)))
    if not (20.0 <= args.double_gap_ms <= 250.0):
        raise SystemExit("--double-gap-ms must be within 20..250 ms so the second tap stays inside the K1 double-tap window")
    if args.emit == "mcu":
        unknown_cmds = [cmd for _kw, cmd in parsed_commands if cmd not in KNOWN_MCU_COMMANDS]
        if unknown_cmds:
            raise SystemExit("unsupported --emit mcu command(s): %s (supported: %s)"
                             % (", ".join(unknown_cmds), ", ".join(KNOWN_MCU_COMMANDS)))
    if args.wav and args.record:
        raise SystemExit("--record is for live capture only; WAV replay never saves audio")
    if args.wav and args.emit != "dry-run":
        print("[SAFETY] --wav is offline read-only replay: ignoring --emit %s, staying dry-run." % args.emit, flush=True)
        args.emit = "dry-run"
    log = Log(args.log)
    jsonl = Jsonl(args.jsonl)
    global win_key1
    try:
        log.say("=" * 78)
        log.say("voice_asr_events.py | energy-event-gated SenseVoice-Small ASR | offline dino voice control")
        log.say("[NOTE] One accepted sound event emits at most one semantic command. Do not run two live voice-control instances on the microphone.")
        if args.wav:
            run_wav(args, log, jsonl)
        else:
            run_live(args, log, jsonl)
    finally:
        jsonl.close()
        log.close()


win_key1 = None
mcu_k1 = None

if __name__ == "__main__":
    main()
