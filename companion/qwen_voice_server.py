"""Local Xiaozhi WebSocket Voice Server backed by Kaggle Qwen 2.5 32B.

Usage:
    python scripts/qwen_voice_server.py

Connects to ESP32 flashed with hala-qwen-local (ws://<laptop-ip>:8000),
transcribes speech with faster-whisper, queries Kaggle qwen2.5:32b
(with MCP tool support), synthesizes speech with edge-tts, and streams
Opus frames back to the ESP32.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import struct
import time
import urllib.request
from pathlib import Path
from typing import Any

import av
import edge_tts
import numpy as np
import websockets
from faster_whisper import WhisperModel

KAGGLE_BASE_URL = "https://tidy-pigs-add.loca.lt/v1"
KAGGLE_MODEL = "qwen2.5:32b"
CFG_PATH = Path.home() / "Documents" / "Hala-Library" / "_qwen_config.json"


def load_qwen_cfg() -> tuple[str, str]:
    base_url, model = KAGGLE_BASE_URL, KAGGLE_MODEL
    if CFG_PATH.is_file():
        try:
            d = json.loads(CFG_PATH.read_text(encoding="utf-8"))
            base_url = str(d.get("base_url") or base_url).rstrip("/")
            model = str(d.get("model") or model)
        except Exception:
            pass
    return base_url, model


def call_qwen(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    base_url, model = load_qwen_cfg()
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.6,
    }
    if tools:
        body["tools"] = tools
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "bypass-tunnel-reminder": "true",
            "User-Agent": "Hala-Qwen-Server/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def decode_opus_packets_to_pcm16(packets: list[bytes], sample_rate: int = 16000) -> np.ndarray:
    dec = av.CodecContext.create("opus", "r")
    dec.sample_rate = 48000
    dec.layout = "mono"
    dec.open()
    resampler = av.AudioResampler(format="s16", layout="mono", rate=sample_rate)
    chunks: list[np.ndarray] = []
    for pkt_bytes in packets:
        try:
            pkt = av.Packet(pkt_bytes)
            for frame in dec.decode(pkt):
                for rf in resampler.resample(frame):
                    arr = rf.to_ndarray().reshape(-1).astype(np.int16)
                    chunks.append(arr)
        except Exception:
            continue
    return np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.int16)


async def tts_to_opus_packets(text: str, voice: str = "en-US-JennyNeural", frame_ms: int = 20, out_rate: int = 24000) -> tuple[list[bytes], float]:
    comm = edge_tts.Communicate(text, voice)
    mp3_buf = bytearray()
    async for chunk in comm.stream():
        if chunk["type"] == "audio":
            mp3_buf.extend(chunk["data"])
    if not mp3_buf:
        return [], 0.0

    container = av.open(io.BytesIO(bytes(mp3_buf)), format="mp3")
    resampler = av.AudioResampler(format="s16", layout="mono", rate=out_rate)
    pcm_chunks: list[np.ndarray] = []
    for frame in container.decode(audio=0):
        for rf in resampler.resample(frame):
            arr = rf.to_ndarray().reshape(-1).astype(np.int16)
            pcm_chunks.append(arr)
    if not pcm_chunks:
        return [], 0.0
    pcm = np.concatenate(pcm_chunks)

    enc = av.CodecContext.create("libopus", "w")
    enc.sample_rate = out_rate
    enc.layout = "mono"
    enc.format = "s16"
    enc.bit_rate = 32000
    enc.open()

    frame_samples = enc.frame_size or (out_rate * frame_ms // 1000)
    packets: list[bytes] = []
    for off in range(0, len(pcm), frame_samples):
        seg = pcm[off:off + frame_samples]
        if len(seg) < frame_samples:
            seg = np.pad(seg, (0, frame_samples - len(seg)))
        af = av.AudioFrame.from_ndarray(seg.reshape(1, -1), format="s16", layout="mono")
        af.sample_rate = out_rate
        af.pts = off
        for pkt in enc.encode(af):
            packets.append(bytes(pkt))
    for pkt in enc.encode(None):
        packets.append(bytes(pkt))
    return packets, len(pcm) / float(out_rate)


class QwenVoiceServer:
    def __init__(self, whisper_size: str = "base", voice: str = "en-US-JennyNeural") -> None:
        print(f"Loading Whisper ({whisper_size}) on CPU...")
        self.asr = WhisperModel(whisper_size, device="cpu", compute_type="int8")
        self.voice = voice
        print("Whisper ready!")

    async def handle_client(self, ws: websockets.ServerConnection) -> None:
        peer = ws.remote_address
        print(f"[WS] ESP32 connected: {peer}")
        session_id = f"qwen-{int(time.time())}"
        audio_packets: list[bytes] = []
        history: list[dict[str, Any]] = [
            {"role": "system", "content": "You are Hala, a warm, concise voice assistant. Keep replies natural and easy to speak aloud."}
        ]
        mcp_tools: list[dict[str, Any]] = []
        mcp_waiters: dict[int, asyncio.Future] = {}
        mcp_seq = 1
        listening = False
        heard_speech = False
        silence_frames = 0
        noise_floor = 120.0
        opus_dec = av.CodecContext.create("opus", "r")
        opus_dec.sample_rate = 16000
        opus_dec.layout = "mono"
        opus_dec.open()

        def decode_frame_rms(pkt_bytes: bytes) -> float:
            try:
                for frame in opus_dec.decode(av.Packet(pkt_bytes)):
                    arr = frame.to_ndarray()
                    if arr.ndim > 1:
                        arr = arr.reshape(-1)
                    f32 = arr.astype(np.float32)
                    if arr.dtype != np.int16:
                        f32 *= 32767.0
                    return float(np.sqrt(np.mean(f32 * f32)))
            except Exception as exc:
                print(f"[VAD] decode err: {exc}")
            return 0.0

        async def call_esp_mcp(method: str, params: dict[str, Any]) -> Any:
            nonlocal mcp_seq
            cid = mcp_seq
            mcp_seq += 1
            fut = asyncio.get_running_loop().create_future()
            mcp_waiters[cid] = fut
            await ws.send(json.dumps({
                "session_id": session_id,
                "type": "mcp",
                "payload": {"jsonrpc": "2.0", "id": cid, "method": method, "params": params},
            }))
            return await asyncio.wait_for(fut, timeout=15.0)

        async def process_utterance(pkts: list[bytes]) -> None:
            nonlocal listening
            try:
                print(f"[ASR] Transcribing {len(pkts)} packets...")
                pcm = await asyncio.to_thread(decode_opus_packets_to_pcm16, pkts, 16000)
                if len(pcm) < 3200:
                    print(f"[ASR] Too short ({len(pcm)} samples)")
                    listening = True
                    return
                print(f"[ASR] pcm len={len(pcm)} min={pcm.min()} max={pcm.max()} mean={pcm.mean():.1f}")
                audio_f32 = pcm.astype(np.float32) / 32768.0
                def _run_asr():
                    segs, info = self.asr.transcribe(audio_f32, beam_size=1, language="en", condition_on_previous_text=False)
                    return list(segs), info
                segments, info = await asyncio.to_thread(_run_asr)
                text = " ".join(s.text.strip() for s in segments).strip()
                print(f"[User] ({info.language}, p={info.language_probability:.2f}) {text!r}")
                if not text or not any(c.isalnum() for c in text):
                    listening = True
                    return
                await ws.send(json.dumps({"session_id": session_id, "type": "stt", "text": text}))
                history.append({"role": "user", "content": text})
                if len(history) > 15:
                    del history[1:len(history) - 12]

                # Ask Kaggle Qwen 2.5 32B (with up to 3 tool rounds)
                reply_text = ""
                try:
                    for _ in range(3):
                        resp = await asyncio.to_thread(call_qwen, history, mcp_tools or None)
                        msg = resp["choices"][0]["message"]
                        history.append(msg)
                        tcalls = msg.get("tool_calls") or []
                        if not tcalls:
                            reply_text = (msg.get("content") or "").strip()
                            break
                        for tc in tcalls:
                            fn = tc["function"]["name"]
                            args = json.loads(tc["function"].get("arguments") or "{}")
                            print(f"[MCP] {fn}({args})")
                            try:
                                res = await call_esp_mcp("tools/call", {"name": fn, "arguments": args})
                            except Exception as exc:
                                res = {"error": str(exc)}
                            history.append({
                                "role": "tool",
                                "tool_call_id": tc["id"],
                                "content": json.dumps(res),
                            })
                except Exception as qwen_exc:
                    print(f"[ERR] Kaggle Qwen error: {qwen_exc}")
                    reply_text = f"Sorry, the Kaggle Qwen server returned an error: {qwen_exc}"

                if not reply_text:
                    reply_text = "Done."
                print(f"[Qwen] {reply_text}")

                await ws.send(json.dumps({"session_id": session_id, "type": "tts", "state": "start"}))
                await ws.send(json.dumps({"session_id": session_id, "type": "tts", "state": "sentence_start", "text": reply_text}))
                opus_out, total_sec = await tts_to_opus_packets(reply_text, voice=self.voice, frame_ms=20, out_rate=24000)
                pkt_sec = (total_sec / len(opus_out)) if opus_out else 0.020
                t0 = time.monotonic()
                for idx, op in enumerate(opus_out):
                    await ws.send(op)
                    if idx >= 15:
                        target = t0 + (idx - 14) * (pkt_sec * 0.94)
                        wait = target - time.monotonic()
                        if wait > 0:
                            await asyncio.sleep(wait)
                await asyncio.sleep(0.25)
                await ws.send(json.dumps({"session_id": session_id, "type": "tts", "state": "stop"}))
            except Exception as exc:
                import traceback
                print(f"[ERR] process_utterance failed: {exc}")
                traceback.print_exc()
                listening = True

        try:
            async for message in ws:
                if isinstance(message, bytes):
                    if listening:
                        audio_packets.append(message)
                        rms = decode_frame_rms(message)
                        if len(audio_packets) <= 5:
                            noise_floor = 0.7 * noise_floor + 0.3 * rms
                        thresh = max(3200.0, noise_floor * 1.75)
                        if len(audio_packets) % 15 == 1:
                            print(f"[VAD] pkts={len(audio_packets)} rms={rms:.1f} thresh={thresh:.1f} heard={heard_speech}")
                        if rms > thresh and len(audio_packets) > 3:
                            heard_speech = True
                            silence_frames = 0
                        else:
                            if not heard_speech:
                                noise_floor = 0.92 * noise_floor + 0.08 * rms
                            else:
                                silence_frames += 1
                        if (heard_speech and silence_frames >= 10) or len(audio_packets) >= 100:
                            listening = False
                            heard_speech = False
                            silence_frames = 0
                            pkts = list(audio_packets)
                            audio_packets.clear()
                            asyncio.create_task(process_utterance(pkts))
                    continue
                data = json.loads(message)
                mtype = data.get("type")
                if mtype == "hello":
                    await ws.send(json.dumps({
                        "type": "hello",
                        "transport": "websocket",
                        "session_id": session_id,
                        "audio_params": {"format": "opus", "sample_rate": 24000, "channels": 1, "frame_duration": 60},
                    }))
                    # Query ESP32 MCP tools
                    asyncio.create_task(self._load_tools(call_esp_mcp, mcp_tools))
                elif mtype == "listen":
                    st = data.get("state")
                    if st == "start":
                        print("[WS] listen: start")
                        listening = True
                        heard_speech = False
                        silence_frames = 0
                        audio_packets.clear()
                    elif st == "stop":
                        listening = False
                        heard_speech = False
                        silence_frames = 0
                        pkts = list(audio_packets)
                        audio_packets.clear()
                        if pkts:
                            asyncio.create_task(process_utterance(pkts))
                elif mtype == "mcp":
                    payload = data.get("payload") or {}
                    cid = payload.get("id")
                    if cid in mcp_waiters and not mcp_waiters[cid].done():
                        mcp_waiters.pop(cid).set_result(payload.get("result", payload))
        except websockets.ConnectionClosed:
            print(f"[WS] ESP32 disconnected: {peer}")

    async def _load_tools(self, call_esp_mcp, mcp_tools: list[dict[str, Any]]) -> None:
        try:
            await call_esp_mcp("initialize", {"capabilities": {}})
            res = await call_esp_mcp("tools/list", {})
            for t in (res or {}).get("tools", []):
                mcp_tools.append({
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("inputSchema", {"type": "object", "properties": {}}),
                    },
                })
            print(f"[MCP] Loaded {len(mcp_tools)} tools from ESP32")
        except Exception as exc:
            print(f"[MCP] Tool discovery skipped: {exc}")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Local Xiaozhi WebSocket server powered by Kaggle Qwen 2.5 32B")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--whisper", default="base", help="Whisper model size: tiny, base, small")
    parser.add_argument("--voice", default="en-US-JennyNeural", help="edge-tts voice name")
    args = parser.parse_args()

    srv = QwenVoiceServer(whisper_size=args.whisper, voice=args.voice)
    async with websockets.serve(srv.handle_client, args.host, args.port):
        print(f"Qwen Voice Server listening on ws://{args.host}:{args.port}")
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
