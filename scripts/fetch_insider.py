"""
승도리 데이터 대시보드 - 내부자매매 수집기

  한국  OpenDART  임원ㆍ주요주주특정증권등소유상황보고서 (DART_API_KEY 필요)
  미국  SEC EDGAR Form 4 (SEC_CONTACT: SEC 가 요구하는 연락처 이메일)

매수·매도만 모읍니다. 증여·상속·스톡옵션·합병·신규보고 등은 제외합니다.
날짜(공시일)별로 site/data/insider/<시장>-<날짜>.enc.json, 목록은 index.enc.json 에 암호화해 저장합니다.
한 번에 다 받기엔 많아서, 최근 날짜부터 정해진 시간(INSIDER_MINUTES)만큼 받고 다음 실행 때 이어서 채웁니다.
"""
import base64
import html
import io
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from fetch_prices import ITER, KST, ROOT, derive, get, warn

DIR = os.path.join(ROOT, "site", "data", "insider")
KEEP_DAYS = 90
MAX_TRIES = 3   # 계속 열리지 않는 공시는 세 번 시도 후 건너뜀


class Stop(Exception):
    """이 시장은 이번 실행에서 더 받지 않음 (한도 초과·차단·키 오류)"""


class Client:
    """초당 요청 수를 지키는 다운로드"""

    def __init__(self, per_sec, ua):
        self.gap, self.ua, self.next, self.lock = 1 / per_sec, ua, 0.0, threading.Lock()

    def get(self, url):
        for i in range(3):
            with self.lock:
                wait = self.next - time.monotonic()
                self.next = max(self.next, time.monotonic()) + self.gap
            if wait > 0:
                time.sleep(wait)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": self.ua})
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code in (403, 429):
                    raise Stop(f"접속 제한 (HTTP {e.code})")
                if e.code == 404 or i == 2:
                    raise
            except Exception as e:
                if i == 2:   # 연결이 계속 끊기면 이 시장은 멈추고 다음 실행에서 이어감
                    raise Stop(f"연결 실패 ({type(e).__name__})")
            time.sleep(2 * (i + 1))


def number(s):
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", s or "")
    return float(m.group(0).replace(",", "")) if m else None


def fold(trades, base):
    """한 공시 안의 여러 체결을 매수/매도별 한 줄로 합침. trades: [(방향, 날짜, 수량, 단가|None)]"""
    out = []
    for side in "bs":
        t = [x for x in trades if x[0] == side]
        if not t:
            continue
        qty = sum(x[2] for x in t)
        priced = all(x[3] for x in t)
        amt = sum(x[2] * x[3] for x in t) if priced else None
        days = sorted(x[1] for x in t if x[1])
        out.append(dict(base, s=side, q=round(qty, 2), a=round(amt) if priced else None,
                        p=float(f"{amt / qty:.6g}") if priced else None,
                        d1=days[0] if days else None, d2=days[-1] if days else None))
    return out


