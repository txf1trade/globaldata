"""
每日更新 indicators.json、headlines.json、meta.json（都放在 repo 根目錄）。

- 行情（股市指數、VIX、美債、黃金／白銀／銅／原油／天然氣／白金等商品期貨、比特幣、美元、日圓）：Yahoo Finance（yfinance）
- 高收益債利差、美國2年期公債殖利率：FRED 公開 CSV（不需要 API key）
- 新聞：Google 新聞 RSS（繁體中文）
- 抓不到的指標會保留上一次的數值與日期，不會清空。
- 行事曆：期貨結算日依交易所休市曆自動推算；FOMC、CPI、非農日期從官方網站自動抓；
  美股重要公司財報日（含公布後 EPS 實際 vs 預估、隔日股價）來自 Yahoo Finance。
- 標記 "manual": true 的指標（例如台股融資、升息機率、AI 債務）沒有免費資料來源，不會被自動改寫，請手動編輯 indicators.json。
"""
import csv
import io
import json
import math
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT
TW = timezone(timedelta(hours=8))

# id -> (Yahoo 代碼, 名稱, 類別, 單位, 說明)
YAHOO = {
    "spx":    ("^GSPC",    "標普500",            "股市", "點", "美股大盤；距一年高點跌逾10%即屬「修正」"),
    "ixic":   ("^IXIC",    "那斯達克",            "股市", "點", "科技股權重高，最能反映AI題材的資金進出"),
    "sox":    ("^SOX",     "費城半導體",          "股市", "點", "AI晶片股是本輪賣壓核心，台股連動高"),
    "twii":   ("^TWII",    "台股加權",            "股市", "點", "台股高度集中在電子與AI供應鏈"),
    "otc":    ("^TWOII",   "櫃買指數",            "股市", "點", "中小型股與電子題材股為主，散戶比重高，反映市場投機與資金熱度"),
    "n225":   ("^N225",    "日經225",             "股市", "點", "日本股市；也會受日圓與日銀升息影響"),
    "kospi":  ("^KS11",    "韓股KOSPI",           "股市", "點", "記憶體與半導體權重高"),
    "vix":    ("^VIX",     "VIX恐慌指數",         "恐慌與流動性", "", "30以上屬高度恐慌，代表避險需求急升"),
    "us10y":  ("^TNX",     "美國10年期公債殖利率", "利率與央行", "%", "全球借貸成本基準；5%是市場關注的穩定門檻"),
    "dxy":    ("DX-Y.NYB", "美元指數",            "利率與央行", "", "美元走強會把資金從新興市場抽走"),
    "usdjpy": ("JPY=X",    "美元兌日圓",          "利率與央行", "", "逼近160時日本可能干預；日圓急升會引發套利交易平倉"),
    "gold":   ("GC=F",     "黃金期貨",            "商品期貨", "美元", "每盎司。若和股市一起跌，代表投資人被迫賣資產換現金"),
    "silver": ("SI=F",     "白銀期貨",            "商品期貨", "美元", "每盎司。兼具避險與工業用途，波動比黃金大，方向通常與黃金一致"),
    "copper": ("HG=F",     "銅期貨",              "商品期貨", "美元", "每磅。被視為景氣的先行指標（銅博士），大跌常代表市場擔心需求轉弱"),
    "wti":    ("CL=F",     "WTI原油",             "商品期貨", "美元", "每桶。油價高會推升通膨、讓央行難以放鬆"),
    "brent":  ("BZ=F",     "布蘭特原油",          "商品期貨", "美元", "每桶。國際油價基準，與WTI價差反映區域供需差異"),
    "natgas": ("NG=F",     "天然氣期貨",          "商品期貨", "美元", "每百萬英熱單位。受天氣與庫存影響，單日波動大；影響電價與通膨"),
    "platinum": ("PL=F",   "白金期貨",            "商品期貨", "美元", "每盎司。汽車觸媒與工業需求為主，對景氣敏感度高於黃金"),
    "btc":    ("BTC-USD",  "比特幣",              "避險與商品", "美元", "高槓桿資產，常最先反映流動性收縮"),
}

# id -> (FRED 序列, 名稱, 類別, 單位, 說明)
FRED = {
    "hy_oas": ("BAMLH0A0HYM2", "美國高收益債利差", "恐慌與流動性", "%", "利差擴大代表企業借錢變貴、信用市場緊縮"),
    "us2y":   ("DGS2",         "美國2年期公債殖利率", "利率與央行", "%", "反映市場對聯準會升降息的預期"),
}

NEWS_QUERIES = [
    "全球股市 流動性",
    "聯準會 升息",
    "美債殖利率",
    "AI 股 拋售",
    "台股 外資 賣超",
]


def worst(*signals):
    order = {"red": 0, "yellow": 1, "green": 2}
    return min(signals, key=lambda s: order.get(s, 3))


def signal_for(i, value, change, drawdown):
    """燈號規則：red=壓力明顯、yellow=注意、green=正常。可依自己的判斷修改門檻。"""
    s = "green"
    if YAHOO.get(i, (None, None, ""))[2] == "股市":
        if change is not None:
            s = worst(s, "red" if change <= -3 else "yellow" if change <= -1.5 else "green")
        if drawdown is not None:
            s = worst(s, "red" if drawdown <= -10 else "yellow" if drawdown <= -5 else "green")
    elif i == "vix":
        s = "red" if value >= 30 else "yellow" if value >= 20 else "green"
    elif i == "us10y":
        s = "red" if value >= 5.0 else "yellow" if value >= 4.6 else "green"
    elif i == "us2y":
        s = "yellow" if value >= 4.5 else "green"
    elif i == "dxy":
        s = "red" if value >= 106 else "yellow" if value >= 103 else "green"
    elif i == "usdjpy":
        s = "red" if value >= 160 else "yellow" if value >= 155 else "green"
    elif i == "wti":
        s = "red" if value >= 100 else "yellow" if value >= 90 else "green"
    elif i == "gold":
        s = "yellow" if (change is not None and change <= -2) else "green"
    elif i == "silver":
        if change is not None:
            s = "red" if change <= -4 else "yellow" if change <= -2 else "green"
    elif i == "copper":
        if change is not None:
            s = "red" if change <= -3 else "yellow" if change <= -1.5 else "green"
    elif i == "brent":
        s = "red" if value >= 100 else "yellow" if value >= 90 else "green"
    elif i == "natgas":
        if change is not None:
            s = "red" if abs(change) >= 6 else "yellow" if abs(change) >= 3 else "green"
    elif i == "platinum":
        if change is not None:
            s = "red" if change <= -4 else "yellow" if change <= -2 else "green"
    elif i == "btc":
        if change is not None:
            s = "red" if change <= -5 else "yellow" if change <= -3 else "green"
        if drawdown is not None:
            s = worst(s, "red" if drawdown <= -30 else "yellow" if drawdown <= -20 else "green")
    elif i == "hy_oas":
        s = "red" if value >= 5 else "yellow" if value >= 4 else "green"
    return s


def fetch_yahoo(rows_by_id):
    try:
        import yfinance as yf
    except ImportError:
        print("yfinance 未安裝，略過行情更新", file=sys.stderr)
        return
    for i, (ticker, name, group, unit, note) in YAHOO.items():
        try:
            tk = yf.Ticker(ticker)
            hist = tk.history(period="1y", auto_adjust=False)
            hist = hist.dropna(subset=["Close"])
            if len(hist) < 2:
                raise ValueError("資料不足")
            close = float(hist["Close"].iloc[-1])
            prev = float(hist["Close"].iloc[-2])
            as_of = hist.index[-1].strftime("%Y-%m-%d")
            # Yahoo 的日線常常晚一天才補上亞洲市場當天那一根，用小時線補
            try:
                intraday = tk.history(period="5d", interval="60m", auto_adjust=False).dropna(subset=["Close"])
                if len(intraday):
                    last_day = intraday.index[-1].strftime("%Y-%m-%d")
                    if last_day > as_of:
                        prev = close
                        close = float(intraday["Close"].iloc[-1])
                        as_of = last_day
            except Exception as e:
                print(f"{i} 小時線讀取失敗，使用日線：{e}", file=sys.stderr)
            high = max(float(hist["Close"].max()), close)
            if i == "us10y":
                if close > 20:  # 舊格式 ×10
                    close, prev = close / 10, prev / 10
                change, change_unit = round((close - prev) * 100), "bp"
            else:
                change, change_unit = round((close / prev - 1) * 100, 2), "%"
            drawdown = (close / high - 1) * 100 if high else None
            value = round(close, 2)
            extra = ""
            if drawdown is not None and drawdown <= -5 and group in ("股市", "避險與商品", "商品期貨"):
                extra = f"；距一年高點 {drawdown:.1f}%"
            rows_by_id[i] = {
                "id": i, "group": group, "name": name, "value": value, "unit": unit,
                "change": change, "change_unit": change_unit, "change_pt": round(close - prev, 2), "as_of": as_of,
                "signal": signal_for(i, value, change if change_unit == "%" else None, drawdown),
                "note": note + extra,
                "source_name": "Yahoo Finance",
                "source_url": f"https://finance.yahoo.com/quote/{urllib.request.quote(ticker)}",
            }
        except Exception as e:  # 保留舊值
            print(f"{i} ({ticker}) 更新失敗，保留舊值：{e}", file=sys.stderr)

    # 黃金與股市同跌 → 流動性壓力紅燈
    eq_red = sum(1 for k in ("spx", "ixic", "twii") if rows_by_id.get(k, {}).get("signal") == "red")
    g = rows_by_id.get("gold")
    if g and g.get("change") is not None and g["change"] <= -2 and eq_red >= 2:
        g["signal"] = "red"


