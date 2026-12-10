"""
鵝鵝日報小幫手 - diary_bot.py  ✦ 優化版 v2.0
═══════════════════════════════════════════════
功能清單：
 1. Groq 三分類意圖判斷：leave / cancel / diary
    - 硬規則防呆：句子太短、無日期線索、日期數量過多 → 強制反問
    - leave：解析日期+假別 → 寫入 special_days → 文字確認
    - cancel：解析日期 → 從 special_days 刪除 → 文字確認
    - diary：結構化拆解 → 產出 V1+V2 → 存入 SQLite → 附月曆 PNG
 2. 「補充：XXX」— 追加修正今天已存的日報內容
 3. 「員工自評」/ 「員工自評 YYYY-MM-DD YYYY-MM-DD」— 彙整日報 → 三維評分
 4. 「月曆」— 單獨重新產生當月月曆圖
 5. 「請假記錄」/ 「請假記錄 7月」— 查看請假清單
 6. 「查看X/XX日報」— 查看特定日期日報
 7. 每日 14:00（台灣時間）平日提醒推播（JobQueue）
 8. 每週日自動備份 SQLite → Google Drive（JobQueue）
 9. 每小時健康檢查（由外部 health_check.sh 呼叫）
═══════════════════════════════════════════════
"""

import os
import time
import asyncio
import json
import logging
import re
import sqlite3
import calendar
import requests
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import (
    Application, MessageHandler, CommandHandler,
    ContextTypes, filters, JobQueue
)
from groq import Groq
from opencc import OpenCC
from PIL import Image, ImageDraw, ImageFont

load_dotenv()

# ── 環境變數 ────────────────────────────────────────
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID", "")
GROQ_API_KEY       = os.environ.get("GROQ_API_KEY", "")
GAS_BACKUP_URL     = "https://script.google.com/macros/s/AKfycbzLByF3oltzhfk6n24sfxbQQPerYeBAX-OrfQwYS0BsjSodmJtEuSFJzAhZqFYUsPTb/exec"
DB_PATH            = "/root/diary-bot/diary.db"
CALENDAR_IMG_PATH  = "/root/diary-bot/calendar_output.png"
FONT_PATH          = "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"

# ── 防呆硬規則 ──────────────────────────────────────
MIN_LEAVE_TEXT_LEN      = 5    # 請假句子最少字元數
MAX_LEAVE_DATES         = 5    # 一次最多標記/取消日期數量
RELATIVE_DATE_KEYWORDS  = ("明天", "明日", "後天", "后天", "下週", "下周", "今天", "今日")
LEAVE_KEYWORDS          = ("請假", "病假", "事假", "年假", "特休", "生理假", "月假",
                           "例假", "假", "不來", "休息", "休假", "取消", "撤銷")

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)
# 網路套件的 INFO 日誌會把含機器人 token 的完整網址寫進日誌，調成只記警告以上
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

groq_client = Groq(api_key=GROQ_API_KEY, timeout=90.0, max_retries=1)  # 單次呼叫最多等90秒，避免卡死
SELF_REVIEW_TIMEOUT = 420  # 員工自評整體最長等待秒數
cc = OpenCC('t2s')  # 繁→簡（V2用）
TAIWAN_TZ = timezone(timedelta(hours=8))


# ══════════════════════════════════════════════════════
#  SYSTEM PROMPT — 日報解析（優化版 v2.0）
# ══════════════════════════════════════════════════════
DIARY_PARSE_PROMPT = """你是集團綜合部-行政組（L2）的日報整理助理。
使用者是行政組長 Luna，負責管理共享服務中心(忠孝)、共享服務中心(宏國)、客服中心、運營中心、SETV、智影等多個辦公場域。

任務：把 Luna 輸入的口語化工作描述整理成「結構化日報 JSON」。
⚠️ 嚴格要求：僅輸出純JSON，禁止任何額外文字，禁止 markdown code fence。

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
【模組標籤】從以下7個中選最貼切的（可重複）：

制度優化/AI    — 流程改善/SOP建立/Bot建置/自動化腳本/系統優化/AI工具應用
行政費用       — 報銷申請/備用金/請款單/費用核對/帳單追蹤/付款確認
辦公室相關     — 設施維護/清潔安排/設備報修/門禁管理/空間整備/環境巡檢
行政文件       — 文件整理/表單製作/合約跟進/資料彙整/會議紀錄/系統填報
資產相關       — 採購申請/到貨驗收/盤點清點/入庫報廢/設備調撥/庫存管理
外務支援/跨部門 — 跨部門協作/廠商溝通/訪客接待/外部聯繫/跨組支援
人事/出勤支持  — 出勤考核/考勤異常/新進作業/離職流程/班表調整/人員培訓

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
【輸出 JSON 格式】：
{
  "today_results": [
    {
      "tag": "模組標籤（從上方7個中選）",
      "text": "工作事項｜具體成果｜量化數據（如件數/金額/進度/達成率）",
      "status": "已完成 | 進行中 | 待審核 | 追蹤中"
    }
  ],
  "blockers": "【模組】未完成原因／當前卡點（若無填「無」）",
  "exceptions": "【模組】異常情況／影響範圍／處理結果（若無填「無」）",
  "tomorrow_plan": [
    "【模組】後續計劃／下一步動作1",
    "【模組】後續計劃／下一步動作2",
    "【模組】後續計劃／下一步動作3"
  ],
  "ai_usage": "今日使用AI工具情況（若無填「無」）"
}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
【text 欄位格式規範】
格式：工作事項｜具體成果｜量化數據
✅ 優化日報機器人提醒功能｜完成自動觸發邏輯調整與測試｜測試3次／功能優化1項
✅ 提交第四周預算並推進請款流程｜完成預算提報，請款流程已啟動｜預算1份／進行中
❌ 處理門號的事情
❌ 跟廠商聯絡

【status 選項】
 已完成 → 當天完全結案
 進行中 → 已動作但需後續
 待審核 → 等待他人回應或決定
 追蹤中 → 需持續跟進的事項

【其他規則】
- today_results 至少一條，合理拆分，不捏造
- 若未明確提及明日計劃，tomorrow_plan 留空陣列 []
- 若原文明確提到具體數字或金額（如「NT$6,621」「3次」「7間辦公室」），必須完整保留在量化數據欄位中，不可省略、簡化或用籠統詞彙（如「彙整」「相關」）取代原始數字
- 若原文依辦公室、部門或類別分組列出多組數據（如「共享服務中心：清潔用品$6,621」「運營中心：清潔用品$13,565」），量化數據欄位必須保留各組名稱與其對應數字的關係，用分號或換行區隔各組，不可打散拼接成無法辨識歸屬的數字清單
- 若原文沒有提到具體數字，量化數據欄位填「1次」或「1項」（依事項性質判斷），不要填「-」或空白
- 輸出使用繁體中文
"""


# ══════════════════════════════════════════════════════
#  SYSTEM PROMPT — 意圖分類（三分類）
# ══════════════════════════════════════════════════════
INTENT_PROMPT = """你是一個意圖分類器，將使用者輸入分為三類：leave / cancel / diary。

leave  = 明確要標記某些具體日期為請假/特殊狀態
cancel = 明確要取消/撤銷某些具體日期的標記
diary  = 一般工作描述，或不確定的輸入

輸出格式（純JSON，唯一輸出）：
{
  "intent": "leave | cancel | diary",
  "dates": ["YYYY-MM-DD", ...],
  "leave_type": "病假 | 事假 | 年假 | 生理假 | 其他",
  "label": "使用者輸入中的具體事由文字，例如中秋節、補休、員工旅遊；若只是標準假別如病假/年假則留空字串",
  "confidence": "high | low"
}

規則：
- dates 只列出有明確出現的具體日期，不推斷、不補全
- 若輸入模糊或不確定，intent 填 diary，confidence 填 low
- 只有 high confidence 時才填 leave 或 cancel
- 不要添加任何JSON以外的文字

範例：
「9/25 中秋節」 → intent=leave, dates=["2026-09-25"], leave_type=其他, confidence=high
「12/25 聖誕節休假」 → intent=leave, dates=["2026-12-25"], leave_type=其他, confidence=high
「補休10/1」 → intent=leave, dates=["2026-10-01"], leave_type=其他, confidence=high
只要句子裡有具體日期＋一個像是假別、節日、事由的詞彙，即使不在標準假別清單內，也應視為leave，confidence給high，leave_type填「其他」。
"""

