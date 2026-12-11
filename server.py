"""GCP VM 端(兩段式模型應用):gemini-3.5-transcribe-live 即時轉錄 → gemini-3.1-flash-lite 多輪對話。

  Mac 麥克風 ──PCM──> server ──> 轉錄模型 ──逐字稿──> 對話模型
  Mac 終端機 <──JSON lines── 逐字稿 + 串流回覆

需和 common.py 放在同一個目錄。認證用 VM 綁定的 service account。

環境變數:
  GOOGLE_CLOUD_PROJECT   選填,預設自動從 VM metadata 取得
  GOOGLE_CLOUD_LOCATION  預設 global
  GEMINI_MODEL           轉錄模型,預設 gemini-3.5-transcribe-live
  CHAT_MODEL             對話模型,預設 gemini-3.1-flash-lite
  CHAT_SYSTEM            對話的 system prompt
  LANGUAGE_CODES         如 "cmn-Hant-TW,en-US";留空=自動偵測
  CUSTOM_VOCAB           逗號分隔專有名詞
"""


import argparse
import asyncio
import os

from google import genai
from google.genai import types

import common
from common import Conn, log

SESSION_SECONDS = 9 * 60  # Live transcription 單 session 上限 10 分鐘,提早換新
MERGE_SECONDS = 1.0  # 定稿句子之間停頓不到這個秒數就合併成同一個問題
FINAL_REPLY_SECONDS = 20  # client 斷線後,最多再等幾秒把還沒答完的問題答完

TRANSCRIBE_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-transcribe-live")
CHAT_MODEL = os.environ.get("CHAT_MODEL", "gemini-3.1-flash-lite")
CHAT_SYSTEM = os.environ.get(
    "CHAT_SYSTEM",
    "你是語音助理。使用者的話來自語音轉文字,可能有同音錯字,請依上下文理解。"
    "回答要簡短口語,使用繁體中文(除非使用者用其他語言)。",
)

client: genai.Client  # main() 建立


def live_config() -> types.LiveConnectConfig:
    tr = types.AudioTranscriptionConfig(language_codes=common.env_list("LANGUAGE_CODES"))
    if vocab := common.env_list("CUSTOM_VOCAB"):
        tr.custom_vocabulary = vocab
    return types.LiveConnectConfig(response_modalities=["TEXT"], input_audio_transcription=tr)


async def chat_worker(conn: Conn, chat, questions: "asyncio.Queue[str]") -> None:
    """依序回答問題;短時間內連續定稿的句子合併成一個問題。多輪歷史由 chat 物件保存。"""
    while True:
        parts = [await questions.get()]
        while True:
            try:
                parts.append(await asyncio.wait_for(questions.get(), MERGE_SECONDS))
            except TimeoutError:
                break
        await conn.send("reply_start")
        try:
            async for chunk in await chat.send_message_stream(" ".join(parts)):
                if chunk.text:
                    await conn.send("reply", chunk.text)
        except Exception as e:  # noqa: BLE001
            log.warning("對話失敗: %r", e)
            await conn.send("error", f"對話失敗: {e!r}")
        finally:
            await conn.send("reply_end")
            for _ in parts:
                questions.task_done()


async def on_connect(conn: Conn) -> None:
    chat = client.aio.chats.create(
        model=CHAT_MODEL, config=types.GenerateContentConfig(system_instruction=CHAT_SYSTEM)
    )
    questions: asyncio.Queue[str] = asyncio.Queue()

    async def on_message(msg: types.LiveServerMessage) -> None:
        sc = msg.server_content
        if not sc:
            return
        if (interim := sc.interim_input_transcription) and interim.text:
            await conn.send("interim", interim.text)
        if (final := sc.input_transcription) and (text := (final.text or "").strip()):
            log.info("[你] %s", text)
            await conn.send("final", text)
            questions.put_nowait(text)

    config = live_config()
    worker = asyncio.create_task(chat_worker(conn, chat, questions))
    await conn.send("info", f"已連線:轉錄={TRANSCRIBE_MODEL} 對話={CHAT_MODEL}")
    try:
        await common.keep_session(
            conn,
            lambda: common.run_live_session(
                client, conn, model=TRANSCRIBE_MODEL, config=config,
                on_message=on_message, max_seconds=SESSION_SECONDS,
            ),
        )
        # client 已停止送音訊:把還在排隊的問題答完再關連線
        await asyncio.wait_for(questions.join(), FINAL_REPLY_SECONDS)
    except TimeoutError:
        log.warning("最後的回覆逾時,放棄")
    finally:
        worker.cancel()


def main() -> None:
    global client
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=9000)
    args = p.parse_args()
    common.setup_logging()
    client = common.make_client("GOOGLE_CLOUD_LOCATION", "global")
    common.run(common.serve(args.port, on_connect, f"轉錄={TRANSCRIBE_MODEL} 對話={CHAT_MODEL}"))


if __name__ == "__main__":
    main()