def fetch_fred(rows_by_id):
    for i, (series, name, group, unit, note) in FRED.items():
        try:
            url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}"
            with urllib.request.urlopen(url, timeout=30) as r:
                text = r.read().decode("utf-8")
            pts = [(d, v) for d, v in csv.reader(io.StringIO(text)) if v not in ("", ".") and d[:1].isdigit()]
            d1, v1 = pts[-1]
            d0, v0 = pts[-2]
            value, prev = float(v1), float(v0)
            rows_by_id[i] = {
                "id": i, "group": group, "name": name, "value": round(value, 2), "unit": unit,
                "change": round((value - prev) * 100), "change_unit": "bp", "as_of": d1,
                "signal": signal_for(i, value, None, None), "note": note,
                "source_name": "FRED", "source_url": f"https://fred.stlouisfed.org/series/{series}",
            }
        except Exception as e:
            print(f"{i} ({series}) 更新失敗，保留舊值：{e}", file=sys.stderr)


def fetch_news(old_rows):
    try:
        import feedparser
    except ImportError:
        print("feedparser 未安裝，略過新聞更新", file=sys.stderr)
        return old_rows
    seen, out = set(), []
    cutoff = datetime.now(TW) - timedelta(days=7)
    for q in NEWS_QUERIES:
        url = ("https://news.google.com/rss/search?q=" + urllib.request.quote(q + " when:7d")
               + "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant")
        try:
            feed = feedparser.parse(url)
        except Exception as e:
            print(f"新聞 {q} 失敗：{e}", file=sys.stderr)
            continue
        for e in feed.entries[:4]:
            title = e.get("title", "").strip()
            link = e.get("link", "")
            if not title or not link.startswith("http") or title in seen:
                continue
            try:
                dt = datetime(*e.published_parsed[:6], tzinfo=timezone.utc).astimezone(TW)
            except Exception:
                dt = datetime.now(TW)
            if dt < cutoff:
                continue
            src = e.get("source", {}).get("title", "") if isinstance(e.get("source"), dict) else ""
            if src and title.endswith(" - " + src):
                title = title[: -len(" - " + src)]
            seen.add(title)
            out.append({"id": f"n{len(out)+1}", "date": dt.strftime("%Y-%m-%d"), "topic": q.split()[0],
                        "title": title, "source_name": src or "Google 新聞", "source_url": link})
    out.sort(key=lambda r: r["date"], reverse=True)
    return out[:12] if out else old_rows


# ---------- 行事曆：期貨結算日（交易所休市曆）與經濟數據日期（官方網站） ----------
from datetime import date

UA = {"User-Agent": "Mozilla/5.0 (market-risk-monitor; GitHub Actions)"}