# ══════════════════════════════════════════════════════
#  SYSTEM PROMPT — 員工自評生成
# ══════════════════════════════════════════════════════
SELF_REVIEW_PROMPT = """你是集團綜合部-行政組（L2）行政組長 Luna 的績效自評助理。
根據提供的日報紀錄，產出可直接填入公司自評系統的內容。

評分系統：
- 三維：成果（×50%）、主動（×30%）、協作（×20%）
- Agent：實際產出提升（×60%）、工具使用深度（×30%）、學習分享（×10%）

評分標準（積極正向，充分體現高強度多場域管理複雜度）：
- 三維各項：95–99 分（成果因量化產出可打高）
- Agent各項：96–100 分（有實際Bot開發與AI落地，可給高分）
- 整體基調：Luna本期負責多辦公室協作、AI工具開發、大量離職流程，複雜度高，分數應充分反映此努力，並依當月日報實際內容給分，各項分數不可全部相同；JSON範例中的0只是佔位，必須填入依評分標準給出的實際分數

輸出純JSON，禁止任何額外文字：
{
  "scores": {"成果": 0, "主動": 0, "協作": 0},
  "work_description": "工作說明，400-500字，簡體中文，必須涵蓋：①負責場域（共享服務中心(忠孝)/共享服務中心(宏國)/客服中心/運營中心/SETV/智影）②本期所有主要執行事項（離職流程/資產採購/設備盤點/門號管理/廠商協調/費用核銷/AI工具開發等）③數字只能引用日報原文實際出現的數字，沒有數字就寫成果描述，不可自行估算、加總或推算出新數字（例如「超過50項」「累計30項」這類合計），也不可編造；此規則只供內部遵守，輸出內容中不可提及、聲明或解釋這條規則，也不可寫「依據日報」「未自行估算」這類說明；④文字必須通順自然、像人寫的工作總結，依主題歸納，每個主題用一兩句話說明做了什麼與成果；嚴禁把每天的數字羅列成數字串（例如「分別為4、2、5、5…」「累計優化項為3、5、7…」），同一類重複性工作用「每日」「持續」「多次」概括，每個主題最多只挑1～2個最具代表性的數字或金額；字數必須接近500字，但不可超過500字",
  "highlights": "本期亮點，200字以內，簡體中文，2-3項最有代表性成果，強調數據與影響，不可羅列數字串",
  "challenges": "本期挑戰，200字以內，簡體中文，遇到的困難與應對方式",
  "next_focus": "下期重點，200字以內，簡體中文，3-4項重點計劃；只描述方向，目標或預期數字若日報沒有提到就不要寫，不可自行設定任何具體數字目標",
  "agent_scores": {"實際產出提升": 0, "工具使用深度": 0, "學習分享": 0},
  "ai_tool_description": "AI工具使用說明，250-300字，簡體中文，只能根據本期日報實際提到的AI工具、Bot開發與成果撰寫；不可加入日報沒有提到的工具、功能、節省時數或金額，也不可自行估算、加總或推算出新數字（例如「超過X項」「累計X項」）"
}
"""



# ══════════════════════════════════════════════════════
#  資料庫操作
# ══════════════════════════════════════════════════════
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS diaries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT,
            raw_input TEXT,
            data_json TEXT,
            created_at TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS special_days (
            date TEXT PRIMARY KEY,
            type TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS self_reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label TEXT,
            review_json TEXT,
            created_at TEXT
        )
    """)
    conn.commit()
    conn.close()


def save_diary(date_str: str, raw_input: str, data: dict):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "INSERT INTO diaries (date, raw_input, data_json, created_at) VALUES (?, ?, ?, ?)",
        (date_str, raw_input,
         json.dumps(data, ensure_ascii=False),
         datetime.now(TAIWAN_TZ).isoformat())
    )
    conn.commit()
    conn.close()


_TRASH_DDL = """CREATE TABLE IF NOT EXISTS diaries_trash (
    id INTEGER, date TEXT, raw_input TEXT, data_json TEXT, created_at TEXT, deleted_at TEXT)"""


def replace_diary_for_date(date_str: str, raw_input: str, data: dict) -> int:
    """同一天只保留最新一篇：舊的先移進 diaries_trash（可救回）再寫入新的；回傳被覆蓋的舊篇數"""
    conn = sqlite3.connect(DB_PATH)
    try:
        c = conn.cursor()
        c.execute(_TRASH_DDL)
        now_iso = datetime.now(TAIWAN_TZ).isoformat()
        c.execute("SELECT id, date, raw_input, data_json, created_at FROM diaries WHERE date=?", (date_str,))
        old = c.fetchall()
        for r in old:
            c.execute("INSERT INTO diaries_trash VALUES (?,?,?,?,?,?)", (*r, now_iso))
        c.execute("DELETE FROM diaries WHERE date=?", (date_str,))
        c.execute(
            "INSERT INTO diaries (date, raw_input, data_json, created_at) VALUES (?, ?, ?, ?)",
            (date_str, raw_input, json.dumps(data, ensure_ascii=False), now_iso)
        )
        conn.commit()
        return len(old)
    finally:
        conn.close()


def dedupe_diaries() -> int:
    """把過去同一天重複的日報，只留最新一篇，其餘移進 diaries_trash（可救回）；回傳移走的篇數"""
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute(_TRASH_DDL)
        c.execute("SELECT id, date, raw_input, data_json, created_at FROM diaries "
                  "WHERE id NOT IN (SELECT MAX(id) FROM diaries GROUP BY date)")
        old = c.fetchall()
        now_iso = datetime.now(TAIWAN_TZ).isoformat()
        for r in old:
            c.execute("INSERT INTO diaries_trash VALUES (?,?,?,?,?,?)", (*r, now_iso))
            c.execute("DELETE FROM diaries WHERE id=?", (r[0],))
        conn.commit()
        conn.close()
        return len(old)
    except Exception as e:
        logger.warning(f"整理重複日報時發生錯誤（不影響運作）：{type(e).__name__}")
        return 0


def get_latest_diary_for_date(date_str: str):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "SELECT id, raw_input, data_json FROM diaries WHERE date=? ORDER BY id DESC LIMIT 1",
        (date_str,)
    )
    row = c.fetchone()
    conn.close()
    if row:
        return row[0], row[1], json.loads(row[2])
    return None


def update_diary(diary_id: int, raw_input: str, data: dict):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "UPDATE diaries SET raw_input=?, data_json=? WHERE id=?",
        (raw_input, json.dumps(data, ensure_ascii=False), diary_id)
    )
    conn.commit()
    conn.close()


def search_diaries(keyword: str, limit: int = 15):
    """在每天最新一篇日報的原文中搜尋關鍵字（金額可不管有沒有千分位逗號）；回傳 (總天數, [(日期, 片段)])"""
    import unicodedata
    norm = lambda s: unicodedata.normalize("NFKC", s).lower()
    kw = norm(keyword.strip())
    kws = {kw, kw.replace(",", "")}
    plain = kw.replace(",", "")
    if re.fullmatch(r"\d{4,}", plain):
        kws.add(f"{int(plain):,}")
    kws.discard("")
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT date, raw_input FROM diaries WHERE id IN (SELECT MAX(id) FROM diaries GROUP BY date) ORDER BY date DESC")
    rows = c.fetchall()
    conn.close()
    hits = []
    for date, raw in rows:
        for line in (raw or "").splitlines():
            nl = norm(line)
            pos = [nl.find(k) for k in kws if k in nl]
            if pos:
                i = min(pos)
                s = line.strip()
                if len(s) > 90:
                    start = max(0, min(i, len(s)) - 30)
                    s = ("…" if start else "") + s[start:start + 90] + "…"
                hits.append((date, s))
                break
    return len(hits), hits[:limit]


def trash_today_diaries(date_str: str) -> int:
    """刪除某天所有日報，但先複製到 diaries_trash（可還原）；回傳刪除筆數"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS diaries_trash (
        id INTEGER, date TEXT, raw_input TEXT, data_json TEXT, created_at TEXT, deleted_at TEXT)""")
    c.execute("SELECT id, date, raw_input, data_json, created_at FROM diaries WHERE date=?", (date_str,))
    rows = c.fetchall()
    now_iso = datetime.now(TAIWAN_TZ).isoformat()
    for r in rows:
        c.execute("INSERT INTO diaries_trash VALUES (?,?,?,?,?,?)", (*r, now_iso))
    c.execute("DELETE FROM diaries WHERE date=?", (date_str,))
    conn.commit()
    conn.close()
    return len(rows)


def get_diaries_in_range(start: str, end: str) -> list:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "SELECT date, data_json FROM diaries WHERE id IN ("
        "SELECT MAX(id) FROM diaries WHERE date>=? AND date<=? GROUP BY date) ORDER BY date ASC",
        (start, end)
    )
    rows = c.fetchall()
    conn.close()
    return [(r[0], json.loads(r[1])) for r in rows]


SECRETARY_DB = "/root/secretary-bot/secretary.db"  # Mini App（secretary-bot）的請假資料，只讀不改
_PARTIAL_RE = re.compile(r"\d{1,2}(?::\d{2})?\s*[-~–—]\s*\d{1,2}(?::\d{2})?|半天|半日")


def _is_partial_leave(note: str) -> bool:
    """備註看起來只請部分時段（例如「補休17-19」「事假4H」「半天」）→ 不算整天請假"""
    n = note or ""
    if _PARTIAL_RE.search(n):
        return True
    m = re.search(r"(\d+(?:\.\d+)?)\s*[hH小時时]", n)
    return bool(m and float(m.group(1)) < 8)


def _leave_type_from_note(note: str, leave_type: str) -> str:
    text = f"{note or ''} {leave_type or ''}"
    if "病" in text:
        return "病假"
    if "生理" in text:
        return "生理假"
    if "特休" in text or "年假" in text:
        return "年假"
    return "其他"


def get_secretary_leaves(start: str = None, end: str = None) -> dict:
    """讀 Mini App 裡 Luna 本人的整天請假（同事的不讀、部分時段的不算）；回傳 {日期: (假別, 備註)}。
    讀不到時回傳空的，不影響日報機器人運作。"""
    try:
        conn = sqlite3.connect(f"file:{SECRETARY_DB}?mode=ro", uri=True, timeout=5)
        sql = "SELECT leave_date, note, leave_type FROM leaves WHERE LOWER(TRIM(person_name))='luna'"
        args = []
        if start and end:
            sql += " AND leave_date>=? AND leave_date<=?"
            args = [start, end]
        rows = conn.execute(sql + " ORDER BY leave_date", args).fetchall()
        conn.close()
    except Exception as e:
        logger.warning(f"讀取 Mini App 請假資料失敗（{type(e).__name__}），本次只用日報機器人自己的標記")
        return {}
    out = {}
    for d, note, lt in rows:
        if _is_partial_leave(note):
            continue
        out[d] = (_leave_type_from_note(note, lt), (note or "").strip())
    return out


def get_special_days(year: int, month: int) -> dict:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    prefix = f"{year:04d}-{month:02d}"
    c.execute("SELECT date, type, label FROM special_days WHERE date LIKE ?", (prefix + "%",))
    rows = c.fetchall()
    conn.close()
    own = {r[0]: (r[1], r[2] or "") for r in rows}
    # Mini App 的請假一併顯示；同一天以日報機器人自己的標記為準
    return {**get_secretary_leaves(prefix + "-01", prefix + "-31"), **own}


def get_special_dates_in_range(start: str, end: str) -> set:
    """區間內被標記為請假／特殊日的日期集合"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT date FROM special_days WHERE date>=? AND date<=?", (start, end))
    rows = {r[0] for r in c.fetchall()}
    conn.close()
    return rows | set(get_secretary_leaves(start, end))