# ---------------------------------------------------------------- 한국 (OpenDART)
class Korea:
    api = "https://opendart.fss.or.kr/api/"

    def __init__(self, key):
        self.key, self.http = key, Client(3, "dorydata/1.0")

    def days(self, start, today):
        d = today
        while d >= start:
            if d.weekday() < 5:
                yield d.strftime("%Y-%m-%d")
            d -= timedelta(days=1)

    def is_open(self, day, today):
        return day >= today.strftime("%Y-%m-%d")   # 오늘은 공시가 계속 올라오므로 확정하지 않음

    @staticmethod
    def check(status, msg):
        if status in ("010", "011", "012", "020", "800", "901"):
            raise Stop(f"DART {status}: {msg}")
        raise ValueError(f"DART {status}: {msg}")

    def filings(self, day):
        out, page = {}, 1
        while True:
            q = urllib.parse.urlencode({"crtfc_key": self.key, "bgn_de": day.replace("-", ""), "end_de": day.replace("-", ""),
                                        "pblntf_detail_ty": "D002", "page_no": page, "page_count": 100})
            r = json.loads(self.http.get(self.api + "list.json?" + q))
            if r["status"] == "013":   # 조회된 데이터 없음
                return out
            if r["status"] != "000":
                self.check(r["status"], r.get("message", ""))
            for x in r["list"]:
                if "임원" in x["report_nm"]:
                    out[x["rcept_no"]] = x
            if page >= int(r["total_page"]):
                return out
            page += 1

    def load(self, no, x):
        raw = self.http.get(self.api + "document.xml?" + urllib.parse.urlencode({"crtfc_key": self.key, "rcept_no": no}))
        if raw[:2] != b"PK":
            t = raw.decode("utf-8", "replace")
            s, m = re.search(r"<status>(\d+)", t), re.search(r"<message>([^<]*)", t)
            self.check(s.group(1) if s else "?", m.group(1) if m else t[:80])
        z = zipfile.ZipFile(io.BytesIO(raw))
        body = z.read(next((n for n in z.namelist() if n.startswith(no)), z.namelist()[0]))
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            text = body.decode("cp949", "replace")
        return self.parse(text, no, x)

    @staticmethod
    def parse(text, no, x):
        rows = []
        for tr in re.findall(r"<TR\b.*?</TR>", text, re.S | re.I):
            rows.append([re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip()
                         for c in re.findall(r"<T[DHEU]\b[^>]*>(.*?)</T[DHEU]>", tr, re.S | re.I)])

        def after(label):
            for r in rows:
                for i, c in enumerate(r[:-1]):
                    if c.replace(" ", "").startswith(label):
                        return "" if r[i + 1] in ("-", "") else r[i + 1]
            return ""

        role = " · ".join(v for v in (after("직위명"), after("주요주주")) if v) or after("임원(등기여부)")
        ratio = next((number(r[3]) for r in rows if len(r) > 3 and r[0].replace(" ", "") == "이번보고서"), None)
        trades, kinds, plan, start = [], [], False, False
        for r in rows:
            if r and r[0].replace(" ", "") == "보고사유":
                start = True
                continue
            if not start or len(r) < 8:
                continue
            why, qty = r[0].replace(" ", ""), number(r[4])
            if why == "합계":
                break
            if not qty or not re.search("매수|매도|매매", why) or re.search("선택권|청구권", why):
                continue
            # 부호 없이 '장내매도 / 1,000'처럼 적은 보고서도 있음
            sell = qty < 0 or "(-)" in why or "매도" in why
            d = re.findall(r"\d+", r[1])
            day = f"{int(d[0]):04d}-{int(d[1]):02d}-{int(d[2]):02d}" if len(d) >= 3 else None
            trades.append(("s" if sell else "b", day, abs(qty), number(r[6].replace("-", ""))))
            kinds.append(r[2])
            plan |= len(r) > 8 and bool(re.search(r"\d{4}", r[8]))
        base = {"id": no, "co": x["corp_name"], "tk": x.get("stock_code", "").strip(),
                "mk": {"Y": "유가", "K": "코스닥", "N": "코넥스"}.get(x.get("corp_cls"), ""),
                "nm": x["flr_nm"], "ro": role, "rt": ratio}
        other = sorted({k for k in kinds if k and k != "보통주"})
        if other:
            base["k"] = ", ".join(other)
        if plan:
            base["pl"] = 1
        if "정정" in x["report_nm"]:
            base["am"] = 1
        return fold(trades, base)