def _get(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _cal(code):
    """交易所休市曆；套件不可用時回傳 None，改用「週一到週五」近似。"""
    try:
        import exchange_calendars as xc
        today = datetime.now(TW).date()
        return xc.get_calendar(code, start=str(today - timedelta(days=40)), end=str(today + timedelta(days=400)))
    except Exception as e:
        print(f"{code} 休市曆無法使用，改用平日近似：{e}", file=sys.stderr)
        return None


def _is_session(cal, d):
    if cal is None:
        return d.weekday() < 5
    try:
        return bool(cal.is_session(d.isoformat()))
    except Exception:
        return d.weekday() < 5


def _shift(cal, d, forward=True):
    """遇休市：forward=True 順延到下一個交易日，False 提前到前一個交易日。"""
    step = timedelta(days=1 if forward else -1)
    for _ in range(15):
        if _is_session(cal, d):
            return d
        d += step
    return d


def _nth_weekday(y, m, weekday, n):
    d = date(y, m, 1)
    d = d + timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _nth_last_session(cal, y, m, n):
    d = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
    found = 0
    for _ in range(40):
        if _is_session(cal, d):
            found += 1
            if found == n:
                return d
        d -= timedelta(days=1)
    return d


def settlement_events(days_ahead=45):
    """依各交易所規則推算結算日，遇休市依規則順延或提前。"""
    today = datetime.now(TW).date()
    end = today + timedelta(days=days_ahead)
    tw, kr, jp, us = _cal("XTAI"), _cal("XKRX"), _cal("XTKS"), _cal("XNYS")
    out = []
    y, m = today.year, today.month
    for _ in range(3):
        ym = f"{m}月"
        quarter = m in (3, 6, 9, 12)
        # 台指期：第三個週三，遇休市順延
        d = _shift(tw, _nth_weekday(y, m, 2, 3), True)
        out.append({"id": f"auto_txf_{y}{m:02d}", "date": d.isoformat(), "tw_time": "13:30", "region": "台灣",
                    "event": f"台指期{ym}合約結算",
                    "why": "結算價取13:00–13:30平均，結算前多空攻防常使尾盤波動放大",
                    "source_url": "https://www.taifex.com.tw/cht/5/fSPCalendar"})
        # 富台指：當月倒數第二個台灣交易日
        d = _nth_last_session(tw, y, m, 2)
        out.append({"id": f"auto_sgx_{y}{m:02d}", "date": d.isoformat(), "tw_time": "13:30", "region": "台灣",
                    "event": f"富台指（SGX）{ym}合約結算",
                    "why": "結算價取台股收盤前25分鐘平均，外資期現貨部位調整可能放大尾盤波動",
                    "source_url": "https://www.sgx.com/derivatives/products/ftse-taiwan-index-futures"})
        # 日經225 SQ：第二個週五，遇休市提前
        d = _shift(jp, _nth_weekday(y, m, 4, 2), False)
        out.append({"id": f"auto_sq_{y}{m:02d}", "date": d.isoformat(), "tw_time": "08:00（開盤）", "region": "日本",
                    "event": "日經225 " + ("季度大結算（SQ）" if quarter else "月結算（SQ）"),
                    "why": "以開盤價結算，開盤前後常出現大額買賣單",
                    "source_url": "https://www.jpx.co.jp/english/derivatives/rules/last-trading-day/"})
        if quarter:
            # 美股四巫日：第三個週五，遇休市提前
            d = _shift(us, _nth_weekday(y, m, 4, 3), False)
            out.append({"id": f"auto_quad_{y}{m:02d}", "date": d.isoformat(), "tw_time": "22:30起", "region": "美國",
                        "event": "美股四巫日",
                        "why": "股指期貨、選擇權、個股期權同步到期，台道瓊／台那斯達克同日結算；收盤前一小時（台北隔天凌晨）波動最大",
                        "source_url": "https://www.cmegroup.com/trading/equity-index/"})
            # 韓股四巫日：第二個週四，遇休市提前
            d = _shift(kr, _nth_weekday(y, m, 3, 2), False)
            out.append({"id": f"auto_krquad_{y}{m:02d}", "date": d.isoformat(), "tw_time": "14:20", "region": "韓國",
                        "event": "韓股四巫日",
                        "why": "指數期貨、選擇權與個股期貨同步到期，可能加劇外資進出與尾盤波動",
                        "source_url": "https://global.krx.co.kr/"})
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return [e for e in out if today.isoformat() <= e["date"] <= end.isoformat()]


_MONTHS = {k: i + 1 for i, k in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def _us_to_tw(d, hhmm):
    """美東時間 → 台灣時間（自動處理夏令時間）。"""
    from zoneinfo import ZoneInfo
    h, mi = hhmm
    t = datetime(d.year, d.month, d.day, h, mi, tzinfo=ZoneInfo("America/New_York")).astimezone(TW)
    return t.date(), t.strftime("%H:%M")


def parse_fomc(html):
    """解析 Fed 官網 FOMC 行程，回傳 [(會議最後一天 date, 文字, 是否公布經濟預測／點陣圖)]。日期後面有 * 代表有經濟預測（SEP）。"""
    import re
    out = []
    parts = re.split(r"(\d{4}) FOMC Meetings", html)
    for i in range(1, len(parts) - 1, 2):
        year = int(parts[i])
        body = parts[i + 1]
        for mon, days in re.findall(r'fomc-meeting__month[^>]*>\s*<strong>([A-Za-z/]+)</strong>.*?fomc-meeting__date[^>]*>\s*([\d\-]+\*?)', body, re.S):
            last_mon = mon.split("/")[-1][:3].lower()
            if last_mon not in _MONTHS:
                continue
            sep = days.endswith("*")
            last_day = int(days.rstrip("*").split("-")[-1])
            try:
                out.append((date(year, _MONTHS[last_mon], last_day), f"{mon} {days}", sep))
            except ValueError:
                pass
    return out


# BLS 官網常擋自動程式，抓不到時用這份官方公布日（https://www.bls.gov/schedule/news_release/ ，2026/12 查核）
BLS_FALLBACK = {
    "CPI": [("December 2026", "2027-01-13"), ("January 2027", "2027-02-11"), ("February 2027", "2027-03-10"),
            ("March 2027", "2027-04-13"), ("April 2027", "2027-05-12"), ("May 2027", "2027-06-10"),
            ("June 2027", "2027-07-14"), ("July 2027", "2027-08-11"), ("August 2027", "2027-09-14"),
            ("September 2027", "2027-10-14"), ("October 2027", "2027-11-10"), ("November 2027", "2027-12-10")],
    "非農就業報告": [("December 2026", "2027-01-08"), ("January 2027", "2027-02-05"), ("February 2027", "2027-03-05"),
                ("March 2027", "2027-04-02"), ("April 2027", "2027-05-07"), ("May 2027", "2027-06-04"),
                ("June 2027", "2027-07-02"), ("July 2027", "2027-08-06"), ("August 2027", "2027-09-03"),
                ("September 2027", "2027-10-08"), ("October 2027", "2027-11-05"), ("November 2027", "2027-12-03")],
}
BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
              "Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-US,en;q=0.9"}


def parse_bls(html):
    """解析 BLS 公布行程表，回傳 [(參考月份文字, 公布日 date, (時, 分))]。"""
    import re
    out = []
    for ref, rel, tm in re.findall(r"<td>\s*([A-Z][a-z]{2,4}\.?\s+\d{4})\s*</td>\s*<td>\s*([A-Z][a-z]{2,4}\.?\s+\d{1,2},\s+\d{4})\s*</td>\s*<td>\s*(\d{1,2}:\d{2}\s*[AP]M)\s*</td>", html):
        mon, day, year = re.match(r"([A-Za-z]+)\.?\s+(\d{1,2}),\s+(\d{4})", rel).groups()
        h, mi = map(int, re.match(r"(\d{1,2}):(\d{2})", tm).groups())
        if "PM" in tm and h != 12:
            h += 12
        try:
            out.append((ref, date(int(year), _MONTHS[mon[:3].lower()], int(day)), (h, mi)))
        except (KeyError, ValueError):
            pass
    return out


def _ref_month_zh(ref):
    import re
    m = re.match(r"([A-Za-z]+)", ref)
    return f"{_MONTHS.get(m.group(1)[:3].lower(), '')}月" if m else ""


def econ_events(days_ahead=45):
    """從官方網站抓 FOMC、CPI、非農的日期；抓不到就略過（保留手動資料）。"""
    today = datetime.now(TW).date()
    end = today + timedelta(days=days_ahead)
    out = []
    try:
        fed_url = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
        for d, label, sep in parse_fomc(_get(fed_url)):
            # 利率決議（美東14:00）＋主席記者會（14:30）；有 * 的會議另公布經濟預測與點陣圖
            twd, twt = _us_to_tw(d, (14, 0))
            _, twt2 = _us_to_tw(d, (14, 30))
            out.append({"id": f"auto_fomc_{d.isoformat()}", "date": twd.isoformat(), "tw_time": f"{twt}（{twt2}記者會）",
                        "region": "美國", "importance": "critical",
                        "event": f"FOMC利率決議{'＋點陣圖' if sep else ''}（美東{d.month}/{d.day}）",
                        "why": "聯準會利率決策，左右全球資金成本與股債走勢；決議後半小時主席召開記者會，談話常讓股市反轉"
                               + ("。這次同時公布經濟預測與點陣圖（官員對未來利率的預期）" if sep else ""),
                        "guide": "看三件事：利率是否符合預期、聲明文字的變化、主席記者會對下一次會議的暗示"
                                 + ("；點陣圖中位數若比上次多升息＝偏鷹派，對股市不利" if sep else ""),
                        "source_url": fed_url})
            # 會議紀要：決議後 3 週的週三 美東14:00
            m = d + timedelta(days=21)
            twd, twt = _us_to_tw(m, (14, 0))
            out.append({"id": f"auto_fomcmin_{d.isoformat()}", "date": twd.isoformat(), "tw_time": twt, "region": "美國",
                        "importance": "high", "event": f"FOMC會議紀要（{d.month}月會議）",
                        "why": "公布上次會議官員討論細節，可看出多少人傾向升息或降息，常影響美債殖利率與美元",
                        "guide": "紀要比聲明更鷹派（較多官員支持升息、擔心通膨）＝利率預期上升，股市承壓；偏鴿則有利股市",
                        "source_url": "https://www.federalreserve.gov/monetarypolicy/fomcminutes.htm"})
            # 褐皮書：會議第一天前兩週的週三 美東14:00（＝決議日前14天）
            b = d - timedelta(days=14)
            twd, twt = _us_to_tw(b, (14, 0))
            out.append({"id": f"auto_beige_{b.isoformat()}", "date": twd.isoformat(), "tw_time": twt, "region": "美國",
                        "importance": "normal", "event": "聯準會褐皮書",
                        "why": f"12 個地區聯準銀行的景氣調查，是{d.month}月FOMC會議的參考資料",
                        "guide": "看「經濟活動」與「物價」的描述：多數地區說成長放緩＝景氣降溫；物價壓力加大＝升息理由增加",
                        "source_url": "https://www.federalreserve.gov/monetarypolicy/beige-book-default.htm"})
    except Exception as e:
        print(f"FOMC 行程抓取失敗：{e}", file=sys.stderr)
    for url, name, why in [
        ("https://www.bls.gov/schedule/news_release/cpi.htm", "CPI", "通膨是否降溫，決定後續利率方向"),
        ("https://www.bls.gov/schedule/news_release/empsit.htm", "非農就業報告", "就業太強→升息壓力；太弱→衰退疑慮"),
    ]:
        try:
            req = urllib.request.Request(url, headers=BROWSER_UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                rows = parse_bls(r.read().decode("utf-8", "replace"))
            if not rows:
                raise ValueError("表格是空的")
        except Exception as e:
            print(f"{name} 行程抓取失敗，改用內建官方日期：{e}", file=sys.stderr)
            rows = [(ref, date.fromisoformat(d), (8, 30)) for ref, d in BLS_FALLBACK[name]]
        for ref, d, hm in rows:
            twd, twt = _us_to_tw(d, hm)
            out.append({"id": f"auto_{'cpi' if name == 'CPI' else 'nfp'}_{d.isoformat()}", "date": twd.isoformat(),
                        "tw_time": twt, "region": "美國", "event": f"{_ref_month_zh(ref)}{name}",
                        "why": why, "source_url": url})
    return [e for e in out if today.isoformat() <= e["date"] <= end.isoformat()]


HOLIDAY_ZH = {
    "Thanksgiving": "感恩節", "Christmas": "聖誕節", "New Year's Day": "元旦", "Dr. Martin Luther King Jr. Day": "金恩紀念日",
    "President's Day": "總統日", "Presidents' Day": "總統日", "Good Friday": "耶穌受難日", "Memorial Day": "陣亡將士紀念日",
    "Juneteenth": "六月節", "Independence Day": "獨立紀念日", "Labor Day": "勞動節", "Labour Day": "勞動節",
    "Constitution Day": "行憲紀念日", "Peace Memorial Day": "和平紀念日", "Children's Day": "兒童節",
    "Tomb Sweeping Day": "清明節", "Dragon Boat Festival": "端午節", "Mid-Autumn Festival": "中秋節", "National Day": "國慶日",
}


def holiday_events(days_ahead=45):
    """依交易所休市曆列出美股、台股休市日與美股提前收盤日。"""
    today = datetime.now(TW).date()
    end = today + timedelta(days=days_ahead)
    out = []
    for code, region, label, why in [
        ("XNYS", "美國", "美股", "美股休市，台股與台指期夜盤少了美股方向，流動性較低、隔天容易反映兩天消息"),
        ("XTAI", "台灣", "台股", "台股與台指期休市，留意休市期間國際市場變化，復市開盤可能跳空"),
    ]:
        cal = _cal(code)
        if cal is None:
            continue
        names = {}
        try:
            h = cal.regular_holidays.holidays(start=str(today), end=str(end), return_name=True)
            names = {d.date(): n for d, n in h.items()}
        except Exception:
            pass
        d = today
        while d <= end:
            if d.weekday() < 5 and not _is_session(cal, d):
                zh = HOLIDAY_ZH.get(names.get(d, ""), "")
                out.append({"id": f"auto_hol_{code}_{d.isoformat()}", "date": d.isoformat(), "tw_time": "全日", "region": region,
                            "event": f"{label}休市" + (f"（{zh}）" if zh else ""), "why": why,
                            "source_url": "https://www.nyse.com/markets/hours-calendars" if code == "XNYS" else "https://www.twse.com.tw/zh/trading/holiday.html"})
            d += timedelta(days=1)
        if code == "XNYS":
            try:
                ec = cal.early_closes
                for ts in ec[(ec >= str(today)) & (ec <= str(end))]:
                    d = ts.date()
                    twd, twt = _us_to_tw(d, (13, 0))
                    out.append({"id": f"auto_early_{d.isoformat()}", "date": d.isoformat(), "tw_time": "提前收盤", "region": "美國",
                                "event": "美股提前收盤", "why": f"美東13:00收盤（台北{twd.month}/{twd.day} {twt}），交易量少、價格容易大幅波動",
                                "source_url": "https://www.nyse.com/markets/hours-calendars"})
            except Exception as e:
                print(f"提前收盤日讀取失敗：{e}", file=sys.stderr)
    return out


# ---------- 商品期貨：換倉（最後交易日、首次通知日） ----------
# id -> (中文名, 主要合約月份, 最後交易日規則, 是否列首次通知日, 美東結算時刻)
# 規則依 CME/NYMEX 合約規格推算（以紐約證交所休市曆近似 CME 營業日），實際日期以交易所公告為準。
COMMODITIES = {
    "gold":     ("黃金",   (2, 4, 6, 8, 10, 12), "last3", True,  (13, 30)),
    "silver":   ("白銀",   (3, 5, 7, 9, 12),     "last3", True,  (13, 30)),
    "copper":   ("銅",     (3, 5, 7, 9, 12),     "last3", False, (13, 0)),
    "platinum": ("白金",   (1, 4, 7, 10),        "last3", False, (13, 30)),
    "wti":      ("WTI原油", tuple(range(1, 13)), "cl",    False, (14, 30)),
    "brent":    ("布蘭特原油", tuple(range(1, 13)), "brent", False, (14, 30)),
    "natgas":   ("天然氣", tuple(range(1, 13)), "ng",     False, (14, 30)),
}


def _prev_month(y, m):
    return (y, m - 1) if m > 1 else (y - 1, 12)


def _first_session(cal, y, m):
    d = date(y, m, 1)
    for _ in range(15):
        if _is_session(cal, d):
            return d
        d += timedelta(days=1)
    return d


def _sessions_before(cal, d, n):
    """往前數 n 個營業日。"""
    for _ in range(n):
        d -= timedelta(days=1)
        for _ in range(15):
            if _is_session(cal, d):
                break
            d -= timedelta(days=1)
    return d


def _last_trading_day(cal, rule, y, m):
    """合約交割月 (y, m) 的最後交易日。"""
    if rule == "last3":   # 黃金、白銀、銅、白金：交割月倒數第3個營業日
        return _nth_last_session(cal, y, m, 3)
    if rule == "cl":      # WTI：交割月前一個月25日（遇休市取前一營業日）之前3個營業日
        py, pm = _prev_month(y, m)
        d = date(py, pm, 25)
        if not _is_session(cal, d):
            d = _shift(cal, d, False)
        return _sessions_before(cal, d, 3)
    if rule == "brent":   # 布蘭特：交割月前兩個月的最後一個營業日
        py, pm = _prev_month(*_prev_month(y, m))
        return _nth_last_session(cal, py, pm, 1)
    if rule == "ng":      # 天然氣：交割月前一個月的倒數第3個營業日
        py, pm = _prev_month(y, m)
        return _nth_last_session(cal, py, pm, 3)
    raise ValueError(rule)


def commodity_rolls(today, horizon_days=150, cal=None):
    """回傳未來 horizon_days 內的商品期貨換倉日，依日期排序。kind: ltd=最後交易日、fnd=首次通知日。"""
    cal = cal if cal is not None else _cal("XNYS")
    end = today + timedelta(days=horizon_days)
    out = []
    for cid, (name, months, rule, has_fnd, close) in COMMODITIES.items():
        y, m = today.year, today.month
        for _ in range(10):
            if m in months:
                out.append({"id": cid, "name": name, "kind": "ltd", "month": m, "close": close,
                            "date": _last_trading_day(cal, rule, y, m)})
                if has_fnd:  # 貴金屬首次通知日：交割月前一個月的最後一個營業日（已用 CME 公告的2026黃金表核對）
                    py, pm = _prev_month(y, m)
                    out.append({"id": cid, "name": name, "kind": "fnd", "month": m, "close": close,
                                "date": _nth_last_session(cal, py, pm, 1)})
            m += 1
            if m == 13:
                y, m = y + 1, 1
    return sorted([e for e in out if today <= e["date"] <= end], key=lambda e: (e["date"], e["id"]))


def commodity_events(days_ahead=45):
    """商品期貨換倉日 → 行事曆事件。同一天、同一合約月份的商品合併成一條；歸在「全部事件」，不列入「只看重要」。"""
    today = datetime.now(TW).date()
    end = today + timedelta(days=days_ahead)
    order = list(COMMODITIES)
    groups = {}
    for e in commodity_rolls(today):
        if e["date"] <= end:
            groups.setdefault((e["date"], e["kind"], e["month"]), []).append(e)
    out = []
    for (d, kind, month), items in sorted(groups.items()):
        items.sort(key=lambda x: order.index(x["id"]))
        names = "、".join(x["name"] for x in items)
        times = sorted({_us_to_tw(d, x["close"]) for x in items}, key=lambda t: t[1])
        next_day = times[-1][0] > d
        twt = times[0][1] if len(times) == 1 else f"{times[0][1]}–{times[-1][1]}"
        metal = any(x["id"] in ("gold", "silver", "copper", "platinum") for x in items)
        if kind == "ltd":
            title = f"{names}期貨{month}月合約最後交易日（結算換倉）"
            why = ("近月合約的最後交易日，基金與ETF多在此前把部位換到下一個月份，近月成交量下降、"
                   "價差與波動容易放大；連續合約走勢圖可能出現換月跳空。美東結算，台北時間在隔日凌晨")
        else:
            title = f"{names}期貨{month}月合約首次通知日（換倉）"
            why = ("持倉過了首次通知日，就可能被通知實物交割，不想交割的投資人多在此日前換倉，"
                   "是換倉高峰；連續合約價格可能因此出現跳空")
        out.append({"id": f"auto_cmd_{'+'.join(x['id'] for x in items)}_{kind}_{d.isoformat()}", "date": d.isoformat(),
                    "tw_time": f"約隔日{twt}" if next_day else f"約{twt}", "region": "商品",
                    "event": title, "why": why, "importance": "normal",
                    "source_url": "https://www.cmegroup.com/trading/metals/" if metal else "https://www.cmegroup.com/trading/energy/"})
    return out


def attach_rolls(rows_by_id):
    """替商品行情加上「下次換倉日」，網頁商品區塊會顯示。"""
    try:
        rolls = commodity_rolls(datetime.now(TW).date())
    except Exception as e:
        print(f"換倉日推算失敗：{e}", file=sys.stderr)
        return
    for cid, r in rows_by_id.items():
        if cid not in COMMODITIES:
            continue
        nxt = next((x for x in rolls if x["id"] == cid), None)
        if nxt:
            r["roll_date"] = nxt["date"].isoformat()
            r["roll_label"] = f"{nxt['month']}月合約" + ("首次通知日" if nxt["kind"] == "fnd" else "最後交易日")
        else:
            r.pop("roll_date", None)
            r.pop("roll_label", None)


# ---------- 美股重要公司財報 ----------
# 代碼 -> (中文名, 重要程度, 為什麼重要)。重要程度：critical=紅字、high=列入「只看重要」（財報至少為 high）
EARNINGS = {
    "NVDA":  ("輝達",   "critical", "AI晶片龍頭，營收與下季財測直接牽動台積電、AI伺服器供應鏈、費半與台股"),
    "TSM":   ("台積電ADR", "critical", "台積電在美國掛牌的ADR（1單位＝5股台股），台灣法說會後於美股開盤反應，隔天影響台股台積電與台指期"),
    "AVGO":  ("博通",   "high", "客製化AI晶片（ASIC）與網通龍頭，影響ASIC、網通與高速傳輸族群"),
    "MU":    ("美光",   "high", "記憶體景氣的領先指標，影響南亞科、華邦電等記憶體族群"),
    "MSFT":  ("微軟",   "high", "Azure雲端成長與AI資本支出指引，影響AI伺服器族群"),
    "GOOGL": ("Google", "high", "雲端成長與AI資本支出，影響AI伺服器、網通族群"),
    "AMZN":  ("亞馬遜", "high", "AWS雲端成長與資本支出，影響AI伺服器族群"),
    "META":  ("Meta",   "high", "AI資本支出指引是AI供應鏈的重要訂單訊號"),
    "AAPL":  ("蘋果",   "high", "iPhone銷售與財測，是鴻海、大立光等蘋果供應鏈的風向球"),
    "TSLA":  ("特斯拉", "high", "電動車交車與毛利率，影響美股科技股氣氛與電動車供應鏈"),
    "ORCL":  ("甲骨文", "high", "AI雲端訂單（未完成訂單RPO）與舉債擴建資料中心，和「AI企業債務」指標相關"),
    "AMD":   ("超微",   "high", "AI GPU與伺服器CPU，第二大AI晶片供應商，影響AI供應鏈"),
    "JPM":   ("摩根大通", "high", "美股財報季的開跑指標，反映美國經濟、消費與信用狀況"),
}
EARN_GUIDE = ("看三件事：EPS與營收是否高於預估、下季財測（營收指引）是否上調、AI資本支出計畫。"
              "財測低於預期常比當季數字更傷股價；公布後的實際數字與隔日股價反應，見「過去一週」")


def _fnum(x):
    try:
        x = float(x)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _earn_session(hour, sym):
    """依美東公布時間判斷盤前／盤後。Yahoo 沒給時間時，hour 為 None。"""
    if sym == "TSM":
        return "bmo"  # 台積電在台灣下午開法說會，等於美股開盤前
    if hour is None:
        return None
    if hour >= 16:
        return "amc"
    if hour < 10:
        return "bmo"
    return "dmh"


def _earn_dates(tk, sym, today):
    """回傳 [(美東日期, 美東小時或None, 預估EPS, 實際EPS)]。先用 Yahoo 財報行事曆，失敗改用 calendar + earnings_history。"""
    out = []
    try:
        df = tk.get_earnings_dates(limit=8)
        if df is not None and len(df):
            for ts, row in df.iterrows():
                ts = ts.tz_convert("America/New_York") if getattr(ts, "tzinfo", None) else ts
                hour = ts.hour if (ts.hour or ts.minute) else None
                out.append((ts.date(), hour, _fnum(row.get("EPS Estimate")), _fnum(row.get("Reported EPS"))))
            return out
    except Exception as e:
        print(f"{sym} 財報行事曆讀取失敗，改用備援：{e}", file=sys.stderr)
    try:
        cal = tk.calendar or {}
        for d in (cal.get("Earnings Date") or [])[:1]:
            out.append((d, None, _fnum(cal.get("Earnings Average")), None))
    except Exception as e:
        print(f"{sym} calendar 讀取失敗：{e}", file=sys.stderr)
    try:  # 已公布的季度：earnings_history 以「季底」為索引，公布日約在季底後 2～10 週
        hist = tk.earnings_history
        if hist is not None and len(hist):
            for q, row in hist.iterrows():
                qd = q.date()
                if today - timedelta(days=100) <= qd <= today:  # 最近一季
                    out.append((None, None, _fnum(row.get("epsEstimate")), _fnum(row.get("epsActual"))))
    except Exception as e:
        print(f"{sym} earnings_history 讀取失敗：{e}", file=sys.stderr)
    return out


def _reaction(tk, d, sess):
    """財報後第一個交易日的股價漲跌%；還沒開盤或抓不到回傳 None。"""
    try:
        h = tk.history(start=str(d - timedelta(days=10)), end=str(d + timedelta(days=8)), auto_adjust=False)["Close"].dropna()
        days = [x.date() for x in h.index]
        if sess == "bmo" or sess == "dmh":
            if d not in days:
                return None
            i = days.index(d)
        else:  # 盤後（或時間未定，大型股多半盤後公布）：看隔一個交易日
            after = [k for k, x in enumerate(days) if x > d]
            if not after:
                return None
            i = after[0]
        if i == 0:
            return None
        return (float(h.iloc[i]) / float(h.iloc[i - 1]) - 1) * 100
    except Exception:
        return None


def earnings_events(old_rows=(), days_back=8, days_ahead=45):
    """重要公司的財報日 → 行事曆事件。已公布的補上 EPS 實際 vs 預估與隔日股價反應（寫在 result）。"""
    try:
        import yfinance as yf
    except ImportError:
        return []
    today = datetime.now(TW).date()
    start, end = today - timedelta(days=days_back), today + timedelta(days=days_ahead)
    out = []
    for sym, (name, level, why) in EARNINGS.items():
        try:
            tk = yf.Ticker(sym)
            rows = _earn_dates(tk, sym, today)
            dated = [r for r in rows if r[0]]
            undated = [r for r in rows if not r[0]]
            if undated:  # 備援模式：行事曆上已列出、但還沒結果的過去財報，用 earnings_history 最近一季補上實際值
                for r in old_rows:
                    if (r.get("kind") == "earnings" and r.get("symbol") == sym and not r.get("result") and r.get("us_date")
                            and start.isoformat() <= r["us_date"] < today.isoformat()
                            and not any(x[0].isoformat() == r["us_date"] for x in dated)):
                        dated.append((date.fromisoformat(r["us_date"]), r.get("us_hour"), undated[-1][2], undated[-1][3]))
            dated.sort(key=lambda r: r[0])
            for i, (d, hour, est, act) in enumerate(dated):
                if not (start <= d <= end):
                    continue
                sess = _earn_session(hour, sym)
                if sym == "TSM":  # ADR 在台灣法說會後的美股開盤反應
                    twd, t = _us_to_tw(d, (9, 30))
                    twt = t + "（美股開盤反應）"
                elif hour is not None:
                    twd, t = _us_to_tw(d, (hour, 0))
                    twt = t + ("（美股盤後）" if sess == "amc" else "（美股盤前）" if sess == "bmo" else "（美股盤中）")
                else:
                    twd, twt = d, "美東當天（盤前或盤後未定）"
                past_eps = [r[3] for r in dated[:i] if r[3] is not None]
                ev = {"id": f"auto_earn_{sym}_{d.isoformat()}", "date": twd.isoformat(), "tw_time": twt,
                      "region": "美國", "kind": "earnings",
                      "symbol": sym, "us_date": d.isoformat(), "us_hour": hour,
                      "event": f"{name}（{sym}）財報", "why": why, "guide": EARN_GUIDE, "importance": level,
                      "source_url": f"https://finance.yahoo.com/quote/{sym}/"}
                if est is not None:
                    ev["forecast"] = f"EPS {est:.2f} 美元"
                if past_eps:
                    ev["prev"] = f"上季EPS {past_eps[-1]:.2f} 美元"
                if act is not None:
                    ev["actual"] = f"EPS {act:.2f} 美元"
                    parts = []
                    if est:
                        sp = (act / est - 1) * 100
                        parts.append(f"{'優於' if sp > 0.5 else '低於' if sp < -0.5 else '符合'}預期 {sp:+.1f}%")
                    rx = _reaction(tk, d, sess)
                    if rx is not None:
                        parts.append(f"隔日股價 {rx:+.1f}%" if sess in ("amc", None) else f"當天股價 {rx:+.1f}%")
                    txt = "；".join(parts)
                    if txt:
                        ev["result"] = txt
                out.append(ev)
        except Exception as e:
            print(f"{sym} 財報日讀取失敗：{e}", file=sys.stderr)
    return out


# ---------- 台股權值股法說會（公開資訊觀測站 法人說明會一覽表） ----------
# 代碼 -> (名稱, 重要程度, 為什麼重要)。台股台積電（2330）與美股台積電ADR（TSM）分開列。
# 月營收、季報期限的函式 tw_report_deadlines 保留但目前不使用。
TW_CONF = {
    "2330": ("台積電", "critical", "台股權值最大，法說會的營收指引、毛利率、資本支出與AI需求看法影響整個台股、台指期與半導體"),
    "2454": ("聯發科", "high", "IC設計龍頭、台股前三大權值股，手機與AI ASIC展望影響IC設計族群"),
}
TW_CONF_GUIDE = ("看三件事：營收與毛利率是否優於預期、下一季營收／毛利率指引是否上調、資本支出與AI訂單看法。"
                 "指引上修＝利多該股與相關族群，下修通常會帶動同族群下跌")
MOPS_CONF_URL = "https://mopsov.twse.com.tw/mops/web/t100sb02_1"


def _mops_conferences(roc_year, month):
    """官方法人說明會一覽表（上市）：回傳 [(代碼, 名稱, '115/01/08', '14:00', 地點, 擇要訊息)]。"""
    import urllib.parse
    from bs4 import BeautifulSoup
    body = urllib.parse.urlencode({"encodeURIComponent": "1", "step": "1", "firstin": "1", "off": "1",
                                   "TYPEK": "sii", "year": str(roc_year), "month": f"{month:02d}", "co_id": ""}).encode()
    req = urllib.request.Request("https://mopsov.twse.com.tw/mops/web/ajax_t100sb02_1", data=body,
                                 headers={**UA, "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        html = resp.read().decode("utf-8", errors="replace")
    if "查無資料" in html:
        return []
    table = BeautifulSoup(html, "html.parser").find("table", id="myTable")
    if table is None:
        raise ValueError("公開資訊觀測站回應非預期頁面（可能暫時限制存取）")
    out = []
    for tr in table.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all("td")]
        if len(cells) >= 6 and cells[0].strip().isdigit():
            out.append(tuple(cells[:6]))
    return out


def tw_conference_events(days_back=8, days_ahead=45):
    """台股權值股自辦法說會 → 行事曆事件（略過受邀參加券商論壇的場次）。"""
    import re
    today = datetime.now(TW).date()
    start, end = today - timedelta(days=days_back), today + timedelta(days=days_ahead)
    months, d = [], date(start.year, start.month, 1)
    while d <= end:
        months.append((d.year, d.month))
        d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    out, seen = [], set()
    for y, m in months:
        try:
            rows = _mops_conferences(y - 1911, m)
        except Exception as e:
            print(f"法說會一覽表 {y}/{m} 讀取失敗：{e}", file=sys.stderr)
            continue
        for code, _name, dstr, tstr, place, summary in rows:
            code = code.strip()
            if code not in TW_CONF or "受邀" in summary + place:
                continue
            mm = re.search(r"(\d{2,3})/(\d{1,2})/(\d{1,2})", dstr)
            if not mm:
                continue
            day = date(int(mm.group(1)) + 1911, int(mm.group(2)), int(mm.group(3)))
            if not (start <= day <= end) or (code, day) in seen:
                continue
            seen.add((code, day))
            name, level, why = TW_CONF[code]
            tm = re.search(r"\d{1,2}:\d{2}", tstr)
            short = re.sub(r"\s+", " ", summary).strip()
            out.append({"id": f"auto_twconf_{code}_{day.isoformat()}", "date": day.isoformat(),
                        "tw_time": (tm.group(0) if tm else "") + "（法說會）", "region": "台灣", "kind": "earnings",
                        "symbol": code, "event": f"{name}（{code}）法說會",
                        "why": why + (f"。主題：{short[:60]}" if short else ""), "guide": TW_CONF_GUIDE,
                        "importance": level, "source_url": MOPS_CONF_URL})
    return out


def tw_report_deadlines(days_ahead=45):
    """台股月營收（每月10日前）與季報、年報公布期限（法定日期）。"""
    today = datetime.now(TW).date()
    end = today + timedelta(days=days_ahead)
    out = []
    y, m = today.year, today.month
    for _ in range(3):
        d = date(y, m, 10)
        if today <= d <= end:
            pm = m - 1 or 12
            out.append({"id": f"auto_twrev_{d.isoformat()}", "date": d.isoformat(), "tw_time": "期限", "region": "台灣",
                        "kind": "earnings", "event": f"台股{pm}月營收公布期限",
                        "why": "上市櫃公司須在每月10日前公布上月營收，台積電等權值股多在此前公布；營收年增率是盤中個股漲跌的重要依據",
                        "importance": "normal", "source_url": "https://mopsov.twse.com.tw/mops/web/t21sc04_ifrs"})
        y, m = (y + (m == 12), m % 12 + 1)
    for (mo, dd, label) in [(3, 31, "去年年報（Q4）"), (5, 15, "第1季財報"), (8, 14, "第2季財報"), (11, 14, "第3季財報")]:
        for yy in (today.year, today.year + 1):
            d = date(yy, mo, dd)
            if today <= d <= end:
                out.append({"id": f"auto_twrpt_{d.isoformat()}", "date": d.isoformat(), "tw_time": "期限", "region": "台灣",
                            "kind": "earnings", "event": f"台股{label}公布期限",
                            "why": "上市櫃公司財報的法定公布期限，多數公司在期限前一兩週公布；EPS優於預期的個股常有表現",
                            "importance": "normal", "source_url": "https://mopsov.twse.com.tw/mops/web/t163sb04"})
    return out


# ---------- 台積電、聯發科月營收（每月10日前公布） ----------
TW_REV = {"2330": ("台積電", "critical"), "2454": ("聯發科", "high")}


def tw_revenue_events(days_back=8, days_ahead=45):
    """台積電、聯發科每月10日前公布上月營收。公布前：前值＝上月營收；公布後：公布值＝當月營收，結果＝月增、年增。"""
    today = datetime.now(TW).date()
    start, end = today - timedelta(days=days_back), today + timedelta(days=days_ahead)
    try:
        data = json.loads(_get("https://openapi.twse.com.tw/v1/opendata/t187ap05_L", timeout=40))
        rev = {(r.get("公司代號", "").strip(), str(r.get("資料年月", "")).strip()): r for r in data}
    except Exception as e:
        print(f"月營收開放資料讀取失敗：{e}", file=sys.stderr)
        rev = {}
    out = []
    y, m = start.year, start.month
    while date(y, m, 10) <= end:
        d = date(y, m, 10)
        if d >= start:
            py, pm = (y, m - 1) if m > 1 else (y - 1, 12)
            for code, (name, level) in TW_REV.items():
                ev = {"id": f"auto_twrev_{code}_{py}{pm:02d}", "date": d.isoformat(), "tw_time": "10日前（多在下午）",
                      "region": "台灣", "kind": "earnings", "symbol": code, "event": f"{name}{pm}月營收",
                      "why": f"{name}每月10日前公布上月營收，年增率與月增率是AI需求與股價的即時指標",
                      "guide": "看年增率是否維持高成長、月增是否轉正，並和公司上次法說會給的季營收指引比較（達成率）",
                      "importance": level, "source_url": "https://mopsov.twse.com.tw/mops/web/t05st10_ifrs"}
                ppy, ppm = (py, pm - 1) if pm > 1 else (py - 1, 12)
                r = rev.get((code, f"{py - 1911}{pm:02d}"))      # 這個月的營收（公布後才有）
                r0 = rev.get((code, f"{ppy - 1911}{ppm:02d}"))   # 上個月的營收（當作前值）
                try:
                    if r:
                        amt = float(r["營業收入-當月營收"]) / 1e5  # 仟元 → 億元
                        ev["actual"] = f"{amt:,.0f}億元"
                        ev["prev"] = f"{ppm}月{float(r['營業收入-上月營收']) / 1e5:,.0f}億元"
                        ev["result"] = (f"月增{float(r['營業收入-上月比較增減(%)']):+.1f}%、"
                                        f"年增{float(r['營業收入-去年同月增減(%)']):+.1f}%"
                                        f"（去年同月{float(r['營業收入-去年當月營收']) / 1e5:,.0f}億元）")
                    elif r0:
                        ev["prev"] = (f"{ppm}月{float(r0['營業收入-當月營收']) / 1e5:,.0f}億元"
                                      f"（年增{float(r0['營業收入-去年同月增減(%)']):+.1f}%）")
                except Exception:
                    pass
                out.append(ev)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


# ---------- 指數季度調整（被動資金在收盤集合競價買賣，尾盤常爆量） ----------
def index_rebalance_events(days_back=8, days_ahead=100):
    """富時（臺灣50／中型100／高股息、富時全球）與 MSCI 季度調整的台股實際買賣日。
    富時：3/6/9/12月第三個週五收盤後生效（台股休市則提前到前一個交易日，例：2026年6月為6/18週四）。
    MSCI：2/5/8/11月最後一個交易日收盤後生效（偶有例外，以 MSCI 公告為準）。"""
    today = datetime.now(TW).date()
    start, end = today - timedelta(days=days_back), today + timedelta(days=days_ahead)
    tw = _cal("XTAI")
    out = []
    y, m = start.year, start.month
    while date(y, m, 1) <= end:
        if m in (3, 6, 9, 12):
            d = _shift(tw, _nth_weekday(y, m, 4, 3), False)
            if start <= d <= end:
                out.append({"id": f"auto_ftserebal_{y}{m:02d}", "date": d.isoformat(), "tw_time": "13:25–13:30（收盤集合競價）",
                            "region": "台灣", "kind": "rebalance", "importance": "high",
                            "event": "富時指數季度調整生效",
                            "why": "臺灣50（0050、006208）、中型100、高股息（0056）與富時全球指數同步在今天收盤換股，"
                                   "被動資金集中在最後一盤成交，常見尾盤爆量與權值股劇烈波動；名單約兩週前由證交所／富時公布"
                                   + "；通常和美股四巫日同一天",
                            "guide": "看被納入、刪除的個股：納入股常在生效日前先漲、當天尾盤爆量；刪除股尾盤賣壓重。"
                                     "大盤尾盤的漲跌多半是資金調整，不一定代表趨勢",
                            "source_url": "https://www.taiwanindex.com.tw/"})
        if m in (2, 5, 8, 11):
            d = _nth_last_session(tw, y, m, 1)
            if start <= d <= end:
                out.append({"id": f"auto_mscirebal_{y}{m:02d}", "date": d.isoformat(), "tw_time": "13:25–13:30（收盤集合競價）",
                            "region": "台灣", "kind": "rebalance", "importance": "high",
                            "event": "MSCI季度調整生效",
                            "why": "MSCI 新興市場、全球指數調整台股成分股與權重，追蹤的被動資金在今天台股收盤一次買賣，"
                                   "外資尾盤常出現大額買超或賣超；名單約兩週半前公布（日期以 MSCI 公告為準）",
                            "guide": "看台股權重是上調還是下調、台積電等權值股的權重變化，以及被納入、刪除的個股。"
                                     "尾盤爆量多半是被動資金調整，隔天常有反向修正",
                            "source_url": "https://www.msci.com/index-review"})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


# ---------- 數據事件的「怎麼看」與前值 ----------
GUIDES = [
    ("東京CPI", "日本通膨領先指標；高於預估＝日銀12月升息機率提高，日圓走強"),
    ("會議紀錄", "內容偏鷹（多數委員支持續升息）＝股市承壓；偏鴿（討論暫停升息）＝利多"),
    ("非農", "新增就業高於預估且超過+10萬＝偏強，升息壓力加大；0～+5萬＝持平（目前就業損益平衡約+0.5萬人）；負值或失業率升破4.3%＝偏弱，衰退疑慮升高"),
    ("CPI", "看核心CPI月增：0.2%以下＝降溫（利多股市）；0.3%＝偏熱；0.4%以上＝過熱，升息壓力加大。公布值高於預估通常不利股市"),
    ("PCE", "Fed最看重的通膨指標，目標2%。核心PCE月增0.2%以下＝降溫；0.3%以上＝偏熱，支持續升息"),
    ("PPI", "生產端物價，月增0.2%以下＝溫和；0.4%以上＝成本壓力升溫，之後可能轉嫁到CPI"),
    ("JOLTS", "職缺比前值減少＝勞動市場降溫（有助通膨回落）；明顯增加＝勞動市場仍緊，升息壓力"),
    ("ISM", "50以上＝擴張、50以下＝收縮；物價分項高於60代表通膨壓力仍大"),
    ("零售", "月增高於0.5%＝消費強勁，升息壓力；0以下＝消費轉弱，景氣放緩"),
    ("FOMC", "照預期升1碼＝影響有限；升2碼或暗示明年多次升息＝偏鷹，股市承壓；不升息或語氣轉鴿＝利多股市"),
    ("日銀", "升息＝日圓走強，可能引發日圓套利交易平倉、全球股市賣壓；按兵不動＝日圓偏弱、壓力暫緩"),
    ("歐洲央行", "升息或偏鷹＝全球利率維持高檔；降息或轉鴿＝美元相對走強"),
    ("英國央行", "升息或偏鷹＝全球利率維持高檔；降息或轉鴿＝英鎊走弱"),

]

def guide_for(event):
    for key, text in GUIDES:
        if key in event:
            return text
    return ""


def _fred_series(series):
    text = _get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}")
    return [(d, float(v)) for d, v in csv.reader(io.StringIO(text)) if d[:1].isdigit() and v not in ("", ".")]


def latest_values():
    """從 FRED 算出最新一期的 CPI（年增、月增、核心月增）與非農（新增、失業率）。回傳 {key: (月份, 文字)}。"""
    out = {}
    try:
        cpi, core, nsa = _fred_series("CPIAUCSL"), _fred_series("CPILFESL"), _fred_series("CPIAUCNS")
        m = int(cpi[-1][0][5:7])
        yoy = f"年增{(nsa[-1][1] / nsa[-13][1] - 1) * 100:.1f}%、" if len(nsa) > 13 and nsa[-1][0] == cpi[-1][0] else ""
        out["CPI"] = (m, f"{m}月{yoy}月增{(cpi[-1][1] / cpi[-2][1] - 1) * 100:.1f}%、核心月增{(core[-1][1] / core[-2][1] - 1) * 100:.1f}%")
    except Exception as e:
        print(f"CPI 數值計算失敗：{e}", file=sys.stderr)
    try:
        pay, ur = _fred_series("PAYEMS"), _fred_series("UNRATE")
        m = int(pay[-1][0][5:7])
        chg = (pay[-1][1] - pay[-2][1]) / 10  # 千人 → 萬人
        out["非農"] = (m, f"{m}月{chg:+.1f}萬（失業率{ur[-1][1]:.1f}%）")
    except Exception as e:
        print(f"非農數值計算失敗：{e}", file=sys.stderr)
    return out


def enrich_events(rows):
    """替數據事件補上「怎麼看」；CPI、非農：公布前補前值，公布後（FRED 已有該月數字）補上公布值 actual。手動填的內容一律保留。"""
    import re
    vals = None
    for r in rows:
        ev = str(r.get("event", ""))
        if not r.get("guide"):
            g = guide_for(ev)
            if g:
                r["guide"] = g
        key = "CPI" if ("CPI" in ev and r.get("region") == "美國") else "非農" if "非農" in ev else None
        if not key or (r.get("prev") and r.get("actual")):
            continue
        if vals is None:
            vals = latest_values()
        if key not in vals:
            continue
        m_latest, text = vals[key]
        mm = re.search(r"(\d{1,2})月", ev)
        m_event = int(mm.group(1)) if mm else None
        if m_event == m_latest:
            if not r.get("actual"):
                r["actual"] = text
        elif not r.get("prev"):
            r["prev"] = text
    return rows


DUP_KEYS = ("結算", "四巫", "SQ", "FOMC", "CPI", "非農", "休市", "提前收盤")


def update_calendar():
    path = DATA / "calendar.json"
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))["rows"]
    except Exception:
        rows = []
    today = datetime.now(TW).date()
    # 保留過去一週的事件（含自動產生的結算日、休市日），供「過去一週」檢視；未來的自動事件每次重新產生
    keep = [r for r in rows if str(r.get("date", "")) >= (today - timedelta(days=8)).isoformat()
            and (not str(r.get("id", "")).startswith("auto_") or str(r.get("date", "")) < today.isoformat() or r.get("result"))]

    def dup(e):
        key = next((k for k in DUP_KEYS if k in e["event"]), None)
        return any(r.get("date") == e["date"] and r.get("region") == e["region"]
                   and key and key in str(r.get("event", "")) for r in keep)

    auto = settlement_events() + econ_events() + holiday_events() + commodity_events()
    try:
        reb = index_rebalance_events()
        ids = {e["id"] for e in reb}
        keep[:] = [r for r in keep if r.get("id") not in ids]  # 每次重新產生（保留手動補上的 result／actual）
        auto += reb
    except Exception as e:
        print(f"指數調整日更新失敗：{e}", file=sys.stderr)
    try:
        earn = earnings_events(rows)
    except Exception as e:
        print(f"財報日更新失敗：{e}", file=sys.stderr)
        earn = []
    for fn in (tw_conference_events, tw_revenue_events):
        try:
            earn += fn()
        except Exception as e:
            print(f"{fn.__name__} 失敗：{e}", file=sys.stderr)
    # 財報事件每次重新產生（可能補上結果或改日期）；抓不到時保留舊的
    new_ids = {e["id"] for e in earn}
    keep = [r for r in keep if r.get("id") not in new_ids]
    rows = keep + [e for e in auto if not dup(e)] + earn
    rows = enrich_events(rows)
    rows.sort(key=lambda r: (r.get("date", ""), r.get("tw_time", "")))
    path.write_text(json.dumps({"rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------- 原本手動的指標：能自動的改成自動 ----------
def fetch_cpi(rows_by_id):
    """美國 CPI 年增率：FRED CPIAUCSL，自行計算年增率。"""
    try:
        text = _get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=CPIAUCSL")
        pts = [(d, float(v)) for d, v in csv.reader(io.StringIO(text)) if d[:1].isdigit() and v not in ("", ".")]
        d1, v1 = pts[-1]
        _, v0 = pts[-13]
        _, vp = pts[-2]
        _, vp0 = pts[-14]
        yoy, prev_yoy = (v1 / v0 - 1) * 100, (vp / vp0 - 1) * 100
        m = int(d1[5:7])
        rows_by_id["us_cpi"] = {
            "id": "us_cpi", "group": "利率與央行", "name": f"美國CPI年增率（{m}月）", "value": round(yoy, 1), "unit": "%",
            "change": round((yoy - prev_yoy) * 100), "change_unit": "bp", "as_of": d1, "freq": "monthly",
            "signal": "red" if yoy >= 4 else "yellow" if yoy >= 3 else "green",
            "note": "通膨越高，聯準會越難降息；3%以上屬偏高",
            "source_name": "FRED", "source_url": "https://fred.stlouisfed.org/series/CPIAUCSL"}
    except Exception as e:
        print(f"CPI 更新失敗，保留舊值：{e}", file=sys.stderr)


def fetch_ftw(rows_by_id):
    """富台指（SGX 富時台灣指數期貨近月）：Yahoo 沒有這個商品，改從 HiStock 網頁讀取報價（盡力而為，抓不到就保留舊值）。"""
    import re
    url = "https://histock.tw/index-tw/TWN"
    try:
        html = _get(url)
        text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"&nbsp;|\s+", " ", text)
        i = text.find("富台期")
        m = re.search(r"([\d,]{3,}\.\d+)\s*([▲▼△▽+\-])\s*([\d,.]+)\s*([▲▼△▽+\-])?\s*([\d.]+)\s*%", text[max(i, 0):])
        if not m:
            raise ValueError("找不到報價格式")
        value = float(m.group(1).replace(",", ""))
        sign = -1 if m.group(2) in "▼▽-" else 1
        pct = sign * float(m.group(5))
        old = rows_by_id.get("twii", {})
        rows_by_id["ftw"] = {
            "id": "ftw", "group": "股市", "name": "富台指（SGX）", "value": round(value, 2), "unit": "點",
            "change": round(pct, 2), "change_unit": "%", "as_of": datetime.now(TW).strftime("%Y-%m-%d"),
            "signal": old.get("signal") or signal_for("twii", value, pct, None),
            "note": "新加坡交易所的富時台灣指數期貨（近月），外資避險主要工具；台股收盤後與夜間仍交易，可預先反映台股方向",
            "source_name": "HiStock嗨投資", "source_url": url}
    except Exception as e:
        print(f"富台指更新失敗，保留舊值：{e}", file=sys.stderr)

# ---------- 原本手動的台股、日債指標：改用官方公開資料自動更新 ----------
def _twse(path, **params):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    return json.loads(_get(f"https://www.twse.com.tw/rwd/zh/{path}?response=json&{q}"))


def _num(x):
    import re
    return float(re.sub(r"[^\d.\-]", "", str(x).split("(")[0]) or "nan")


def fetch_tw_breadth(rows_by_id):
    """台股上漲家數占比：證交所每日收盤行情「漲跌證券數合計」（上市股票）。"""
    try:
        d = _twse("afterTrading/MI_INDEX", type="MS")
        t = next(t for t in d.get("tables", []) if "漲跌證券數" in str(t.get("title", "")))
        col = t["fields"].index("股票") if "股票" in t["fields"] else 2
        get = lambda key: next(r for r in t["data"] if str(r[0]).startswith(key))[col]
        up, down = _num(get("上漲")), _num(get("下跌"))
        lim_up = str(get("上漲")).split("(")[-1].rstrip(")") if "(" in str(get("上漲")) else "0"
        lim_dn = str(get("下跌")).split("(")[-1].rstrip(")") if "(" in str(get("下跌")) else "0"
        share = up / (up + down) * 100
        ds = d["date"]
        rows_by_id["tw_breadth"] = {
            "id": "tw_breadth", "group": "恐慌與流動性", "name": "台股上漲家數占比", "value": round(share, 1), "unit": "%",
            "change": None, "change_unit": "", "as_of": f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}",
            "signal": "red" if share < 20 else "yellow" if share < 40 else "green",
            "note": f"上市股票 {int(up)} 家漲（漲停 {lim_up}）、{int(down)} 家跌（跌停 {lim_dn}）；占比以漲＋跌家數計算",
            "source_name": "臺灣證券交易所", "source_url": "https://www.twse.com.tw/zh/trading/historical/mi-index.html"}
    except Exception as e:
        print(f"台股上漲家數更新失敗，保留舊值：{e}", file=sys.stderr)


def fetch_tw_margin(rows_by_id):
    """台股融資餘額一週變化：證交所信用交易統計（上市），和約 7 天前比較。"""
    def bal(date=None):
        d = _twse("marginTrading/MI_MARGN", selectType="MS", **({"date": date} if date else {}))
        if d.get("stat") != "OK":
            return None, None
        row = next(r for r in d["tables"][0]["data"] if str(r[0]).startswith("融資金額"))
        return _num(row[-1]) / 1e5, d["date"]  # 仟元 → 億元
    try:
        now, ds = bal()
        if now is None:
            raise ValueError("今天沒有資料")
        base = datetime.strptime(ds, "%Y%m%d").date() - timedelta(days=7)
        old = None
        for k in range(6):  # 遇假日往前找
            old, _ = bal((base - timedelta(days=k)).strftime("%Y%m%d"))
            if old:
                break
        if not old:
            raise ValueError("找不到一週前的資料")
        diff = now - old
        pct = diff / old * 100
        rows_by_id["tw_margin"] = {
            "id": "tw_margin", "group": "恐慌與流動性", "name": "台股融資餘額（一週）", "value": round(diff, 1), "unit": "億元",
            "change": round(pct, 1), "change_unit": "%", "as_of": f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}",
            "signal": "red" if pct <= -10 else "yellow" if pct <= -3 or pct >= 8 else "green",
            "note": f"上市融資餘額 {now:,.0f} 億元，與一週前相比增減；快速減少＝斷頭與被迫賣出",
            "source_name": "臺灣證券交易所", "source_url": "https://www.twse.com.tw/zh/trading/margin/mi-margn.html"}
    except Exception as e:
        print(f"台股融資更新失敗，保留舊值：{e}", file=sys.stderr)


