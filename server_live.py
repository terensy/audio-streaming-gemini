"""VM 端(Gemini 3.8 Live):單一語音模型直接聽、直接答,文字回傳到 Mac。

  Mac 麥克風 ──PCM──> server_live ──> gemini-3.8-live ──> 輸入逐字稿 + 輸出逐字稿
  Mac 終端機 <──JSON lines── server_live

gemini-3.8-live 的 response_modalities 只接受 AUDIO,這裡用 output_audio_transcription
取得它「說的話」的文字;音訊本身不傳回 Mac。
需和 common.py 放在同一個目錄。認證用 VM 綁定的 service account。

環境變數:
  GOOGLE_CLOUD_PROJECT   選填,預設自動從 VM metadata 取得
  LIVE_LOCATION          預設 us-central1(刻意不讀 GOOGLE_CLOUD_LOCATION,3.8 Live 不支援 global)
  LIVE_MODEL             預設 gemini-3.8-live(也可用 gemini-3.8-live-extended-thinking)
  LIVE_SYSTEM            system prompt
  LIVE_VOICE             預設 Aoede
  LIVE_LANGUAGE          預設 zh-Hant(BCP-47,設定 speech_config.language_code,影響模型說話的
                         語言與口音,逐字稿也跟著一致);設成空字串則不指定(預設偏 en-US)
  CUSTOM_VOCAB           逗號分隔專有名詞(輸入辨識用)
  LIVE_RESUME=1          啟用 context window compression + session resumption,
                         重連後續接同一段對話(Vertex 上未驗證,出錯就別開)
"""
import argparse
import os

from google import genai
from google.genai import types

import common
from common import Conn, log

MODEL = os.environ.get("LIVE_MODEL", "gemini-3.8-live")
SYSTEM = os.environ.get("LIVE_SYSTEM", "你是語音助理。回答簡短口語,使用繁體中文(除非使用者用其他語言)。")
VOICE = os.environ.get("LIVE_VOICE", "Aoede")
LANGUAGE = os.environ.get("LIVE_LANGUAGE", "zh-Hant")
RESUME = os.environ.get("LIVE_RESUME") == "1"

client: genai.Client  # main() 建立


def live_config(resume_handle: str | None) -> types.LiveConnectConfig:
    in_tr = types.AudioTranscriptionConfig()
    if vocab := common.env_list("CUSTOM_VOCAB"):
        in_tr.custom_vocabulary = vocab
    cfg = types.LiveConnectConfig(
        response_modalities=["AUDIO"],  # 3.8 Live 不接受 TEXT
        system_instruction=types.Content(parts=[types.Part.from_text(text=SYSTEM)]),
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE)),
            language_code=LANGUAGE or None,
        ),
        input_audio_transcription=in_tr,
        output_audio_transcription=types.AudioTranscriptionConfig(),
    )
    if RESUME:
        cfg.context_window_compression = types.ContextWindowCompressionConfig(sliding_window=types.SlidingWindow())
        cfg.session_resumption = types.SessionResumptionConfig(handle=resume_handle)
    return cfg


class Turn:
    """把 Live 的零碎逐字稿整理成 client 的 interim / final / reply 訊息。"""

    def __init__(self, conn: Conn):
        self.conn = conn
        self.user_buf = ""
        self.replying = False
        self.resume_handle: str | None = None

    async def flush_user(self) -> None:
        if text := self.user_buf.strip():
            log.info("[你] %s", text)
            await self.conn.send("final", text)
        self.user_buf = ""

    async def end(self) -> None:
        """結束目前這一輪(turn 完成、被插話、或 session 中斷時)。"""
        await self.flush_user()
        if self.replying:
            self.replying = False
            await self.conn.send("reply_end")

    async def on_message(self, msg: types.LiveServerMessage) -> None:
        if (upd := msg.session_resumption_update) and upd.resumable and upd.new_handle:
            self.resume_handle = upd.new_handle
        if msg.go_away is not None:
            log.info("go_away,剩餘 %s", msg.go_away.time_left)
        sc = msg.server_content
        if not sc:
            return
        if (t := sc.input_transcription) and t.text:
            self.user_buf += t.text
            await self.conn.send("interim", self.user_buf)
        if (t := sc.output_transcription) and t.text:
            await self.flush_user()
            if not self.replying:
                self.replying = True
                await self.conn.send("reply_start")
            await self.conn.send("reply", t.text)
        if sc.interrupted or sc.turn_complete:
            await self.end()


async def on_connect(conn: Conn) -> None:
    turn = Turn(conn)

    async def run_once() -> bool:
        await turn.end()  # 上一個 session 中斷時,把沒收尾的回覆結束掉
        return await common.run_live_session(
            client, conn, model=MODEL, config=live_config(turn.resume_handle), on_message=turn.on_message
        )

    await conn.send("info", f"已連線:{MODEL}(語音模型,回覆以文字顯示)")
    await common.keep_session(conn, run_once)


def main() -> None:
    global client
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=9000)
    args = p.parse_args()
    common.setup_logging()
    client = common.make_client("LIVE_LOCATION", "us-central1")
    common.run(common.serve(args.port, on_connect, f"model={MODEL} language={LANGUAGE or 'auto'} resume={'on' if RESUME else 'off'}"))


if __name__ == "__main__":
    main()