def save_special_day(date_str: str, leave_type: str, label: str = ""):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO special_days (date, type, label) VALUES (?, ?, ?)", (date_str, leave_type, label))
    conn.commit()
    conn.close()


def delete_special_day(date_str: str):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("DELETE FROM special_days WHERE date=?", (date_str,))
    conn.commit()
    conn.close()


def get_all_special_days(month_prefix: str = None) -> list:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    if month_prefix:
        c.execute("SELECT date, type FROM special_days WHERE date LIKE ? ORDER BY date", (month_prefix + "%",))
    else:
        c.execute("SELECT date, type FROM special_days ORDER BY date")
    rows = c.fetchall()
    conn.close()
    sec = get_secretary_leaves(*( (month_prefix + "-01", month_prefix + "-31") if month_prefix else (None, None) ))
    have = {r[0] for r in rows}
    rows = list(rows) + [(d, v[0]) for d, v in sec.items() if d not in have]
    return sorted(rows)


def save_self_review(label: str, data: dict):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "INSERT INTO self_reviews (label, review_json, created_at) VALUES (?, ?, ?)",
        (label, json.dumps(data, ensure_ascii=False), datetime.now(TAIWAN_TZ).isoformat())
    )
    conn.commit()
    conn.close()


# ══════════════════════════════════════════════════════
#  Groq API 呼叫
# ══════════════════════════════════════════════════════
# 模型備援清單：改為讀取共用設定檔 model_config.py（供 model_watch.py 共用同一份清單）
import sys
sys.path.append("/root/shared-bot-config")
from model_config import GROQ_MODEL_FALLBACK_LIST
from shared_config import REASONING_EFFORT

_notify_last = {}


def notify_owner(text: str, key: str = None, cooldown: int = 600):
    """主動傳 Telegram 給 Luna（同一類通知在 cooldown 秒內只傳一次，避免洗版）；失敗不影響主流程。
    可在背景執行緒中呼叫。"""
    try:
        if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
            return
        k = key or text[:60]
        now = time.time()
        if now - _notify_last.get(k, 0) < cooldown:
            return
        _notify_last[k] = now
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text[:3500]},
            timeout=10,
        )
    except Exception as e:
        logger.warning(f"主動通知傳送失敗（{type(e).__name__}）")  # 不記錄細節，避免網址含 token


def _groq_json(system_prompt: str, user_text: str, temperature: float = 0.3) -> dict:
    """呼叫 Groq，回傳 JSON dict（含防呆清洗、模型自動備援）"""
    last_error = None
    for idx, model_name in enumerate(GROQ_MODEL_FALLBACK_LIST):
        try:
            resp = groq_client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_text},
                ],
                temperature=temperature,
                reasoning_effort=REASONING_EFFORT,
            )
            raw = resp.choices[0].message.content.strip()
            if raw.startswith("```"):
                raw = re.sub(r"^```(?:json)?", "", raw).strip()
                raw = re.sub(r"```$", "", raw).strip()
            result = json.loads(raw)
            if idx > 0:
                logging.warning(f"[模型備援] 主模型失敗，已改用備用模型「{model_name}」成功處理。")
                notify_owner(f"⚠️ 主 AI 模型呼叫失敗，已自動改用備用模型「{model_name}」。功能照常，但品質可能略有不同。",
                             key="model_fallback", cooldown=6 * 3600)
            return result
        except Exception as e:
            last_error = e
            logging.error(f"[模型備援] 模型「{model_name}」呼叫失敗：{e}")
            continue
    notify_owner(f"❌ 所有 AI 模型都呼叫失敗，日報整理與員工自評暫時無法使用。\n最後錯誤：{str(last_error)[:200]}",
                 key="all_models_failed", cooldown=1800)
    raise RuntimeError(f"所有備援模型皆呼叫失敗，最後錯誤：{last_error}")


def call_groq_intent(user_text: str) -> dict:
    return _groq_json(INTENT_PROMPT, user_text, temperature=0.1)


def call_groq_parse(user_text: str) -> dict:
    return _groq_json(DIARY_PARSE_PROMPT, user_text, temperature=0.3)


def call_groq_self_review(diary_summary: str) -> dict:
    return _groq_json(SELF_REVIEW_PROMPT, diary_summary, temperature=0.4)


# ══════════════════════════════════════════════════════
#  日報格式化：V1（系統表單格式）
# ══════════════════════════════════════════════════════
import re as _re

_UNIT_MAP = {"项": "項", "间": "間", "个": "個", "场": "場", "张": "張", "笔": "筆"}
_UNITS = "項项件次筆笔桶人間间支張张個个場场台套"