def fetch_jgb10(rows_by_id):
    """日本10年期公債殖利率：日本財務省每日公布的 CSV。"""
    import re
    try:
        text = _get("https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv")
        rows = list(csv.reader(io.StringIO(text)))
        head = next(r for r in rows if r and r[0].strip() == "Date")
        col = head.index("10Y")
        pts = [(r[0], float(r[col])) for r in rows if r and re.match(r"\d{4}/\d{1,2}/\d{1,2}$", r[0].strip()) and r[col] not in ("", "-")]
        (d1, v1), (_, v0) = pts[-1], pts[-2]
        y, m, dd = map(int, d1.split("/"))
        rows_by_id["jgb10"] = {
            "id": "jgb10", "group": "利率與央行", "name": "日本10年期公債殖利率", "value": round(v1, 3), "unit": "%",
            "change": round((v1 - v0) * 100, 1), "change_unit": "bp", "as_of": f"{y:04d}-{m:02d}-{dd:02d}",
            "signal": "red" if v1 >= 3 else "yellow" if v1 >= 1.5 else "green",
            "note": "日本長期利率；越高，日本資金越可能從海外搬回日本",
            "source_name": "日本財務省", "source_url": "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/index.htm"}
    except Exception as e:
        print(f"日債殖利率更新失敗，保留舊值：{e}", file=sys.stderr)


