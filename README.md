# 語音串流:Mac 麥克風 → GCP VM → Gemini → 文字回傳到 Mac

```
Mac                                              GCP VM (只聽 127.0.0.1:9000,用 VM 的 service account 認證)
┌──────────────┐  PCM 16kHz  ┌──────────────────┐   ┌─────────────────────────────────────────────┐
│ client.py    │ ──────────> │ IAP SSH tunnel   │ ─>│ server.py       轉錄 → 對話(兩段式)           │
│ 收音+顯示文字  │ <────────── │ -L 9000:…:9000   │ <─│ server_live.py  單一語音模型(3.8 Live)        │
└──────────────┘ JSON lines  └──────────────────┘   └─────────────────────────────────────────────┘
```

兩個 server **擇一**執行,都用同一個 `client.py` 和同一條 tunnel;共用邏輯在 [common.py](common.py),VM 上要和 server 放在同一個目錄:

| | [server.py](server.py) | [server_live.py](server_live.py) |
|---|---|---|
| 流程 | `gemini-3.5-transcribe-live` 轉錄 → `gemini-3.1-flash-lite` 對話 | `gemini-3.8-live` 直接聽、直接答 |
| 回覆形式 | 文字 | 模型輸出音訊,以輸出逐字稿顯示成文字 |
| 多輪記憶 | 有(保留對話歷史) | 有(session 內);超時重連後需 `LIVE_RESUME=1` 才能續接 |
| 預設 location | `global` | `us-central1`(文件未列 `global`) |

Mac 終端機的顯示:
```
… 今天天氣怎麼          ← 暫時結果(同一行更新)
🎤 今天天氣怎麼樣?      ← 定稿
🤖 我沒辦法查即時天氣…  ← 模型回覆(串流)
```

## 快速開始