# ---------------------------------------------------------------- 미국 (SEC EDGAR)
class America:
    root = "https://www.sec.gov/Archives/"

    def __init__(self, contact):
        self.http = Client(8, f"dorydata {contact}")   # SEC 한도: 초당 10건

    def days(self, start, today):
        out = []
        for y, q in sorted({(d.year, (d.month - 1) // 3 + 1) for d in (start, start + timedelta(days=45), today)}):
            try:
                j = json.loads(self.http.get(f"{self.root}edgar/daily-index/{y}/QTR{q}/index.json"))
            except (urllib.error.HTTPError, Stop) as e:
                # 분기 첫날처럼 아직 폴더가 없으면 건너뜀
                if (y, q) != (today.year, (today.month - 1) // 3 + 1):
                    raise
                warn(f"SEC {y}Q{q} 목록: {e}")
                continue
            for i in j["directory"]["item"]:
                m = re.fullmatch(r"form\.(\d{4})(\d\d)(\d\d)\.idx", i["name"])
                if m:
                    out.append("-".join(m.groups()))
        return [d for d in sorted(out, reverse=True) if d >= start.strftime("%Y-%m-%d")]

    def is_open(self, day, today):
        return False   # 일별 목록은 하루가 끝난 뒤 한 번 만들어짐

    def filings(self, day):
        y, m = int(day[:4]), int(day[5:7])
        t = self.http.get(f"{self.root}edgar/daily-index/{y}/QTR{(m - 1) // 3 + 1}/form.{day.replace('-', '')}.idx").decode("latin-1")
        out = {}
        for line in t.splitlines():
            if re.match(r"4(/A)?\s", line):   # 같은 공시가 회사·보고자별로 여러 번 나옴
                path = line.split()[-1]
                out[path.rsplit("/", 1)[-1][:-4]] = {"path": path, "am": line.startswith("4/A")}
        return out

    def load(self, no, x):
        t = self.http.get(self.root + x["path"]).decode("utf-8", "replace")
        return self.parse(t, no, x)

    @staticmethod
    def parse(t, no, x):
        m = re.search(r"<XML>\s*(.*?)\s*</XML>", t, re.S)
        r = ET.fromstring(m.group(1).encode())
        val = lambda e, p: (e.findtext(p) or "").strip()
        yes = lambda e, p: val(e, p).lower() in ("1", "true")
        trades = []
        for n in r.iterfind("nonDerivativeTable/nonDerivativeTransaction"):
            code = val(n, "transactionCoding/transactionCode")
            qty = number(val(n, "transactionAmounts/transactionShares/value"))
            if code in ("P", "S") and qty:
                trades.append(("b" if code == "P" else "s", val(n, "transactionDate/value")[:10], qty,
                               number(val(n, "transactionAmounts/transactionPricePerShare/value"))))
        if not trades:
            return []
        own = r.findall("reportingOwner")
        rel, ro = own[0].find("reportingOwnerRelationship"), []
        if rel is not None:
            if yes(rel, "isOfficer"):
                ro.append(val(rel, "officerTitle") or "임원")
            if yes(rel, "isDirector"):
                ro.append("이사")
            if yes(rel, "isTenPercentOwner"):
                ro.append("10% 주주")
            if not ro and yes(rel, "isOther"):
                ro.append(val(rel, "otherText") or "기타")
        nm = html.unescape(val(own[0], "reportingOwnerId/rptOwnerName"))
        tk = val(r, "issuer/issuerTradingSymbol").upper()
        base = {"id": no, "cik": val(r, "issuer/issuerCik").lstrip("0"), "co": html.unescape(val(r, "issuer/issuerName")),
                "tk": "" if tk in ("NONE", "N/A", "NA") else tk,
                "nm": nm + (f" 외 {len(own) - 1}" if len(own) > 1 else ""), "ro": " · ".join(ro)}
        if yes(r, "aff10b5One"):
            base["pl"] = 1
        if x["am"]:
            base["am"] = 1
        return fold(trades, base)


# ---------------------------------------------------------------- 저장소
class Store:
    """직전 배포본을 이어받아 날짜별 파일을 관리. 모든 파일이 같은 salt 를 써서 브라우저가 키를 한 번만 만든다."""

    def __init__(self, password):
        self.base = os.environ.get("PREV_BASE", "").strip().rstrip("/")
        raw = self.fetch("index")
        self.index = {"kr": {"days": []}, "us": {"days": []}}
        self.salt = os.urandom(16)
        self.key = None
        if raw:
            p = json.loads(raw)
            salt = base64.b64decode(p["salt"])
            key = derive(password, salt, p["iter"])
            try:
                self.index = self.open(p, key)
                self.salt, self.key = salt, key
            except Exception:
                warn("이전 내부자매매 데이터를 현재 비밀번호로 열 수 없어 새로 시작")
        self.key = self.key or derive(password, self.salt, ITER)
        self.raw = {}
        names = [f"{m}-{d['d']}" for m in ("kr", "us") for d in self.index[m]["days"]]
        with ThreadPoolExecutor(8) as ex:
            self.raw = {n: r for n, r in zip(names, ex.map(self.fetch, names)) if r}
        for m in ("kr", "us"):
            self.index[m]["days"] = [d for d in self.index[m]["days"] if f"{m}-{d['d']}" in self.raw]

    def fetch(self, name):
        """없으면 None. 통신 오류는 그대로 올려 배포를 중단시킨다 (쌓인 날짜를 지우지 않도록)."""
        if self.base:
            try:
                return get(f"{self.base}/data/insider/{name}.enc.json?t={int(time.time())}")
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                raise
        path = os.path.join(DIR, name + ".enc.json")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return f.read()
        return None

    @staticmethod
    def open(p, key):
        d = base64.b64decode
        return json.loads(AESGCM(key).decrypt(d(p["iv"]), d(p["ct"]), None))

    def seal(self, data):
        iv, b = os.urandom(12), lambda x: base64.b64encode(x).decode()
        plain = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        return json.dumps({"v": 1, "iter": ITER, "salt": b(self.salt), "iv": b(iv), "ct": b(AESGCM(self.key).encrypt(iv, plain, None))})

    def day(self, name):
        return self.open(json.loads(self.raw[name]), self.key) if name in self.raw else {"rows": [], "seen": [], "tries": 0}

    def write(self):
        os.makedirs(DIR, exist_ok=True)
        keep = {f"{m}-{d['d']}" for m in ("kr", "us") for d in self.index[m]["days"]}
        for f in os.listdir(DIR):
            if f.endswith(".enc.json"):
                os.remove(os.path.join(DIR, f))
        for n in keep:
            with open(os.path.join(DIR, n + ".enc.json"), "w", encoding="utf-8") as f:
                f.write(self.raw[n])
        with open(os.path.join(DIR, "index.enc.json"), "w", encoding="utf-8") as f:
            f.write(self.seal(self.index))


# ---------------------------------------------------------------- 메인
def collect(name, src, store, now, minutes):
    market = store.index[name]
    days = {d["d"]: d for d in market["days"]}
    start, deadline = now - timedelta(days=KEEP_DAYS), time.monotonic() + minutes * 60
    days = {k: v for k, v in days.items() if k >= start.strftime("%Y-%m-%d")}
    got = fail = 0
    try:
        for day in src.days(start, now):
            if days.get(day, {}).get("fin"):
                continue
            if time.monotonic() > deadline:
                print(f"  {name}: 시간 한도 - {day} 이전은 다음 실행에서 이어서 받음")
                break
            data = store.day(f"{name}-{day}")
            listed = src.filings(day)
            todo = [k for k in listed if k not in set(data["seen"])]
            stop, bad = None, 0

            def one(k):
                if stop or time.monotonic() > deadline + 60:
                    return k, None, "시간 한도"
                try:
                    return k, src.load(k, listed[k]), None
                except Exception as e:
                    return k, None, e

            late = False
            with ThreadPoolExecutor(8) as ex:
                for k, rows, err in ex.map(one, todo):
                    if err is None:
                        data["rows"] += rows
                        data["seen"].append(k)
                        got += 1
                    elif isinstance(err, Stop):
                        stop = err
                    elif err == "시간 한도":
                        late = True
                    else:
                        bad += 1
                        warn(f"{name} {k}: {type(err).__name__} {err}")
            fail += bad
            data["tries"] += bool(bad)
            fin = not (stop or late or src.is_open(day, now) or (bad and data["tries"] < MAX_TRIES))
            if fin:
                data["seen"] = []
            rows = data["rows"]
            tot = {s: [r for r in rows if r["s"] == s and "am" not in r] for s in "bs"}
            store.raw[f"{name}-{day}"] = store.seal(data)
            days[day] = {"d": day, "b": len(tot["b"]), "s": len(tot["s"]), "ba": sum(r["a"] or 0 for r in tot["b"]),
                         "sa": sum(r["a"] or 0 for r in tot["s"]), "n": len(rows), "fin": int(fin)}
            if stop:
                raise stop
        market.pop("err", None)
        market["at"] = now.isoformat(timespec="minutes")
    except Exception as e:
        warn(f"{name}: {type(e).__name__} {e} - 받은 데까지만 저장")
        market["err"] = "갱신 지연"
    market["days"] = sorted(days.values(), key=lambda d: d["d"], reverse=True)
    print(f"{name}: 공시 {got}건 새로 확인, 실패 {fail}건, 보관 {len(days)}일")


def main():
    password = os.environ.get("DASH_PASSWORD", "")
    if not password:
        sys.exit("DASH_PASSWORD 가 없습니다.")
    minutes = float(os.environ.get("INSIDER_MINUTES", "8"))
    store, now, jobs = Store(password), datetime.now(KST), []
    for name, env, cls in (("kr", "DART_API_KEY", Korea), ("us", "SEC_CONTACT", America)):
        v = os.environ.get(env, "").strip()
        if v:
            jobs.append((name, cls(v)))
        else:
            warn(f"{env} 가 없어 {name} 은 건너뜀")
            store.index[name]["err"] = "연결 전"
    with ThreadPoolExecutor(2) as ex:
        for f in [ex.submit(collect, n, s, store, now, minutes) for n, s in jobs]:
            f.result()
    store.write()


if __name__ == "__main__":
    main()