def fetch_otc_backup(rows_by_id):
    """櫃買指數：Yahoo（^TWOII）抓不到時，改用鉅亨網報價 API（盡力而為，抓不到就保留舊值）。"""
    if rows_by_id.get("otc", {}).get("as_of", "") >= _last_tw_session():
        return
    url = "https://ws.api.cnyes.com/ws/api/v1/charting/history?symbol=TWS:OTC01:INDEX&resolution=D&quote=1"
    try:
        q = json.loads(_get(url))["data"]["quote"]
        value, pt, pct = float(q["6"]), float(q["11"]), float(q["56"])
        if not 50 < value < 5000:
            raise ValueError(f"數值不合理：{value}")
        rows_by_id["otc"] = {
            "id": "otc", "group": "股市", "name": "櫃買指數", "value": round(value, 2), "unit": "點",
            "change": round(pct, 2), "change_unit": "%", "change_pt": round(pt, 2), "as_of": _last_tw_session(),
            "signal": worst(signal_for("twii", value, pct, None), rows_by_id.get("twii", {}).get("signal", "green")),
            "note": "中小型股與電子題材股為主，散戶比重高，反映市場投機與資金熱度",
            "source_name": "鉅亨網", "source_url": "https://www.cnyes.com/twstock/OTC01"}
    except Exception as e:
        print(f"櫃買指數（備援）更新失敗，保留舊值：{e}", file=sys.stderr)