已經完成[一次性準備](#1-一次性準備)的話,每次使用只要 3 個 terminal。
先設好變數,下面的指令就能直接複製貼上(換成你自己的值):

```bash
export VM_NAME=你的VM名稱
export ZONE=你的zone
```

**Terminal 1:啟動 VM 上的 server**
```bash
cd <專案資料夾>
# 有改過程式才需要上傳
gcloud compute scp common.py server.py server_live.py $VM_NAME:~/ --zone $ZONE --tunnel-through-iap

gcloud compute ssh $VM_NAME --zone $ZONE --tunnel-through-iap
# ↓ 進入 VM 後,兩個選一個
python3 server.py         # 轉錄 + 對話
python3 server_live.py    # gemini-3.8-live
```
看到 `等待連線 127.0.0.1:9000` 就代表 server 就緒。

**Terminal 2:開 tunnel(保持開著,沒有輸出是正常的)**
```bash
gcloud compute ssh $VM_NAME --zone $ZONE --tunnel-through-iap -- -N -L 9000:127.0.0.1:9000
```

**Terminal 3:開始收音**
```bash
cd <專案資料夾>
./.venv/bin/python client.py
```
對著麥克風說話,逐字稿與回覆會顯示在這個 terminal。`Ctrl+C` 停止(會先收完最後一句)。

第一次使用,或遇到錯誤,看下面的[一次性準備](#1-一次性準備)與[疑難排解](#疑難排解)。

## 環境假設

| 項目 | 值 |
|---|---|
| Project | `PROJECT_ID` |
| VM | `VM_NAME`,zone `ZONE`(本文件的 `PROJECT_ID` / `VM_NAME` / `ZONE` 請換成你自己的值);假設**沒有外部 IP**、**沒有對外網路** |
| 連線方式 | IAP tunnel(`--tunnel-through-iap`) |
| 認證 | VM 綁定的 service account(ADC),不用 API key |

## 1. 一次性準備

### GCP 權限(目前此專案已滿足)
- `aiplatform.googleapis.com` 已啟用
- VM 的 service account 有 `roles/aiplatform.user`
- VM 的 access scope 含 `cloud-platform`

```bash
# 若換 VM / 專案,依序確認:
gcloud services enable aiplatform.googleapis.com
gcloud projects add-iam-policy-binding PROJECT_ID \
  --member="serviceAccount:SA_EMAIL" --role="roles/aiplatform.user"
gcloud compute instances set-service-account VM_NAME --zone ZONE \
  --service-account=SA_EMAIL --scopes=cloud-platform     # 需先停機
```

### Mac 端:建立虛擬環境
Homebrew 的 Python 不允許直接 `pip install`(PEP 668),用專案內的 `.venv`:
```bash
cd <專案資料夾>
python3 -m venv .venv
./.venv/bin/pip install sounddevice
```
第一次執行 client 時,macOS 會要求麥克風權限,要允許你跑指令的 app(VS Code 或 Terminal)。

### VM 端:離線安裝相依套件
VM 沒有對外網路,`apt` / `pip` 都連不出去(Private Google Access 只通 Google API)。
做法是在 Mac 下載 Linux 版 wheel,解開後用 `PYTHONPATH` 指過去:

```bash
# Mac:下載 Linux / Python 3.13 / x86_64 版的 google-genai 與相依套件並打包
python3 -m venv /tmp/dl && /tmp/dl/bin/pip install -q google-genai   # 只為了取得 pip
/tmp/dl/bin/pip download --platform manylinux2014_x86_64 --platform manylinux_2_17_x86_64 \
  --platform manylinux_2_28_x86_64 --platform any --python-version 3.13 --implementation cp \
  --only-binary=:all: google-genai -d /tmp/wheels
mkdir /tmp/libs && for w in /tmp/wheels/*.whl; do unzip -q -o "$w" -d /tmp/libs; done
tar czf deps.tgz -C /tmp/libs .

# Mac:上傳
gcloud compute scp deps.tgz VM_NAME:~/ --zone ZONE --tunnel-through-iap

# VM:解開並設定 PYTHONPATH(只需一次)
mkdir -p ~/libs && tar xzf ~/deps.tgz -C ~/libs
echo 'export PYTHONPATH=$HOME/libs' >> ~/.bashrc && source ~/.bashrc
```
> VM 的 Python 版本若不是 3.13,把 `--python-version` 改成對應版本(VM 上 `python3 --version` 查)。
> 想讓 VM 能直接 `pip install`,要讓 VM 所在的子網路有 Cloud NAT;這會動到共用網路設定,需先確認。

## 2. 每次使用

**① 上傳 server(有改程式才需要)**
```bash
gcloud compute scp common.py server.py server_live.py \
  VM_NAME:~/ --zone ZONE --tunnel-through-iap
```

**② VM:啟動 server**(用 IAP 登入:`gcloud compute ssh VM_NAME --zone ZONE --tunnel-through-iap`)
```bash
python3 server.py         # 轉錄 + 對話
# 或
python3 server_live.py    # 3.8 Live
```
啟動成功會先印出 `Vertex AI project=… location=…` 和 `等待連線 127.0.0.1:9000`。

**③ Mac:開 tunnel(新 terminal,保持執行,沒有輸出是正常的)**
```bash
gcloud compute ssh VM_NAME --zone ZONE --tunnel-through-iap \
  -- -N -L 9000:127.0.0.1:9000
```
> 黃色的 NumPy WARNING 可忽略。

**④ Mac:開始收音**
```bash
./.venv/bin/python client.py              # 預設麥克風
./.venv/bin/python client.py --list       # 列出裝置
./.venv/bin/python client.py --device 1   # 指定裝置(index 或名稱)
```
`Ctrl+C` 停止收音後,client 會再等幾秒把最後一句的轉錄和回覆收完(再按一次 `Ctrl+C` 直接離開)。
換 server 時,先停掉舊的 server,再啟動新的,client 重連即可。

## 環境變數(VM 端)

共用:

| 變數 | 說明 |
|---|---|
| `GOOGLE_CLOUD_PROJECT` | 預設自動從 VM metadata 取得 |
| `CUSTOM_VOCAB` | 專有名詞,逗號分隔,提升辨識率 |

`server.py`:

| 變數 | 說明 |
|---|---|
| `GOOGLE_CLOUD_LOCATION` | 預設 `global` |
| `GEMINI_MODEL` | 轉錄模型,預設 `gemini-3.5-transcribe-live` |
| `CHAT_MODEL` | 對話模型,預設 `gemini-3.1-flash-lite` |
| `CHAT_SYSTEM` | 對話的 system prompt |
| `LANGUAGE_CODES` | 如 `cmn-Hant-TW,en-US`;不設=自動偵測 |

`server_live.py`:

| 變數 | 說明 |
|---|---|
| `LIVE_LOCATION` | 預設 `us-central1`(也可用 `us` / `eu`);刻意不讀 `GOOGLE_CLOUD_LOCATION`,因為 3.8 Live 不支援 `global` |
| `LIVE_MODEL` | 預設 `gemini-3.8-live`;也可用 `gemini-3.8-live-extended-thinking` |
| `LIVE_SYSTEM` | system prompt |
| `LIVE_VOICE` | 聲音,預設 `Aoede` |
| `LIVE_LANGUAGE` | 預設 `zh-Hant`;設定模型說話的語言/口音(`speech_config.language_code`)。設成空字串則不指定 |
| `LIVE_RESUME=1` | 啟用 context window compression + session resumption(Vertex 上未驗證,出錯就別開) |


## 通訊協定

- 上行(Mac → VM):raw PCM,16kHz / 單聲道 / int16 little-endian,每 100ms 一包。
- 下行(VM → Mac):JSON lines,`{"type": ..., "text": ...}`
  - `interim` 暫時結果、`final` 定稿、`reply_start` / `reply` / `reply_end` 回覆串流、`info` / `error` 狀態訊息。

## 行為與限制

- **session 時限**:Live transcription 單一 session 約 10 分鐘。`server.py` 每 9 分鐘主動換新 session,TCP 不斷線,換線瞬間可能漏掉不到 1 秒的字。`server_live.py` 在 session 結束後自動重連(對話內容是否保留見上表)。
- **合併問題**(`server.py`):1 秒內連續定稿的句子會合併成同一個問題再送給對話模型。
- **自動重連**:Gemini 連線出錯時會自動重連,間隔 1、2、4… 秒,最長 30 秒;client 斷線就停止。
- **插話**(`server_live.py`):模型回答到一半你開口,會中斷目前那段回覆。
- **沒有語音回覆**:回覆只以文字回傳。`gemini-3.8-live` 的音訊雖然會產生(也會計費),但不會傳回 Mac。
- **轉錄模型限制**:不支援說話者分離與逐字時間戳。
- **模型 ID**:都可用環境變數覆寫;出現 `404` / `not found`,先檢查 location 與模型 ID。
- **安全性**:server 只聽 `127.0.0.1`,資料全走 IAP / SSH 加密,不需要開 GCP 防火牆。

## 疑難排解

| 現象 | 原因 / 處理 |
|---|---|
| client `Connection refused` | server 沒啟動,或 tunnel 沒開 |
| VM `ModuleNotFoundError: No module named 'google'` | `~/libs` 沒解開或 `PYTHONPATH` 沒設,見「離線安裝」 |
| VM `apt` / `pip` 連不上 | 正常,VM 無對外網路,用離線安裝 |
| `403` / `PERMISSION_DENIED` / insufficient scopes | 檢查 `roles/aiplatform.user` 與 VM access scope 是否含 `cloud-platform` |
| `Publisher model … was not found` | location 不對(3.8 Live 用 `LIVE_LOCATION=us-central1` / `us`),或專案沒有該模型存取權 |
| VM `No module named 'common'` | `common.py` 沒上傳,或沒和 server 放在同一個目錄 |
| Mac 一直出現 `⚠️ … 重連中` | server 端 session 連不上 Gemini,看 VM terminal 的錯誤訊息 |
| 說話沒有任何輸出 | 確認麥克風權限與預設裝置(`--list`);VM 端是否印出 `client 已連線` |
| `pip install` 在 Mac 報 externally-managed-environment | 用 `./.venv/bin/pip`,不要用系統 pip |
