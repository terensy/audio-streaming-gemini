"""server.py / server_live.py 共用:Vertex client、TCP 連線、音訊轉送、Live session 生命週期。

連線協定(同一條 TCP,經 SSH / IAP tunnel):
  上行 client → server:raw PCM,16kHz / mono / int16 little-endian
  下行 server → client:JSON lines {"type": ..., "text": ...}
    interim | final | reply_start | reply | reply_end | info | error
"""


import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable

import google.auth
from google import genai
from google.genai import types

CHUNK_BYTES = 16000 * 2 // 10  # 100ms
AUDIO_MIME = "audio/pcm;rate=16000"
CLIENT_DRAIN_SECONDS = 5  # client 斷線後,最多再等幾秒收最後的結果
BACKOFF_MAX_SECONDS = 30
HEALTHY_SESSION_SECONDS = 30  # session 撐過這麼久才算穩定,重設退避時間

log = logging.getLogger("voice")

OnMessage = Callable[[types.LiveServerMessage], Awaitable[None]]


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")


def env_list(name: str) -> list[str]:
    return [s.strip() for s in os.environ.get(name, "").split(",") if s.strip()]


def make_client(location_env: str, default_location: str) -> genai.Client:
    """用 Application Default Credentials(在 GCE VM 上就是 VM 綁定的 service account)。"""
    project = os.environ.get("GOOGLE_CLOUD_PROJECT") or google.auth.default()[1]
    location = os.environ.get(location_env, default_location)
    log.info("Vertex AI project=%s location=%s", project, location)
    return genai.Client(enterprise=True, project=project, location=location)


class Conn:
    """一個 client 連線。send() 可被多個 task 同時呼叫。"""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self._lock = asyncio.Lock()

    @property
    def gone(self) -> bool:
        return self.reader.at_eof()

    async def send(self, type_: str, text: str = "") -> None:
        line = json.dumps({"type": type_, "text": text}, ensure_ascii=False) + "\n"
        async with self._lock:
            try:
                self.writer.write(line.encode())
                await self.writer.drain()
            except (ConnectionError, RuntimeError):
                pass  # client 已斷線;由音訊端讀到 EOF 收尾


async def _pump_audio(conn: Conn, session) -> None:
    """TCP → Gemini。正常 return 代表 client 已斷線。"""
    while data := await conn.reader.read(CHUNK_BYTES):
        await session.send_realtime_input(audio=types.Blob(data=data, mime_type=AUDIO_MIME))
    await session.send_realtime_input(audio_stream_end=True)


async def _receive_forever(session, on_message: OnMessage) -> None:
    # SDK 的 session.receive() 每個 turn 結束就停止,所以外面要再包一層迴圈;
    # 連線關閉時 SDK 會丟 APIError,這個函式只會以例外結束。
    while True:
        async for msg in session.receive():
            await on_message(msg)


async def run_live_session(
    client: genai.Client,
    conn: Conn,
    *,
    model: str,
    config: types.LiveConnectConfig,
    on_message: OnMessage,
    max_seconds: float | None = None,
) -> bool:
    """跑一個 Live session。回傳 True=client 已斷線;False=到達 max_seconds,呼叫端應換新 session。"""
    async with client.aio.live.connect(model=model, config=config) as session:
        sender = asyncio.create_task(_pump_audio(conn, session))
        receiver = asyncio.create_task(_receive_forever(session, on_message))
        try:
            done, _ = await asyncio.wait(
                {sender, receiver}, timeout=max_seconds, return_when=asyncio.FIRST_COMPLETED
            )
            if sender in done:
                sender.result()  # 送音訊失敗就拋出
                await asyncio.wait({receiver}, timeout=CLIENT_DRAIN_SECONDS)
                return True
            if receiver in done:
                receiver.result()  # 拋出連線錯誤
            return False
        finally:
            for t in (sender, receiver):
                t.cancel()
            await asyncio.gather(sender, receiver, return_exceptions=True)


async def keep_session(conn: Conn, run_once: Callable[[], Awaitable[bool]]) -> None:
    """持續開 Live session 直到 client 斷線;出錯時指數退避重連(1, 2, 4 … 30 秒)。"""
    delay = 1
    while not conn.gone:
        started = time.monotonic()
        try:
            if await run_once():
                return
            continue  # 到期換新 session,立即重開
        except Exception as e:  # noqa: BLE001
            if time.monotonic() - started > HEALTHY_SESSION_SECONDS:
                delay = 1
            log.warning("session 錯誤: %r,%d 秒後重連", e, delay)
            await conn.send("error", f"Live session 錯誤: {e!r},{delay} 秒後重連")
        await asyncio.sleep(delay)
        delay = min(delay * 2, BACKOFF_MAX_SECONDS)


async def serve(port: int, on_connect: Callable[[Conn], Awaitable[None]], banner: str) -> None:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        log.info("client 已連線")
        try:
            await on_connect(Conn(reader, writer))
        except Exception:  # noqa: BLE001
            log.exception("連線處理失敗")
        finally:
            writer.close()
            log.info("client 已斷線")

    server = await asyncio.start_server(handler, "127.0.0.1", port)  # 只聽 localhost,靠 tunnel 進來
    log.info("等待連線 127.0.0.1:%d,%s", port, banner)
    async with server:
        await server.serve_forever()


def run(coro: Awaitable[None]) -> None:
    try:
        asyncio.run(coro)
    except KeyboardInterrupt:
        log.info("已停止")