def _find_unsupported_numbers(review: dict, source_text: str) -> list:
    """找出自評內容中、日報原文沒有出現過的數字（AI 自行加總或編造的）；有單位的數字連單位一起比對"""
    def _tokens(text):
        text = _re.sub(r"(?<![\d,.])\d{1,2}\s?[\.、](?=\s)", " ", text)
        pairs, nums = set(), set()
        for num, unit in _re.findall(r"(\d[\d,]*\.?\d*)\s?([" + _UNITS + r"])?", text):
            num = num.replace(",", "").rstrip(".")
            if not num:
                continue
            nums.add(num)
            if unit:
                pairs.add((num, _UNIT_MAP.get(unit, unit)))
        return nums, pairs
    src_nums, src_pairs = _tokens(source_text)
    out = []
    for key in ("work_description", "highlights", "challenges", "next_focus", "ai_tool_description"):
        val = review.get(key, "")
        if not isinstance(val, str):
            val = str(val)
        nums, pairs = _tokens(val)
        for num in sorted(nums):
            with_unit = [p for p in pairs if p[0] == num]
            if with_unit:
                ok = all(p in src_pairs for p in with_unit)
            else:
                ok = num in src_nums
            label = num + (with_unit[0][1] if with_unit else "")
            if not ok and label not in out:
                out.append(label)
    return out


def _number_tokens(text: str):
    """抽出文字中的數字（去千分位、全形轉半形）；有單位的另存 (數字, 單位)"""
    import unicodedata
    text = unicodedata.normalize("NFKC", text)
    text = _re.sub(r"(?<![\d,.])\d{1,2}\s?[\.、](?=\s)", " ", text)
    pairs, nums = set(), set()
    for num, unit in _re.findall(r"(\d[\d,]*\.?\d*)\s?([" + _UNITS + r"])?", text):
        num = num.replace(",", "").rstrip(".")
        if not num:
            continue
        nums.add(num)
        if unit:
            pairs.add((num, _UNIT_MAP.get(unit, unit)))
    return nums, pairs


def _collect_strings(obj) -> list:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in _collect_strings(v)]
    if isinstance(obj, (list, tuple)):
        return [s for v in obj for s in _collect_strings(v)]
    return []


# 提示詞規定「原文沒數字時填 1次／1項」，這是預設補位，不算 AI 編造
_DEFAULT_FILLERS = {("1", "次"), ("1", "項")}


def _find_unsupported_numbers_in_data(data: dict, source_text: str) -> list:
    """找出整理後日報中、使用者原文沒有出現過的數字（AI 自行推算或寫錯的）"""
    src_nums, src_pairs = _number_tokens(source_text)
    out = []
    for val in _collect_strings(data):
        nums, pairs = _number_tokens(val)
        for num in sorted(nums):
            with_unit = [p for p in pairs if p[0] == num]
            if with_unit:
                ok = all(p in src_pairs or p in _DEFAULT_FILLERS for p in with_unit)
            else:
                ok = num in src_nums
            label = num + (with_unit[0][1] if with_unit else "")
            if not ok and label not in out:
                out.append(label)
    return out


def _find_dropped_numbers(data: dict, source_text: str) -> list:
    """找出你原文中的重要數字（金額、帶單位的數量），整理後的日報卻沒有出現的"""
    import unicodedata
    out_nums = set()
    for v in _collect_strings(data):
        out_nums |= _number_tokens(v)[0]
    text = unicodedata.normalize("NFKC", source_text)
    src_nums, src_pairs = _number_tokens(text)
    cand = {}
    for num, unit in src_pairs:
        cand[num] = num + unit
    for m in _re.findall(r"(?:NT\$|NTD|\$|¥)\s?(\d[\d,]*\.?\d*)", text):
        n = m.replace(",", "").rstrip(".")
        if n:
            cand.setdefault(n, "NT$" + n)
    for m in _re.findall(r"(\d[\d,]*\.?\d*)\s?元", text):
        n = m.replace(",", "").rstrip(".")
        if n:
            cand.setdefault(n, n + "元")
    for n in src_nums:
        if n.isdigit() and len(n) >= 4:
            cand.setdefault(n, n)
    out = []
    for num, label in sorted(cand.items()):
        digits = num.replace(".", "")
        if _re.fullmatch(r"(19|20)\d\d", num):          # 年份
            continue
        if len(digits) >= 8 or (num.startswith("0") and "." not in num and len(num) > 1):  # 電話／編號
            continue
        if num not in out_nums:
            out.append(label)
    return out


def call_groq_parse_checked(raw_text: str):
    """整理日報並核對數字：①整理後出現原文沒有的數字 ②原文的重要數字被漏掉。
    有問題時自動重試一次，取問題較少的一份；回傳 (data, 要顯示給使用者的警告文字，沒問題為空字串)"""
    def _check(d):
        return (_find_unsupported_numbers_in_data(d, raw_text), _find_dropped_numbers(d, raw_text))
    data = call_groq_parse(raw_text)
    extra, dropped = _check(data)
    if extra or dropped:
        data2 = call_groq_parse(raw_text)
        extra2, dropped2 = _check(data2)
        if len(extra2) + len(dropped2) < len(extra) + len(dropped):
            data, extra, dropped = data2, extra2, dropped2
    warn = []
    if extra:
        warn.append("⚠️ 以下數字在你的原文找不到（可能是 AI 改寫或推算），貼上公司系統前請確認或刪除：" + "、".join(extra))
    if dropped:
        warn.append("⚠️ 你原文有這些數字，整理後的日報裡沒有，請確認要不要補上：" + "、".join(dropped))
    return data, "\n\n".join(warn)


_NUMBER_DUMP = _re.compile(r"\d+(?:\s?、\s?\d+){3,}")


def _has_number_dump(review: dict) -> bool:
    """內容裡是否有連續4個以上、用頓號串起來的數字（把每天數字原封不動羅列）"""
    for key in ("work_description", "highlights", "challenges", "next_focus", "ai_tool_description"):
        v = review.get(key, "")
        if _NUMBER_DUMP.search(v if isinstance(v, str) else str(v)):
            return True
    return False


def _missing_score_keys(review: dict) -> list:
    """AI 沒給出（或格式不對）的分數項目"""
    miss = []
    sc, ag = review.get("scores", {}), review.get("agent_scores", {})
    for k in ("成果", "主動", "協作"):
        _get_score(sc if isinstance(sc, dict) else {}, k, 0, miss)
    for k in ("實際產出提升", "工具使用深度", "學習分享"):
        _get_score(ag if isinstance(ag, dict) else {}, k, 0, miss)
    return miss


def _self_review_checked(summary: str):
    """產出員工自評；數字在原文找不到、或 AI 漏給分數時，最多重試3次，取問題最少的一份。
    （在背景執行緒中跑，不卡住機器人）"""
    best = None
    for attempt in range(4):
        review = call_groq_self_review(summary)
        bad = _find_unsupported_numbers(review, summary)
        score = (len(_missing_score_keys(review)), len(bad), int(_has_number_dump(review)))
        if best is None or score < best[0]:
            best = (score, review, bad)
        if score == (0, 0, 0):
            break
    return best[1], best[2]


def _get_score(scores: dict, key: str, default, missing: list):
    """取分數；AI 沒給或格式不對時用預設值，並記錄下來以便提醒"""
    try:
        v = float(scores[key])
        if not (0 <= v <= 100):
            raise ValueError
        return int(v) if v == int(v) else v
    except Exception:
        missing.append(key)
        return default


def build_v1(data: dict, date_str: str) -> str:
    STATUS_ICON = {
        "完成": "✅", "跟進中": "🔄", "待確認": "⏳", "已上報": "📢"
    }

    lines = [
        "📋 集團綜合部－行政組｜工作日報",
        "══════════════════════════",
        f"日期：{date_str}　　職級：L2",
        f"填報人：Luna（資深行政專員）",
        "══════════════════════════",
        "",
        "① 今日執行結果 RESULTS",
        "──────────────────────",
    ]

    for item in data.get("today_results", []):
        icon = STATUS_ICON.get(item.get("status", "完成"), "✅")
        lines.append(f"{icon} [{item['tag']}]")
        lines.append(f"   {item['text']}")
        if item.get("status") and item["status"] != "完成":
            lines.append(f"   狀態：{item['status']}")
        lines.append("")

    lines += [
        "② 阻塞事項 BLOCKERS",
        "──────────────────────",
        data.get("blockers", "無"),
        "",
        "③ 異常上報 REVIEW",
        "──────────────────────",
        data.get("exceptions", "無"),
        "",
        "④ 明日計畫 NEXT STEPS",
        "──────────────────────",
    ]

    plan = data.get("tomorrow_plan", [])
    if plan:
        for i, p in enumerate(plan, 1):
            lines.append(f"{i}. {p}")
    else:
                lines.append("無")

    ai = data.get("ai_usage", "無")
    if ai and ai != "無":
        lines += ["", "⑤ AI 工具應用紀錄", "──────────────────────", ai]

    return "\n".join(lines)