def _last_tw_session():
    """最近一個已收盤（13:30 後）的台股交易日。"""
    now = datetime.now(TW)
    d = now.date() if now.hour * 60 + now.minute >= 13 * 60 + 35 else now.date() - timedelta(days=1)
    cal = _cal("XTAI")
    for _ in range(15):
        if _is_session(cal, d):
            return d.isoformat()
        d -= timedelta(days=1)
    return d.isoformat()


def main():
    ind_path = DATA / "indicators.json"
    old = json.loads(ind_path.read_text(encoding="utf-8"))["rows"]
    rows_by_id = {r["id"]: r for r in old}
    order = [r["id"] for r in old]

    fetch_yahoo(rows_by_id)
    fetch_fred(rows_by_id)
    fetch_cpi(rows_by_id)
    fetch_ftw(rows_by_id)
    fetch_otc_backup(rows_by_id)
    fetch_tw_breadth(rows_by_id)
    fetch_tw_margin(rows_by_id)
    fetch_jgb10(rows_by_id)
    attach_rolls(rows_by_id)

    for i in list(YAHOO) + list(FRED):
        if i not in order:
            order.append(i)
    for k in ("ftw", "otc"):  # 富台指、櫃買指數排在台股加權後面
        if k in rows_by_id and k not in order:
            order.insert(order.index("twii") + 1 if "twii" in order else len(order), k)
    rows = [rows_by_id[i] for i in order if i in rows_by_id]
    for r in rows:
        for k in ("value", "change"):
            if isinstance(r.get(k), float) and not math.isfinite(r[k]):
                r[k] = None
    ind_path.write_text(json.dumps({"rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")

    news_path = DATA / "headlines.json"
    old_news = json.loads(news_path.read_text(encoding="utf-8"))["rows"]
    news_path.write_text(json.dumps({"rows": fetch_news(old_news)}, ensure_ascii=False, indent=1), encoding="utf-8")

    try:
        update_calendar()
    except Exception as e:
        print(f"行事曆更新失敗：{e}", file=sys.stderr)

    (DATA / "meta.json").write_text(json.dumps(
        {"updated_at": datetime.now(TW).strftime("%Y-%m-%d %H:%M")}, ensure_ascii=False), encoding="utf-8")
    print("更新完成")


if __name__ == "__main__":
    main()
