"""
승도리 데이터 대시보드 수집기

config.json 의 품목 가격을 모아 비밀번호(DASH_PASSWORD)로 AES-256-GCM 암호화해
site/data/prices.enc.json 에 저장합니다.

  yahoo       Yahoo Finance 선물·지수·주식 (지연 시세 + 1년 일별 종가)
  fred        FRED / IMF 월평균 가격
  trendforce  TrendForce 공개 가격표 (과거 값은 실행할 때마다 누적)

어떤 출처가 실패하면 직전 배포본(PREV_BASE, 없으면 로컬 파일)의 값을 유지합니다.

    pip install cryptography
    DASH_PASSWORD=비밀번호 python scripts/fetch_prices.py
"""
import base64
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "site", "data", "prices.enc.json")
ITER = 310_000
KST = timezone(timedelta(hours=9))
UA_BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/143.0 Safari/537.36"
UA_PLAIN = "curl/8.10.1"  # FRED 는 브라우저로 위장한 요청에 응답하지 않음
STALE_DAYS = 14           # 이보다 오래된 선물 시세는 거래가 끊긴 것으로 보고 제외


def warn(msg):
    print("  ! " + msg, file=sys.stderr)


def get(url, ua=UA_BROWSER, tries=3, timeout=20):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 404 or i == tries - 1:
                raise
        except Exception:
            if i == tries - 1:
                raise
        time.sleep(1.5 * (i + 1))


# ---------------------------------------------------------------- 수집
def yahoo(symbol):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range=1y&interval=1d"
    r = json.loads(get(url))["chart"]["result"][0]
    m = r["meta"]
    ts = m["regularMarketTime"]
    if time.time() - ts > STALE_DAYS * 86400:
        raise ValueError(f"시세가 오래됨 ({datetime.fromtimestamp(ts, KST):%Y-%m-%d})")
    off = m.get("gmtoffset", 0)
    hist = {}
    for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]):
        if c is not None:
            hist[datetime.fromtimestamp(t + off, timezone.utc).strftime("%Y-%m-%d")] = float(f"{c:.6g}")
    pct = m.get("regularMarketChangePercent")
    if pct is None:
        closes = list(hist.values())
        pct = (m["regularMarketPrice"] / closes[-2] - 1) * 100
    # 장 마감 후 일부 품목(ICE 커피·코코아·설탕)은 Yahoo 등락률이 전일이 아닌 당일 종가 대비로 나온다.
    # 틀린 값을 보여주지 않도록 비워 둔다.
    bar = hist.get(datetime.fromtimestamp(ts + off, timezone.utc).strftime("%Y-%m-%d"))
    if bar and bar != float(f"{m['regularMarketPrice']:.6g}") \
            and abs(pct - (m["regularMarketPrice"] / bar - 1) * 100) < 0.02:
        pct = None
    return {"p": m["regularMarketPrice"], "c": None if pct is None else round(pct, 2), "ts": ts, "h": sorted(hist.items()), "f": "d"}


def fred_all(ids):
    """한 번에 10개씩 CSV 로 받음."""
    start = f"{datetime.now(KST).year - 3}-01-01"
    out = {}

    def load(chunk):
        res = {}
        rows = get("https://fred.stlouisfed.org/graph/fredgraph.csv?" + urllib.parse.urlencode(
            {"id": ",".join(chunk), "cosd": start}, safe=","), ua=UA_PLAIN).strip().splitlines()
        cols = rows[0].strip().split(",")[1:]
        for i, sid in enumerate(cols, 1):
            h = []
            for row in rows[1:]:
                v = row.strip().split(",")
                if v[0] >= start and v[i] not in ("", "."):
                    h.append((v[0], float(f"{float(v[i]):.6g}")))
            if len(h) > 1:
                res[sid] = {"p": h[-1][1], "c": round((h[-1][1] / h[-2][1] - 1) * 100, 2),
                            "d": h[-1][0], "h": h, "f": "m"}
        return res

    chunks = [ids[i:i + 10] for i in range(0, len(ids), 10)]
    with ThreadPoolExecutor(2) as ex:
        for f in [ex.submit(load, c) for c in chunks]:
            try:
                out.update(f.result())
            except Exception as e:
                warn(f"FRED: {e}")
    return out


def clean(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def num(s):
    m = re.search(r"-?[\d,]+(?:\.\d+)?", s)
    return float(m.group(0).replace(",", "")) if m else None


def trendforce(page):
    """{섹션 제목: {"d": 갱신일, "rows": [{name, avg, hi, lo, chg}]}}"""
    t = get(f"https://www.trendforce.com/price/{page}")
    out = {}
    parts = re.split(r'class="[^"]*price-title[^"]*"[^>]*>', t)[1:]
    for part in parts:
        title = clean(part.split("<", 1)[0])
        d = re.search(r"Last Update\s*(\d{4}-\d{2}-\d{2})", part)
        table = re.search(r"<table.*?</table>", part, re.S)
        if not (d and table):
            continue
        rows = [[clean(c) for c in re.findall(r"<t[hd]\b.*?</t[hd]>", r, re.S)]
                for r in re.findall(r"<tr.*?</tr>", table.group(0), re.S)]
        if not rows or rows[0][0] != "Item":
            continue
        head = rows[0]

        def col(*names):
            return next((head.index(n) for n in names if n in head), None)

        ia, ih, il = col("Session Average", "Average"), col("Session High", "High"), col("Session Low", "Low")
        ic = col("Session Change", "Average Change")
        items = [{"n": r[0], "avg": num(r[ia]), "hi": num(r[ih]), "lo": num(r[il]),
                  "chg": num(r[ic]) if ic is not None else None}
                 for r in rows[1:] if len(r) == len(head) and num(r[ia]) is not None]
        if items:
            out[re.sub(r"\s*\(.*\)$", "", title)] = {"d": d.group(1), "rows": items}
    if not out:
        raise ValueError("가격표를 찾지 못함 (페이지 구조 변경?)")
    return out


# ---------------------------------------------------------------- 암호화
def derive(password, salt, it):
    return PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=it).derive(password.encode())