# ══════════════════════════════════════════════════════
#  日報格式化：V2（簡中 Telegram 格式）
# ══════════════════════════════════════════════════════
def build_v2(data: dict, date_str: str) -> str:
    """V2：簡中 Telegram 格式（對齊 Mio 規範）"""

    # 今日結果
    results_lines = []
    for item in data.get("today_results", []):
        tag    = cc.convert(item.get("tag", ""))
        text   = cc.convert(item.get("text", ""))
        status = cc.convert(item.get("status", "已完成"))
        results_lines.append(f"【{tag}】{text}｜{cc.convert(item.get("status", "已完成"))}")
    results_text = "\n".join(results_lines) if results_lines else "（无）"

    # 死鎖阻礙
    blockers_cn = cc.convert(data.get("blockers", "无"))

    # 異常復盤
    exceptions_cn = cc.convert(data.get("exceptions", "无"))

    # 明日計劃
    plan = data.get("tomorrow_plan", [])
    if plan:
        plan_text = "\n".join(f"{i}. {cc.convert(p)}" for i, p in enumerate(plan, 1))
    else:
        plan_text = "无"

    # AI應用
    ai = data.get("ai_usage", "无")
    ai_section = ""
    if ai and ai not in ("無", "无"):
        ai_cn = cc.convert(ai)
        ai_section = f"\n\n## 【制度优化/AI】\n\n- AI工具应用：{ai_cn}"

    v2 = (
        f"[REPORT-ORG:行政部] [LEVEL:L2] [TYPE:日报] [DATE:{date_str}]\n"
        f"\n"
        f"> 提交人: Luna\n"
        f"> 岗位: 资深行政专员\n"
        f"> 层级: L2\n\n"
        f"## 【今日结果】\n\n"
        f"- 今日工作：\n"
        f"{results_text}\n\n"
        f"## 【死锁阻碍】\n\n"
        f"- 卡点描述：\n"
        f"{blockers_cn}\n\n"
        f"## 【异常复盘】\n\n"
        f"- 异常事项：\n"
        f"{exceptions_cn}\n\n"
        f"## 【明日计划】\n\n"
        f"- 明日TOP 3任务：\n"
        f"{plan_text}"
        f"{ai_section}"
    )
    return v2

# ══════════════════════════════════════════════════════
#  月曆圖生成（深紫色主題）
# ══════════════════════════════════════════════════════
LEAVE_COLOR_MAP = {
    "病假":   (180, 60,  60),
    "事假":   (180, 80,  80),
    "年假":   (200, 100, 140),
    "生理假": (220, 100, 160),
    "其他":   (120, 120, 130),
}


