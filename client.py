"""本機端:收錄麥克風 → TCP localhost:PORT(SSH tunnel 轉發到 GCP VM);
同時接收 VM 回傳的逐字稿與 Gemini 回覆,顯示在這個終端機。

上行:16kHz / mono / int16 little-endian raw PCM
下行:JSON lines  {"type": interim|final|reply_start|reply|reply_end|error|info, "text": ...}
"""


import argparse
import json
import queue
import socket
import sys
import threading

import sounddevice as sd

SAMPLE_RATE = 16000
CHANNELS = 1
BLOCK_MS = 100
FINAL_WAIT_SECONDS = 8  # Ctrl+C 後最多等 server 送完最後結果的秒數


def show(msg: dict) -> None:
    t, text = msg.get("type"), msg.get("text", "")
    if t == "interim":
        print(f"\r\033[K… {text}", end="", flush=True)
    elif t == "final":
        print(f"\r\033[K🎤 {text}", flush=True)
    elif t == "reply_start":
        print("🤖 ", end="", flush=True)
    elif t == "reply":
        print(text, end="", flush=True)
    elif t == "reply_end":
        print("\n", flush=True)
    elif t == "error":
        print(f"\r\033[K⚠️  {text}", file=sys.stderr, flush=True)
    elif t == "info":
        print(f"ℹ️  {text}", flush=True)


def receive_loop(sock: socket.socket, stop: threading.Event) -> None:
    try:
        for line in sock.makefile("r", encoding="utf-8"):
            if line.strip():
                show(json.loads(line))
    except (OSError, ValueError):
        pass
    finally:
        print("\n與 VM 的連線已結束", file=sys.stderr)
        stop.set()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=9000)
    p.add_argument("--device", default=None, help="麥克風裝置 (名稱或 index),--list 可列出")
    p.add_argument("--list", action="store_true", help="列出音訊裝置後離開")
    args = p.parse_args()

    if args.list:
        print(sd.query_devices())
        return

    try:
        sock = socket.create_connection((args.host, args.port))
    except ConnectionRefusedError:
        sys.exit(f"連不上 {args.host}:{args.port}:請確認 tunnel 已開、VM 上的 server 正在執行")
    print(f"已連線 {args.host}:{args.port},開始收音 (Ctrl+C 結束)")

    stop = threading.Event()
    threading.Thread(target=receive_loop, args=(sock, stop), daemon=True).start()

    q: queue.Queue[bytes] = queue.Queue()

    def callback(indata, frames, time_info, status):
        if status:
            print(status, file=sys.stderr)
        q.put(bytes(indata))

    device = int(args.device) if args.device and args.device.isdigit() else args.device
    try:
        with sd.RawInputStream(
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype="int16",
            blocksize=SAMPLE_RATE * BLOCK_MS // 1000,
            device=device,
            callback=callback,
        ):
            while not stop.is_set():
                try:
                    sock.sendall(q.get(timeout=0.5))
                except queue.Empty:
                    continue
    except KeyboardInterrupt:
        # 只關上行,讓 server 收到 EOF 後把最後一句的轉錄/回覆送完
        print("\n停止收音,等待最後的結果… (再按 Ctrl+C 直接離開)", file=sys.stderr)
        try:
            sock.shutdown(socket.SHUT_WR)
            stop.wait(FINAL_WAIT_SECONDS)
        except (OSError, KeyboardInterrupt):
            pass
    except (BrokenPipeError, ConnectionResetError):
        print("連線中斷", file=sys.stderr)
    except sd.PortAudioError as e:
        print(f"麥克風開啟失敗: {e}(用 --list 查裝置、確認 macOS 麥克風權限)", file=sys.stderr)
    finally:
        sock.close()


if __name__ == "__main__":
    main()