def encrypt(data, password):
    salt, iv = os.urandom(16), os.urandom(12)
    plain = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    b = lambda x: base64.b64encode(x).decode()
    return {"v": 1, "iter": ITER, "salt": b(salt), "iv": b(iv),
            "ct": b(AESGCM(derive(password, salt, ITER)).encrypt(iv, plain, None))}


def decrypt(p, password):
    d = base64.b64decode
    return json.loads(AESGCM(derive(password, d(p["salt"]), p["iter"])).decrypt(d(p["iv"]), d(p["ct"]), None))


def load_prev(password):
    """직전 데이터 {품목키: item}. 첫 실행(404)·비밀번호 변경이면 빈 값.
    통신 오류면 누적된 반도체 이력을 덮어쓰지 않도록 중단."""
    base = os.environ.get("PREV_BASE", "").strip().rstrip("/")
    if base:
        try:
            raw = get(f"{base}/data/prices.enc.json?t={int(time.time())}")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                print("이전 데이터 없음 - 새로 시작")
                return {}
            raise
    elif os.path.exists(OUT):
        with open(OUT, encoding="utf-8") as f:
            raw = f.read()
    else:
        return {}
    try:
        data = decrypt(json.loads(raw), password)
    except Exception:
        warn("이전 데이터를 현재 비밀번호로 열 수 없어 새로 시작 (비밀번호 변경?)")
        return {}
    return {i["k"]: i for c in data["categories"] for g in c["groups"] for i in g["items"]}


# ---------------------------------------------------------------- 메인
def main():
    password = os.environ.get("DASH_PASSWORD", "")
    if not password:
        sys.exit("DASH_PASSWORD 가 없습니다. (GitHub: Settings > Secrets and variables > Actions)")
    with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    prev = load_prev(password)
    now = datetime.now(KST)
    keep_from = (now - timedelta(days=cfg.get("keep_days", 730))).strftime("%Y-%m-%d")

    groups = [g for c in cfg["categories"] for g in c["groups"]]
    items = [i for g in groups for i in g.get("items", [])]
    syms = [i["yahoo"] for i in items if "yahoo" in i] + ["KRW=X"]
    pages = sorted({g["trendforce"] for g in groups if "trendforce" in g})

    def safe(fn, arg):
        try:
            return fn(arg)
        except Exception as e:
            warn(f"{arg}: {e}")
            return None

    with ThreadPoolExecutor(6) as ex:
        f_fred = ex.submit(fred_all, [i["fred"] for i in items if "fred" in i])
        f_tf = {p: ex.submit(safe, trendforce, p) for p in pages}
        ya = dict(zip(syms, ex.map(lambda s: safe(yahoo, s), syms)))
        fr, tf = f_fred.result(), {p: f.result() or {} for p, f in f_tf.items()}

    fresh = kept = missing = 0
    cats = []
    for c in cfg["categories"]:
        gs = []
        for g in c["groups"]:
            out = []
            if "trendforce" in g:
                src = "TrendForce"
                sec = tf[g["trendforce"]].get(g["section"])
                pre = f"tf:{g['section']}:"
                if sec:
                    for r in sec["rows"]:
                        k = pre + r["n"]
                        h = dict(map(tuple, prev.get(k, {}).get("h", [])))
                        h[sec["d"]] = r["avg"]
                        out.append({"k": k, "n": r["n"], "u": "$", "s": src, "f": "s", "p": r["avg"],
                                    "c": r["chg"], "hi": r["hi"], "lo": r["lo"], "d": sec["d"],
                                    "h": sorted(x for x in h.items() if x[0] >= keep_from)})
                        fresh += 1
                else:
                    warn(f"TrendForce '{g['section']}' 없음 - 이전 값 유지")
                    old = [dict(v, old=1) for k, v in prev.items() if k.startswith(pre)]
                    out += old
                    kept += len(old)
                    missing += not old
            for i in g.get("items", []):
                is_y = "yahoo" in i
                k = ("y:" + i["yahoo"]) if is_y else ("f:" + i["fred"])
                got = ya.get(i["yahoo"]) if is_y else fr.get(i["fred"])
                if got:
                    fresh += 1
                elif k in prev:
                    got = dict(prev[k], old=1)
                    kept += 1
                else:
                    warn(f"{i['name']}: 값 없음")
                    missing += 1
                    continue
                out.append(dict(got, k=k, n=i["name"], u=i["unit"], s="Yahoo Finance" if is_y else "FRED·IMF"))
            if out:
                gs.append({"name": g["name"], "items": out})
        cats.append({"id": c["id"], "name": c["name"], "groups": gs})

    print(f"수집 {fresh}건 / 이전 값 유지 {kept}건 / 없음 {missing}건")
    if not fresh:
        sys.exit("새로 받은 값이 없어 배포하지 않습니다.")

    fx = ya.get("KRW=X")
    data = {"title": cfg["title"], "updated": now.isoformat(timespec="minutes"),
            "fx": {"p": fx["p"], "c": fx["c"]} if fx else None, "categories": cats}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(encrypt(data, password), f)
    print(f"저장 완료 ({os.path.getsize(OUT) // 1024} KB)")


if __name__ == "__main__":
    main()