def generate_calendar_image(year: int, month: int) -> str:
    now = datetime.now(TAIWAN_TZ)
    today = now.strftime("%Y-%m-%d")

    special = get_special_days(year, month)

    # 計算本月工作日（排除週六日）
    cal = calendar.monthcalendar(year, month)
    all_workdays = []
    for week in cal:
        for i, day in enumerate(week):
            if day != 0 and i < 5:  # 週一~週五
                all_workdays.append(f"{year:04d}-{month:02d}-{day:02d}")

    # 已填日報的日期
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    prefix = f"{year:04d}-{month:02d}"
    c.execute("SELECT DISTINCT date FROM diaries WHERE date LIKE ?", (prefix + "%",))
    submitted_dates = {r[0] for r in c.fetchall()}
    conn.close()

    workday_count = len([d for d in all_workdays if d not in special])
    submitted_workdays = [d for d in all_workdays if d in submitted_dates and d not in special]
    submitted_count = len(submitted_workdays)
    rate = submitted_count / workday_count * 100 if workday_count > 0 else 0

    # ── 繪圖設定 ──
    W, H = 700, 560
    BG         = (18,  16,  35)
    SURFACE    = (30,  25,  55)
    ACCENT     = (130, 100, 220)
    TODAY_RING = (255, 190, 50)
    TEXT_MAIN  = (235, 230, 255)
    TEXT_SUB   = (150, 140, 190)
    GREEN_DONE = (60,  160, 100)
    GREY_OFF   = (50,  45,  75)

    img  = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    try:
        font_title  = ImageFont.truetype(FONT_PATH, 22)
        font_header = ImageFont.truetype(FONT_PATH, 16)
        font_day    = ImageFont.truetype(FONT_PATH, 18)
        font_small  = ImageFont.truetype(FONT_PATH, 13)
        font_stat   = ImageFont.truetype(FONT_PATH, 15)
    except Exception:
        font_title  = ImageFont.load_default()
        font_header = font_day = font_small = font_stat = font_title

    # 標題
    title = f"{year}年{month}月  日報進度"
    draw.text((W // 2, 28), title, font=font_title, fill=TEXT_MAIN, anchor="mm")

    # 統計列
    stat_text = f"已填 {submitted_count} 天 ／ 工作日 {workday_count} 天 ／ 完成率 {rate:.0f}%"
    draw.text((W // 2, 56), stat_text, font=font_stat, fill=TEXT_SUB, anchor="mm")

    # 進度條
    bar_x, bar_y, bar_w, bar_h = 60, 72, W - 120, 10
    draw.rounded_rectangle([bar_x, bar_y, bar_x + bar_w, bar_y + bar_h], radius=5, fill=GREY_OFF)
    fill_w = int(bar_w * rate / 100)
    if fill_w > 0:
        draw.rounded_rectangle([bar_x, bar_y, bar_x + fill_w, bar_y + bar_h], radius=5, fill=ACCENT)

    # 星期標題
    weekdays = ["一", "二", "三", "四", "五", "六", "日"]
    col_w = (W - 80) // 7
    for i, wd in enumerate(weekdays):
        cx = 40 + i * col_w + col_w // 2
        color = TEXT_SUB if i < 5 else (180, 80, 80)
        draw.text((cx, 100), wd, font=font_header, fill=color, anchor="mm")

    # 分隔線
    draw.line([(40, 114), (W - 40, 114)], fill=SURFACE, width=1)

    # 日期格子
    row_y = 130
    for week in cal:
        for i, day in enumerate(week):
            if day == 0:
                continue
            date_str_cell = f"{year:04d}-{month:02d}-{day:02d}"
            cx = 40 + i * col_w + col_w // 2
            cy = row_y + 24

            is_weekend   = (i >= 5)
            is_today     = (date_str_cell == today)
            is_submitted = (date_str_cell in submitted_dates)
            is_special   = (date_str_cell in special)
            leave_type, day_label = special.get(date_str_cell, ("", ""))

            # 背景圓
            r = 20
            if is_special:
                circle_color = LEAVE_COLOR_MAP.get(leave_type, LEAVE_COLOR_MAP["其他"])
                draw.ellipse([cx-r, cy-r, cx+r, cy+r], fill=circle_color)
            elif is_submitted and not is_weekend:
                draw.ellipse([cx-r, cy-r, cx+r, cy+r], fill=GREEN_DONE)
            elif is_weekend:
                draw.ellipse([cx-r, cy-r, cx+r, cy+r], fill=GREY_OFF)

            # 今日外框
            if is_today:
                draw.ellipse([cx-r-3, cy-r-3, cx+r+3, cy+r+3], outline=TODAY_RING, width=2)

            # 日期數字
            if is_weekend:
                num_color = (120, 110, 150)
            elif is_special or is_submitted:
                num_color = (240, 240, 240)
            else:
                num_color = TEXT_MAIN
            draw.text((cx, cy), str(day), font=font_day, fill=num_color, anchor="mm")

            # 假別小字
            if is_special and leave_type:
                draw.text((cx, cy + r + 8), day_label if day_label else leave_type, font=font_small, fill=TEXT_SUB, anchor="mm")

        row_y += 68

    # 圖例
    legend_items = [
        (GREEN_DONE, "已填日報"),
        (LEAVE_COLOR_MAP["病假"], "病假"),
        (LEAVE_COLOR_MAP["年假"], "年/特休"),
        (LEAVE_COLOR_MAP["生理假"], "生理假"),
        (LEAVE_COLOR_MAP["其他"], "其他假"),
        (GREY_OFF, "例假日"),
    ]
    lx, ly = 40, H - 36
    for color, label in legend_items:
        draw.ellipse([lx, ly + 2, lx + 12, ly + 14], fill=color)
        draw.text((lx + 16, ly + 8), label, font=font_small, fill=TEXT_SUB, anchor="lm")
        lx += 90

    img.save(CALENDAR_IMG_PATH)
    return CALENDAR_IMG_PATH


# ══════════════════════════════════════════════════════
#  防呆：請假意圖硬規則檢查
# ══════════════════════════════════════════════════════
def _pass_leave_guard(text: str, dates: list) -> tuple[bool, str]:
    """回傳 (通過, 拒絕原因)"""
    if len(text.strip()) < MIN_LEAVE_TEXT_LEN:
        return False, "輸入太短，我不確定你的意思喔，請說清楚一點（例如：「明天病假」、「7/10 請年假」）。"

    has_digit = bool(re.search(r"\d", text))
    has_relative = any(kw in text for kw in RELATIVE_DATE_KEYWORDS)
    if not has_digit and not has_relative:
        return False, "看不到具體日期喔～請補充日期（例如：「7/10 病假」或「明天請假」）。"

    if len(dates) > MAX_LEAVE_DATES:
        return False, f"偵測到超過 {MAX_LEAVE_DATES} 個日期，怕誤判，請一次只標記幾天喔。"

    return True, None


# ══════════════════════════════════════════════════════
#  月曆發送
# ══════════════════════════════════════════════════════
async def send_calendar(update: Update, year: int, month: int):
    try:
        img_path = generate_calendar_image(year, month)
        with open(img_path, "rb") as f:
            await update.message.reply_photo(photo=f, caption=f"📅 {year}年{month}月 日報進度")
    except Exception as e:
        logger.exception("月曆圖生成失敗")
        await update.message.reply_text(f"⚠️ 月曆產生失敗：{e}")


# ══════════════════════════════════════════════════════
#  Google Drive 備份
# ══════════════════════════════════════════════════════
BACKUP_LOG = "/root/diary-bot/backup.log"  # 由排程 backup_to_drive.py 寫入（每週日 22:00 台灣時間上傳 Google Drive）


def drive_backup_status():
    """讀排程備份記錄，確認本週日的 Google Drive 備份是否成功；回傳 (狀態, 說明)"""
    try:
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        last = None
        with open(BACKUP_LOG, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "備份結果" in line or "中止本次備份" in line:
                    last = line.strip()
        if last is None:
            return "unknown", "備份記錄裡找不到結果"
        if not last.startswith(today_utc):
            return "unknown", f"今天沒有新的備份記錄（最後一筆：{last[:60]}）"
        if '"status":"ok"' in last.replace(" ", ""):
            return "ok", ""
        return "error", last[:140]
    except Exception as e:
        return "unknown", f"讀不到備份記錄：{str(e)[:80]}"


BACKUP_DIR = "/root/diary-bot/backups"


def local_backup(keep: int = 8):
    """本機備份整個資料庫（SQLite 官方備份方式），只保留最近 keep 份；回傳 (是否成功, 說明)"""
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        dest = os.path.join(BACKUP_DIR, f"diary_{datetime.now(TAIWAN_TZ).strftime('%Y%m%d')}.db")
        src = sqlite3.connect(DB_PATH)
        dst = sqlite3.connect(dest)
        src.backup(dst)
        dst.close()
        src.close()
        check = sqlite3.connect(dest)
        n = check.execute("SELECT COUNT(*) FROM diaries").fetchone()[0]
        check.close()
        files = sorted(f for f in os.listdir(BACKUP_DIR)
                       if re.fullmatch(r"diary_\d{8}\.db", f))
        for f in files[:-keep]:
            os.remove(os.path.join(BACKUP_DIR, f))
        return True, f"{n} 篇日報，{os.path.getsize(dest) // 1024} KB"
    except Exception as e:
        logger.exception(f"本機備份失敗：{e}")
        return False, str(e)[:120]


# ══════════════════════════════════════════════════════
#  排程：每日提醒 & 週日備份
# ══════════════════════════════════════════════════════
async def daily_reminder(context):
    now = datetime.now(TAIWAN_TZ)
    if now.weekday() >= 5:
        return
    today = now.strftime("%Y-%m-%d")
    if today in get_special_dates_in_range(today, today):
        return  # 今天已標記請假／特殊日，不提醒
    existing = get_latest_diary_for_date(today)
    if existing:
        return
    await context.bot.send_message(
        chat_id=TELEGRAM_CHAT_ID,
        text=(
            f"📋 Luna，今天（{today}）的日報還沒填喔！\n\n"
            "直接傳一段今天做了什麼給我，我幫你整理好 🙌"
        )
    )


async def weekly_backup(context):
    now = datetime.now(TAIWAN_TZ)
    if now.weekday() != 6:
        return
    local_ok, local_msg = local_backup()
    drive_status, drive_msg = drive_backup_status()
    lines = ["💾 週日備份結果"]
    lines.append(f"• 本機備份：{'✅ 成功（' + local_msg + '）' if local_ok else '❌ 失敗：' + local_msg}")
    if drive_status == "ok":
        lines.append("• Google Drive：✅ 成功")
    elif drive_status == "error":
        lines.append(f"• Google Drive：❌ 失敗（{drive_msg}）")
    else:
        lines.append(f"• Google Drive：⚠️ 無法確認是否成功（回應：{drive_msg}）")
    await context.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text="\n".join(lines))


# ══════════════════════════════════════════════════════
#  主訊息處理
# ══════════════════════════════════════════════════════
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_text = update.message.text.strip()
    now = datetime.now(TAIWAN_TZ)
    today_str = now.strftime("%Y-%m-%d")

    # 白名單：只服務指定使用者
    if str(update.effective_chat.id) != str(TELEGRAM_CHAT_ID):
        await update.message.reply_text("這個 Bot 只服務特定使用者喔 🙅")
        return

    # ── 指令：月曆 ──────────────────────────────────
    if user_text in ("月曆", "日曆", "月历", "日历", "7月月曆", "7月月历") or re.match(r"^\d{1,2}月月[曆歷历]$", user_text):
        await send_calendar(update, now.year, now.month)
        return

    # ── 指令：請假記錄 ──────────────────────────────
    leave_record_match = re.match(r"^請假記錄\s*(\d{1,2}月?)?$", user_text)
    if leave_record_match:
        month_hint = leave_record_match.group(1)
        if month_hint:
            m = int(re.search(r"\d+", month_hint).group())
            prefix = f"{now.year:04d}-{m:02d}"
        else:
            prefix = None

        rows = get_all_special_days(prefix)
        if not rows:
            await update.message.reply_text("目前沒有請假記錄喔。")
        else:
            lines = ["📅 請假記錄：\n"]
            for d, t in rows:
                lines.append(f"• {d}　{t}")
            await update.message.reply_text("\n".join(lines))
        return

    # ── 指令：查看特定日期日報 ─────────────────────
    date_lookup = re.search(r"查看\s*(\d{1,2})[/／](\d{1,2})\s*日?報?", user_text)
    if date_lookup:
        m, d = int(date_lookup.group(1)), int(date_lookup.group(2))
        try:
            target = datetime(now.year, m, d).strftime("%Y-%m-%d")
        except ValueError:
            await update.message.reply_text("日期格式無法識別，請用「查看 7/15 日報」這種格式。")
            return
        existing = get_latest_diary_for_date(target)
        if not existing:
            await update.message.reply_text(f"{target} 沒有日報記錄。")
            return
        _, _, data = existing
        await update.message.reply_text(build_v1(data, target))
        await update.message.reply_text(build_v2(data, target))
        return

    # ── 指令：搜尋歷史日報 ──────────────────────────
    search_match = re.match(r"^(?:搜尋|搜索)(?:\s+|\s*[：:]\s*)([^\n]{1,40})$", user_text)
    if search_match:
        kw = search_match.group(1).strip()
        total, hits = search_diaries(kw)
        if total == 0:
            await update.message.reply_text(f"🔍 找不到包含「{kw}」的日報。")
        else:
            lines = [f"🔍 搜尋「{kw}」：共 {total} 天" + (f"（只顯示最近 {len(hits)} 天）" if total > len(hits) else ""), ""]
            for d, snip in hits:
                lines.append(f"{d}　{snip}")
            await update.message.reply_text("\n".join(lines))
        return

    # ── 指令：重寫今天日報 ──────────────────────────
    rewrite_match = re.match(r"^(?:重寫|重写)\s*[：:]\s*(.+)$", user_text, re.S)
    if rewrite_match:
        new_raw = rewrite_match.group(1).strip()
        existing = get_latest_diary_for_date(today_str)
        if not existing:
            await update.message.reply_text("今天還沒有日報可以重寫，請直接傳今天的工作描述。")
            return
        diary_id = existing[0]
        try:
            await update.message.reply_text("重新整理中…")
            new_data, _bad = await asyncio.to_thread(call_groq_parse_checked, new_raw)
            update_diary(diary_id, new_raw, new_data)
            await update.message.reply_text("✅ 已用新內容取代今天的日報：")
            await update.message.reply_text(build_v1(new_data, today_str))
            await update.message.reply_text(build_v2(new_data, today_str))
            if _bad:
                await update.message.reply_text(_bad)
            await send_calendar(update, now.year, now.month)
        except Exception as e:
            logger.exception("重寫處理失敗")
            await update.message.reply_text(f"重寫失敗（原本的日報沒有被改動）：{e}")
        return

    # ── 指令：刪除今天日報（兩段式確認，刪除前先存進垃圾桶）──
    if user_text in ("刪除今天日報", "刪除今日日報", "删除今天日报", "删除今日日报"):
        if not get_latest_diary_for_date(today_str):
            await update.message.reply_text("今天沒有日報可以刪除。")
            return
        context.user_data["pending_delete"] = (today_str, datetime.now(TAIWAN_TZ).timestamp())
        await update.message.reply_text(f"⚠️ 確定要刪除 {today_str} 的日報嗎？2 分鐘內傳「確認刪除」才會執行。")
        return
    if user_text == "確認刪除":
        pend = context.user_data.get("pending_delete")
        if not pend or pend[0] != today_str or datetime.now(TAIWAN_TZ).timestamp() - pend[1] > 120:
            context.user_data.pop("pending_delete", None)
            await update.message.reply_text("沒有待確認的刪除（可能已逾時），請重新傳「刪除今天日報」。")
            return
        context.user_data.pop("pending_delete", None)
        n = trash_today_diaries(today_str)
        await update.message.reply_text(f"✅ 已刪除今天（{today_str}）的日報，共 {n} 筆。現在可以重新傳今天的日報了。")
        await send_calendar(update, now.year, now.month)
        return

    # ── 指令：員工自評 ──────────────────────────────
    if user_text.startswith("員工自評") or user_text.startswith("员工自评"):
        date_range = re.findall(r"(\d{4}-\d{2}-\d{2})", user_text)
        if len(date_range) >= 2:
            start_str, end_str = date_range[0], date_range[1]
        else:
            start_str = now.strftime("%Y-%m-01")
            end_str = today_str

        await update.message.reply_text("彙整日報資料中，請稍候…")

        entries = get_diaries_in_range(start_str, end_str)
        if not entries:
            await update.message.reply_text(f"找不到 {start_str} ~ {end_str} 的日報資料。")
            return

        # 計算工作日完成率
        import calendar as cal_mod
        s = datetime.strptime(start_str, "%Y-%m-%d")
        e = datetime.strptime(end_str, "%Y-%m-%d")
        # 與月曆圖同一套算法：請假／特殊日不算工作日，週末日報也不計入完成天數
        _special = get_special_dates_in_range(start_str, end_str)
        _days = [s + timedelta(days=i) for i in range((e - s).days + 1)]
        _leave_weekdays = sum(1 for d in _days if d.weekday() < 5 and d.strftime("%Y-%m-%d") in _special)
        total_workdays = sum(
            1 for d in _days
            if d.weekday() < 5 and d.strftime("%Y-%m-%d") not in _special
        )
        diary_dates = {
            d for d, _ in entries
            if datetime.strptime(d, "%Y-%m-%d").weekday() < 5 and d not in _special
        }
        _leave_note = f"（已扣除請假／特殊日 {_leave_weekdays} 天）" if _leave_weekdays else ""

        # 組合日報摘要
        summary_lines = [
            f"日報彙整期間：{start_str} ~ {end_str}",
            f"已填工作日：{len(diary_dates)} / {total_workdays}",
            "",
            "── 各日工作摘要 ──",
        ]
        for date_str, data in entries:
            results = data.get("today_results", [])
            texts = [f"[{r['tag']}] {r['text']}" for r in results]
            summary_lines.append(f"\n{date_str}：")
            summary_lines.extend(texts)
            ai = data.get("ai_usage", "")
            if ai and ai != "無":
                summary_lines.append(f"  AI應用：{ai}")

        summary = "\n".join(summary_lines)

        try:
            _missing_scores = []
            await update.message.reply_text("AI 撰寫中，約需 1～3 分鐘，期間可以繼續使用其他功能…")
            review, bad_numbers = await asyncio.wait_for(
                asyncio.to_thread(_self_review_checked, summary), timeout=SELF_REVIEW_TIMEOUT)
            review["_workday_total"] = total_workdays
            review["_diary_count"] = len(diary_dates)
            save_self_review(f"{start_str}~{end_str}", review)

            d_scores = review.get("dimension_scores", {})
            ai_score = review.get("ai_score", {})
            highlights = review.get("highlights", [])
            improvement = review.get("improvement", "")
            overall = review.get("overall_summary", "")

            sc          = review.get("scores", {})
            ag          = review.get("agent_scores", {})
            s_r         = _get_score(sc, "成果", 95, _missing_scores)
            s_a         = _get_score(sc, "主動", 94, _missing_scores)
            s_c         = _get_score(sc, "協作", 93, _missing_scores)
            综合         = round(s_r*0.5 + s_a*0.3 + s_c*0.2, 1)
            a_o         = _get_score(ag, "實際產出提升", 96, _missing_scores)
            a_d         = _get_score(ag, "工具使用深度", 97, _missing_scores)
            a_s         = _get_score(ag, "學習分享", 89, _missing_scores)
            agent综合    = round(a_o*0.6 + a_d*0.3 + a_s*0.1, 1)
            wd          = review.get("work_description", "")
            hl          = review.get("highlights", "")
            ch          = review.get("challenges", "")
            nf          = review.get("next_focus", "")
            ai          = review.get("ai_tool_description", "")

            await update.message.reply_text(
                f"📊 員工自評生成完畢\n"
                f"══════════════════════════\n"
                f"評估期間：{start_str} ~ {end_str}\n"
                f"日報完成率：{len(diary_dates)}/{total_workdays} 個工作日{_leave_note}\n\n"
                f"━━ 三維評分 ━━\n"
                f"成果（×50%）：{s_r} 分\n"
                f"主動（×30%）：{s_a} 分\n"
                f"協作（×20%）：{s_c} 分\n"
                f"綜合分預估：{综合}\n\n"
                f"━━ Agent效能自評 ━━\n"
                f"實際產出提升（×60%）：{a_o} 分\n"
                f"工具使用深度（×30%）：{a_d} 分\n"
                f"學習分享（×10%）：{a_s} 分\n"
                f"Agent綜合分：{agent综合}"
            )
            await update.message.reply_text(
                f"📝 本期總結（可直接貼上系統）\n"
                f"══════════════════════════\n"
                f"【工作說明】{len(wd)}字\n{wd}\n\n"
                f"【本期亮點】{len(hl)}字\n{hl}\n\n"
                f"【本期挑戰】{len(ch)}字\n{ch}\n\n"
                f"【下期重點】{len(nf)}字\n{nf}"
            )
            await update.message.reply_text(
                f"🤖 AI工具使用說明（{len(ai)}字）\n"
                f"══════════════════════════\n"
                f"{ai}"
            )
            if _missing_scores:
                await update.message.reply_text(
                    "⚠️ AI 沒有給出這些分數：" + "、".join(_missing_scores)
                    + "，上面顯示的是程式預設值，不是 AI 評的，請自行確認或重新產生。")
            if bad_numbers:
                await update.message.reply_text("⚠️ 以下數字在日報原文找不到（可能是 AI 自行推算），貼上公司系統前請確認或刪除：" + "、".join(bad_numbers))
        except asyncio.TimeoutError:
            logger.error("員工自評逾時")
            await update.message.reply_text(f"⚠️ 自評產生超過 {SELF_REVIEW_TIMEOUT // 60} 分鐘，已先中止（機器人沒有當機）。請稍後再傳一次「員工自評」。")
        except Exception as e:
            logger.exception("員工自評生成失敗")
            await update.message.reply_text(f"自評生成失敗：{e}")
        return

    # ── 指令：補充 ──────────────────────────────────
    if user_text.startswith("補充：") or user_text.startswith("补充："):
        supplement = user_text[3:].strip()
        existing = get_latest_diary_for_date(today_str)
        if not existing:
            await update.message.reply_text("今天還沒有日報，請先傳今天的工作描述。")
            return
        diary_id, raw_old, data_old = existing
        new_raw = raw_old + "\n補充：" + supplement
        try:
            await update.message.reply_text("處理補充內容中…")
            new_data, _bad = await asyncio.to_thread(call_groq_parse_checked, new_raw)
            update_diary(diary_id, new_raw, new_data)
            await update.message.reply_text("✅ 補充完成！更新後的日報：")
            await update.message.reply_text(build_v1(new_data, today_str))
            await update.message.reply_text(build_v2(new_data, today_str))
            if _bad:
                await update.message.reply_text(_bad)
            await send_calendar(update, now.year, now.month)
        except Exception as e:
            logger.exception("補充處理失敗")
            await update.message.reply_text(f"補充處理失敗：{e}")
        return

    # ── 意圖判斷：請假 or 日報 ──────────────────────
    await update.message.reply_text("收到，整理中…")
    try:
        intent_data = await asyncio.to_thread(call_groq_intent, user_text)
        intent     = intent_data.get("intent", "diary")
        dates      = intent_data.get("dates", [])
        leave_type = intent_data.get("leave_type", "其他")
        label       = intent_data.get("label", "")
        confidence = intent_data.get("confidence", "low")

        # 請假處理
        if intent == "leave" and confidence == "high":
            passed, reason = _pass_leave_guard(user_text, dates)
            if not passed:
                if reason:
                    await update.message.reply_text(reason)
                else:
                    # reason 為 None 表示根本不像請假，轉為日報處理
                    intent = "diary"
            else:
                now_year = datetime.now(TAIWAN_TZ).year
                fixed = []
                for d in dates:
                    parts = d.split("-")
                    if len(parts)==3 and int(parts[0]) < now_year:
                        d = str(now_year)+"-"+parts[1]+"-"+parts[2]
                    fixed.append(d)
                for d in fixed:
                    save_special_day(d, leave_type, label)
                dates_str = "、".join(fixed)
                await update.message.reply_text(f"✅ 已標記：{dates_str} → {label if label else leave_type}")
                await send_calendar(update, int(fixed[-1].split("-")[0]), int(fixed[-1].split("-")[1]))
                return

        # 取消請假
        if intent == "cancel" and confidence == "high":
            passed, reason = _pass_leave_guard(user_text, dates)
            if not passed:
                if reason:
                    await update.message.reply_text(reason)
                    return
                intent = "diary"
            else:
                for d in dates:
                    delete_special_day(d)
                dates_str = "、".join(dates)
                await update.message.reply_text(f"✅ 已取消標記：{dates_str}")
                _still = [d for d in dates if d in get_secretary_leaves(min(dates), max(dates))]
                if _still:
                    await update.message.reply_text("ℹ️ " + "、".join(_still) + " 是在 Mini App 登記的請假，月曆仍會顯示，要取消請到 Mini App 刪除。")
                await send_calendar(update, now.year, now.month)
                return

        # 日報處理
        if intent == "diary":
            data, _bad = await asyncio.to_thread(call_groq_parse_checked, user_text)
            replaced = replace_diary_for_date(today_str, user_text, data)
            if replaced:
                await update.message.reply_text("🔄 已用這次的內容覆蓋今天原本的日報，只保留最新版。")
            await update.message.reply_text(build_v1(data, today_str))
            await update.message.reply_text(build_v2(data, today_str))
            if _bad:
                await update.message.reply_text(_bad)
            await send_calendar(update, now.year, now.month)

    except Exception as e:
        logger.exception("訊息處理失敗")
        await update.message.reply_text(f"處理時發生錯誤，請再試一次。\n錯誤：{e}")


# ══════════════════════════════════════════════════════
#  錯誤與啟動通知
# ══════════════════════════════════════════════════════
async def on_error(update, context):
    """排程或處理流程出現沒被接住的錯誤時，主動通知 Luna（短暫的網路錯誤不通知）"""
    err = context.error
    logger.error("未處理的錯誤", exc_info=err)
    if type(err).__name__ in ("NetworkError", "TimedOut", "RetryAfter"):
        return
    await asyncio.to_thread(
        notify_owner,
        f"⚠️ 日報機器人發生未預期的錯誤：{type(err).__name__}: {str(err)[:200]}\n（已寫入日誌，如持續發生請截圖給 Claude）",
        "unhandled_error", 600)


async def on_start(app):
    """服務啟動（含更新後重啟）時通知一次"""
    await asyncio.to_thread(
        notify_owner,
        f"🟢 日報機器人已啟動（{datetime.now(TAIWAN_TZ).strftime('%Y-%m-%d %H:%M')}）",
        "start", 0)


# ══════════════════════════════════════════════════════
#  /start 指令
# ══════════════════════════════════════════════════════
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "嗨 Luna！我是鵝鵝日報小幫手 📋\n\n"
        "━━━━━━━━━━━━━━━━\n"
        "【主要功能】\n"
        "• 直接傳工作描述 → 自動整理 V1+V2 日報 + 月曆圖\n"
        "• 傳「補充：XXX」→ 追加修正今日日報\n"
        "• 傳請假句子（含日期）→ Bot 自動辨識並標記\n"
        "• 傳取消句子（含日期）→ Bot 自動辨識並取消\n"
        "• 傳「月曆」→ 查看本月進度圖\n"
        "• 傳「請假記錄」→ 查看所有請假\n"
        "• 傳「請假記錄 7月」→ 查看特定月份\n"
        "• 傳「查看 7/15 日報」→ 查看特定日期日報\n"
        "• 傳「搜尋 關鍵字或金額」→ 找出現在哪幾天的日報\n"
        "• 傳「重寫：新內容」→ 用新內容取代今天的日報\n"
        "• 傳「刪除今天日報」→ 刪除今天日報（需再確認一次）\n"
        "• 傳「員工自評」→ 產出本月評分報告\n"
        "• 傳「員工自評 2026-07-01 2026-07-31」→ 自訂期間\n"
        "━━━━━━━━━━━━━━━━\n"
        "輸入太模糊的話，Bot 會反問，不會亂猜 🙅\n\n"
        "範例：\n"
        "「今天完成商務中心3支門號續租，整理7月採購清單，"
        "協調清潔廠商驗收，明天跟進燈具維修進度」"
    )


# ══════════════════════════════════════════════════════
#  主程式
# ══════════════════════════════════════════════════════
def main():
    init_db()
    _n = dedupe_diaries()
    if _n:
        logger.info(f"已整理重複日報：{_n} 篇舊版移進 diaries_trash，每天只保留最新一篇")
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).post_init(on_start).build()

    # 指令
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_error_handler(on_error)

    # 排程：每日 14:00 台灣時間提醒（UTC 06:00）
    app.job_queue.run_daily(daily_reminder, time=datetime(2000, 1, 1, 6, 0, 0).time())

    # 排程：每週日 22:30 台灣時間回報備份結果（UTC 14:30；Drive 上傳由 22:00 的排程先跑）
    app.job_queue.run_daily(weekly_backup, time=datetime(2000, 1, 1, 14, 30, 0).time())

    logger.info("鵝鵝日報小幫手 v2.0 啟動中…")
    app.run_polling()


if __name__ == "__main__":
    main()
