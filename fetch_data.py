#!/usr/bin/env python3
"""
AI 사이클 모니터 — 데이터 수집기 (v3)
시세 + 신용 종합패널 + 뉴스 + EDGAR 8-K(AI 본문요약) + 한 문장 요약 -> data.json
표준 라이브러리만. Python 3.9+
"""
import json, os, urllib.request, urllib.parse, re, time, html, gzip, hashlib
from datetime import datetime, timezone, timedelta

VERSION = "2.26.9"   # index.html 헤더 · data.json.version 과 단일 유지
UA = {"User-Agent": "ai-cycle-monitor/1.0 (personal research)"}
SEC_UA = {"User-Agent": "ai-cycle-monitor jiskim.boop@gmail.com", "Accept-Encoding": "gzip, deflate"}
# 구글 뉴스 RSS는 봇 UA에 503(Service Unavailable)을 자주 반환 → 실제 브라우저 UA 사용
BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
              "Accept": "application/rss+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
              "Accept-Language": "en-US,en;q=0.9"}
APIKEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
FRED_KEY = os.environ.get("FRED_API_KEY", "").strip()
GPU_KEY = os.environ.get("COMPUTEPRICES_KEY", "").strip()   # 선택: 무키 시간당60회→키 5000회
GC_TOKEN = os.environ.get("GOATCOUNTER_API_TOKEN", "").strip()
GC_SITE = os.environ.get("GOATCOUNTER_SITE", "https://jiskim.goatcounter.com").strip()
# 실러 CAPE 수동값 (자동 스크래이핑 실패 시 사용 — 월 1회 multpl.com 확인 후 갱신)
CAPE_MANUAL = 42.7  # 2026-06 기준
CAPE_MANUAL_DATE = "2026-06-04"   # v2.26.3: 수동값 기준일(42.7 입력 b04986ae3 = 6/5 KST 미국 개장 전 → 직전 종가일) — cape_asof·경과일·E10 보정 기산점. 수동값 갱신 시 함께 갱신
CAPE_MANUAL_REF_SPY = 757.09   # v2.26.3: 기준일 SPY 종가 — 가격조정 분모(종전 743.0 = 6월 평균이라 관측 이후 가격 혼입 +1.9% 과대). 수동값 갱신 시 함께 갱신
CAPE_E10_GROWTH = 0.07   # v2.26.3: E10 분모(10년 평균 실질이익·현재 달러) 성장 연 7%[추정] — 문헌 CAPE 앵커(24.12 37.5·25.12 40.0) 역산 6.9~7.2%
CAPE_STALE_D = 45   # v2.26.3: 수동 기준값 경과 45일 초과 → '오래됨' 표시(표시 전용 · 알림 없음)

def get(url, headers=UA, timeout=25):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip": raw = gzip.decompress(raw)
        return raw.decode("utf-8", "replace")

CLAUDE_MODELS=("claude-haiku-5-5","claude-haiku-4-5-20251001")   # v2.26.1: 1순위 Haiku 5.5(지시 준수 개선·단가 1/10) → 모델·파라미터 거부(400/404) 시 직전 모델로 1회 폴백
CLAUDE_LAST={}   # 마지막 호출 진단(→ data.json summary._llm) — Actions 로그 없이 모델·중단 사유 관찰
def claude(prompt, max_tokens=200, effort="low", timeout=60):
    """Messages API — 이 스크립트는 표준 라이브러리만 쓰므로 urllib 직접 호출.
    Haiku 5.5: 적응형 사고가 기본으로 켜지고 사고 토큰도 max_tokens에 포함 → 여유분 가산, 깊이는 effort로 조절.
    응답은 블록 type으로 읽음(사고 블록이 앞에 올 수 있음) · stop_reason refusal/max_tokens·빈 응답은 None → 호출부가 결정적 문장으로 폴백."""
    CLAUDE_LAST.clear()
    if not APIKEY: return None
    for model in CLAUDE_MODELS:
        new=model.startswith("claude-haiku-5")
        body={"model":model,"max_tokens":(max_tokens+16000) if new else max_tokens,"messages":[{"role":"user","content":prompt}]}
        if new: body["output_config"]={"effort":effort}
        req=urllib.request.Request("https://api.anthropic.com/v1/messages",data=json.dumps(body).encode(),
            headers={"x-api-key":APIKEY,"anthropic-version":"2023-06-01","content-type":"application/json"})
        try:
            with urllib.request.urlopen(req,timeout=timeout) as r: j=json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            CLAUDE_LAST.update({"model":model,"err":f"HTTP {e.code}"})
            if e.code in (400,404) and model!=CLAUDE_MODELS[-1]: continue
            return None
        except Exception as e:
            CLAUDE_LAST.update({"model":model,"err":type(e).__name__}); return None
        stop=j.get("stop_reason")
        txt="".join(b.get("text","") for b in (j.get("content") or []) if b.get("type")=="text").strip()
        CLAUDE_LAST.update({"model":j.get("model") or model,"stop":stop,"err":None})
        if stop in ("refusal","max_tokens") or not txt:
            CLAUDE_LAST["err"]=stop if stop in ("refusal","max_tokens") else "빈 응답"; return None
        return txt
    return None

# ---- 시세 (신용 종목 BIZD·ARCC·OBDC·HYG 추가)
PRICE_SYMBOLS = [
    # AI 밸류체인 — 자본 흐름 상류→하류
    "NVDA","AVGO","AMD","TSM","ASML","MRVL",            # 반도체·연산
    "MU","SNDK","STX","WDC","005930.KS","000660.KS",    # 메모리(미국+한국: 삼성·SK하이닉스)
    "ANET","ALAB","CRDO","VRT","CIEN","COHR",            # 네트워킹·DC장비
    "VST","CEG","NRG","TLN","GEV","PWR",                 # 전력·유틸리티
    "FCX","SCCO","CPER","CCJ","URA","UEC",               # 원자재(구리3·우라늄3)
    "MSFT","GOOGL","AMZN","META","ORCL",                 # 하이퍼스케일러
    "CRWV","NBIS",                                        # 네오클라우드·GPU임대 (수급 프록시)
    "SPCX",                                               # SpaceX·xAI (상장 — 표시 전용, 바스켓 미포함)
    "ANT",                                                # v2.26.3: Anthropic(상장) — AI v3 ④ 자금조달 바스켓 가격(누락 시 n=3 거짓 충족) · 체인 바스켓·판정 미포함
    # 신용·사모대출
    "BIZD","ARCC","OBDC","HYG","BKLN","SRLN","JBBB",
    # 거시·시스템
    "%5EVIX","%5EVIX3M","%5EVVIX","%5ESKEW","%5EMOVE","DX-Y.NYB","%5EIRX","LQD","SPY","QQQ","%5ETNX",
    # 한국 지수
    "%5EKS11","%5EKQ11",
    # 자금흐름
    "GLD","BTC-USD","USO","JPY=X","KRW=X","%5EOVX",   # v2.24.0 관찰: 원화(USD/KRW)·유가 변동성(OVX)
    # 선물 (24시간 — 장외/주말 시장 방향)
    "ES=F","NQ=F","YM=F","GC=F","CL=F","HG=F","ZN=F","EWY","BZ=F",   # v2.24.0 관찰: 브렌트
]
FUT_SET = {"ES=F","NQ=F","YM=F","GC=F","CL=F","HG=F","ZN=F","BZ=F"}
DIVADJ_SET = {"BIZD","ARCC","OBDC","BKLN","SRLN","JBBB","HYG","LQD"}   # v2.26.3: 월·분기 배당 신용 종목 — 추세 필드(sma·chg5/20·high3m)는 배당조정 종가로 계산(리플레이 parse_yahoo와 동일 조건)
def _chart_json(sym):
    # 야후 chart: query1 404 시 query2로 재시도 (^VIX 등 간헐적 단일심볼 404 대응)
    last=None
    for host in ("query1","query2"):
        url=f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?range=6mo&interval=1d&includePrePost=true"
        try:
            j=json.loads(get(url))
            if j.get("chart",{}).get("result"): return j
            last=Exception("empty result")
        except Exception as e:
            last=e
            if "404" not in str(e): break   # 404가 아니면 호스트 바꿔도 무의미
    raise last or Exception("chart fetch failed")

def _yahoo_closes(res, meta, adj=False):
    """v2.26.1 T1: 야후 일봉의 마지막 봉 종가가 null로 오는 글리치(대개 ET 20:00~21:30 = 00~02Z) 보정.
    그대로 None을 지우면 closes[-1]=전일·closes[-2]=전전일이 되어 '이틀치 변화'를 하루 등락으로 읽음
    (2026-12-12 01:03Z: SPY 표시 −2.69% vs 실제 +0.25% → '시장 급락' 허위 점등·조기경보 주의→경계).
    마지막 원시 봉이 null이고 그 봉의 거래소 날짜 = regularMarketTime 날짜면 regularMarketPrice(그날 정규 종가/현재가)로 채운다."""
    raw=list(res["indicators"]["quote"][0].get("close") or [])
    if adj:   # v2.26.3: 배당조정 — adjclose 우선·None이면 close(리플레이 parse_yahoo 동일) · adjclose 없거나 길이 불일치면 원 종가 유지
        aj=((res["indicators"].get("adjclose") or [{}])[0] or {}).get("adjclose") or []
        if len(aj)==len(raw): raw=[a if a is not None else c for a,c in zip(aj,raw)]
    ts=res.get("timestamp") or []
    reg=meta.get("regularMarketPrice"); mt=meta.get("regularMarketTime")
    if raw and raw[-1] is None and reg is not None and mt and len(ts)==len(raw):
        off=meta.get("gmtoffset") or 0
        if time.gmtime(ts[-1]+off)[:3]==time.gmtime(mt+off)[:3]: raw[-1]=reg
    return [c for c in raw if c is not None]

def fetch_quote(sym):
    try:
        j=_chart_json(sym); res=j["chart"]["result"][0]
        meta=res["meta"]
        reg=meta.get("regularMarketPrice")
        pre=meta.get("preMarketPrice"); post=meta.get("postMarketPrice")
        # 현재가: 애프터>프리>정규 (장외 변동 반영). meta 값이 가장 최신 체결가.
        price = post if post is not None else (pre if pre is not None else reg)
        closes=_yahoo_closes(res,meta)   # v2.26.1: 마지막 봉 null 보정(이틀치 등락 오독 방지)
        tc=_yahoo_closes(res,meta,adj=True) if sym in DIVADJ_SET else closes   # v2.26.3: 추세(sma·chg5/20·high3m)는 배당조정 종가(배당락 톱니→이평선 하회 허위 방지) — 표시가·당일등락·regClose는 원값
        sma=lambda n: round(sum(tc[-n:])/min(n,len(tc)),2) if tc else None
        is_fut = sym in FUT_SET
        # 등락률 기준선:
        # - 선물(24h): 직전 정산가 대비. 단 야후 일봉이 '현재 진행봉'을 closes[-1]에 넣을 때가 있어(그땐 closes[-1]≈현재가)
        #   → closes[-1]이 현재가와 사실상 같으면 진행봉으로 보고 closes[-2](직전 정산가)를, 다르면 closes[-1]을 기준.
        # - 장외(애프터/프리): 오늘 정규 종가(closes[-1]) 대비 (장외 변동만)
        # - 정규장 주식/지수: 전 거래일 종가(closes[-2]) 대비
        # 주의: meta.chartPreviousClose는 '6개월 차트 시작 직전'이라 어제 종가 아님 → 사용 금지
        extended = (post is not None) or (pre is not None)
        if is_fut and len(closes)>=2:
            prev = closes[-2] if abs(price-closes[-1]) < abs(closes[-1])*0.0003 else closes[-1]
        elif extended and len(closes)>=1:
            prev = closes[-1]
        elif len(closes)>1:
            prev = closes[-2]
        else:
            prev = reg
        chg=round((price/prev-1)*100,2) if prev else 0
        chg5=round((price/tc[-6]-1)*100,2) if len(tc)>5 else None
        chg20=round((price/tc[-21]-1)*100,2) if len(tc)>20 else None   # v2.24.0: 20거래일 변화(관찰 지표·요약 변화분)
        # 세션: 선물은 거의 24시간이라 '24h'로, 주식·지수는 pre/post/reg
        if is_fut:
            sess = "24h"
        else:
            sess = "post" if post is not None else ("pre" if pre is not None else "reg")
        # 가격 신선도(체결시각) — 디버그/표시용
        mt = meta.get("regularMarketTime")
        return {"price":round(price,2),"chg":chg,"chg5":chg5,"chg20":chg20,
                "sma20":sma(20),"sma50":sma(50),"sma200":sma(200),
                "high3m":round(max(tc[-63:]),2) if tc else None,
                "reg":round(reg,2) if reg is not None else None,
                "pre":round(pre,2) if pre is not None else None,
                "post":round(post,2) if post is not None else None,
                "regClose":round(closes[-1],2) if closes else None,
                "sess":sess,"mt":mt,"ok":True}
    except Exception as e:
        # 폴백: quote API에서 현재가/전일종가만이라도 확보 (chart 404 우회)
        try:
            qj=json.loads(get(f"https://query1.finance.yahoo.com/v7/finance/quote?symbols={sym}"))
            r=(qj.get("quoteResponse",{}).get("result") or [None])[0]
            if r and r.get("regularMarketPrice") is not None:
                price=r.get("postMarketPrice") or r.get("preMarketPrice") or r["regularMarketPrice"]
                prevc=r.get("regularMarketPreviousClose")
                chg=round((price/prevc-1)*100,2) if prevc else r.get("regularMarketChangePercent")
                return {"price":round(price,2),"chg":chg,"chg5":None,"chg20":None,
                        "sma20":None,"sma50":None,"sma200":None,"high3m":None,
                        "sess":"reg","mt":r.get("regularMarketTime"),"ok":True,"degraded":True}
        except Exception: pass
        return {"ok":False,"err":str(e)[:120]}
def fetch_prices():
    out={}
    for s in PRICE_SYMBOLS: out[s.replace("%5E","^")]=fetch_quote(s); time.sleep(0.6)
    return out

# ---- 뉴스
NEWS_QUERIES={
 "credit":['"private credit" redemption gate','"private credit" NAV discount',
   'BDC default OR markdown OR "non-accrual"','CoreWeave debt OR refinancing',
   'data center "asset-backed" OR ABS AI',
   '"Blue Owl" OR Blackstone OR Apollo private credit stress'],
 "fundamental":['hyperscaler capex guidance','Microsoft OR Amazon OR Meta OR Oracle capex AI',
   'AI capex cut OR slowdown OR depreciation',
   'H100 OR H200 OR GPU rental price','HBM memory shortage OR oversupply',
   'Nvidia GPU lead time OR allocation','TSMC CoWoS capacity OR utilization',
   '"OpenAI" (revenue OR funding OR IPO OR lawsuit OR valuation OR compute OR shortfall)',
   '"Anthropic" (Claude OR revenue OR funding OR valuation OR IPO)',
   'SpaceX (Starship OR funding OR valuation OR IPO OR launch)',
   'xAI (Grok OR Musk OR funding OR valuation)'],
 "macro":['Fed rate decision OR FOMC','recession risk yield curve',
   'VIX market volatility selloff','credit spreads widening',
   'geopolitical risk markets','Middle East war oil OR conflict markets',
   'military strike OR invasion markets','sanctions tariff escalation markets'],
 "flow":['dollar index DXY move','oil price WTI OR crude',
   'copper price OR commodities','Japan yen carry trade','gold price safe haven'],
}
TRIGGER=re.compile(r"\b(gate|redemption|defaults?|downgrade[ds]?|markdowns?|non-accrual|cuts?|miss(es|ed)?|slowdowns?|write-?downs?|distress|halt|shortfalls?|lawsuits?|probes?|layoffs?|burn(ed|s)?|plunge[ds]?|warn(s|ed|ing)?|sued?)\b",re.I)
# 지정학·돌발 거시 중대 트리거 (강한 조합 — 오탐 최소화)
GEO_TRIGGER=re.compile(r"\b(invasion|invades?|airstrike|missile strike|nuclear|martial law|coup|oil embargo|strait of hormuz|declares? war|state of emergency|attack on)\b",re.I)
def clean(t): return html.unescape(re.sub("<[^>]+>"," ",t)).strip()
def nomd(s):
    s=re.sub(r'[#*`>_]+',' ',s)      # 마크다운 기호 제거
    return re.sub(r'\s+',' ',s).strip()
def _get_news(url, tries=3):
    """구글 뉴스 RSS: 브라우저 UA + 503/429 등 일시 오류 재시도(백오프)"""
    for i in range(tries):
        try:
            return get(url, headers=BROWSER_UA, timeout=20)
        except Exception as e:
            code=getattr(e,"code",None)
            if (code in (503,429,500,502,504) or code is None) and i<tries-1:
                time.sleep(1.2*(i+1)); continue   # 1.2s, 2.4s 백오프 후 재시도
            raise
def fetch_news_query(q):
    url="https://news.google.com/rss/search?q="+urllib.parse.quote(q+" when:14d")+"&hl=en-US&gl=US&ceid=US:en"
    items=[]
    try:
        xml=_get_news(url)
        for m in re.finditer(r"<item>(.*?)</item>",xml,re.S):
            b=m.group(1)
            title=clean((re.search(r"<title>(.*?)</title>",b,re.S) or [None,""])[1])
            link=clean((re.search(r"<link>(.*?)</link>",b,re.S) or [None,""])[1])
            pub=clean((re.search(r"<pubDate>(.*?)</pubDate>",b,re.S) or [None,""])[1])
            src=clean((re.search(r"<source[^>]*>(.*?)</source>",b,re.S) or [None,""])[1])
            if title: items.append({"title":title,"link":link,"pub":pub,"src":src,"trig":bool(TRIGGER.search(title)),"geo":bool(GEO_TRIGGER.search(title))})
    except Exception as e:
        return [{"title":f"[수집 실패] {str(e)[:80]}","link":"","pub":"","src":"","trig":False}]
    return items
def dedupe(items):
    seen,out=set(),[]
    for it in items:
        k=re.sub(r"[^a-z0-9]","",it["title"].lower())[:60]
        if k in seen: continue
        seen.add(k); out.append(it)
    return out
def parse_date(s):
    for f in ("%a, %d %b %Y %H:%M:%S %Z","%a, %d %b %Y %H:%M:%S %z"):
        try: return datetime.strptime(s,f).timestamp()
        except Exception: pass
    return 0
def fetch_news():
    out={}
    for cat,qs in NEWS_QUERIES.items():
        items=[]
        for q in qs: items+=fetch_news_query(q); time.sleep(0.5)
        items=dedupe(items); items.sort(key=lambda x:parse_date(x["pub"]),reverse=True)
        out[cat]=items[:6]
    return out

# ---- EDGAR 8-K + AI 본문 한 줄 요약
EDGAR_CIKS={"OBDC (Blue Owl Capital)":"0001655888","ARCC (Ares Capital)":"0001287750",
 "BXSL (Blackstone Secured Lending)":"0001736035","FSK (FS KKR)":"0001422183",
 "GBDC (Golub Capital)":"0001476765"}
ITEM_MAP={"1.01":"중요계약 체결","1.03":"파산/법정관리","2.02":"실적 발표","2.03":"채무/의무 발생",
 "3.01":"상장규정 위반","3.02":"증권 매각","5.02":"임원 변경","7.01":"Reg FD 공시",
 "8.01":"기타 중요사건","9.01":"재무제표/첨부"}
def edgar_recent_8k(cik):
    j=json.loads(get(f"https://data.sec.gov/submissions/CIK{cik}.json",headers=SEC_UA))
    r=j["filings"]["recent"]
    for i,form in enumerate(r["form"]):
        if form.startswith("8-K"):
            accn=r["accessionNumber"][i].replace("-","")
            doc=r["primaryDocument"][i]
            link=f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accn}/{doc}"
            return {"form":form,"date":r["filingDate"][i],"link":link}
    return None
def summarize_filing(link):
    # 본문 텍스트 추출
    try:
        txt=clean(get(link,headers=SEC_UA))
    except Exception:
        txt=""
    items=sorted(set(re.findall(r"Item\s+(\d+\.\d+)",txt)))
    item_label=", ".join(f"Item {x}"+(f"({ITEM_MAP[x]})" if x in ITEM_MAP else "") for x in items[:3])
    if APIKEY and len(txt)>250:
        s=claude("다음은 미국 BDC의 8-K 공시 본문이다. 무슨 사건인지 한국어 평문 한 문장(45자 내외)으로 핵심만. "
                 "마크다운 기호(#, *, 머리말) 쓰지 말고 문장만 출력. 실적·배당·인수·자금조달·소송·임원변경 등 위주.\n\n"+txt[:3500], max_tokens=120)
        if s:
            s=nomd(s)
            if not re.search(r"(미제공|불가능|내용이 (없|포함)|제목과 기본|확인할 수 없)", s):
                return s
    return item_label or "내용 분류 불가"
def fetch_edgar(prev=None):
    out=[]
    today=datetime.now(timezone.utc).date()
    cache={}
    for e in ((prev or {}).get("edgar") or []):
        lk=e.get("link"); sm=e.get("summary")
        if lk and sm and e.get("form")!="ERR": cache[lk]=sm
    for name,cik in EDGAR_CIKS.items():
        try:
            rec=edgar_recent_8k(cik)
            if rec:
                if rec["link"] in cache:
                    rec["summary"]=cache[rec["link"]]; rec["_cached"]=True   # 동일 공시 → 캐시(비용0)
                else:
                    rec["summary"]=summarize_filing(rec["link"])
                try:
                    d=datetime.strptime(rec["date"],"%Y-%m-%d").date()
                    rec["new"]=(today-d).days<=3
                except Exception: rec["new"]=False
                out.append({"name":name,**rec})
        except Exception as e:
            out.append({"name":name,"form":"ERR","date":str(e)[:50],"link":"","summary":"","new":False})
        time.sleep(0.6)
    out.sort(key=lambda x:x.get("date",""),reverse=True)
    return out

# ---- 한 문장 요약 (AI 섹터 + 거시 통합)
# ── 관찰 지표 (v2.24.0 · HANDOFF §11C/§4) — 외생충격·배관·실물 5종. 판정(calc_early·종합) 무영향 ──
#   트리거는 '사전등록 후보'로 문서화만(판정 통합은 KLR 원장 n≥5 확정 후 제안). [제안]=이번 세션에서 수치화한 부분.
# ── v2.26.0 AI v3 관찰 전용(판정 무영향 · HANDOFF §17.3) — 자금조달·수익화·버블·네오클라우드 바스켓·RunPod H100. 분기/일간 원천은 하루 1회만 네트워크.
# v2.26.6: 칸별 위험도 기준[제안] — 버블이 꺼지는 순서로 5단계: ①밸류 과열 → ②과잉 투자 → ③수익화 지연 (연료: 느리게 쌓이는 구조적 과열)
#   → ④자금조달 경색 → ⑤수요 둔화 (발화: 실현 신호). 종합(관찰 판정) = 연료 × 발화 — 연료만으로는 '주의'를 켜지 않음(§17.2 레짐 상시 점등 교훈).
#   v2.26.9(12/18 사용자 결정): 종합 위험도의 AI 칸(vAi) = 이 판정(verdict.lv) · 대기(n) 시 기존 규칙(H100 앵커·주가 바스켓) 대체 — T3 동결의 승인 예외.
AI3_CRIT={
  "bubble":{"a":"ECY ≤ +1%p ∨ NVDA 시총/GDP ≥ 7%","r":"ECY ≤ 0 ∧ NVDA 시총/GDP ≥ 10%"},
  "fund":{"a":"capex/OCF ≥ 0.8 ∨ 순부채 1년 증가 ≥ $50bn","r":"capex/OCF ≥ 1.0 ∨ FCF 합계 < 0"},
  "money":{"a":"capex 증가율 − 매출 증가율 ≥ +40%p ∨ NVDA 매출 yoy < +20%","r":"공급망 3사 중 2곳+ 매출 역성장 ∨ 하이퍼 매출 yoy 중앙값 ≤ +5%"},
  "neo":{"a":"고점 대비 중앙값 ≤ −30% ∨ 1종목+ 첫 종가 하회","r":"(중앙값 ≤ −50% ∧ 과반 ≤ −50%) ∨ 과반 첫 종가 하회"},
  "gpu":{"a":"H100 SXM 시큐어 정가 90일 ≤ −10%","r":"H100 SXM 시큐어 정가 90일 ≤ −20%"},
}
AI3_TRIG={k:"주의 "+v["a"]+" · 위험 "+v["r"]+" [제안]" for k,v in AI3_CRIT.items()}   # 구 필드명 호환
AI3_STAGE=(("bubble","①","밸류 과열","fuel"),("fund","②","과잉 투자","fuel"),("money","③","수익화 지연","fuel"),
           ("neo","④","자금조달 경색","fire"),("gpu","⑤","수요 둔화","fire"))
def ai3_levels(o):
    """v2.26.6 칸별 lv(g/a/r/n)·why + 종합 verdict — 표시·이력 전용(판정·알림 무영향). 결측 칸은 n(판정 제외)."""
    def L(k,lv,why): o[k]["lv"]=lv; o[k]["why"]=why; o[k]["hit"]=(lv=="r")
    def _ok(xs):   # 안정 근거 — 결측 값은 빼고 '이름 값' 나열
        t=" · ".join(f"{n}{'' if n.endswith('$') else ' '}{format(v,fm)}{u}" for n,v,fm,u in xs if v is not None)
        return (t+" — 주의선 미달") if t else "주의선 미달"
    b=o["bubble"]; e,nv=b.get("ecy"),b.get("nvda_gdp_pct")
    if e is None and nv is None: L("bubble","n","ECY·NVDA 시총/GDP 결측")
    elif e is not None and nv is not None and e<=0 and nv>=10: L("bubble","r",f"ECY {e:+.2f}%p ≤ 0 이면서 NVDA 시총/GDP {nv:.1f}% ≥ 10%")
    else:
        rs=([f"ECY {e:+.2f}%p ≤ +1"] if e is not None and e<=1 else [])+([f"NVDA 시총/GDP {nv:.1f}% ≥ 7%"] if nv is not None and nv>=7 else [])
        L("bubble","a" if rs else "g"," · ".join(rs) if rs else _ok([("ECY",e,"+.2f","%p"),("NVDA 시총/GDP",nv,".1f","%")]))
    f=o["fund"]; c,fcf,nd=f.get("capex_ocf"),f.get("fcf_bn"),f.get("netdebt_chg_bn")
    if (f.get("n") or 0)<3 or c is None: L("fund","n",f"하이퍼스케일러 {f.get('n') or 0}/5사만 집계 — 3사 미만이면 판정 제외")
    elif c>=1.0 or (fcf is not None and fcf<0):
        L("fund","r"," · ".join(([f"capex/OCF {c:.2f} ≥ 1.0"] if c>=1.0 else [])+([f"FCF 합계 ${fcf:.0f}bn < 0"] if fcf is not None and fcf<0 else [])))
    else:
        rs=([f"capex/OCF {c:.2f} ≥ 0.8"] if c>=0.8 else [])+([f"순부채 1년 +${nd:.0f}bn ≥ 50"] if nd is not None and nd>=50 else [])
        L("fund","a" if rs else "g"," · ".join(rs) if rs else _ok([("capex/OCF",c,".2f",""),("FCF 합계 $",fcf,".0f","bn")]))
    m=o["money"]; gap,hr=m.get("gap_pp"),m.get("hyper_rev_yoy")
    rv={s:(m.get(s) or {}).get("rev_yoy") for s in AI3_MONEY}; nv=rv.get("NVDA"); neg=[s for s,v in rv.items() if v is not None and v<=0]
    if gap is None and hr is None and all(v is None for v in rv.values()): L("money","n","매출·capex 증가율 결측")
    elif len(neg)>=2 or (hr is not None and hr<=5):
        L("money","r"," · ".join(([f"매출 역성장 {'·'.join(neg)}"] if len(neg)>=2 else [])+([f"하이퍼 매출 yoy {hr:+.1f}% ≤ +5%"] if hr is not None and hr<=5 else [])))
    else:
        rs=([f"capex−매출 괴리 {gap:+.1f}%p ≥ +40"] if gap is not None and gap>=40 else [])+([f"NVDA 매출 yoy {nv:+.1f}% < +20%"] if nv is not None and nv<20 else [])
        L("money","a" if rs else "g"," · ".join(rs) if rs else _ok([("괴리",gap,"+.1f","%p"),("NVDA 매출 yoy",nv,"+.1f","%")]))
    n_=o["neo"]; rows=n_.get("rows") or {}
    vh=[r["vs_hi"] for r in rows.values() if r.get("vs_hi") is not None]; vi=[(s,r["vs_ipo"]) for s,r in rows.items() if r.get("vs_ipo") is not None]
    below=[s for s,v in vi if v<0]; md=n_.get("med_vs_hi"); n50=n_.get("n50") or 0
    if not vh and not vi: L("neo","n","자금조달 바스켓 시세 결측")
    elif (md is not None and md<=-50 and n50>len(vh)/2) or (vi and len(below)>len(vi)/2):
        L("neo","r"," · ".join(([f"고점 대비 중앙값 {md:+.1f}% · {n50}/{len(vh)}종목 −50% 이하"] if md is not None and md<=-50 and n50>len(vh)/2 else [])+([f"첫 종가 하회 {len(below)}/{len(vi)}({'·'.join(below)})"] if vi and len(below)>len(vi)/2 else [])))
    else:
        rs=([f"고점 대비 중앙값 {md:+.1f}% ≤ −30%"] if md is not None and md<=-30 else [])+([f"첫 종가 하회 {'·'.join(below)}"] if below else [])
        L("neo","a" if rs else "g"," · ".join(rs) if rs else _ok([("고점 대비 중앙값",md,"+.1f","%")]))
    g=o["gpu"]; ch=g.get("chg90")
    if ch is None: L("gpu","n",f"90일 이력 부족({g.get('n') or 0}점 · 90일 전 관측부터 판정)")
    else:
        bs=f" ({str(g.get('chg90_base_d'))[5:]} ${g.get('chg90_base')} → ${g.get('sxm_sec')})" if g.get("chg90_base") is not None and g.get("sxm_sec") is not None else ""
        L("gpu","r" if ch<=-20 else "a" if ch<=-10 else "g",f"H100 시큐어 90일 {ch:+.1f}%{bs}"+(" ≤ −20%" if ch<=-20 else " ≤ −10%" if ch<=-10 else " — 주의선 미달"))
    lv={k:o[k]["lv"] for k,*_ in AI3_STAGE}; nm={k:a+" "+b_ for k,a,b_,_ in AI3_STAGE}
    fuel=[k for k,*_,t in AI3_STAGE if t=="fuel"]; fire=[k for k,*_,t in AI3_STAGE if t=="fire"]
    fa=[k for k in fuel if lv[k] in ("a","r")]; fr=[k for k in fuel if lv[k]=="r"]; ta=[k for k in fire if lv[k] in ("a","r")]; tr=[k for k in fire if lv[k]=="r"]
    nr=sum(1 for v in lv.values() if v=="r"); n_ok=sum(1 for v in lv.values() if v!="n")
    if n_ok<3: V="n"
    elif (tr and len(fa)>=2) or nr>=3: V="r"
    elif ta or len(fr)>=2: V="a"
    else: V="g"
    J=lambda ks:"·".join(nm[k] for k in ks)
    fuel_t=(f"연료 {len(fa)}칸 누적({J(fa)})" if fa else "연료 쌓임 없음")
    if V=="n": why=f"판정 가능 칸 {n_ok}/5 — 3칸 미만이라 대기"
    elif V=="r": why=(f"발화 위험({J(tr)}) + {fuel_t}" if tr and len(fa)>=2 else f"위험 {nr}칸")
    elif V=="a": why=(f"발화 신호({J(ta)}) · {fuel_t}" if ta else f"연료 위험 2칸+({J(fr)}) — 발화 신호는 없음")
    else: why=(f"발화 신호 없음 · {fuel_t} — 과열은 쌓였지만 실현 신호 없음" if fa else "발화 신호 없음 · 연료 쌓임 없음")
    lit=[i+1 for i,(k,*_) in enumerate(AI3_STAGE) if lv[k] in ("a","r")]
    o["verdict"]={"lv":V,"why":why,"stage":max(lit) if lit else 0,"fuel_lit":fa,"fire_lit":ta,"n_ok":n_ok,"levels":lv,
                  "rule":"위험 = 발화(④⑤) 위험 ∧ 연료(①~③) 주의+ 2칸 이상, 또는 위험 3칸+ · 주의 = 발화 주의+ 1칸, 또는 연료 위험 2칸 · 연료만 쌓이면 안정(누적 표시) · 판정 가능 칸 3 미만 = 대기"}
    o["hits"]=[k for k in lv if lv[k]=="r"]
    return o
AI3_IPO_REF={"CRWV":(40.0,"2025-03-28"),"NBIS":(20.0,"2024-10-21"),"SPCX":(160.95,"2026-06-12"),"ANT":(97.17,"2026-11-19")}  # 첫 종가(야후 일봉) — 상장가 대비 기준
AI3_HYPER=["MSFT","GOOGL","AMZN","META","ORCL"]
AI3_MONEY=["NVDA","AVGO","TSM"]
AI3_NEO=["CRWV","NBIS","SPCX","ANT"]
def _qv(d,mod,key):
    x=((d or {}).get(mod) or {}).get(key)
    return x.get("raw") if isinstance(x,dict) else (x if isinstance(x,(int,float)) else None)
def _yahoo_qs(sym,modules):
    """야후 quoteSummary(v10) — crumb 필요(_yahoo_crumb 재사용). 실패 None."""
    crumb,op=_yahoo_crumb()
    if not crumb: return None
    u=("https://query2.finance.yahoo.com/v10/finance/quoteSummary/"+urllib.parse.quote(sym)+"?modules="+modules+"&crumb="+urllib.parse.quote(crumb))
    try:
        j=json.loads(op.open(u,timeout=25).read())
        return ((j.get("quoteSummary") or {}).get("result") or [None])[0]
    except Exception as e:
        print("[ai3] quoteSummary 실패",sym,repr(e)[:60]); return None
def _yahoo_fts(sym,types,days=800):
    """야후 fundamentals-timeseries(분기 재무, 무키) → {type:[(asOfDate,raw),…] 오름차순}. 최근 5분기만 응답. 실패 None."""
    p2=int(time.time()); p1=p2-days*86400
    u=("https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/"+urllib.parse.quote(sym)
       +"?type="+",".join(types)+"&period1="+str(p1)+"&period2="+str(p2))
    try:
        j=json.loads(get(u,headers=BROWSER_UA,timeout=25))
        out={}
        for r in (j.get("timeseries") or {}).get("result") or []:
            for k in r:
                if k in types:
                    out[k]=[(v.get("asOfDate"),(v.get("reportedValue") or {}).get("raw")) for v in r[k] if isinstance(v,dict) and (v.get("reportedValue") or {}).get("raw") is not None]
        return out or None
    except Exception as e:
        print("[ai3] fundamentals-timeseries 실패",sym,repr(e)[:60]); return None
def fetch_runpod_h100(prev_hist):
    """RunPod 공개 GraphQL gpuTypes(무키) — H100 SXM/PCIe/NVL·H200·B200 커뮤니티/시큐어 시간당 리스트가. 일 1점 누적(최근 200일). 앵커(fetch_gpu_price) 미연결."""
    q=json.dumps({"query":"{ gpuTypes { id displayName communityPrice securePrice } }"}).encode()
    try:
        req=urllib.request.Request("https://api.runpod.io/graphql",data=q,headers={"content-type":"application/json","User-Agent":BROWSER_UA["User-Agent"]})
        with urllib.request.urlopen(req,timeout=20) as r: j=json.loads(r.read())
    except Exception as e:
        print("[ai3] runpod 실패",repr(e)[:60]); return None
    px={}
    for g in (j.get("data") or {}).get("gpuTypes") or []:
        dn=g.get("displayName") or ""
        if dn in ("H100 SXM","H100 PCIe","H100 NVL","H200 SXM","B200"): px[dn]={"comm":g.get("communityPrice"),"sec":g.get("securePrice")}
    if not px.get("H100 SXM"): return None
    today=datetime.now(timezone.utc).strftime("%Y-%m-%d")
    hist=[h for h in (prev_hist or []) if isinstance(h,dict) and h.get("d")!=today]
    sx=px["H100 SXM"]; hist.append({"d":today,"c":sx.get("comm"),"s":sx.get("sec")}); hist=hist[-200:]
    chg90=None
    pts=[h for h in hist if h.get("c")]
    if len(pts)>=2:
        cut=(datetime.now(timezone.utc)-timedelta(days=90)).strftime("%Y-%m-%d")
        base=next((h for h in pts if h["d"]>=cut),pts[0])
        # v2.26.3: 최초 점이 90일 이전일 때만 산출 — 이력 90일 미만이면 '첫 관측 대비 n일 변화'가 90d로 둔갑(계단 인하 1회로 충족)
        if base is not pts[-1] and base["c"] and pts[0]["d"]<=cut: chg90=round((pts[-1]["c"]/base["c"]-1)*100,1)
    return {"px":px,"hist":hist,"chg90":chg90,"n":len(pts),"src":"runpod gpuTypes 리스트가(커뮤니티/시큐어) · 시장 중앙값 아님"}
# v2.26.7: H100 SXM 시큐어 클라우드 정가 과거값 — archive.org 스냅샷(runpod.io/pricing, H100 SXM 카드 '$x/hr' = FAQ 'on Secure Cloud' 값과 동일,
#   12/12 스냅샷 4.39 = API securePrice 4.39 대조 확인) · 2026년 MMDD:가격 · 62점 2026-06-11~12-12 · 이력에 없는 날짜만 보충(src "wb")
AI3_H100_SEED="0611:3.29,0615:3.29,0625:3.29,0626:3.29,0702:3.29,0711:2.99,0729:2.99,0803:2.99,0804:2.99,0810:2.99,0814:3.29,0822:3.29,0823:3.29,0825:3.29,0828:3.29,0831:3.29,0902:3.29,0911:3.49,0915:3.49,0921:3.49,0925:3.49,0927:3.49,0928:3.49,1003:3.49,1004:3.49,1005:3.49,1008:3.49,1009:3.99,1012:3.99,1013:3.99,1014:3.99,1015:3.99,1016:3.99,1018:3.99,1019:3.99,1022:3.99,1026:3.99,1028:3.99,1029:3.99,1031:3.99,1102:3.99,1105:3.99,1108:3.99,1109:3.99,1111:3.99,1112:3.99,1115:4.39,1116:4.39,1117:4.39,1118:4.39,1120:4.39,1122:4.39,1123:4.39,1125:4.39,1126:4.39,1127:4.39,1129:4.39,1130:4.39,1202:4.39,1207:4.39,1210:4.39,1212:4.39"
def _h100_merge_seed(hist):
    have={h.get("d") for h in hist if isinstance(h,dict)}
    add=[{"d":"2026-"+x[:2]+"-"+x[2:4],"c":None,"s":float(x[5:]),"src":"wb"} for x in AI3_H100_SEED.split(",")]
    return sorted([h for h in hist if isinstance(h,dict)]+[a for a in add if a["d"] not in have],key=lambda h:h["d"])[-400:]
def _h100_chg90(hist, key, now=None):
    """90일 변화(%) — 최초 점이 90일 이전일 때만 · 기준 = 90일 전 이후 첫 관측점. (chg, 기준일, 기준값) 또는 (None,None,None)."""
    pts=[h for h in hist if h.get(key)]
    cut=((now or datetime.now(timezone.utc))-timedelta(days=90)).strftime("%Y-%m-%d")
    if len(pts)<2 or pts[0]["d"]>cut: return None,None,None
    base=next((h for h in pts if h["d"]>=cut),None)
    if base is None or base is pts[-1]: return None,None,None
    return round((pts[-1][key]/base[key]-1)*100,1),base["d"],base[key]
def fetch_ai3(prev,prices,fred,charts,fragility):
    """AI v3 관찰 전용 5칸 — ①fund 자금(하이퍼5 capex/OCF/FCF/순부채·ORCL) ②money 수익화(NVDA·AVGO·TSM 매출yoy·GM·fwdPE·PEG, capex−매출 괴리)
    ③bubble(ECY·CAPE조정·NVDA시총/GDP·RSP/SPY·마진/GDP) ④neo 자금조달 바스켓(고점·첫종가 대비) ⑤gpu RunPod H100.
    daily(분기·일간 원천)는 UTC 하루 1회만 네트워크, 나머지 사이클은 prev 재사용(stale 표기 없음=동일 일자). 어떤 값도 종합/조기경보에 들어가지 않는다."""
    P=prices or {}; pa=(prev or {}).get("ai3") if isinstance((prev or {}).get("ai3"),dict) else {}
    today=datetime.now(timezone.utc).strftime("%Y-%m-%d")
    D=pa.get("daily") if (pa.get("daily_asof")==today and isinstance(pa.get("daily"),dict)) else None
    if D is None:
        pd_=pa.get("daily") if isinstance(pa.get("daily"),dict) else {}
        D={"hyper":{},"money":{},"neo_ref":{},"gdp_bn":None,"runpod":None,"errors":[]}
        for s in AI3_HYPER:
            t=_yahoo_fts(s,["quarterlyCapitalExpenditure","quarterlyOperatingCashFlow","quarterlyFreeCashFlow","quarterlyNetDebt"]); time.sleep(0.4)
            q=_yahoo_qs(s,"financialData"); time.sleep(0.4)
            if not t: D["errors"].append(s); continue
            def _v(k): return [x[1] for x in t.get(k,[])]
            def _cq(k,n):   # v2.26.3: 마지막 n분기 asOfDate 인접 80~100일(연속)일 때만 TTM·yoy — 분기 결측 시 위치 기반 오계산(AMZN '26-06 누락 → 비연속 4분기 합·5분기 비교) 대신 None
                try: dt=[datetime.strptime(str(x[0])[:10],"%Y-%m-%d") for x in t.get(k,[])[-n:]]
                except Exception: return False
                return len(dt)==n and all(80<=(b-a).days<=100 for a,b in zip(dt,dt[1:]))
            def _ttm(k):
                v=_v(k); return sum(v[-4:]) if (len(v)>=4 and _cq(k,4)) else None
            def _yoy(k):
                v=_v(k); return round((v[-1]/v[-5]-1)*100,1) if (len(v)>=5 and v[-5] and _cq(k,5)) else None
            cap,ocf,fcf,nd=_ttm("quarterlyCapitalExpenditure"),_ttm("quarterlyOperatingCashFlow"),_ttm("quarterlyFreeCashFlow"),_v("quarterlyNetDebt")
            rg=_qv(q,"financialData","revenueGrowth")
            D["hyper"][s]={"capex_bn":round(abs(cap)/1e9,1) if cap is not None else None,"ocf_bn":round(ocf/1e9,1) if ocf is not None else None,
                           "fcf_bn":round(fcf/1e9,1) if fcf is not None else None,"capex_yoy":_yoy("quarterlyCapitalExpenditure"),
                           "netdebt_bn":round(nd[-1]/1e9,1) if nd else None,"netdebt_chg_bn":round((nd[-1]-nd[-5])/1e9,1) if (len(nd)>=5 and _cq("quarterlyNetDebt",5)) else None,
                           "asof":(t.get("quarterlyCapitalExpenditure") or [(None,None)])[-1][0],"rev_yoy":round(rg*100,1) if rg is not None else None}
        for s in AI3_MONEY:
            q=_yahoo_qs(s,"financialData,defaultKeyStatistics,price,summaryDetail"); time.sleep(0.4)
            if not q: D["errors"].append(s); continue
            rg=_qv(q,"financialData","revenueGrowth"); gm=_qv(q,"financialData","grossMargins")
            fpe=_qv(q,"summaryDetail","forwardPE") or _qv(q,"defaultKeyStatistics","forwardPE"); mc=_qv(q,"price","marketCap")
            D["money"][s]={"rev_yoy":round(rg*100,1) if rg is not None else None,"gm":round(gm*100,1) if gm is not None else None,
                           "fwd_pe":round(fpe,1) if fpe is not None else None,"peg":_qv(q,"defaultKeyStatistics","pegRatio"),"mcap_bn":round(mc/1e9) if mc else None}
        for s in AI3_NEO:
            q=_yahoo_qs(s,"summaryDetail,price"); time.sleep(0.4)
            if not q: D["errors"].append(s); continue
            mc=_qv(q,"price","marketCap")
            D["neo_ref"][s]={"hi52":_qv(q,"summaryDetail","fiftyTwoWeekHigh"),"mcap_bn":round(mc/1e9,1) if mc else None}
        try:
            g=fred_series_dated("GDP",limit=4) if FRED_KEY else None
            D["gdp_bn"]=g[-1][1] if g else None; D["gdp_asof"]=g[-1][0] if g else None
        except Exception: D["gdp_bn"]=None
        D["runpod"]=fetch_runpod_h100(((pd_.get("runpod") or {}).get("hist")) if isinstance(pd_.get("runpod"),dict) else None) or (pd_.get("runpod") if isinstance(pd_.get("runpod"),dict) else None)
        # 부분 실패 시 이전 일자 값으로 메움(결측 최소화) — 단 전부 실패면 prev 통째로 유지
        for k in ("hyper","money","neo_ref"):
            if not D[k] and isinstance(pd_.get(k),dict): D[k]=pd_[k]; D["errors"].append(k+":prev")
            elif isinstance(pd_.get(k),dict):   # v2.26.3: 종목 단위 수집 실패 → 전일 값 보충(stale) — 합계 기준이 하루 5사→4사로 바뀌어 hit가 뒤집히던 결함
                for s in [s for s in D["errors"] if s in pd_[k] and s not in D[k] and isinstance(pd_[k][s],dict)]: D[k][s]=dict(pd_[k][s],stale=True); D["errors"].append(s+":prev")
        if D["gdp_bn"] is None and pd_.get("gdp_bn"): D["gdp_bn"]=pd_["gdp_bn"]; D["gdp_asof"]=pd_.get("gdp_asof")
    o={"note":"AI 관찰(v2.26.6 5단계 · 연료×발화) · 관찰 판정 — 종합 위험도의 AI 점수·조기경보 무영향 · 기준[제안]","trig":AI3_TRIG,"crit":AI3_CRIT,"daily":D,"daily_asof":today}
    def nz(*v): return all(x is not None for x in v)
    def med(vals):
        v=sorted(x for x in vals if x is not None)
        return None if not v else (v[len(v)//2] if len(v)%2 else round((v[len(v)//2-1]+v[len(v)//2])/2,2))
    H=D.get("hyper") or {}
    def _sum(k):
        v=[x.get(k) for x in H.values() if x.get(k) is not None]; return round(sum(v),1) if v else None
    cap,ocf,fcf=_sum("capex_bn"),_sum("ocf_bn"),_sum("fcf_bn")
    w=[(x["capex_bn"],x["capex_yoy"]) for x in H.values() if nz(x.get("capex_bn"),x.get("capex_yoy"))]
    capex_yoy=round(sum(a*b for a,b in w)/sum(a for a,_ in w),1) if w and sum(a for a,_ in w) else None
    f={"n":sum(1 for x in H.values() if x.get("capex_bn") is not None),"capex_bn":cap,"ocf_bn":ocf,"capex_ocf":round(cap/ocf,2) if (cap and ocf) else None,"fcf_bn":fcf,"capex_yoy":capex_yoy,
       "netdebt_bn":_sum("netdebt_bn"),"netdebt_chg_bn":_sum("netdebt_chg_bn"),"orcl_netdebt_bn":(H.get("ORCL") or {}).get("netdebt_bn"),
       "asof":max([x.get("asof") or "" for x in H.values()] or [""]) or None}
    f["hit"]=bool((f["capex_ocf"] is not None and f["capex_ocf"]>=0.8) or (fcf is not None and fcf<0))
    f["missing"]=[s for s in AI3_HYPER if s not in H]+[s+":gap" for s in AI3_HYPER if s in H and H[s].get("capex_bn") is None]   # v2.26.3: 분기 비연속(TTM 무효) 표기 · n=합산 참여 사 수
    o["fund"]=f
    M=D.get("money") or {}
    rev_med=med([x.get("rev_yoy") for x in H.values()])
    m={"hyper_rev_yoy":rev_med,"hyper_capex_yoy":capex_yoy,"gap_pp":round(capex_yoy-rev_med,1) if nz(capex_yoy,rev_med) else None}
    for s in AI3_MONEY: m[s]=M.get(s)
    nv=(M.get("NVDA") or {}).get("rev_yoy")
    m["hit"]=bool((m["gap_pp"] is not None and m["gap_pp"]>=40) or (nv is not None and nv<=0))
    m["missing"]=[s for s in AI3_MONEY if s not in M]+(["hyper_rev_yoy"] if rev_med is None else [])
    o["money"]=m
    Fd=fred if isinstance(fred,dict) else {}
    rs=[x for x in ((charts or {}).get("rsp_spy") or []) if x is not None]
    nvmc=(M.get("NVDA") or {}).get("mcap_bn"); gdp=D.get("gdp_bn")
    b={"ecy":Fd.get("ecy"),"cape":Fd.get("cape"),"cape_raw":Fd.get("cape_raw"),"cape_adj_pct":Fd.get("cape_adj_pct"),"cape_manual":Fd.get("cape_manual"),
       "nvda_mcap_bn":nvmc,"gdp_bn":gdp,"nvda_gdp_pct":round(nvmc/gdp*100,1) if nz(nvmc,gdp) and gdp else None,
       "rsp_spy":rs[-1] if rs else None,"rsp_spy_chg_pct":round((rs[-1]/rs[0]-1)*100,1) if len(rs)>=2 and rs[0] else None,
       "margin_gdp_pct":(fragility or {}).get("margin_gdp_pct")}
    b["hit"]=bool(nz(b["ecy"],b["nvda_gdp_pct"]) and b["ecy"]<=0 and b["nvda_gdp_pct"]>=10)
    b["missing"]=[k for k in ("ecy","cape","nvda_gdp_pct","rsp_spy","margin_gdp_pct") if b[k] is None]
    o["bubble"]=b
    R=D.get("neo_ref") or {}; rows={}
    for s in AI3_NEO:
        q=P.get(s) or {}; pr=q.get("price") if q.get("ok") else None
        hi=(R.get(s) or {}).get("hi52"); ipo=AI3_IPO_REF[s][0]
        rows[s]={"price":pr,"hi52":hi,"vs_hi":round((pr/hi-1)*100,1) if nz(pr,hi) and hi else None,"vs_ipo":round((pr/ipo-1)*100,1) if pr else None,
                 "ipo":ipo,"ipo_d":AI3_IPO_REF[s][1],"mcap_bn":(R.get(s) or {}).get("mcap_bn")}
    vh=[r["vs_hi"] for r in rows.values() if r["vs_hi"] is not None]
    n50=sum(1 for v in vh if v<=-50)
    e={"rows":rows,"med_vs_hi":med(vh),"n":len(vh),"n50":n50}
    e["hit"]=bool(vh and e["med_vs_hi"]<=-50 and n50>len(vh)/2)
    e["missing"]=[s for s in AI3_NEO if rows[s]["vs_hi"] is None]
    o["neo"]=e
    rp=D.get("runpod") or {}
    if isinstance(rp,dict) and isinstance(rp.get("hist"),list): rp["hist"]=_h100_merge_seed(rp["hist"])   # v2.26.7: 매 사이클 보충(일 캐시와 무관하게 즉시 판정)
    _cs,_bd,_bv=_h100_chg90(rp.get("hist") or [],"s"); _cc,_,_=_h100_chg90(rp.get("hist") or [],"c")
    px=rp.get("px") or {}
    g={"sxm_comm":(px.get("H100 SXM") or {}).get("comm"),"sxm_sec":(px.get("H100 SXM") or {}).get("sec"),"pcie_comm":(px.get("H100 PCIe") or {}).get("comm"),
       "h200_comm":(px.get("H200 SXM") or {}).get("comm"),"b200_comm":(px.get("B200") or {}).get("comm"),"chg90":_cs,"chg90_base_d":_bd,"chg90_base":_bv,"chg90_comm":_cc,
       "n":sum(1 for h in (rp.get("hist") or []) if h.get("s")),"n_wb":sum(1 for h in (rp.get("hist") or []) if h.get("src")=="wb"),"first":((rp.get("hist") or [{}])[0].get("d") if rp.get("hist") else None),
       "last":((rp.get("hist") or [{}])[-1].get("d") if rp.get("hist") else None)}
    g["hit"]=bool(g["chg90"] is not None and g["chg90"]<=-20)
    g["missing"]=[k for k in ("sxm_sec",) if g[k] is None]
    o["gpu"]=g
    ai3_levels(o)   # v2.26.6: 칸별 lv·why + 종합 verdict(hits = 위험 칸)
    o["missing_n"]=sum(len(o[k]["missing"]) for k in ("fund","money","bubble","neo","gpu"))
    o["errors"]=D.get("errors") or []
    return o

OBS_TRIG={
  "energy":"브렌트 +20%/20d ∨ OVX>50",
  "carry":"USDJPY −5%/20d ∧ VIX 5d 상승",
  "dollar":"USDKRW ≥1,550 ∨ DXY +5%/20d[제안]",
  "plumbing":"재할인창구 1차신용 전주 대비 2배+ ∧ ≥$10bn[제안 · '23.3: 4.6→152bn]",
  "real":"Sahm ≥0.5 (신규실업 4주평균은 참고)",
}
def fetch_obs(prices):
    """관찰 전용 5종 — 야후(chg20 포함)·FRED(WLCFLPCL 주간 $mn · SAHMREALTIME 월간 · IC4WSA 주간). hit=트리거 후보 충족(표시용).
    결측은 각 칸 missing[]에 명시(배지). 어떤 값도 calc_early/종합에 들어가지 않는다."""
    P=prices or {}
    def q(sym):
        x=P.get(sym) or {}; return x if x.get("ok") else {}
    def nz(*vals): return all(v is not None for v in vals)
    o={"note":"관찰 전용 · 종합/조기경보 판정 무영향 · 트리거=사전등록 후보(문서화만, 통합은 원장 n≥5 후)","trig":OBS_TRIG}
    bz,ovx=q("BZ=F"),q("^OVX")
    e={"brent":bz.get("price"),"brent_chg20":bz.get("chg20"),"ovx":ovx.get("price")}
    e["hit"]=bool((nz(e["brent_chg20"]) and e["brent_chg20"]>=20) or (nz(e["ovx"]) and e["ovx"]>50))
    e["missing"]=[k for k in ("brent","brent_chg20","ovx") if e[k] is None]
    o["energy"]=e
    jp,vix=q("JPY=X"),q("^VIX")
    c={"usdjpy":jp.get("price"),"usdjpy_chg20":jp.get("chg20"),"vix_chg5":vix.get("chg5")}
    c["hit"]=bool(nz(c["usdjpy_chg20"],c["vix_chg5"]) and c["usdjpy_chg20"]<=-5 and c["vix_chg5"]>0)
    c["missing"]=[k for k in ("usdjpy","usdjpy_chg20","vix_chg5") if c[k] is None]
    o["carry"]=c
    dx,kr=q("DX-Y.NYB"),q("KRW=X")
    d={"dxy":dx.get("price"),"dxy_chg20":dx.get("chg20"),"usdkrw":kr.get("price"),"usdkrw_chg20":kr.get("chg20")}
    d["hit"]=bool((nz(d["usdkrw"]) and d["usdkrw"]>=1550) or (nz(d["dxy_chg20"]) and d["dxy_chg20"]>=5))
    d["missing"]=[k for k in ("dxy","dxy_chg20","usdkrw","usdkrw_chg20") if d[k] is None]
    o["dollar"]=d
    dw=fred_latest("WLCFLPCL") if FRED_KEY else None; time.sleep(0.2)
    sa=fred_latest("SAHMREALTIME") if FRED_KEY else None; time.sleep(0.2)
    ic=fred_obs("IC4WSA",10) if FRED_KEY else None   # 최근 10주(내림차순)
    p={"dw_bn":round(dw["value"]/1000,2) if dw else None,
       "dw_prev_bn":round(dw["prev"]/1000,2) if dw and dw.get("prev") is not None else None,
       "dw_date":dw["date"] if dw else None}
    p["dw_ratio"]=round(p["dw_bn"]/p["dw_prev_bn"],2) if nz(p["dw_bn"],p["dw_prev_bn"]) and p["dw_prev_bn"]>0 else None
    p["hit"]=bool(nz(p["dw_ratio"],p["dw_bn"]) and p["dw_ratio"]>=2 and p["dw_bn"]>=10)
    p["missing"]=[k for k in ("dw_bn","dw_prev_bn") if p[k] is None]
    o["plumbing"]=p
    r={"sahm":sa["value"] if sa else None,"sahm_date":sa["date"] if sa else None,
       "ic4w":ic[0][1] if ic else None,"ic4w_date":ic[0][0] if ic else None,
       "ic4w_chg8w":round((ic[0][1]/ic[8][1]-1)*100,1) if ic and len(ic)>8 and ic[8][1] else None}
    r["hit"]=bool(nz(r["sahm"]) and r["sahm"]>=0.5)
    r["missing"]=[k for k in ("sahm","ic4w") if r[k] is None]
    o["real"]=r
    o["hits"]=[k for k in ("energy","carry","dollar","plumbing","real") if o[k]["hit"]]
    o["missing_n"]=sum(len(o[k]["missing"]) for k in ("energy","carry","dollar","plumbing","real"))
    return o

# ── 요약 v2 (v2.24.0 · HANDOFF §10.2 재설계) — 입력=엔진 실측(뉴스 서사 아님) · 출력=①변화 요약(전일 대비·숫자 인용) + ②레짐 설명 ──
#   규칙: 변화 목록이 비면 문자 그대로 "전일 대비 유의 변화 없음" · 숫자는 실측값만 · 판정과 모순 서술 금지(기계 검증, 위반 시 결정적 문장 폴백)
#   · 뉴스는 '(뉴스 기준)' 격리 표기로만 · 레짐 설명은 레짐 키(판정·밴드·일자)가 바뀔 때만 재생성(고정 허용) → API 호출은 변화 시점에만
#   배경: 이전 요약은 헤드라인 8~18건 입력 → 같은 HY 2.68%를 두고 "경색"↔"양호"가 사이클마다 뒤집힘(9/23 실측) · 판정(신용 0)과 모순
EW_WORD={"g":"안정","a":"주의","r":"경계"}
def _band(v, warn, danger, higher_worse=True):
    if v is None: return None
    if higher_worse: return "위험" if v>=danger else "주의" if v>=warn else "정상"
    return "위험" if v<=danger else "주의" if v<=warn else "정상"

# ---- v2.25.0 스탠스 규칙표(사용자 확정 2026-12-11) — 기존 조기경보·밴드 판정 위에 얹는 표시층(판정 로직 무변경·새 문턱 없음). 위에서 먼저 매칭.
STANCE_LAB={4:"최대 방어",3:"방어",2:"중립",1:"정상"}
STANCE_TXT={4:"신용 전이 — 위험자산 최소, 현금·단기채 중심, 신규 진입 보류",
            3:"비중 축소·레버리지 해제·분할 매도 검토, 반등은 비중 조절 기회",
            2:"신규는 분할, 손절·헤지 점검, 추가 매수 보류",
            1:"계획 비중 유지"}
STANCE_TXT4_EW="급성 시장 스트레스 — 위험자산 최소, 현금·단기채 중심, 신규 진입 보류"   # v2.26.3: 최대 방어가 조기경보 '위험'(옵션·신용시스템·가격 3축 동시) 단독·HY 위험 아님 경로일 때 골자 — '신용 전이' 머리말과 덧붙임 '신용시장 전이 없음'의 한 문장 충돌 해소(레벨·규칙 무변경)
def stance_core(f): return STANCE_TXT4_EW if (f.get("stance_lv") or 1)==4 and f.get("hy_band")!="위험" else STANCE_TXT.get(f.get("stance_lv") or 1,"")
def stance_level(f):
    """→ (레벨 1~4, 라벨, 수식어[]) — 최대 방어: 조기경보 위험 ∨ HY 위험 밴드 · 방어: 경계 ∨ (광범위 위험 ∧ VIX 주의+) · 중립: 주의 ∨ KLR 추적 중 · 정상: 그 외"""
    ew=f.get("ew_st") or ""
    if "(위험)" in ew or f.get("hy_band")=="위험": lv=4
    elif ew.startswith("경계") or (f.get("broad_band")=="위험" and f.get("vix_band") in ("주의","위험")): lv=3
    elif ew.startswith("주의") or f.get("klr"): lv=2
    else: lv=1
    mods=[]
    if lv>=3: mods.append({"위험":"신용시장 전이 발생","주의":"신용시장 전이 조짐","정상":"신용시장 전이 없음"}.get(f.get("hy_band") or "","신용시장 전이 미확인"))   # v2.26.1 자연어
    if f.get("klr"): td=f["klr"].get("td"); mods.append(f"급락 전조 신호 60거래일 안에는 맞지 않아 90거래일까지 연장 추적 {td}/90거래일" if (td or 0)>60 else f"급락 전조 신호 추적 {td}/60거래일")   # v2.26.3: 61~90거래일(60미적중·90추적)은 '75/60' 대신 90 기준
    return lv,STANCE_LAB[lv],mods
# ---- v2.26.1 AI 해설 자연어화 — 모델에 필드명 JSON 대신 '의미를 풀어 쓴 브리핑'(한글 지표명·값·구간·임계까지 거리·한 줄 뜻)을 주고,
#      결정적 폴백 문장도 같은 브리핑에서 만든다. 새 문턱 없음(카드 임계 그대로) · 판정·스탠스 규칙 무변경.
SUM_PV=7   # 해설 프롬프트 버전(v2.26.5: 7 — 해석 전용 프롬프트) — 캐시 키에 포함(바뀌면 구 문장을 재사용하지 않음)
GRP_PLAIN={"신용":"신용시장","금리":"금리","변동성":"변동성","추세":"주가 추세","유동성":"유동성"}
BAND_PLAIN={"위험":"위험 구간","주의":"주의 구간","정상":"정상 범위"}
OBS_PLAIN={"energy":"유가 급변","carry":"엔캐리 청산","dollar":"달러 강세·원화 약세","plumbing":"은행 긴급 차입 급증","real":"실업률 상승(침체 신호)"}   # v2.26.3: 트리거 정의(OBS_TRIG)와 방향·사실이 맞는 라벨 — energy는 유가 급락 중 OVX>50으로도 켜짐 · dollar는 원화 1,550원만으로도 켜짐 · real은 Sahm(오경보 이력)
def _obs_lab(k, f=None):   # v2.26.3: energy만 브렌트 20거래일 변화로 방향 구분(+20%↑ 급등 · 하락 중이면 급락·변동성 급등 · 그 외 변동성 급등), 값 없으면 중립 라벨
    c=(f or {}).get("obs_brent_chg20") if k=="energy" else None
    return OBS_PLAIN.get(k,k) if c is None else "유가 급등" if c>=20 else "유가 급락·변동성 급등" if c<0 else "유가 변동성 급등"
def _jo(w, a, b):
    """받침 유무로 조사 선택(이/가·은/는·을/를) — 괄호 속은 읽지 않고 마지막 한글 음절 기준."""
    w=re.sub(r"\([^)]*\)","",str(w)).strip()
    for ch in reversed(w):
        if "가"<=ch<="힣": return a if (ord(ch)-0xAC00)%28 else b
        if ch.isdigit(): return a if ch in "013678" else b
    return a
def plain_delta(s, f=None):
    """facts_delta 한 줄 → 사람이 읽는 표현(숫자는 그대로 둬서 검증 풀과 일치)."""
    m=re.match(r"^조기경보 (\S+) (\S+)점→(\S+) (\S+)점$",s)
    if m:
        a,sa,b,sb=m.groups(); a=a.replace("경계(위험)","위험"); b=b.replace("경계(위험)","위험")
        return f"조기경보 점수 {sa}→{sb}점('{b}' 단계 유지)" if a==b else f"조기경보 단계 '{a}'→'{b}'({sa}→{sb}점)"
    m=re.match(r"^KLR (\S+)건 (\S+)td 최저 (\S+)%$",s)
    if m: return f"급락 전조 신호 추적({m.group(1)} 시작) {m.group(2)}거래일째, 그 사이 최저 {m.group(3)}%"
    if s=="KLR 추적 종결": return "급락 전조 신호 추적 종료"
    if s.startswith("관찰 트리거 "):
        ks=s[len("관찰 트리거 "):]
        return "관찰 신호: "+(", ".join(_obs_lab(k,f) for k in ks.split(",")) if ks!="없음" else "모두 꺼짐")
    for k,v in (("SPY 당일","S&P500(SPY) 하루 변동"),("HY OAS","하이일드 스프레드"),("HY 밴드","하이일드 스프레드 구간"),
                ("실질10Y 밴드","실질금리 구간"),("실질10Y","실질금리(10년)"),("VIX 밴드","공포지수 구간"),("VIX","공포지수(VIX)"),
                ("MOVE 밴드","채권 변동성 구간"),("MOVE","채권 변동성(MOVE)"),("커브 밴드","장단기 금리차 구간"),("10Y−3M","장단기 금리차"),
                ("10Y","미국 10년 금리"),("순유동성 밴드","유동성 구간"),("SPY 50일선 밴드","주가 추세 구간"),("NFCI 밴드","금융여건지수 구간"),
                ("NFCI","금융여건지수(NFCI)"),("CCC−BB 밴드","저등급 회사채 금리차 구간"),("CCC-BB 밴드","저등급 회사채 금리차 구간"),("CCC−BB","저등급 회사채 금리차"),
                ("입력 결측","수집 실패 지표"),("GPU 앵커 판정 제외 진입","AI 핵심 지표(GPU 임대가) 수집 중단으로 판정 제외"),
                ("GPU 앵커 판정 복귀","AI 핵심 지표(GPU 임대가) 판정 복귀")):
        if s.startswith(k): return v+s[len(k):]
    return s
def _plain_hit(h):
    for k,v in (("HY","하이일드 스프레드"),("CCC-BB","저등급 회사채 금리차"),("CCC−BB","저등급 회사채 금리차"),("VIX","공포지수"),("SPX","S&P500")):
        h=h.replace(k,v)
    return h
def stance_reason(f):
    """스탠스 규칙표(stance_level)가 이 레벨을 고른 이유 — 같은 조건을 그대로 풀어 씀."""
    ew=f.get("ew_st") or ""; lv=f.get("stance_lv") or 1; rs=[]
    if lv==4:
        if "(위험)" in ew: rs.append("조기경보가 최고 단계인 '위험'")
        if f.get("hy_band")=="위험": rs.append("하이일드 스프레드가 위험 구간이라 불안이 신용시장까지 번짐")
    elif lv==3:
        if ew.startswith("경계"): rs.append("조기경보가 '경계' 단계")
        if f.get("broad_band")=="위험" and f.get("vix_band") in ("주의","위험"): rs.append("주가가 50일 평균선 아래로 크게 밀렸고(위험 구간) 공포지수도 높은 편(주의 구간 이상)")
    elif lv==2:
        if ew.startswith("주의"): rs.append("조기경보가 '주의' 단계")
        if f.get("klr"): rs.append("급락 전조 신호를 아직 지켜보는 중")
    if not rs: rs.append("뚜렷한 경고 신호 없음")
    return rs
def plain_brief(f, deltas, base_d=None, prev_f=None):
    """요약 입력 브리핑 + 결정적 폴백 재료. 각 지표 = (짧은 표기, 꼬리 설명). 순서: 주가 → 변동성 → 금리 → 신용 → 유동성."""
    B={"chg":[plain_delta(d,f) for d in (deltas or [])],"hot":[],"warn":[],"calm":[],"worse":[],"better":[],"note":[],"ew":"","credit":""}
    ORD={"정상":0,"주의":1,"위험":2}
    def put(band,short,tail,grp="",bkey=None):
        k={"위험":"hot","주의":"warn","정상":"calm"}.get(band)
        if not k: return
        pb=(prev_f or {}).get(bkey) if bkey else None
        if pb in ORD and band in ORD and pb!=band:   # 오늘 구간이 바뀐 지표 — 방향을 브리핑에 명시(회복 국면을 '위험을 끌어올린다'로 오독 방지)
            tail=(tail+", " if tail else "")+f"오늘 {pb}→{band}로 "+("나빠짐" if ORD[band]>ORD[pb] else "나아짐")
        B[k].append((short,BAND_PLAIN[band]+(", "+tail if tail else ""),grp))
    v50=f.get("spy_vs50"); dd=None
    for h in f.get("ew_hits") or []:
        m=re.search(r"고점\s*(-?\d+(?:\.\d+)?)%",h)
        if m: dd=m.group(1)
    if v50 is not None:
        tl=[]
        if f.get("spy_chg5") is not None and f.get("spy_chg20") is not None: tl.append(f"최근 5거래일 {f['spy_chg5']:+.2f}%·20거래일 {f['spy_chg20']:+.2f}%")
        if dd: tl.append(f"고점 대비 {dd}%")
        if v50<0 and f.get("spy_to_sma50_pct"): tl.append(f"평균선을 되찾으려면 {f['spy_to_sma50_pct']:.1f}% 올라야 함")
        put(f.get("broad_band"),f"S&P500(SPY) 50일 평균선 대비 {v50:+.1f}%",", ".join(tl),"추세","broad_band")
    vix=f.get("vix")
    if vix is not None:
        tl=["주의 20·위험 26"]
        if f.get("vixts") is not None and f["vixts"]>=1.02: tl.append("단기 공포가 장기보다 높은 역전 상태라 한 단계 높여 판정")
        put(f.get("vix_band"),f"공포지수(VIX) {vix:.2f}",", ".join(tl),"변동성","vix_band")
    r=f.get("real")
    if r is not None:
        d=f.get("real_to_danger"); tl=["위험선 2.3%"]
        if d is not None: tl.append(f"위험선보다 {-d:.2f}%p 높음" if d<0 else f"위험선까지 {d:.2f}%p")
        tl.append("높을수록 주식 가치평가에 부담")
        put(f.get("real_band"),f"실질금리(10년) {r:.2f}%",", ".join(tl),"금리","real_band")
    if f.get("move") is not None: put(f.get("move_band"),f"채권 변동성(MOVE) {f['move']:.2f}","주의 100·위험 125","금리","move_band")
    if f.get("curve") is not None: put(f.get("curve_band"),f"장단기 금리차(10년−3개월) {f['curve']:+.2f}%p","0.5 미만 주의·0 미만(역전) 위험","금리","curve_band")
    hy=f.get("hy")
    if hy is not None:
        tl=["주의 4.5%·위험 5.0%"]
        if hy<4.5: tl.append(f"주의선까지 {4.5-hy:.2f}%p 여유")
        elif hy<5.0: tl.append(f"위험선까지 {5.0-hy:.2f}%p")
        else: tl.append(f"위험선보다 {hy-5.0:.2f}%p 높음")
        if f.get("hy_chg20") is not None: tl.append(f"약 한 달 새 {f['hy_chg20']:+.2f}%p")
        tl.append("투기등급 회사의 자금조달 비용 — 신용시장 스트레스의 핵심 지표")
        put(f.get("hy_band"),f"하이일드 스프레드 {hy:.2f}%",", ".join(tl),"신용","hy_band")
    if f.get("cccbb") is not None:
        trend=f.get("cccbb_trend")=="확대"
        tl=["주의 12·위험 15"]+((["12 아래지만 최근 확대 추세라 주의"] if f["cccbb"]<12 else ["최근 확대 추세"]) if trend else [])+["저등급 기업부터 자금 사정이 나빠지는지 보는 지표"]
        put(f.get("cccbb_band"),f"저등급 회사채 금리차(CCC−BB) {f['cccbb']:.2f}%p",", ".join(tl),"신용","cccbb_band")
    if f.get("nfci") is not None: put(f.get("nfci_band"),f"금융여건지수(NFCI) {f['nfci']:.2f}","0보다 크면 평균보다 빡빡한 금융여건","신용","nfci_band")
    if f.get("netliq_chg4w_pct") is not None: put(f.get("netliq_band"),f"시중 유동성 4주 변화 {f['netliq_chg4w_pct']:+.2f}%","−1.2% 주의·−3% 위험","유동성","netliq_band")
    # 조기경보·신용 전이
    hits=[_plain_hit(h) for h in (f.get("ew_hits") or [])][:5]
    est=f.get("ew_st") or "?"
    B["ew"]=(f"조기경보 '위험' 단계(최고 단계) {f.get('ew_score')}점" if "(위험)" in est else f"조기경보 '{est}' 단계 {f.get('ew_score')}점")+(f" (켜진 신호: {', '.join(hits)})" if hits else "")
    g=f.get("grp") or {}
    if g.get("신용")=="위험": B["credit"]="주식시장 불안이 신용시장까지 번졌습니다. 하이일드 스프레드 등 신용 지표가 위험 구간에 들었습니다."
    elif f.get("hy_band")=="정상" and not (B["hot"] or B["warn"]): B["credit"]="신용시장도 안정적입니다. 하이일드 스프레드가 정상 범위에 있습니다."
    elif f.get("hy_band")=="정상": B["credit"]="주식시장 불안이 신용시장으로는 아직 번지지 않았습니다. 하이일드 스프레드가 정상 범위에 있습니다."
    elif f.get("hy_band")=="주의": B["credit"]="신용시장에 조짐이 보입니다. 하이일드 스프레드가 주의 구간에 들었습니다."
    else: B["credit"]="하이일드 스프레드 자료가 없어 불안이 신용시장으로 번졌는지는 판단하지 않습니다."
    # 더 나빠지는 조건 / 나아지는 조건 — 임계까지 거리만(새 문턱 없음). v2.26.1 r3: 내부 상태명 대신 쉬운 말 · 가까운 순 정렬
    ew=f.get("ew_st") or ""; W=[]   # (상대 거리, 문장) — 상대 거리 = 남은 폭 ÷ 현재값
    if ew.startswith("경계") and "(위험)" not in ew and f.get("ew_strong_need"):
        W.append((-1,f"조기경보의 핵심 경고 신호가 {f['ew_strong_need']}개 더 켜지면 경보가 최고 단계인 '위험'으로 올라감"))
    if vix is not None and f.get("vix_to_warn") is not None and f["vix_to_warn"]>0:
        W.append((f["vix_to_warn"]/vix,f"공포지수가 20을 넘으면(지금보다 {f['vix_to_warn']:.2f} 상승) 시장 불안이 '주의' 수준으로 높아짐"))
    elif vix is not None and f.get("vix_to_danger") is not None and f["vix_to_danger"]>0:
        W.append((f["vix_to_danger"]/vix,f"공포지수가 26을 넘으면(지금보다 {f['vix_to_danger']:.2f} 상승) 시장 불안이 '위험' 수준으로 높아짐"))
    if hy is not None:
        if hy<4.5: W.append(((4.5-hy)/hy,f"하이일드 스프레드가 4.5%를 넘으면(+{4.5-hy:.2f}%p) 신용시장에 '주의' 신호, 5.0%를 넘으면(+{5.0-hy:.2f}%p) '위험' 신호 — 주식시장 불안이 신용시장으로 번지는 신호"))
        elif hy<5.0: W.append(((5.0-hy)/hy,f"하이일드 스프레드가 5.0%를 넘으면(+{5.0-hy:.2f}%p) 신용시장에 '위험' 신호 — 불안이 신용시장으로 번졌다는 뜻"))
    if r is not None and f.get("real_to_warn") is not None and f["real_to_warn"]>0:
        W.append((f["real_to_warn"]/max(abs(r),0.5),f"실질금리가 1.8%를 넘으면(+{f['real_to_warn']:.2f}%p) 금리 부담이 '주의' 수준으로 높아짐"))
    elif r is not None and f.get("real_to_danger") is not None and f["real_to_danger"]>0:
        W.append((f["real_to_danger"]/max(abs(r),0.5),f"실질금리가 2.3%를 넘으면(+{f['real_to_danger']:.2f}%p) 금리 부담이 '위험' 수준으로 높아짐"))
    B["worse"]=[t for _,t in sorted(W,key=lambda x:x[0])]
    k=f.get("klr") or {}
    if k and k.get("spx_to_hit") is not None and k["spx_to_hit"]<0:
        now=f"(지금 {k['spx_now']:+.2f}%)" if k.get("spx_now") is not None else ""
        hyp=(f" 하이일드 스프레드가 그날보다 1.50%p(지금 {k['hy_now_bp']/100:+.2f}%p) 넘게 오르면") if k.get("hy_now_bp") is not None else ""
        ext=(k.get("td") or 0)>60   # v2.26.3: 60미적중·90추적 구간 — 잔여는 90 기준(engine_facts left), 적중은 '90일내 적중(60기준 미적중)'으로 기록됨(update_klr)
        B["worse"].append(f"급락 전조 신호가 {k.get('entry')}에 켜져 {k.get('td')}거래일째 지켜보는 중"+("(60거래일 안에는 맞지 않아 90거래일까지 연장 추적)" if ext else "")+f": 남은 {k.get('left')}거래일 안에 S&P500이 그날보다 10% 넘게 떨어지거나{now}{hyp} 이 신호가 "+("'90거래일 안 적중(60거래일 기준은 빗나감)'으로" if ext else "'맞은' 것으로")+" 기록")
    if hy is not None and hy>=5.0: B["better"].append(f"하이일드 스프레드가 5.0% 아래로 내려가면({hy-5.0:.2f}%p 하락) 신용시장의 '위험' 신호가 꺼짐")
    elif hy is not None and hy>=4.5: B["better"].append(f"하이일드 스프레드가 4.5% 아래로 내려가면({hy-4.5:.2f}%p 하락) 신용시장의 '주의' 신호가 꺼짐")
    if f.get("spy_to_sma50_pct") is not None and f["spy_to_sma50_pct"]>0: B["better"].append(f"S&P500이 {f['spy_to_sma50_pct']:.1f}% 올라 50일 평균선을 되찾으면 단기 하락 흐름에서 벗어난 것으로 봄")
    if f.get("vix_to_danger") is not None and f["vix_to_danger"]<=0: B["better"].append(f"공포지수가 26 아래로 내려가면(지금보다 {-f['vix_to_danger']:.2f} 하락) 시장 불안이 '위험'에서 '주의' 수준으로 내려옴")
    elif f.get("vix_to_warn") is not None and f["vix_to_warn"]<0: B["better"].append(f"공포지수가 20 아래로 내려가면(지금보다 {-f['vix_to_warn']:.2f} 하락) 시장 불안이 평소 수준으로 돌아옴")
    if f.get("real_to_danger") is not None and f["real_to_danger"]<0: B["better"].append(f"실질금리가 2.3% 아래로 내려가면({-f['real_to_danger']:.2f}%p 하락) 금리 부담이 '위험'에서 '주의' 수준으로 내려옴")
    elif f.get("real_to_warn") is not None and f["real_to_warn"]<0: B["better"].append(f"실질금리가 1.8% 아래로 내려가면({-f['real_to_warn']:.2f}%p 하락) 금리 부담이 평소 수준으로 돌아옴")
    if f.get("cccbb_band")=="주의":
        if f.get("cccbb") is not None and f["cccbb"]>=12: B["better"].append(f"저등급 회사채 금리차가 12 아래로 내려가면({f['cccbb']-12:.2f}%p 하락) 신용 쪽 '주의' 신호가 꺼짐")
        elif f.get("cccbb_trend")=="확대": B["better"].append("저등급 회사채 금리차가 더 벌어지지 않으면 신용 쪽 '주의' 신호가 꺼짐")
    # 참고
    n=f.get("klr_n") or 0
    B["note"].append(f"급락 전조 신호가 실제로 맞았는지 확인을 마친 사례가 아직 {n}건뿐이라, 이 신호로 하락 가능성을 숫자로 말하기는 이릅니다." if n<5
                     else f"급락 전조 신호를 사후 채점한 {n}건 중 60거래일 안 적중은 {f.get('klr_hit60')}건입니다.")
    if f.get("gpu_excluded"): B["note"].append("AI 핵심 지표(GPU 임대가) 수집이 끊겨 AI 판정은 관련 주가 흐름만 반영합니다.")
    if f.get("ew_missing"): B["note"].append(f"수집에 실패한 지표가 {len(f['ew_missing'])}개 있어 판단 정확도가 낮습니다.")
    if f.get("obs_hits"): B["note"].append("관찰 신호 켜짐: "+", ".join(_obs_lab(x,f) for x in f["obs_hits"]))
    return B
GLOSS=(("저등급 회사채 금리차","가장 위험한 회사채와 그보다 조금 나은 회사채의 금리 차이. 벌어지면 약한 기업부터 돈을 빌리기 어려워진다는 뜻"),
       ("하이일드 스프레드","신용등급이 낮은 회사가 국채보다 더 얹어 내는 금리. 벌어지면 약한 회사의 돈줄이 마른다는 뜻"),
       ("급락 전조 신호","과거 큰 하락 전에 자주 켜졌던 신호 묶음. 켜진 뒤 60거래일 동안 실제로 크게 떨어지는지 지켜봄"),
       ("핵심 경고 신호","조기경보 신호 가운데 시장 급락·신용 급변처럼 무게가 큰 것"),
       ("실질금리","물가 상승분을 뺀 금리. 높을수록 주식의 매력이 줄어듦"),
       ("공포지수","앞으로 한 달 주가가 얼마나 출렁일지에 대한 시장의 예상치"),
       ("채권 변동성","국채 금리가 얼마나 출렁일지에 대한 예상치"),
       ("장단기 금리차","10년 금리에서 3개월 금리를 뺀 값. 마이너스(역전)면 경기 둔화 신호"),
       ("금융여건지수","기업·가계가 돈을 구하기가 얼마나 어려운지. 0보다 크면 평소보다 빡빡"),
       ("시중 유동성","연준이 풀어 놓은 돈에서 정부 계좌·역레포에 묶인 돈을 뺀 양"),
       ("조기경보","여러 선행 신호를 점수로 합친 이 대시보드의 경보. 안정·주의·경계·위험 네 단계"))
def brief_text(B, f, base_d=None):
    def sec(t, rows): return f"[{t}]\n"+("\n".join("- "+x for x in rows) if rows else "- 없음")
    ln=lambda xs:[x[0]+" — "+x[1] for x in xs]
    mods=f.get("stance_mods") or []
    return "\n\n".join([
        sec(f"오늘 바뀐 것 — 전일({base_d}) 대비",B["chg"]),
        sec("조기경보",[B["ew"]]),
        sec("위험 구간",ln(B["hot"])), sec("주의 구간",ln(B["warn"])), sec("정상 범위",ln(B["calm"])),
        sec("신용시장 전이",[B["credit"]]),
        sec("더 나빠지는 조건",B["worse"]), sec("나아지는 조건",B["better"]),
        sec("참고",B["note"]),
        sec("대응 규칙 결과",[f"대응: {f.get('stance_lab')} — {stance_core(f)}",
                         "이유: "+", ".join(stance_reason(f))]+(["덧붙임: "+" · ".join(mods)] if mods else []))]
        +[sec("용어 풀이(처음 나올 때 짧게 덧붙일 수 있음)",[f"{t}: {g}" for t,g in GLOSS if t in "\n".join([*B["chg"],B["ew"],*[x[0] for x in B["hot"]+B["warn"]+B["calm"]],*B["worse"],*B["better"],*B["note"]])])])
# v2.26.5(composite#13-③): 숫자가 든 문장은 전부 엔진 템플릿(change_text·diag_text·outlook_text·stance_text — 매 사이클 최신 실측)이 쓰고,
#   모델은 각 행 뒤에 붙는 '그래서 무슨 뜻인지' 해석 한 문장만 숫자 없이 씀 → 틀린 숫자가 해설에 섞일 경로 자체를 없앰. 대응 행은 규칙표 결과라 엔진 전용.
INT_LAB={"change":"변화","regime":"시장","outlook":"전망"}
INT_GUIDE={"change":"오늘 바뀐 것들이 합쳐서 나빠지는 쪽인지 나아지는 쪽인지, 엇갈린다면 무엇과 무엇이 엇갈리는지.",
           "regime":"지금 부담이 어디(주가 추세·변동성·금리·신용·유동성 가운데)에 몰려 있고 어디는 아직 버티는지 — 국면의 성격.",
           "outlook":"앞으로 가장 먼저 확인할 갈림길이 무엇인지 — 조건으로('…하면', '…인지가') 말합니다."}
def interp_prompt(f, brief, eng, rows):
    return ("당신은 개인 투자자용 시장 대시보드의 해설자입니다.\n"
            "아래 [사실 문장]은 시스템이 실측값으로 이미 써서 화면에 그대로 내보내는 문장입니다. 당신은 각 사실 문장 바로 뒤에 붙을 '그래서 무슨 뜻인지' 해석 한 문장만 씁니다.\n"
            "규칙:\n"
            "- 아래 형식의 줄만 출력합니다: "+" / ".join(f"'{INT_LAB[r]}: 문장'" for r in rows)+". 다른 줄·번호·마크다운은 쓰지 않습니다.\n"
            "- 숫자를 하나도 쓰지 않습니다(값·문턱·퍼센트·날짜·점수·개수 모두). 숫자는 사실 문장에 이미 있습니다. 'S&P500'처럼 이름에 붙은 숫자만 괜찮습니다.\n"
            "- 사실 문장을 되풀이하거나 지표를 나열하지 않습니다. 여러 사실을 묶어 전체가 무엇을 뜻하는지 한 문장(30~90자), 합쇼체(~습니다)로 씁니다.\n"
            "- [브리핑]에 없는 원인·사건·전망을 지어내지 않습니다. '반드시·확실히' 같은 단정, 매수·매도 지시, '…해야 합니다' 같은 권고는 쓰지 않습니다.\n"
            "- [정상 범위] 지표를 나쁘다고 쓰지 않고, [주의 구간] 지표를 '위험을 끌어올린다'고 쓰지 않습니다. 신용시장으로 번졌는지는 [신용시장 전이] 문장과 같은 뜻으로만 말합니다.\n"
            "- 영어 약어·내부 표기(td, bp, KLR, 밴드, n=, 변수 이름)는 쓰지 않습니다.\n\n"
            "각 줄에서 할 일:\n"+"\n".join(f"- {INT_LAB[r]}: {INT_GUIDE[r]}" for r in rows)+"\n\n"
            "[사실 문장]\n"+"\n".join(f"- {INT_LAB[r]}: {eng[r]}" for r in rows)+"\n\n[브리핑]\n"+brief)
_INT_LINE=re.compile(r"^\s*[-•·]?\s*\(?(변화|시장|전망)\)?\s*[:：]\s*(.+)$")
_END=(("올라감","올라갑니다"),("높아짐","높아집니다"),("꺼짐","꺼집니다"),("봄","봅니다"),("돌아옴","돌아옵니다"),("내려옴","내려옵니다"))
def _sent(t):
    """브리핑 조건 구절 → 합쇼체 문장(엔진 폴백용). 괄호 속 '지금보다 얼마'는 빼고 문턱값만 남김."""
    t=re.sub(r"\s*\((?:지금보다 )?[+\-−]?\d[^)]*\)","",t).split(" — ")[0].strip()
    t=t.replace("' 신호, ","' 신호가 켜지고, ")
    if t.endswith("' 신호"): t+="가 켜집니다"
    for a_,b_ in _END:
        if t.endswith(a_): t=t[:-len(a_)]+b_; break
    return t if t.endswith(".") else t+"."
def _ro(w):
    """조사 '으로/로' — 한글은 받침(ㄹ 제외) 유무, 숫자는 끝자리 읽기(0·3·6 = 으로), %·%p·점·개 등은 끝 글자 기준."""
    w=re.sub(r"\([^)]*\)","",str(w)).strip().strip("'\"")
    if not w: return "로"
    ch=w[-1]
    if "가"<=ch<="힣": j=(ord(ch)-0xAC00)%28; return "로" if j in (0,8) else "으로"
    if ch.isdigit(): return "으로" if ch in "036" else "로"
    return "로"
_BAND_NM={"HY":"하이일드 스프레드","실질10Y":"실질금리","VIX":"공포지수","MOVE":"채권 변동성","커브":"장단기 금리차","순유동성":"시중 유동성",
          "SPY 50일선":"주가 추세(50일 평균선 기준)","NFCI":"금융여건지수","CCC-BB":"저등급 회사채 금리차","CCC−BB":"저등급 회사채 금리차"}
_NUM_NM={"VIX":"공포지수","HY OAS":"하이일드 스프레드","MOVE":"채권 변동성","실질10Y":"실질금리","10Y":"미국 10년 금리","10Y−3M":"장단기 금리차",
         "CCC−BB":"저등급 회사채 금리차","NFCI":"금융여건지수"}
def change_text(deltas, base_d):
    """결정적 변화 행(폴백·무키) — facts_delta 원문을 합쇼체 문장으로. 같은 지표의 구간 전환과 수치 변화는 한 문장으로 합침. 숫자는 원문 그대로."""
    EO={"안정":0,"주의":1,"경계":2,"위험":3}; BO={"정상":0,"주의":1,"위험":2}
    ew=[]; band={}; num={}; spy=[]; etc=[]
    for d in deltas or []:
        m=re.match(r"^조기경보 (\S+) (\S+)점→(\S+) (\S+)점$",d)
        if m:
            a,sa,b,sb=m.groups(); a=a.replace("경계(위험)","위험"); b=b.replace("경계(위험)","위험")
            if a==b:
                try: up=float(sb)>float(sa)
                except ValueError: up=True
                ew.append(f"조기경보 점수가 {sa}점에서 {sb}점{_ro(sb+'점')} {'올랐지만' if up else '내렸지만'} '{b}' 단계는 그대로입니다.")
            elif a in EO and b in EO:
                n=abs(EO[b]-EO[a]); ew.append(f"조기경보가 '{a}'에서 '{b}'{_ro(b)} {('한','두','세')[min(n,3)-1]} 단계 {'올라갔습니다' if EO[b]>EO[a] else '내려왔습니다'}({sa}점→{sb}점).")
            else: ew.append(f"조기경보가 '{a}'에서 '{b}'{_ro(b)} 바뀌었습니다({sa}점→{sb}점).")
            continue
        m=re.match(r"^(.+?) 밴드 (\S+)→(\S+)$",d)
        if m and m.group(1) in _BAND_NM:
            band[_BAND_NM[m.group(1)]]=(m.group(2),m.group(3)); continue
        m=re.match(r"^(.+?) (-?\d+(?:\.\d+)?)→(-?\d+(?:\.\d+)?)(%p|%)?\(([+\-]\d+(?:\.\d+)?)\)$",d)
        if m and m.group(1) in _NUM_NM:
            num[_NUM_NM[m.group(1)]]=(m.group(2),m.group(3),m.group(4) or "",not m.group(5).startswith("-")); continue
        m=re.match(r"^SPY 당일 ([+\-]\d+(?:\.\d+)?)%$",d)
        if m:
            v=float(m.group(1)); spy.append(f"S&P500은 하루 사이 {abs(v):.2f}% {'올랐습니다' if v>0 else '떨어졌습니다'}."); continue
        m=re.match(r"^입력 결측 (\d+)→(\d+)종$",d)
        if m:
            a,b=int(m.group(1)),int(m.group(2)); etc.append(f"수집에 실패한 지표가 {a}개에서 {b}개{_ro(str(b)+'개')} {'늘었습니다' if b>a else '줄었습니다'}."); continue
        if d=="GPU 앵커 판정 제외 진입": etc.append("AI 핵심 지표(GPU 임대가) 수집이 끊겨 판정에서 빠졌습니다."); continue
        if d=="GPU 앵커 판정 복귀": etc.append("AI 핵심 지표(GPU 임대가)가 다시 판정에 들어갔습니다."); continue
        if d.startswith("관찰 트리거 "):
            ks=d[len("관찰 트리거 "):]
            etc.append("관찰 신호가 모두 꺼졌습니다." if ks=="없음" else "지금 켜진 관찰 신호는 "+", ".join(OBS_PLAIN.get(k,k) for k in ks.split(","))+"입니다."); continue
        m=re.match(r"^KLR (\S+)건 (\S+)td 최저 (\S+)%$",d)
        if m:
            try: mn=float(m.group(3))
            except ValueError: mn=None
            tail=(f" 그 사이 S&P500은 그날보다 최대 {abs(mn):.2f}% 내려갔습니다." if mn is not None and mn<0 else "")
            etc.append(f"{m.group(1)}에 켜진 급락 전조 신호를 {m.group(2)}거래일째 지켜보는 중입니다."+tail); continue
        if d=="KLR 추적 종결": etc.append("급락 전조 신호 추적이 끝났습니다."); continue
        etc.append(plain_delta(d).rstrip(".")+".")
    out=ew+spy
    for nm,(a,b) in band.items():
        worse=BO.get(b,0)>BO.get(a,0)
        if nm in num:
            x,y,u,up=num.pop(nm)
            out.append(f"{nm}{_jo(nm,'은','는')} {x}{u}에서 {y}{u}{_ro(y+u)} {'올라' if up else '내려'} '{a}' 구간에서 '{b}' 구간으로 {'나빠졌습니다' if worse else '나아졌습니다'}.")
        else: out.append(f"{nm}{_jo(nm,'은','는')} '{a}' 구간에서 '{b}' 구간으로 {'나빠졌습니다' if worse else '나아졌습니다'}.")
    for nm,(x,y,u,up) in num.items(): out.append(f"{nm}{_jo(nm,'은','는')} {x}{u}에서 {y}{u}{_ro(y+u)} {'올랐습니다' if up else '내렸습니다'}.")
    out=(out+etc)[:4]
    if not out: return "어제와 비교해 눈에 띄는 변화는 없습니다 (기준 "+str(base_d)+")"
    return "어제와 비교하면 "+" ".join(out)+" (기준 "+str(base_d)+")"
def _nat_item(short):
    """브리핑 지표 표기 → 폴백 문장용 '이름(값)' — 영문 약어·마이너스 부호 없이."""
    m=re.match(r"^S&P500\(SPY\) 50일 평균선 대비 ([+\-]?\d+(?:\.\d+)?)%$",short)
    if m: v=float(m.group(1)); return f"S&P500(50일 평균선보다 {abs(v):.1f}% {'아래' if v<0 else '위'})"
    m=re.match(r"^시중 유동성 4주 변화 ([+\-]?\d+(?:\.\d+)?)%$",short)
    if m: v=float(m.group(1)); return f"시중 유동성(4주 새 {abs(v):.2f}% {'감소' if v<0 else '증가'})"
    m=re.match(r"^(.+?)(?:\([^)]*\))?\s+([+\-−]?\d[\d.,]*(?:%p|%)?)$",short)
    return f"{m.group(1).strip()}({m.group(2)})" if m else short
def _because(rs):
    """대응 이유(규칙 조건 명사구) → '…이기 때문입니다' 한 문장."""
    def cl(x,last):
        if x.endswith("번짐"): return x[:-2]+("번졌기 때문입니다" if last else "번졌고")
        if x.endswith(" 없음"): return x[:-3]+("가 없기 때문입니다" if last else "가 없고")
        return x+("이기 때문입니다" if last else "이고")
    return ", ".join(cl(x,i==len(rs)-1) for i,x in enumerate(rs))
def diag_text(f, B=None):
    """결정적 진단(폴백·무키) — 자연어 2~4문장."""
    B=B or plain_brief(f,[])
    g=f.get("grp") or {}; dr=[GRP_PLAIN.get(x,x) for x in (f.get("drivers") or [])]; wt=[GRP_PLAIN.get(x,x) for x in (f.get("watch") or [])]
    if g.get("신용")=="위험": lead="신용시장 스트레스가 주도하는 국면입니다."
    elif dr: s_="·".join(dr); lead=f"{s_}{_jo(s_,'이','가')} 위험을 끌어올리는 조정 국면입니다."
    elif wt: s_="·".join(wt); lead=f"{s_}{_jo(s_,'이','가')} 주의 구간에 있어 지켜보는 국면입니다."
    else: lead="위험·주의 구간에 든 지표가 없는 안정 국면입니다."
    out=[lead]; pri=lambda x:(0 if x[2]=="신용" and g.get("신용") in ("위험","주의") else 1)   # 신용이 걸리면 신용 항목을 먼저(가장 중요한 전이 신호)
    if B["hot"]: out.append("위험 구간에 든 지표는 "+", ".join(_nat_item(x[0]) for x in sorted(B["hot"],key=pri)[:3])+"입니다.")
    if B["warn"]: out.append("주의 구간에 든 지표는 "+", ".join(_nat_item(x[0]) for x in sorted(B["warn"],key=pri)[:3])+"입니다.")
    out.append(B["credit"])
    return " ".join(out)
def outlook_text(f, B=None):
    """결정적 조건부 시나리오(폴백·무키) — 점예측 없음: 임계 거리·조기경보 격상 조건·급락 전조 추적 잔여만. 문장형."""
    B=B or plain_brief(f,[])
    w=[_sent(x) for x in B["worse"] if not x.startswith("급락 전조 신호가")][:2]   # 가까운 2개(근접순 정렬)
    bt=[_sent(x) for x in B["better"]][:2]
    out=w[:]
    if bt: out.append("반대로 "+bt[0]); out+=bt[1:]
    out.append(B["note"][0])
    txt=" ".join(out)
    if len(txt)>300 and len(bt)>1: txt=" ".join(w+["반대로 "+bt[0],B["note"][0]])   # 길면 나아지는 조건 1개만
    return txt
def stance_text(f, reason=None):
    """스탠스 행 본문(라벨은 화면 배지) — 규칙표 골자 + 이유(모델 문장 또는 규칙 조건) + 덧붙임."""
    lv=f.get("stance_lv") or 1; mods=f.get("stance_mods") or []
    why=reason if reason else _because(stance_reason(f))+"."
    return f"{stance_core(f)}. {why}"+(" ("+" · ".join(mods)+")" if mods else "")

def _irx_bey(d):   # v2.26.3: ^IRX 채권등가 변환(사용자 결정 12/12) — 13주 할인율 d(%) → BEY=365d/(360−91d)(%), JS bey() 미러(연산 순서 동일)
    if d is None: return None
    x=d/100; return 365*x/(360-91*x)*100

def engine_facts(prices, fred, charts, ew, klr, gpu, obs):
    """요약 입력 팩트 — 전부 실측 + 임계 밴드 병기(임계값은 index.html 카드와 동일: HY 4.5/5.0 · 실질 1.8/2.3 · VIX 20/26 · MOVE 100/125 · 커브 0.5/0 · 순유동성 −1.2/−3).
    v2.26.3: hy_band는 FRED HY OAS 레벨만 — 신용 스프레드 카드의 'HYG 당일 −1% 격상'과 'FRED 결측 시 HYG/LQD 대체'는 카드 표시 전용(해설·스탠스·종합 미반영)."""
    p=prices or {}; Fd=fred or {}; ch=charts or {}
    def g(sym,k="price"):
        q=p.get(sym); return q.get(k) if q and q.get("ok") else None
    def fv(k): return (Fd.get(k) or {}).get("value") if isinstance(Fd.get(k),dict) else None
    def fc(k): return (Fd.get(k) or {}).get("chg") if isinstance(Fd.get(k),dict) else None
    def last(a):
        v=[x for x in (a or []) if x is not None]; return v[-1] if v else None
    def d20(a):   # 13pt/90일 시계열 → 약 20거래일 전 ≈ 3포인트 전
        v=[x for x in (a or []) if x is not None]; return round(v[-1]-v[-4],2) if len(v)>=4 else None
    _nm=lambda v: v/10 if (v is not None and v>20) else v   # JS norm() 미러 — 야후 ^TNX/^IRX가 ×10 스케일로 올 때
    tnx,irx=_nm(g("^TNX")),_irx_bey(_nm(g("^IRX")))
    curve=round(tnx-irx,2) if tnx is not None and irx is not None else None
    vix,v3=g("^VIX"),g("^VIX3M")
    spy,s50=g("SPY"),g("SPY","sma50")
    f={"ew_st":EW_WORD.get(ew.get("st"),"?")+("(위험)" if ew.get("risk") else ""),"ew_score":ew.get("score"),"ew_axis":ew.get("axisCount"),"ew_strong":ew.get("strong"),
       "ew_hits":list(ew.get("hits") or []),"ew_missing":list(((ew.get("inputs") or {}).get("missing")) or []),
       "hy":fv("hyoas"),"hy_chg1":fc("hyoas"),"hy_chg20":d20(ch.get("hyoas")),"hy_band":_band(fv("hyoas"),4.5,5.0),
       "nfci":fv("nfci"),"nfci_band":(None if fv("nfci") is None else "위험" if fv("nfci")>0.5 else "주의" if fv("nfci")>0 else "정상"),   # v2.26.3: 미러 정정 — JS fredPanel·calc_early와 같이 >0·>0.5(이전 ≥)
       "cccbb":last(ch.get("ccc_bb")),"cccbb_band":_band(last(ch.get("ccc_bb")),12,15),
       "real":fv("realrate"),"real_chg1":fc("realrate"),"real_band":_band(fv("realrate"),1.8,2.3),
       "vix":vix,"vix_chg1":g("^VIX","chg"),"vix_band":_band(vix,20,26),"vixts":round(_vts(p),2) if vix and _vts(p) else None,   # v2.26.3: 동기 비율(_vts)
       "move":g("^MOVE"),"move_chg1":g("^MOVE","chg"),"move_band":_band(g("^MOVE"),100,125),
       "tnx":tnx,"curve":curve,"curve_band":(None if curve is None else ("위험" if tnx-irx<0 else "주의" if tnx-irx<0.5 else "정상")),   # v2.26.1 미러 정정: JS curveAxis와 같이 원값·엄격 부등호
       "netliq_bn":(Fd.get("netliq") or {}).get("value") if isinstance(Fd.get("netliq"),dict) else None,
       "netliq_chg4w_bn":(Fd.get("netliq") or {}).get("chg4w") if isinstance(Fd.get("netliq"),dict) else None,
       "spy":spy,"spy_chg1":g("SPY","chg"),"spy_chg5":g("SPY","chg5"),"spy_chg20":g("SPY","chg20"),
       "spy_vs50":round((spy/s50-1)*100,1) if spy and s50 else None,"qqq_chg1":g("QQQ","chg"),
       "gpu_excluded":bool((gpu or {}).get("excluded")),"gpu_median":(gpu or {}).get("median"),
       "obs_hits":list((obs or {}).get("hits") or [])}
    f["obs_brent_chg20"]=((obs or {}).get("energy") or {}).get("brent_chg20")   # v2.26.3: 관찰 '에너지' 라벨 방향(급등/급락) 판별용 — 판정 무관
    # 순유동성: JS netLiqAxis 미러 — chg4w는 $bn 절대값, 판정은 chg4w/value*100(%) 기준 −1.2/−3
    #   [v2.24.1 정정] v2.24.0은 bn을 %로 오독해 −9.3bn(−0.16%)을 '위험'으로 판정 → 요약이 거시 카드(안정)와 모순
    f["netliq_chg4w_pct"]=round(f["netliq_chg4w_bn"]/f["netliq_bn"]*100,2) if (f["netliq_chg4w_bn"] is not None and f["netliq_bn"]) else None
    _nl=(f["netliq_chg4w_bn"]/f["netliq_bn"]*100) if f["netliq_chg4w_pct"] is not None else None   # v2.26.1 미러 정정: 반올림 전 원값으로 판정(JS netLiqAxis)
    f["netliq_band"]=_band(_nl,-1.2,-3.0,False)
    # 광범위: JS basket(SPY·QQQ)+pStatus 미러 — chg≤−5 또는 20·50일선 동시 하회=위험 · 한 선 하회=주의 · 과반 규칙
    def _pst(sym):
        q=p.get(sym)
        if not (q and q.get("ok")): return None
        if q.get("chg") is not None and q["chg"]<=-5: return "r"
        b20=bool(q.get("sma20") and q["price"]<q["sma20"]); b50=bool(q.get("sma50") and q["price"]<q["sma50"])
        return "r" if (b20 and b50) else "a" if (b20 or b50) else "g"
    _sts=[x for x in (_pst("SPY"),_pst("QQQ")) if x]
    if _sts:
        _r=_sts.count("r"); _n=len(_sts)
        f["broad_band"]="위험" if _r>_n/2 else "주의" if (_r+_sts.count("a"))>_n/2 else "정상"
    else: f["broad_band"]=None
    # VIX: JS vixAxis 미러 — 기간구조(VIX/VIX3M) ≥1.02면 한 단계 격상
    if f["vix_band"] and vix and (_vts(p) or 0)>=1.02:   # v2.26.1 미러 정정: 반올림 전 비율(JS vixAxis) · v2.26.3: 동기 비율(_vts)
        f["vix_band"]={"정상":"주의","주의":"위험","위험":"위험"}[f["vix_band"]]
    # CCC-BB: JS refTrend 미러 — 레벨 12/15 + 최근 6포인트 확대 추세면 최소 주의
    _cv=[x for x in (ch.get("ccc_bb") or []) if x is not None]
    if len(_cv)>=2 and f["cccbb_band"]=="정상":
        _w=_cv[-6:]; _eps=abs(_cv[-1])*0.003 or 1e-6
        if (_w[-1]-_w[0])>=_eps: f["cccbb_band"]="주의"; f["cccbb_trend"]="확대"   # v2.26.3: 미러 정정 — JS refTrend(|dir|≥eps ∧ dir>0)와 같이 ≥
    f["_fv"]=3   # 팩트 스키마 버전 — 밴드 정의 변경 시 증가(구버전 기준일과의 밴드 비교 생략) · 3 = 커브 3M 채권등가(v2.26.3)
    ents=[e for e in ((klr or {}).get("entries") or []) if e.get("status") in ("추적중","60미적중·90추적")]
    if ents:
        e=ents[-1]; f["klr"]={"entry":e.get("entry_date"),"td":e.get("td"),"min_spx":e.get("min_spx_pct"),"max_hy_bp":e.get("max_hy_bp"),"left":max(0,(90 if (e.get("td") or 0)>60 else 60)-(e.get("td") or 0)),"status":e.get("status"),   # v2.26.3: left = 60미적중·90추적(td>60)이면 90 기준 잔여(이전 0 고정)
                              "spx_now":e.get("spx_now_pct"),"hy_now_bp":e.get("hy_now_bp")}
    else: f["klr"]=None
    # ---- v2.25.0 진단·시나리오·스탠스 입력 — 전부 기존 판정·임계에서 파생(새 문턱 없음·T3 무관). 거리 부호: + = 임계까지 여유, − = 이미 초과
    def _worst(*bs):
        bs=[b for b in bs if b]
        return "위험" if "위험" in bs else "주의" if "주의" in bs else ("정상" if bs else None)
    f["grp"]={"신용":_worst(f["hy_band"],f["cccbb_band"],f["nfci_band"]),"금리":_worst(f["real_band"],f["move_band"],f["curve_band"]),
              "변동성":f["vix_band"],"추세":f["broad_band"],"유동성":f["netliq_band"]}
    f["drivers"]=[k for k,v in f["grp"].items() if v=="위험"]; f["watch"]=[k for k,v in f["grp"].items() if v=="주의"]; f["calm"]=[k for k,v in f["grp"].items() if v=="정상"]
    def _to(v,t): return None if v is None else round(t-v,2)
    f["vix_to_warn"]=_to(vix,20); f["vix_to_danger"]=_to(vix,26)
    f["hy_to_warn_bp"]=None if f["hy"] is None else round((4.5-f["hy"])*100); f["hy_to_danger_bp"]=None if f["hy"] is None else round((5.0-f["hy"])*100)
    f["real_to_warn"]=_to(f["real"],1.8); f["real_to_danger"]=_to(f["real"],2.3); f["move_to_warn"]=_to(f["move"],100)
    f["spy_to_sma50_pct"]=round((s50/spy-1)*100,1) if (spy and s50) else None   # 50일선 회복에 필요한 상승률 — v2.26.1 정정: −spy_vs50이 아니라 s50/spy−1(−6.0% 아래 → +6.4% 필요)
    f["ew_strong_need"]=max(0,3-(ew.get("strong") or 0)); f["ew_axis_need"]=max(0,3-(ew.get("axisCount") or 0))   # '위험'(3축·3점·강한3)까지
    _st=(klr or {}).get("stats") or {}; f["klr_n"]=_st.get("n",0); f["klr_hit60"]=_st.get("hit60",0)
    if f.get("klr"):
        k=f["klr"]
        k["spx_to_hit"]=None if k.get("spx_now") is None else round(-10-k["spx_now"],2)     # 적중(SPX −10%)까지 추가 하락 필요폭(%p)
        k["hy_to_hit_bp"]=None if k.get("hy_now_bp") is None else round(150-k["hy_now_bp"])
    f["stance_lv"],f["stance_lab"],f["stance_mods"]=stance_level(f)
    return f

SIG={"vix":2.0,"hy":0.10,"move":8.0,"real":0.10,"tnx":0.10,"curve":0.15,"cccbb":0.5,"nfci":0.10}   # 유의 변화 문턱(수치 지표)
def facts_delta(base, cur):
    """전일 기준(base) 대비 유의 변화 목록 — 판정·밴드 전환은 항상 유의, 수치는 SIG 문턱. 비면 '유의 변화 없음'."""
    if not base: return []
    out=[]
    def num(k,label,fmt,thr,unit=""):
        a,b=base.get(k),cur.get(k)
        if a is None or b is None: return
        d=b-a
        if abs(d)<thr: return
        out.append(f"{label} {fmt%a}→{fmt%b}{unit}({'+' if d>=0 else ''}{fmt%d})")
    if base.get("ew_st")!=cur.get("ew_st") or base.get("ew_score")!=cur.get("ew_score"):
        out.append(f"조기경보 {base.get('ew_st')} {base.get('ew_score')}점→{cur.get('ew_st')} {cur.get('ew_score')}점")
    for k,label in (("hy_band","HY 밴드"),("real_band","실질10Y 밴드"),("vix_band","VIX 밴드"),("move_band","MOVE 밴드"),("curve_band","커브 밴드"),
                    ("netliq_band","순유동성 밴드"),("broad_band","SPY 50일선 밴드"),("nfci_band","NFCI 밴드"),("cccbb_band","CCC-BB 밴드")):
        if base.get(k) and cur.get(k) and base[k]!=cur[k]: out.append(f"{label} {base[k]}→{cur[k]}")
    num("vix","VIX","%.2f",SIG["vix"]); num("hy","HY OAS","%.2f",SIG["hy"],"%"); num("move","MOVE","%.2f",SIG["move"])
    num("real","실질10Y","%.2f",SIG["real"],"%"); num("tnx","10Y","%.2f",SIG["tnx"],"%"); num("curve","10Y−3M","%.2f",SIG["curve"],"%p")
    num("cccbb","CCC−BB","%.2f",SIG["cccbb"],"%p"); num("nfci","NFCI","%.3f",SIG["nfci"])
    if cur.get("spy_chg1") is not None and abs(cur["spy_chg1"])>=1.0: out.append(f"SPY 당일 {cur['spy_chg1']:+.2f}%")
    if set(base.get("ew_missing") or [])!=set(cur.get("ew_missing") or []): out.append(f"입력 결측 {len(base.get('ew_missing') or [])}→{len(cur.get('ew_missing') or [])}종")
    if bool(base.get("gpu_excluded"))!=bool(cur.get("gpu_excluded")): out.append("GPU 앵커 판정 "+("제외 진입" if cur.get("gpu_excluded") else "복귀"))
    if set(base.get("obs_hits") or [])!=set(cur.get("obs_hits") or []): out.append("관찰 트리거 "+(",".join(cur.get("obs_hits") or []) or "없음"))
    bk,ck=(base.get("klr") or {}),(cur.get("klr") or {})
    if bk.get("status")!=ck.get("status") or (bk and ck and bk.get("min_spx")!=ck.get("min_spx")):
        out.append(f"KLR {ck.get('entry')}건 {ck.get('td')}td 최저 {ck.get('min_spx')}%" if ck else "KLR 추적 종결")
    return out

def regime_text(f):
    """결정적 레짐 설명(폴백·무키) — 판정·임계 거리·KLR·결측만 나열."""
    parts=[f"조기경보 {f['ew_st']} {f['ew_score']}점·{f['ew_axis']}축"]
    if f.get("hy") is not None: parts.append(f"HY {f['hy']:.2f}%({f['hy_band']}·위험선 5.0)")
    if f.get("real") is not None: parts.append(f"실질10Y {f['real']:.2f}%({f['real_band']}·위험선 2.3)")
    if f.get("move") is not None: parts.append(f"MOVE {f['move']:.2f}({f['move_band']})")
    if f.get("vix") is not None: parts.append(f"VIX {f['vix']:.2f}({f['vix_band']})")
    if f.get("curve") is not None: parts.append(f"10Y−3M {f['curve']:+.2f}%p({f['curve_band']})")
    if f.get("spy_vs50") is not None: parts.append(f"SPY 50일선 대비 {f['spy_vs50']:+.1f}%")
    if f.get("klr"): k=f["klr"]; parts.append(f"KLR {k['entry']} 진입 {k['td']}/60td 최저 {k['min_spx']}%")
    if f.get("gpu_excluded"): parts.append("GPU 앵커 판정 제외(수집 중단)")
    if f.get("ew_missing"): parts.append(f"입력 결측 {len(f['ew_missing'])}종")
    return " · ".join(parts)

_NUM=re.compile(r"\d+(?:[.,]\d+)?")
THRESH_NUMS={4.5,5.0,0.0,0.5,12.0,15.0,1.8,2.3,20.0,26.0,0.95,1.02,100.0,125.0,1.2,3.0,60.0,30.0,40.0,90.0,10.0,150.0,50.0,200.0,
             2.5,45.0,110.0,145.0,0.3,0.7,1.5,97.0,38.0}   # 카드 임계·KLR 규칙 상수 · v2.26.3: 누락 9개 추가(경계 2.5·VIX 항복권/시장 폭 45·VVIX 110·SKEW 145·NFCI 신용서브 0.3·DXY 0.7·사모대출 5d 1.5·고점권 97%·CAPE 38), 관찰 전용 1550 제거(팩트에 없음) — 0·3·5·10·12는 부호 대조의 소수 표기(−3.0% 등) 허용용으로 유지
# v2.26.1: 지수·기간 '이름' 속 숫자(S&P 500의 500, 50일 평균선의 50 …)는 실측값이 아니므로 숫자 검증 전에 지움 — 12/12 첫 사이클 오탐('실측 외 숫자 500') 정정
_NAME_NUM=re.compile(r"S&P\s?500|나스닥\s?100|러셀\s?2000|(?:5|20|50|100|200)일\s?(?:이동)?(?:평균선|선)|(?:2|5|10|30)년(?:물)?|3개월(?:물)?|H100|B200|(?:60|90)거래일|4주")
# v2.26.1: 사람이 읽는 해설에 남으면 안 되는 내부 표기(nomd가 '_'를 지운 뒤에도 남는 토큰 기준)
_JARGON=re.compile(r"(?<![A-Za-z])(?:td|bp|KLR|grp|drivers|calm|band)(?![A-Za-z])|밴드|n\s?=\s?\d")
def _nums_in(t):
    out=set()
    for m in _NUM.findall(t or ""):
        try: out.add(float(m.replace(",","")))
        except ValueError: pass
    return out
def _snums_in(t):
    """v2.26.3: 부호 대조용 — [(부호 반영 값, 부호 명시 여부, 정수 표기 여부)]. 부호 = 숫자 바로 앞 +·-·− 이고 그 앞 글자가 영숫자·한글이 아닐 때만(10Y−3M·날짜 하이픈 제외)."""
    t=t or ""; out=[]
    for m in _NUM.finditer(t):
        try: a=float(m.group(0).replace(",",""))
        except ValueError: continue
        i=m.start(); s=t[i-1:i]; s2=t[i-2:i-1] if i>=2 else ""
        sg=(-1 if s in "-−" else 1) if (s and s in "+-−" and not s2.isalnum()) else 0
        out.append((a*(sg or 1),sg!=0,re.fullmatch(r"\d+",m.group(0)) is not None))
    return out
# v2.26.3: 방향 모순 — '−6.0% 반등'·'+2% 하락'처럼 부호와 서술 방향이 어긋난 문장(12/12 라이브 'SPX -6.0% 반등' 통과 사례)
_DIR_BAD=re.compile(r"(?<![0-9A-Za-z가-힣])[-−]\d+(?:[.,]\d+)?\s?(?:%p|%|포인트)?\s?(?:반등|상승(?!률)|회복|오르|올라)|(?<![0-9A-Za-z가-힣])\+\d+(?:[.,]\d+)?\s?(?:%p|%|포인트)?\s?(?:하락(?!률)|급락|떨어|내려|내리)")
def validate_summary(text, facts_txt, f, require_num=False, kind=None):
    """모델 출력 기계 검증 — 위반 사유 문자열, 통과 None.
    ① 실측·변화목록·브리핑·임계 상수에 없는 숫자(수치 비교 · 19.5↔19.50 동일 취급 · 지수·기간 이름 속 숫자 제외) ② 변화행 숫자 인용 필수 ③ '정상' 밴드 지표에 악화 서술 ④ 마크다운 ⑤ 내부 표기(v2.26.1)
    ⑥ v2.26.3: 부호 붙은 숫자는 부호까지 실측과 대조(임계 상수·정수 0~12 표기는 부호 무관) · '−x% 반등'·'+x% 하락' 방향 모순 거부
    kind: diag='정상' 영역에 악화 서술 거부 · outlook=단정어 거부·조건부 필수·원장 n<5면 유보 문장 필수 · stance=라벨로 시작 금지·매매 지시 거부"""
    if not text or re.search(r"[#*`]",text): return "형식"
    if require_num and not re.search(r"\d",text): return "숫자 없음"
    j=_JARGON.search(text)
    if j: return "내부 표기 "+j.group(0)
    if len(text)>320: return "길이 초과"
    allowed=_nums_in(facts_txt)|THRESH_NUMS
    bad=[n for n in _nums_in(_NAME_NUM.sub(" ",text)) if not any(abs(n-a)<0.006 for a in allowed) and not (n==int(n) and 0<=n<=12)]
    if bad: return "실측 외 숫자 "+",".join(f"{b:g}" for b in bad[:3])
    sp=[v for v,_,_ in _snums_in(facts_txt)]   # v2.26.3: 부호 있는 허용 풀(부호 없는 실측 = 양수)
    sbad=[v for v,sg,lit in _snums_in(_NAME_NUM.sub(" ",text)) if sg and not (lit and abs(v)<=12) and not any(abs(abs(v)-a)<0.006 for a in THRESH_NUMS) and not any(abs(v-x)<0.006 for x in sp)]
    if sbad: return "부호 불일치 "+",".join(f"{x:+g}" for x in sbad[:3])
    if _DIR_BAD.search(text): return "방향 모순"
    if f.get("hy_band")=="정상" and re.search(r"스프레드\s*(확대|급등|상승)|신용\s*경색|신용경색",text): return "HY 모순"
    if f.get("vix_band")=="정상" and re.search(r"변동성\s*(급등|폭발)|공포\s*(구간|확산|장세)",text): return "VIX 모순"
    if f.get("real_band")=="정상" and re.search(r"실질금리\s*(급등|고공)",text): return "실질금리 모순"
    g=f.get("grp") or {}
    if kind=="diag":
        if g.get("신용")=="정상" and re.search(r"신용\s*(악화|경색|스트레스)|신용\s*전이\s*(발생|진행|확산|시작)",text): return "신용 모순"
        if g.get("유동성")=="정상" and re.search(r"유동성\s*(위축|악화|경색|고갈)",text): return "유동성 모순"
        if g.get("추세")=="정상" and re.search(r"추세\s*(붕괴|이탈|약세)",text): return "추세 모순"
    if kind=="outlook":
        if re.search(r"확실|반드시|틀림없|필연|불가피",text): return "단정 표현"
        if not re.search(r"면|시|경우|조건",text): return "조건부 아님"
        if (f.get("klr_n") or 0)<5 and not re.search(r"유보|이르|이릅|섣부",text): return "원장 유보 누락"
    if kind=="stance":   # 모델 출력은 '이유 문장'만 — 골자·덧붙임은 엔진(stance_text)이 붙이고 라벨은 화면 배지
        if not text or re.match(r"(스탠스|대응)\s*[:：\-—]?",text): return "스탠스 라벨 불일치"
        if re.search(r"(매수|매도|진입|청산)\s*하(라|세요|십시오|시기)|추천|권유|종목",text): return "매매 지시"
        if re.search(r"필요가\s*(크|있)|대비(할|해야)|줄여야|늘려야|낮춰야|높여야|(해야|하셔야)\s*합니다",text): return "근거 밖 결론"
        if len(text)>160: return "스탠스 근거 과장"
    return None
def validate_interp(text, f, row=None):
    """v2.26.5 해석 문장 검증 — 위반 사유, 통과 None. 숫자 0개(지수·기간 이름 속 숫자 제외) · 12~140자 · 단정·매매 지시·권고 거부
    + 기존 형식·내부 표기·'정상' 밴드 모순(validate_summary kind=diag 규칙을 모든 행에 적용)."""
    if not text: return "빈 문장"
    if re.search(r"\d",_NAME_NUM.sub(" ",text)): return "숫자 포함"
    if len(text)<12: return "너무 짧음"
    if len(text)>140: return "길이 초과"
    if re.search(r"확실|반드시|틀림없|필연|불가피",text): return "단정 표현"
    if re.search(r"(매수|매도|진입|청산)\s*하(라|세요|십시오|시기)|추천|권유|종목",text): return "매매 지시"
    if re.search(r"(해야|하셔야)\s*합니다|줄여야|늘려야|낮춰야|높여야|필요가\s*(크|있)",text): return "권고"
    return validate_summary(text,"",f,kind="diag")

def summarize_engine(prev, prices, fred, charts, ew, klr, gpu, obs, news):
    f=engine_facts(prices,fred,charts,ew,klr,gpu,obs)
    ps=((prev or {}).get("summary") or {}) if isinstance((prev or {}).get("summary"),dict) else {}
    today=datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d")   # KST 일자(사용자 시간대) — '전일'의 정의
    base=ps.get("_base") if isinstance(ps.get("_base"),dict) else None
    tod=ps.get("_today") if isinstance(ps.get("_today"),dict) else None
    if tod and tod.get("d")!=today: base=tod          # 날짜 바뀜 → 어제 마지막 팩트가 오늘의 비교 기준
    if not base: base={"d":today,"f":f}                # 첫 가동: 오늘 첫 팩트 기준(전일 비교는 내일부터)
    tod={"d":today,"f":f}
    if (base.get("f") or {}).get("_fv")!=f.get("_fv"):   # 밴드 정의가 다른 구버전 기준일 → 밴드 전환 비교 생략(가짜 '변화' 방지)
        base={"d":base.get("d"),"f":{**(base.get("f") or {}),**{k:None for k in ("netliq_band","broad_band","vix_band","cccbb_band","curve","curve_band")}}}
    deltas=facts_delta(base.get("f"),f)
    B=plain_brief(f,deltas,base.get("d"),base.get("f")); brief=brief_text(B,f,base.get("d"))   # v2.26.1 자연어 브리핑(모델 입력 + 폴백 재료)
    geo_titles=[it["title"] for k in ("macro","flow") for it in (news or {}).get(k,[]) if it.get("geo")][:2]
    delta_key=hashlib.sha1(("|".join(deltas)+"|"+str(base.get("d"))+"|pv"+str(SUM_PV)).encode("utf-8")).hexdigest()[:10]
    rk={k:f.get(k) for k in ("ew_st","hy_band","real_band","vix_band","move_band","curve_band","netliq_band","broad_band","gpu_excluded","obs_hits","stance_lv")}
    regime_key=hashlib.sha1((json.dumps(rk,ensure_ascii=False,sort_keys=True)+today+"|pv"+str(SUM_PV)).encode("utf-8")).hexdigest()[:10]
    src=dict(ps.get("_src") or {}) if isinstance(ps.get("_src"),dict) else {}
    # v2.26.5(composite#13-③): 사실(숫자) 문장 = 엔진 템플릿, 매 사이클 최신 실측으로 다시 씀 · 모델 = 행 뒤 해석 한 문장(숫자 0개) · 대응 행 = 엔진 전용(규칙표 결과)
    eng={"change":change_text(deltas,base.get("d")) if deltas else "어제와 비교해 눈에 띄는 변화는 없습니다 (기준 "+str(base.get("d"))+")",
         "regime":diag_text(f,B),"outlook":outlook_text(f,B),"stance":stance_text(f)}
    rows=(["change"] if deltas else [])+["regime","outlook"]
    pint=ps.get("_int") if isinstance(ps.get("_int"),dict) and ps.get("_pv")==SUM_PV else {}
    interp={"change":None,"regime":None,"outlook":None}; val={}; llm=ps.get("_llm")   # val = 행별 검증 실패 사유(data.json summary._val)
    for r in rows:   # 같은 변화 집합(변화 행) · 같은 레짐·일자(시장·전망 행)면 채택된 해석 재사용(호출 절약·문장 안정 — 숫자가 없어 값이 움직여도 유효)
        same=(ps.get("_delta_key")==delta_key) if r=="change" else (ps.get("_regime_key")==regime_key)
        if same and pint.get(r): interp[r]=pint[r]
    tk=delta_key+"|"+regime_key; tries=ps.get("_tries") if isinstance(ps.get("_tries"),dict) and ps["_tries"].get("k")==tk else {"k":tk,"n":0}
    need=[r for r in rows if interp[r] is None]
    if APIKEY and need and tries["n"]<3:   # 같은 키에서 최대 3회(채택 안 된 행만 다시)
        tries={"k":tk,"n":tries["n"]+1}
        s=claude(interp_prompt(f,brief,eng,need),max_tokens=500,effort="medium",timeout=150)
        llm=dict(CLAUDE_LAST) or None
        if s:
            got={}
            for l in s.split("\n"):
                m=_INT_LINE.match(nomd(l))
                if m: got.setdefault({"변화":"change","시장":"regime","전망":"outlook"}[m.group(1)],m.group(2).strip())
            for r in need:
                v=validate_interp(got.get(r),f,r) if r in got else "행 누락"
                val[r]=v
                if v is None: interp[r]=got[r]
            if any(val.values()): print("[summary] 해석 검증 실패 → 그 행은 사실 문장만:",{k:v for k,v in val.items() if v})
        elif llm: print("[summary] 모델 호출 실패 → 사실 문장만:",llm)
    geo=(" (뉴스 기준) "+(geo_titles[0] if len(geo_titles[0])<=80 else geo_titles[0][:79]+"…")) if geo_titles else ""
    out={}
    for r in ("change","regime","outlook","stance"):
        out[r]=eng[r]+((" "+interp[r]) if interp.get(r) else "")+(geo if r=="regime" else "")
        src[r]="claude" if interp.get(r) else "engine"
    by="claude" if "claude" in src.values() else "engine"
    return {"text":"\n".join(out[r] for r in ("change","regime","outlook","stance")),**out,
            "stance_lv":f.get("stance_lv"),"stance_lab":f.get("stance_lab"),"by":by,"base_d":base.get("d"),
            "_eng":eng,"_int":interp,"_geo":geo,
            "_base":base,"_today":tod,"_delta_key":delta_key,"_regime_key":regime_key,"_deltas":deltas[:12],"_src":src,"_val":val,"_pv":SUM_PV,"_llm":llm,
            "_tries":tries,"_val_last":({**{k:v for k,v in val.items() if v},"ts":datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")} if any(val.values()) else ps.get("_val_last"))}

# ---- FRED 유동성·시스템 스트레스 (선행지표)
FRED_SERIES = {
    "nfci":      "NFCI",          # 금융상황지수 (양수=긴축)
    "nfcicredit":"NFCICREDIT",    # 신용 서브지수 (조기경보)
    "hyoas":     "BAMLH0A0HYM2",  # HY 옵션조정스프레드 (%)
    "sofr":      "SOFR",          # 레포 금리
    "iorb":      "IORB",          # 지준부리금리
    # 구조적 버블 압력 (분기/월간, 느림)
    "dsr":       "TDSP",          # 가계 부채상환비율 (%)
    "hhdebt":    "HDTGPDUSQ163N", # 가계부채/GDP (%)
    "ffr":       "DFF",           # 연방기금금리 (%)
    "realrate":  "DFII10",        # 10Y 실질금리(TIPS) — AI 밸류에이션 동인
}
def fred_latest(series_id):
    if not FRED_KEY: return None
    url=("https://api.stlouisfed.org/fred/series/observations?series_id="+series_id+
         "&api_key="+FRED_KEY+"&file_type=json&sort_order=desc&limit=8")
    try:
        raw=get(url)
        if raw is None: return None
        obs=json.loads(raw).get("observations",[])
        vals=[(o["date"],float(o["value"])) for o in obs if o["value"] not in (".","")]
        if not vals: return None
        date,latest=vals[0]
        prev=vals[1][1] if len(vals)>1 else None
        return {"date":date,"value":round(latest,3),
                "prev":round(prev,3) if prev is not None else None,
                "chg":round(latest-prev,3) if prev is not None else None}
    except Exception:
        return None

def fetch_cape():
    # 실러 CAPE — multpl.com 스크래이핑 시도 (403 차단 잦음 → 실패 시 수동값 사용)
    for url in ["https://www.multpl.com/shiller-pe/table/by-month",
                "https://www.multpl.com/shiller-pe"]:
        try:
            raw=get(url, headers={"User-Agent":"Mozilla/5.0 (research)"})
            if not raw: continue
            m=re.search(r'Current Shiller PE Ratio[^0-9]*([0-9]+\.[0-9]+)', raw)
            if m: return round(float(m.group(1)),2)
        except Exception:
            continue
    return None

def fred_obs(series_id, limit=70):
    if not FRED_KEY: return None
    url=("https://api.stlouisfed.org/fred/series/observations?series_id="+series_id+
         "&api_key="+FRED_KEY+"&file_type=json&sort_order=desc&limit="+str(limit))
    try:
        raw=get(url)
        if raw is None: return None
        obs=json.loads(raw).get("observations",[])
        out=[(o["date"],float(o["value"])) for o in obs if o["value"] not in (".","")]
        return out or None
    except Exception:
        return None

def _asof(obs, target):
    for d,v in obs:
        if d<=target: return v
    return obs[-1][1] if obs else None

def _sofr_iorb_bp(sofr_date, sofr_val, iorb_desc, max_gap=3):
    # v2.26.3: SOFR 관측일 기준 IORB as-of 조인(iorb_desc 최신순·SOFR일 뒤 IORB 무시·공백 3일 초과/창 밖=None) — 최신값끼리 빼면 정책금리 변경일 ±25bp 가짜 스프레드
    for d,v in (iorb_desc or []):
        if d<=sofr_date:
            gap=(datetime.strptime(sofr_date,"%Y-%m-%d")-datetime.strptime(d,"%Y-%m-%d")).days
            return round((sofr_val-v)*100,1) if gap<=max_gap else None
    return None

def fetch_netliq():
    # 순유동성[$bn] = WALCL(백만)/1000 - WTREGEN(백만)/1000 - RRPONTSYD(십억), 날짜 as-of 조인
    if not FRED_KEY: return None
    wal=fred_obs("WALCL",70); tga=fred_obs("WTREGEN",70); rrp=fred_obs("RRPONTSYD",70)
    if not (wal and tga and rrp): return None
    def nl(t):
        w=_asof(wal,t); x=_asof(tga,t); r=_asof(rrp,t)
        if w is None or x is None or r is None: return None
        return w/1000.0 - x/1000.0 - r   # WALCL·WTREGEN은 백만→십억, RRP는 이미 십억
    anchor=wal[0][0]
    import datetime
    d0=datetime.date.fromisoformat(anchor)
    d4=(d0-datetime.timedelta(days=28)).isoformat()
    now=nl(anchor); prev=nl(d4)
    if now is None: return None
    return {"value":round(now,1),"chg4w":round(now-prev,1) if prev is not None else None,"asof":anchor}

def ecb_obs(flow_key, n=24):
    # ECB Data Portal CSV → (기간, 값) 최신순. 값 단위는 시리즈 원단위(M2 잔액은 €백만).
    url=("https://data-api.ecb.europa.eu/service/data/"+flow_key+
         "?format=csvdata&lastNObservations="+str(n))
    try:
        raw=get(url)
        if not raw: return None
        lines=raw.strip().split("\n")
        if len(lines)<2: return None
        hdr=[h.strip() for h in lines[0].split(",")]
        ti=hdr.index("TIME_PERIOD"); vi=hdr.index("OBS_VALUE")
        out=[]
        for ln in lines[1:]:
            c=ln.split(",")
            if len(c)<=max(ti,vi): continue
            try: out.append((c[ti].strip(), float(c[vi])))
            except Exception: continue
        out.sort(reverse=True)
        return out or None
    except Exception:
        return None

def _norm_month(p):
    p=p.replace("M","-")                      # 2026M04 → 2026-04
    return (p+"-28") if len(p)==7 else p       # 월간을 월말 날짜로 (문자열 _asof 호환)

def fetch_g2_m2():
    # 글로벌 M2(선진권 실측) = 미국 M2(FRED WM2NS, $bn) + 유로존 M2(ECB BSI M20, €백만→$).
    # 미국 주간·유로존 월간 혼합, 시차 ~1개월. 환율 DEXUSEU(USD/EUR).
    # 중국·일본은 최신 무료 API가 없어(IMF/FRED 시차·동결) 제외 — 설명/주석 참조.
    if not FRED_KEY: return None
    us = fred_obs("WM2NS", 70)                                  # [(date,$bn)] 주간 최신순
    eu = ecb_obs("BSI/M.U2.Y.V.M20.X.1.U2.2300.Z01.E", 24)     # [(YYYY-MM,€백만)] 월간 최신순
    fx = fred_obs("DEXUSEU", 220)                               # [(date,USD/EUR)] 일간
    if not (us and eu and fx): return None
    import datetime
    eu=[(_norm_month(p), v) for p,v in eu]
    anchor=us[0][0]
    d0=datetime.date.fromisoformat(anchor)
    def back(n): return (d0 - datetime.timedelta(days=n)).isoformat()
    def total(t):                                              # 해당 시점 미국+유로존 합 ($T)
        u=_asof(us,t); e=_asof(eu,t); x=_asof(fx,t)
        if u is None or e is None or x is None or x==0: return None
        return (u + (e/1000.0)*x) / 1000.0                     # e/1000=€bn, ×x=$bn, +u, /1000=$T
    now=total(anchor)
    if now is None: return None
    p13=total(back(91))
    un,uo=_asof(us,anchor),_asof(us,back(91))
    en,eo=_asof(eu,anchor),_asof(eu,back(91))
    xn=_asof(fx,anchor)
    series=[]
    for k in range(12,-1,-1):
        tv=total(back(k*7)); series.append(round(tv,2) if tv is not None else None)
    return {"value": round(now,2), "series": series,
            "chg13w": round((now/p13-1)*100,2) if p13 else None,
            "us_chg13w": round((un/uo-1)*100,2) if (un and uo) else None,
            "eu_chg13w": round((en/eo-1)*100,2) if (en and eo) else None,
            "us_t": round(un/1000.0,2) if un else None,
            "eu_t": round((en/1000.0)*xn/1000.0,2) if (en and xn) else None,
            "asof": anchor, "eu_asof": eu[0][0]}

def cape_adjust(fred, prices, now=None):
    """v2.26.0 T1: 수동 CAPE를 현재 주가로 조정 — CAPE ∝ 가격(분모 10년 실질이익은 월 단위로 느림). 스크래핑 성공(cape_manual=False)이면 원값 유지.
    v2.26.3: 수동값 = CAPE_MANUAL × (SPY/기준일 종가) ÷ (1+CAPE_E10_GROWTH)^(경과일/365.25) — E10 성장 보정은 [추정] · cape_asof·cape_age_d·cape_stale(>45일) 동봉.
    ECY(초과 CAPE 수익률, Shiller 2020) = 100/CAPE − 실질10Y(TIPS·DFII10) [%p] — 음수면 주식 기대 실질수익이 무위험 실질금리보다 낮음(버블 수치화)."""
    if not (isinstance(fred,dict) and fred.get("ok")): return
    q=(prices or {}).get("SPY") or {}
    spy=q.get("price") if q.get("ok") else None
    if fred.get("cape_manual") and fred.get("cape") is not None:
        age=((now or datetime.now(timezone.utc)).date()-datetime.strptime(CAPE_MANUAL_DATE,"%Y-%m-%d").date()).days   # v2.26.3: 기준일 경과일(일 단위 비례)
        fred["cape_asof"]=CAPE_MANUAL_DATE; fred["cape_age_d"]=age; fred["cape_stale"]=age>CAPE_STALE_D
        if spy:
            g=(1+CAPE_E10_GROWTH)**(max(age,0)/365.25)   # v2.26.3: E10 분모 성장 보정(사용자 결정③ · 추정)
            fred["cape_raw"]=fred["cape"]
            fred["cape_adj_pct"]=round((spy/CAPE_MANUAL_REF_SPY-1)*100,1)
            fred["cape_e10_pct"]=round((g-1)*100,1)
            fred["cape"]=round(fred["cape"]*spy/CAPE_MANUAL_REF_SPY/g,1)
    rr=(fred.get("realrate") or {}).get("value") if isinstance(fred.get("realrate"),dict) else None
    fred["ecy"]=round(100/fred["cape"]-rr,2) if (fred.get("cape") and rr is not None) else None

def fetch_fred():
    if not FRED_KEY:
        return {"ok":False,"note":"FRED_API_KEY 미설정"}
    out={"ok":True}
    for k,sid in FRED_SERIES.items():
        out[k]=fred_latest(sid); time.sleep(0.2)
    # SOFR-IORB 스프레드 (레포 경색 근사, bp)
    try:
        if out.get("sofr") and out.get("iorb"):
            # v2.26.3: IORB는 SOFR 관측일 as-of(FRED IORB는 미래일까지 선공표 → 최신값끼리 빼면 FOMC 직후 ±25bp 가짜 값), 조인 실패=None(결측)
            out["sofr_iorb"]=_sofr_iorb_bp(out["sofr"]["date"],out["sofr"]["value"],fred_obs("IORB",30) or [(out["iorb"]["date"],out["iorb"]["value"])])  # bp
    except Exception:
        out["sofr_iorb"]=None
    # 실러 CAPE (스크래이핑 시도 → 실패 시 수동값)
    _cape=fetch_cape()
    out["cape"]=_cape if _cape is not None else CAPE_MANUAL
    out["cape_manual"]=(_cape is None)
    out["netliq"]=fetch_netliq()
    out["gm2"]=fetch_g2_m2()
    return out

# ---- 차트용 과거 시계열 (B: 과거 90일, 주간 다운샘플)
def fetch_series_yahoo(sym, points=13):
    url=f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=3mo&interval=1d"
    try:
        j=json.loads(get(url)); res=j["chart"]["result"][0]
        closes=_yahoo_closes(res,res.get("meta") or {})   # v2.26.1: 마지막 봉 null 보정
        if not closes: return None
        if len(closes)<=points: return [round(c,2) for c in closes]
        step=len(closes)/points
        out=[round(closes[min(int(i*step),len(closes)-1)],2) for i in range(points)]
        out[-1]=round(closes[-1],2)
        return out
    except Exception:
        return None

def fred_series(series_id, points=13):
    if not FRED_KEY: return None
    url=("https://api.stlouisfed.org/fred/series/observations?series_id="+series_id+
         "&api_key="+FRED_KEY+"&file_type=json&sort_order=desc&limit=120")
    try:
        raw=get(url)
        if raw is None: return None
        obs=json.loads(raw).get("observations",[])
        vals=[float(o["value"]) for o in obs if o["value"] not in (".","")]
        if not vals: return None
        vals=vals[::-1]
        if len(vals)<=points: return [round(v,3) for v in vals]
        step=len(vals)/points
        out=[round(vals[min(int(i*step),len(vals)-1)],3) for i in range(points)]
        out[-1]=round(vals[-1],3)
        return out
    except Exception:
        return None

# ── 구조 취약성 패널 (표시 전용 · 판정 미반영) ───────────────────────────
def fred_series_dated(series_id, limit=1000):
    """FRED 원시 시계열 (날짜 포함, asc 정렬). 커브 재정상화 경과월·GDP 최신값용"""
    if not FRED_KEY: return None
    url=("https://api.stlouisfed.org/fred/series/observations?series_id="+series_id+
         "&api_key="+FRED_KEY+"&file_type=json&sort_order=desc&limit="+str(limit))
    try:
        raw=get(url)
        if raw is None: return None
        obs=json.loads(raw).get("observations",[])
        out=[(o["date"],float(o["value"])) for o in obs if o["value"] not in (".","")]
        return out[::-1] or None
    except Exception:
        return None

def fred_sofr_iorb_series(points=13):
    # v2.26.3: SOFR−IORB 차트[bp] — 관측 120개 인덱스 zip(SOFR 영업일·IORB 달력일로 창이 달라 가짜 −24~−28bp) 대신 SOFR 관측일마다 IORB as-of 조인 후 fred_series와 같은 다운샘플
    try:
        sofr=fred_series_dated("SOFR",120); iorb=fred_series_dated("IORB",200)
        if not (sofr and iorb): return None
        iorb=iorb[::-1]
        vals=[x for x in (_sofr_iorb_bp(d,v,iorb) for d,v in sofr) if x is not None]
        if not vals: return None
        if len(vals)<=points: return vals
        step=len(vals)/points
        out=[vals[min(int(i*step),len(vals)-1)] for i in range(points)]
        out[-1]=vals[-1]
        return out
    except Exception:
        return None

FINRA_HTML_HEADERS={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9"}

def _parse_margin(html):
    """FINRA 표 텍스트에서 최신월 debit balance 추출 (내림차순 표라 첫 매치=최신)"""
    txt=re.sub(r"<[^>]+>"," ",html); txt=re.sub(r"\s+"," ",txt)
    m=re.search(r"((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[\s\-\.]{0,2}(?:20)?\d{2})\s*\$?\s*([\d,]{7,11})", txt)
    if m:
        val=int(m.group(2).replace(",",""))
        if 200_000<=val<=5_000_000: return val, m.group(1).strip()   # $200B~$5T sanity ($M 단위)
    return None,None

def fetch_finra_margin():
    """FINRA 마진부채 최신월 ($M). ①FINRA 직접 ②웨이백 스냅샷 폴백. 실패 시 (None,None,None) → 호출부 prev 유지"""
    wb="https://web.archive.org/web/"+datetime.now(timezone.utc).strftime("%Y%m%d")+"/https://www.finra.org/rules-guidance/key-topics/margin-accounts/margin-statistics"
    tries=[("finra","https://www.finra.org/rules-guidance/key-topics/margin-accounts/margin-statistics"),
           ("archive",wb)]
    for tag,u in tries:
        try:
            html=get(u, headers=FINRA_HTML_HEADERS, timeout=30)
            v,a=_parse_margin(html or "")
            print(f"[fragility] margin {tag}: len={len(html or '')} → {v} ({a})")
            if v: return v,a,tag
        except Exception as e:
            print(f"[fragility] margin {tag} 실패: {type(e).__name__} {str(e)[:80]}")
    return None,None,None

def fetch_ebp(prev):
    """연준 초과 채권 프리미엄(EBP) — GZ(2012) 스프레드 분해의 잔차 = 위험선호.
    월간 CSV(1973~ 전체 이력 매월 재배포, 4영업일 10시 이후 갱신, 전 이력 수정 가능).
    일 1회만 fetch(예의), 실패 시 이전값 유지. z·역대 정점은 전체 이력에서 산출(3년창 문제 없음)."""
    pe=(prev or {}).get("ebp") or {}
    today=datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if pe.get("fetched")==today and pe.get("val") is not None:
        return pe
    url="https://www.federalreserve.gov/econres/notes/feds-notes/ebp_csv.csv"
    try:
        raw=get(url, headers=FINRA_HTML_HEADERS, timeout=30)
        rows=[r.strip() for r in (raw or "").replace("\r","").split("\n") if r.strip()]
        if len(rows)<24: raise ValueError("rows<24")
        hdr=[c.strip().strip('"').lower() for c in rows[0].split(",")]
        i_e=next((i for i,c in enumerate(hdr) if "ebp" in c), 1)
        i_p=next((i for i,c in enumerate(hdr) if "prob" in c), 2)
        data=[]
        for r in rows[1:]:
            cs=[c.strip().strip('"') for c in r.split(",")]
            if len(cs)<=i_e: continue
            try: e=float(cs[i_e])
            except Exception: continue
            p=None
            if len(cs)>i_p:
                try: p=float(cs[i_p])
                except Exception: p=None
            if abs(e)<10: data.append((cs[0],e,p))
        if len(data)<24: raise ValueError("data<24")
        vals=[e for _,e,_ in data]
        m=sum(vals)/len(vals); sd=(sum((v-m)**2 for v in vals)/len(vals))**0.5 or 1e-9
        cur_d,cur_e,cur_p=data[-1]
        if cur_p is not None and cur_p<=1.5: cur_p*=100.0   # 0~1 스케일이면 %로
        pk=max(data,key=lambda x:x[1])
        out={"val":round(cur_e,2),"z":round((cur_e-m)/sd,2),
             "prob":(round(cur_p,1) if cur_p is not None else None),
             "asof":cur_d,"mean":round(m,2),"sd":round(sd,2),"hist_n":len(data),
             "peak":round(pk[1],2),"peak_d":pk[0],
             "prev_val":(round(data[-2][1],2) if len(data)>=2 else None),
             "fetched":today,"src":"fed"}
        print("[ebp]",out["asof"],out["val"],"z",out["z"],"prob",out["prob"],"n",out["hist_n"])
        return out
    except Exception as e:
        print("[ebp] 실패:",type(e).__name__,str(e)[:80])
        if pe.get("val") is not None:
            pe["src"]="prev"; return pe
        return {"val":None,"src":None}

def build_fragility(prev):
    """취약성 패널 원자료: 마진부채/GDP + 커브(T10Y2Y) 상태. CAPE·HY·RSP/SPY는 charts에서 클라이언트가 직접 읽음"""
    fr={}
    mv,masof,msrc=fetch_finra_margin()
    pf=(prev or {}).get("fragility") or {}
    if mv is None:   # 스크랩 실패 → 월간 지표라 이전값 유지가 합리적
        fr["margin_mn"]=pf.get("margin_mn"); fr["margin_asof"]=pf.get("margin_asof"); fr["margin_src"]="prev" if pf.get("margin_mn") else None
    else:
        fr["margin_mn"]=mv; fr["margin_asof"]=masof; fr["margin_src"]=msrc
    gdp=fred_series_dated("GDP", limit=8)          # 명목 GDP ($B, SAAR) 최신 분기
    gdp_bn=gdp[-1][1] if gdp else None
    fr["margin_gdp_pct"]=round(fr["margin_mn"]/1000.0/gdp_bn*100,2) if (fr.get("margin_mn") and gdp_bn) else None
    cur=fred_series_dated("T10Y2Y", limit=1000)    # 일간 ~1000영업일 ≈ 4년 — '24.9 재정상화 포함
    if cur:
        last=cur[-1][1]
        fr["curve_bp"]=round(last*100); fr["curve_inverted"]=last<0
        neg=[d for d,v in cur if v<0]
        if fr["curve_inverted"]: fr["curve_uninv_months"]=0.0
        elif neg:
            dt=datetime.strptime(neg[-1],"%Y-%m-%d").date()
            fr["curve_uninv_months"]=round((datetime.now(timezone.utc).date()-dt).days/30.44,1)
        else:
            fr["curve_uninv_months"]=None   # 조회창 내 역전 없음(=충분히 오래 정상)
    else:
        fr["curve_bp"]=None; fr["curve_inverted"]=None; fr["curve_uninv_months"]=None
    print("[fragility] margin:",fr.get("margin_mn"),fr.get("margin_asof"),fr.get("margin_src"),
          "| margin/GDP:",fr.get("margin_gdp_pct"),"% | curve:",fr.get("curve_bp"),"bp · 재정상화",fr.get("curve_uninv_months"),"개월")
    return fr

def _gpu_win(hist):
    """v2.26.3: H100 hist 시간창 — 마지막 점 기준 48h 이내(최대 48점) · JS gpuWin 미러. 복구 첫 사이클에 수개월 전 유지값이 first가 되어 가짜 위험·주의가 최대 47h 뜨던 결함 차단."""
    h=[x for x in (hist or []) if isinstance(x,dict) and x.get("v") is not None]
    def _t(x):
        try: return datetime.strptime(str(x.get("d"))[:13],"%Y-%m-%dT%H").replace(tzinfo=timezone.utc).timestamp()
        except Exception: return None
    t1=_t(h[-1]) if h else None
    if t1 is None: return h[-48:]
    return [x for x in h if _t(x) is not None and t1-_t(x)<48*3600][-48:]
def fetch_gpu_price(prev):
    """H100 시세(중앙값) 수집 — computeprices.com 무료 JSON(/api/v1/gpu-prices). 실패시 graceful.
    누적: 시간당 1포인트씩 최근 48개 (추세 그래프용)."""
    hist=((prev or {}).get("gpu") or {}).get("hist",[]) if prev else []  # 이전 이력은 gpu.hist에서
    last_ok=((prev or {}).get("gpu") or {}).get("last_ok") if prev else None  # 마지막 '실수집' 시각(시간키)
    median=None; stale=False
    hdr=dict(UA); 
    if GPU_KEY: hdr["X-API-Key"]=GPU_KEY   # 키 있으면 한도 상향(없으면 무키 60회/시)
    # computeprices.com 공개 엔드포인트 — 재시도 2회
    done=False
    was_excl=bool(((prev or {}).get("gpu") or {}).get("excluded"))   # v2.26.4: S2 제외 중이면 1회만 시도(401 반복 호출 축소 · 복구 감지는 유지)
    for url in (("https://computeprices.com/api/v1/gpu-prices",) if was_excl else ("https://computeprices.com/api/v1/gpu-prices",
                "https://computeprices.com/api/v1/prices")):
        for attempt in range(1 if was_excl else 2):
            try:
                raw=get(url, headers=hdr, timeout=15)
                j=json.loads(raw)
                rows=j.get("data") if isinstance(j,dict) else (j if isinstance(j,list) else [])
                prices=[]
                for r in rows:
                    if not isinstance(r,dict): continue
                    gpu=str(r.get("gpu","")).upper()
                    pt=str(r.get("pricing_type","")).lower()
                    pr=r.get("price_per_hour_usd") or r.get("price")
                    if "H100" in gpu and pr and (not pt or "on" in pt or pt=="on_demand"):
                        try: prices.append(float(pr))
                        except: pass
                if prices:
                    prices.sort(); n=len(prices)
                    median=round(prices[n//2] if n%2 else (prices[n//2-1]+prices[n//2])/2, 2)
                    done=True; break
            except Exception:
                if not was_excl: time.sleep(1)
                continue
        if done: break
    # 실패 시 마지막 성공값 유지(빈칸 방지) — 일시적 장애·한도초과 흡수
    if median is None and hist:
        last=[h.get("v") for h in hist if h.get("v") is not None]
        if last: median=last[-1]; stale=True
    # 누적: 시간 단위 포인트 (실시간성). 같은 시(hour)면 덮어쓰고, 새 시간이면 추가. 최근 48개(약 2일).
    # v2.23.6: stale(유지값)은 hist에 재스탬프하지 않는다 — 이전엔 실패 시 유지값을 매 시각 '현재 시각'으로 기록해
    #   S2(48h+ 중단 → AI 앵커 판정 제외)가 영구 미발동('26.7.9 API 401 이후 77일간 2.73 고정). last_ok = 마지막 실수집 시각.
    now=datetime.now(timezone.utc)
    hourkey=now.strftime("%Y-%m-%dT%H")    # 시간 단위 키
    if median is not None and not stale:
        if hist and hist[-1].get("d")==hourkey:
            hist[-1]={"d":hourkey,"v":median}
        else:
            hist.append({"d":hourkey,"v":median})
        hist=_gpu_win(hist)   # v2.26.3: 개수(48) 대신 시간창(48h) — 48h+ 공백 뒤 복구면 낡은 점 자동 폐기
        last_ok=hourkey
    if stale and last_ok is None:
        last_ok="2026-07-09T15"   # 1회성 시드: 재스탬프 결함으로 유실된 마지막 실수집 시각(data.json 커밋 a0259225 = stale:false 최종)
    excluded=False   # S2 상태(알림·요약용 — 판정 자체는 index.html renderGpu가 last_ok로 동일 계산)
    if last_ok:
        try: excluded=(now-datetime.strptime(last_ok,"%Y-%m-%dT%H").replace(tzinfo=timezone.utc)).total_seconds()>48*3600
        except Exception: excluded=False
    return {"median":median,"hist":hist,"stale":stale,"last_ok":last_ok,"excluded":excluded}

def fetch_charts(fred):
    ch={}
    # 야후 기반
    vix=fetch_series_yahoo("%5EVIX")
    vix3m=fetch_series_yahoo("%5EVIX3M")
    ch["vix"]=vix
    ch["tnx"]=fetch_series_yahoo("%5ETNX")
    ch["dxy"]=fetch_series_yahoo("DX-Y.NYB")
    ch["bizd"]=fetch_series_yahoo("BIZD")  # 사모대출 신용 프록시
    ch["move"]=fetch_series_yahoo("%5EMOVE")  # 채권 변동성(신용 확정 보조)
    ch["jpy"]=fetch_series_yahoo("JPY=X")
    ch["uso"]=fetch_series_yahoo("USO")
    ch["cper"]=fetch_series_yahoo("CPER")
    ch["gld"]=fetch_series_yahoo("GLD")
    ch["btc"]=fetch_series_yahoo("BTC-USD")
    # VIX 기간구조 (VIX/VIX3M, >=1 역전=위험) — 두 시계열 길이 맞춰 비율
    if vix and vix3m and len(vix)==len(vix3m):
        ch["vixts"]=[round(a/b,3) if b else None for a,b in zip(vix,vix3m)]
    else:
        ch["vixts"]=None
    # FRED 기반
    ch["hyoas"]=fred_series("BAMLH0A0HYM2")
    ch["nfci"]=fred_series("NFCI")
    # SOFR-IORB (레포 경색, bp) — 두 시계열 차이
    ch["sofr_iorb"]=fred_sofr_iorb_series()   # v2.26.3: 관측 수 zip → SOFR 관측일 기준 IORB as-of 조인
    # 신용 품질 분산 (CCC−BB, %p) — 부실 집중도 선행: CCC가 먼저·크게 벌어짐. 확대=조기 신용경색 신호(HY보다 이름)
    ccc=fred_series("BAMLH0A3HYC"); bb=fred_series("BAMLH0A1HYBB")
    if ccc and bb and len(ccc)==len(bb):
        ch["ccc_bb"]=[round(a-b,2) if (a is not None and b is not None) else None for a,b in zip(ccc,bb)]
    else:
        ch["ccc_bb"]=None
    # 시장 폭 (RSP/SPY 동일가중/시총가중 비율) — 하락=소수 대형주가 지수 떠받침(폭 narrowing). '00·'07 정점 공통 선행
    rsp=fetch_series_yahoo("RSP"); spy=fetch_series_yahoo("SPY")
    if rsp and spy and len(rsp)==len(spy):
        ch["rsp_spy"]=[round(a/b,4) if b else None for a,b in zip(rsp,spy)]
    else:
        ch["rsp_spy"]=None
    # 금융주 상대강도 (XLF/SPY) — '07 금융섹터가 지수 정점 수개월 전 이탈·시스템 붕괴 주도, '23 지역은행이 SVB 수주 선행. 신용경색의 주식측 카나리아
    xlf=fetch_series_yahoo("XLF")
    if xlf and spy and len(xlf)==len(spy):
        ch["xlf_spy"]=[round(a/b,4) if b else None for a,b in zip(xlf,spy)]
    else:
        ch["xlf_spy"]=None
    cape=(fred or {}).get("cape")
    ch["cape"]=[cape]*8 if cape is not None else None
    return ch

def _p_status(q):
    """클라이언트 pStatus 복제: -5%↓ 또는 20&50선 동시 아래=r, 한쪽=a"""
    if not q or not q.get("ok"): return None
    if q.get("chg") is not None and q["chg"]<=-5: return "r"
    pr=q.get("price"); b20=q.get("sma20") and pr<q["sma20"]; b50=q.get("sma50") and pr<q["sma50"]
    if b20 and b50: return "r"
    if b20 or b50: return "a"
    return "g"

def _group_status(p, syms):
    r=a=n=0
    for sym in syms:
        st=_p_status(p.get(sym))
        if st:
            n+=1
            if st=="r": r+=1
            elif st=="a": a+=1
    if not n: return None
    return "r" if r>n/2 else ("a" if (r+a)>n/2 else "g")

CREDIT_SYMS=["BIZD","ARCC","OBDC","CRWV","BKLN","SRLN","JBBB"]   # v2.26.3: _credit_status·ew_inputs 공용(출석부 커버리지)
def _credit_status(p):
    """클라이언트 creditPanel 복제 (7종) — C게이트: 차주(CRWV)는 대주·부채 동반 약세 시에만 투표"""
    syms=CREDIT_SYMS
    stats=[]
    for sym in syms:
        q=p.get(sym)
        st=_p_status(q)
        if st is None: continue
        weak5=q.get("chg5") is not None and q["chg5"]<=-1.5
        stats.append((sym,st,weak5))
    others=[t for t in stats if t[0]!="CRWV"]
    o_confirm=any(t[1]=="r" for t in others) or any(t[2] for t in others)
    use=stats if o_confirm else others   # 단독 차주 약세 = AI 베타 노이즈 → 제외
    n=len(use)
    if not n: return None
    r=sum(1 for t in use if t[1]=="r"); early=sum(1 for t in use if t[2])
    major=r>n/2; trend=early>=2
    if major and trend: return "r"
    if major or trend: return "a"
    if r>=1 or early>=1: return "a"
    return "g"

CHAIN_GROUPS=[["MSFT","GOOGL","AMZN","META","ORCL"],   # v2.26.3: _chain_status·ew_inputs 공용(출석부 커버리지)
              ["NVDA","AVGO","AMD","TSM","ASML","MRVL"],
              ["MU","SNDK","STX","WDC","005930.KS","000660.KS"],
              ["ANET","ALAB","CRDO","VRT","CIEN","COHR"],
              ["VST","CEG","NRG","TLN","GEV","PWR"],
              ["FCX","SCCO","CPER","CCJ","URA","UEC"]]
def _chain_status(p):
    """클라이언트 chainBasket 복제 (그룹 2단 과반)"""
    groups=CHAIN_GROUPS
    r=a=n=0
    for g in groups:
        st=_group_status(p,g)
        if st:
            n+=1
            if st=="r": r+=1
            elif st=="a": a+=1
    if not n: return None
    return "r" if r>n/2 else ("a" if (r+a)>n/2 else "g")

CHAIN_ALL=["MSFT","GOOGL","AMZN","META","ORCL","NVDA","AVGO","AMD","TSM","ASML","MRVL",
           "MU","SNDK","STX","WDC","005930.KS","000660.KS","ANET","ALAB","CRDO","VRT","CIEN","COHR",
           "VST","CEG","NRG","TLN","GEV","PWR","FCX","SCCO","CPER","CCJ","URA","UEC"]

# ── v2.26.0 종합 판정 PY 미러 — 판정 주체는 여전히 index.html(renderSignals). 여기 값은 ①이력 저장(history[].comp) ②그림자(제안 b) 병기 ③클라이언트 드리프트 검출용.
#   현행(cur): 합산 0~6(안정<2≤주의<4≤경계<6≤위험) + F1b(신용∧거시 위험→위험) + F1(신용∨거시 위험→최소 경계)
#   그림자(shadow, 제안 b · 판정 미적용): F1 승격을 '신용 위험' 단독 ∨ '거시 위험 ∧ 신용≥주의'로 제한 — 거시 단독 위험은 합산(≥4)으로만 경계.
#   게이지(제안 a · 표시 전용): 레짐=실질·커브 / 스트레스=VIX·MOVE·순유동성·추세 — 거시 판정(6축)은 그대로.
COMP_RULE="그림자(b): 경계 = 합산≥4 ∨ 신용 위험 ∨ (거시 위험 ∧ 신용≥주의) · 위험 = 합산≥6 ∨ 신용∧거시 위험 — 현행 F1(거시 단독 위험→경계) 제거"
def _lv(b): return {"정상":"g","주의":"a","위험":"r"}.get(b)
def _set_verd(states):
    """JS setVerd 미러(v2.26.3: 도달 불가 kind=='ai' 분기 삭제): 2축+ 위험=r · 1축 위험 또는 2축+ 주의=a · 그 외 g · 입력 없음 None"""
    s=[x for x in states if x]
    if not s: return None
    r=s.count("r"); a=s.count("a")
    return "r" if r>=2 else ("a" if (r==1 or a>=2) else "g")
def _fred_family_status(fred):
    """JS fredPanel 미러 — 가족 단위(①NFCI계열 ②HY ③단기자금): red 2가족=r · red 1가족 또는 amber 2가족=a"""
    if not (isinstance(fred,dict) and fred.get("ok")): return None
    FR={"g":0,"a":1,"r":2}; fam={"nfci":"g","hy":"g","sofr":"g"}; n=0
    def up(k,st):
        if FR[st]>FR[fam[k]]: fam[k]=st
    v=(fred.get("nfci") or {}).get("value") if isinstance(fred.get("nfci"),dict) else None
    if v is not None: up("nfci","r" if v>0.5 else "a" if v>0 else "g"); n+=1
    v=(fred.get("nfcicredit") or {}).get("value") if isinstance(fred.get("nfcicredit"),dict) else None
    if v is not None: up("nfci","r" if v>0.3 else "a" if v>0 else "g"); n+=1
    v=(fred.get("hyoas") or {}).get("value") if isinstance(fred.get("hyoas"),dict) else None
    if v is not None: up("hy","r" if v>=5.0 else "a" if v>=4.5 else "g"); n+=1
    v=fred.get("sofr_iorb")
    if v is not None: up("sofr","r" if v>=10 else "a" if v>0 else "g"); n+=1
    if not n: return None
    fs=list(fam.values()); red=fs.count("r"); amb=fs.count("a")
    return "r" if red>=2 else ("a" if (red>=1 or amb>=2) else "g")
def _gpu_status(gpu):
    """JS renderGpu 미러: median 없음/S2 제외(excluded)→None('n') · hist 첫→끝 누적 −10%=r · −5%=a · 그 외 g"""
    g=gpu or {}
    if g.get("median") is None or g.get("excluded"): return None
    hist=[h.get("v") for h in _gpu_win(g.get("hist"))]   # v2.26.3: 시간창(마지막 점 기준 48h) — JS gpuWin 미러
    if len(hist)>=2 and hist[0]:
        pct=(hist[-1]/hist[0]-1)*100
        return "r" if pct<=-10 else "a" if pct<=-5 else "g"
    return "g"
def composite_verdict(prices,fred,charts,ew,klr,gpu,obs,ebp,ai3=None):
    """종합 위험도 PY 미러 → {"cur","shadow","credit","ai","sys","regime","stress","tot","axes",...}. 네트워크 없음·판정 무영향."""
    try: f=engine_facts(prices,fred,charts,ew or {},klr,gpu,obs)
    except Exception as e:
        return {"cur":None,"shadow":None,"err":type(e).__name__+":"+str(e)[:60],"rule":COMP_RULE}
    lv={k:_lv(f.get(k+"_band")) for k in ("vix","curve","broad","move","real","netliq")}
    v_sys=_set_verd(list(lv.values()))
    v_regime=_set_verd([lv["real"],lv["curve"]])
    v_stress=_set_verd([lv["vix"],lv["move"],lv["netliq"],lv["broad"]])
    s_fred=_fred_family_status(fred)
    credit="r" if s_fred=="r" else "a" if s_fred=="a" else "g"
    cb=[x for x in ((charts or {}).get("ccc_bb") or []) if x is not None]
    if cb:
        if cb[-1]>=15: credit="r"
        elif cb[-1]>=12 and credit=="g": credit="a"
    ez=(ebp or {}).get("z") if isinstance(ebp,dict) else None
    if ez is not None:
        if ez>=2: credit="r"
        elif ez>=1 and credit=="g": credit="a"
    if s_fred is None and not cb and ez is None: credit=None   # v2.26.3: FRED·CCC-BB·EBP 전부 결측 → 신용 미평가(JS credit1='n') — 합산 제외·'안정' 오표기 차단
    s_gpu=_gpu_status(gpu); s_chain=_chain_status(prices or {})
    ai="r" if s_gpu=="r" else "a" if s_gpu=="a" else "a" if s_chain=="r" else ("g" if s_chain else None)
    _a3=((ai3 or {}).get("verdict") or {}).get("lv") if isinstance(ai3,dict) else None
    ai_src="basket"
    if _a3 in ("g","a","r"): ai,ai_src=_a3,"ai3"     # v2.26.9 사용자 결정: AI 칸 = AI 관찰 5단계 판정(대기·부재 시 위 기존 규칙)
    PT={"g":0,"a":1,"r":2}
    tot=sum(PT[v] for v in (credit,ai,v_sys) if v)
    if ai is None and v_sys is None: cur=shadow=None          # JS: validCount(vAi,vSys)==0 → 데이터 대기
    else:
        base="위험" if tot>=6 else "경계" if tot>=4 else "주의" if tot>=2 else "안정"
        cur=base
        if credit=="r" and v_sys=="r": cur="위험"
        elif (credit=="r" or v_sys=="r") and tot<4: cur="경계"
        shadow=base
        if credit=="r" and v_sys=="r": shadow="위험"
        elif (credit=="r" or (v_sys=="r" and credit in ("a","r"))) and tot<4: shadow="경계"
    return {"cur":cur,"shadow":shadow,"credit":credit,"ai":ai,"sys":v_sys,"regime":v_regime,"stress":v_stress,"tot":tot,"ai_src":ai_src,
            "axes":lv,"s_fred":s_fred,"s_gpu":s_gpu,"s_chain":s_chain,"cccbb":(cb[-1] if cb else None),"ebp_z":ez,"rule":COMP_RULE}

def _breadth(p):
    """시장 폭: 추적 밸류체인 35종목 중 50일선 위 비율(%). (above_pct, n)"""
    above=n=0
    for sym in CHAIN_ALL:
        q=p.get(sym)
        if not q or not q.get("ok") or not q.get("sma50") or q.get("price") is None: continue
        n+=1
        if q["price"]>q["sma50"]: above+=1
    return (round(above/n*100) if n else None, n)

def _rising(arr, k=3):
    if not arr or len(arr)<k+1: return False
    t=arr[-(k+1):]
    for i in range(1,len(t)):
        if t[i] is None or t[i-1] is None or t[i]<=t[i-1]: return False
    return True

def _falling(arr, k=3):
    if not arr or len(arr)<k+1: return False
    t=arr[-(k+1):]
    for i in range(1,len(t)):
        if t[i] is None or t[i-1] is None or t[i]>=t[i-1]: return False
    return True

VIXTS_SYNC_S=900   # v2.26.3: VIX·VIX3M 체결시각(mt) 차 허용 15분 — 초과면 마지막 동기 비율 유지(임계 1.02·20 무변경)
def vix_ts_sync(prices, prev):
    """v2.26.3: prices['^VIX']['ts']={r,sync,mt,lr} 부착 — 두 mt 차 ≤15분이면 r=VIX/VIX3M(동기), 아니면 직전 data.json의 마지막 동기 비율(lr) 승계(없으면 None).
    VIX·VIX3M 중 하나라도 수집 실패면 r=None(결측=미평가 유지)이되 lr(마지막 동기 비율)·mt(그 시각)는 보존 — 피드 장애 1사이클이 승계를 끊지 않게.
    배경: 장외엔 VIX만 GTH 값으로 갱신되고 VIX3M은 전일 종가 → 비동기 비율이 역전을 허위로 만듦(역전 사이클 1,590 중 257이 30분+ 어긋남)."""
    P=prices if isinstance(prices,dict) else {}
    q=P.get("^VIX"); q3=P.get("^VIX3M") if isinstance(P.get("^VIX3M"),dict) else {}
    if not isinstance(q,dict): return
    pt=((((prev or {}).get("prices") or {}).get("^VIX")) or {}).get("ts") if isinstance(prev,dict) else None
    pt=pt if isinstance(pt,dict) else {}
    lr=pt.get("lr") if pt.get("lr") is not None else pt.get("r")
    v=q.get("price") if q.get("ok") else None; v3=q3.get("price") if q3.get("ok") else None
    m,m3=q.get("mt"),q3.get("mt")
    if v is not None and v3 and m and m3 and abs(m-m3)<=VIXTS_SYNC_S: r=v/v3; q["ts"]={"r":r,"sync":True,"mt":max(m,m3),"lr":r}
    else: q["ts"]={"r":(lr if (v is not None and v3) else None),"sync":False,"mt":pt.get("mt") if lr is not None else None,"lr":lr}
def _vts(p):
    """v2.26.3: 판정용 VIX/VIX3M — ts(동기 비율) 우선, ts 없는 구 데이터·리플레이는 원비율(JS vixTs 미러)"""
    q=(p or {}).get("^VIX") or {}; t=q.get("ts")
    if isinstance(t,dict): return t.get("r")
    q3=(p or {}).get("^VIX3M") or {}
    v=q.get("price") if q.get("ok") else None; v3=q3.get("price") if q3.get("ok") else None
    return v/v3 if (v is not None and v3) else None

def ew_inputs(prices,fred,charts):
    """R3 출석부: calc_early가 실제 소비하는 입력의 가용성 — 결측=해당 신호 미평가(점수 하한 편향).
    ⚠ calc_early에 신호 추가/삭제 시 이 목록도 함께 갱신(패치 시점 기계 추출로 동기화됨).
    v2.26.3: 묶음 입력도 점호 — 사모대출 7종(_credit_status) 과반 미만, AI 체인 6그룹(_chain_status) 과반 미만 또는 시장 폭 표본(_breadth) 20종 미만이면 결측(cov에 n/7·n/6그룹·n/35종)."""
    P=prices or {}; F=fred or {}; C=charts or {}
    _p=lambda k: bool(P.get(k) and P[k].get("ok") and P[k].get("price") is not None)
    _f=lambda k: bool((F.get(k) or {}).get("value") is not None)
    _c=lambda k: bool(C.get(k))
    items=[("DX-Y.NYB",_p("DX-Y.NYB")),("ES=F",_p("ES=F")),("GLD",_p("GLD")),("HYG",_p("HYG")),("NQ=F",_p("NQ=F")),("QQQ",_p("QQQ")),("SPY",_p("SPY")),("MOVE",_p("^MOVE")),("SKEW",_p("^SKEW")),("VIX",_p("^VIX")),("VIX3M",_p("^VIX3M")),("VVIX",_p("^VVIX")),("HYOAS",_f("hyoas")),("NFCI",_f("nfci")),("차트:bizd",_c("bizd")),("차트:ccc_bb",_c("ccc_bb")),("차트:hyoas",_c("hyoas")),("차트:rsp_spy",_c("rsp_spy")),("차트:vix",_c("vix")),("차트:xlf_spy",_c("xlf_spy"))]
    _cn=sum(1 for s in CREDIT_SYMS if _p_status(P.get(s)))   # v2.26.3: 묶음 커버리지 — 7종 전멸 시 강한 신호 무경고 소실 방지
    _gn=sum(1 for g in CHAIN_GROUPS if _group_status(P,g)); _bn=_breadth(P)[1]
    items+=[("사모대출",_cn*2>len(CREDIT_SYMS)),("AI체인",_gn*2>len(CHAIN_GROUPS) and _bn>=20)]
    missing=[n for n,okv in items if not okv]
    return {"total":len(items),"ok":len(items)-len(missing),"missing":missing,
            "cov":{"사모대출":f"{_cn}/{len(CREDIT_SYMS)}","AI체인":f"{_gn}/{len(CHAIN_GROUPS)}그룹·{_bn}/{len(CHAIN_ALL)}종"}}

def schema_gate(prev_exists, prev, ew, history, klr, ipo=None):
    """R3 현관 검문(구조 보호): 깨진 실행이 좋은 데이터를 덮어쓰지 않게 저장 전 차단.
    소스 결측(야후/FRED 다운)은 기존 feed 헬스 라인 담당 — 여기선 구조만 본다.
    차단 5항: ① 판정 부재 ② 기존 파일 파싱실패(이력·원장 소실 위험) ③ 이력 소실 ④ KLR 원장 축소(append-only 위반) ⑤ ipo_watch.alerted 축소(v2.23.6 — 통지 기억 소실=스팸 재발)"""
    miss=[]
    if not (ew or {}).get("st"): miss.append("early.st 부재")
    if prev_exists and prev is None: miss.append("이전 data.json 파싱 실패")
    _ph=len((prev or {}).get("history")) if isinstance((prev or {}).get("history"),list) else 0
    if not history or len(history)<min(_ph,30): miss.append(f"history 소실({_ph}→{len(history or [])})")   # v2.26.3: update_history는 늘 1건 이상이라 '비었나'만 보면 무력 → 이전 대비 축소 검사(30 = 구 상한 · 상한 증가와 무관하게 오차단 없음)
    _pk=len((((prev or {}).get("klr") or {}).get("entries")) or [])
    _ck=len(((klr or {}).get("entries")) or [])
    if _ck<_pk: miss.append(f"KLR 원장 축소({_pk}→{_ck})")
    _pi=(prev or {}).get("ipo_watch") if isinstance((prev or {}).get("ipo_watch"),dict) else {}
    _pa=len(_pi.get("alerted") or []); _ca=len(((ipo or {}).get("alerted")) or [])
    if ipo is not None and _ca<_pa: miss.append(f"ipo_watch.alerted 축소({_pa}→{_ca})")
    return miss

def calc_early(prices, fred, charts):
    """index.html v1.2와 '동일' 기준 — 알림·이력의 단일 진실원 동기화"""
    p=prices or {}; ch=charts or {}
    def g(sym):
        q=p.get(sym); return q.get("price") if q and q.get("ok") else None
    def gc(sym):
        q=p.get(sym); return q.get("chg") if q and q.get("ok") else None
    def gc5(sym):
        q=p.get(sym); return q.get("chg5") if q and q.get("ok") else None
    hits=[]; score=0.0; fast=slow=price_ax=False
    strong=0; lead_score=0.0   # 선행약세(축 없음) 별도 누적 — 캡 대상(JS와 동일)
    def add(lbl,w,ax):
        nonlocal score,fast,slow,price_ax,strong,lead_score
        hits.append(lbl)
        if w>=1: strong+=1
        if ax=="fast": fast=True; score+=w
        elif ax=="slow": slow=True; score+=w
        elif ax=="price": price_ax=True; score+=w
        else: lead_score+=w   # 선행약세 → 별도 누적
    # 사모대출 (선행 신용, 클라 sCredit)
    sCredit=_credit_status(p)
    if sCredit=="r": add("사모대출 주가 급약세",1,"slow")
    elif sCredit=="a": add("사모대출 주가 약세",0.5,"slow")
    # 강한 신호
    v=g("^VIX"); vts=_vts(p)   # v2.26.3: VIX/VIX3M = 동기 비율(_vts) — 장외 GTH VIX ÷ 전일 VIX3M 허위 역전 차단
    if v is not None and vts and vts>=1.02 and v>=20: add("기간구조 역전",1,"fast")  # 마진+VIX레벨
    spy_c,qqq_c,es_c,nq_c=gc("SPY"),gc("QQQ"),gc("ES=F"),gc("NQ=F")
    cash_drop=(spy_c is not None and spy_c<=-2) or (qqq_c is not None and qqq_c<=-2)
    fut_drop=(es_c is not None and es_c<=-2) or (nq_c is not None and nq_c<=-2)
    if cash_drop or fut_drop:
        add("선물 급락(장외)" if (fut_drop and not cash_drop) else "시장 급락",1,"price")
    hy=(fred.get("hyoas") or {}).get("value") if fred and fred.get("ok") else None
    if hy is not None and hy>=5.0: add("HY스프레드 급등",1,"slow")  # F2: 위험선 5.0
    vix_chg=gc("^VIX")
    if vix_chg is not None and vix_chg>=20: add("VIX 급등",1,"fast")
    # 보조 신호
    sk=g("^SKEW")
    if sk is not None and sk>=150: add("SKEW 급등",0.5,"fast")
    vv=g("^VVIX")
    if vv is not None and vv>=110: add("VVIX 급등",0.5,"fast")
    mv=g("^MOVE")
    if mv is not None and mv>=125: add("MOVE 급등",0.5,"fast")
    hyg5=gc5("HYG")
    if hyg5 is not None and hyg5<=-2: add("신용 급약화",0.5,"price")
    gld_c,dxy_c=gc("GLD"),gc("DX-Y.NYB")
    if gld_c is not None and gld_c>=2 and dxy_c is not None and dxy_c>=0.7: add("안전자산 쏠림",0.5,"price")
    nf=(fred.get("nfci") or {}).get("value") if fred and fred.get("ok") else None
    if nf is not None and nf>0.5: add("NFCI 긴축",0.5,"slow")
    # 선행 약세 (점수만, 축 미세팅 — 추세만으론 '위험' 불가)
    if not cash_drop and not fut_drop:
        spy5,qqq5=gc5("SPY"),gc5("QQQ")
        if (spy5 is not None and spy5<=-2) or (qqq5 is not None and qqq5<=-2):
            add("지수 추세 약세",0.5,None)
    sChain=_chain_status(p)
    if sChain in ("r","a"): add("AI 밸류체인 약세",0.5,None)
    if _rising(ch.get("hyoas")) and not (hy is not None and hy>=5.0): add("HY 상승추세",0.5,None)  # F2
    if _rising(ch.get("vix")) and not (v is not None and v>=26) and not (vix_chg is not None and vix_chg>=20):
        add("VIX 상승추세",0.5,None)
    if _rising(ch.get("ccc_bb")): add("CCC-BB 확대(품질분산)",0.5,None)   # JS earlyWarning과 동일 미러
    if _falling(ch.get("rsp_spy")): add("시장 폭 악화(RSP/SPY)",0.5,None)  # JS earlyWarning과 동일 미러
    _s5,_q5=gc5("SPY"),gc5("QQQ")
    _idxW5=(_s5 is not None and _s5<=-2) or (_q5 is not None and _q5<=-2)
    if _falling(ch.get("xlf_spy")) and not _idxW5: add("금융 상대약세(XLF/SPY)",0.5,None)  # JS 미러 · '07형 다이버전스(지수 정상+금융만 약세)
    def _trough_up(arr,cap):   # 저점이탈: 90일 저점 대비 +30% 이탈 & 레벨 조용 — '07.6 형태 (JS troughUp 미러)
        vv=[x for x in (arr or []) if x is not None]
        if len(vv)<5: return False
        lo=min(vv)
        return lo>0 and vv[-1]>=lo*1.3 and vv[-1]<cap
    if _trough_up(ch.get("hyoas"),5.0): add("HY 저점이탈(+30%)",0.5,None)
    if _trough_up(ch.get("ccc_bb"),12): add("CCC-BB 저점이탈(+30%)",0.5,None)
    spy_up=spy_c is not None and spy_c>=0
    hyg_weak=hyg5 is not None and hyg5<=-1
    if spy_up and hyg_weak: add("시장-신용 괴리",0.5,None)
    spyq=p.get("SPY")
    if spyq and spyq.get("ok") and spyq.get("high3m") and spyq.get("price"):
        near_high=spyq["price"]>=spyq["high3m"]*0.97
        b_pct,b_n=_breadth(p)
        if near_high and b_n>=20 and b_pct is not None and b_pct<45:
            add("폭 축소(쏠림 랠리)",0.5,None)   # 지수는 고점권인데 과반이 50일선 아래 = 좁아진 랠리(고전적 선행)
    # 조기징후 (점수 0, 2개+ → 주의)
    early_hits=[]
    if v is not None and vts and vts>=0.95 and not (vts>=1.02 and v>=20): early_hits.append("기간구조 임박")
    if _falling(ch.get("bizd")): early_hits.append("신용프록시 약화")
    if v is not None and v<20 and sk is not None and sk>=145: early_hits.append("숨은 헤지")
    # 레짐 지속성: 지수가 3개월 고점 대비 -4%+ 낙폭이면 조정 진행 중 — 급성 스파이크 풀려도 유지 (JS와 동일)
    def _dd(o):
        if o and o.get("ok") and o.get("high3m") and o.get("price") is not None:
            return (o["price"]/o["high3m"]-1)*100
        return None
    _dds=[x for x in (_dd(p.get("SPY")),_dd(p.get("QQQ"))) if x is not None]
    regime_dd=min(_dds) if _dds else None
    regime_active = regime_dd is not None and regime_dd<=-4
    if regime_active: add("조정 지속(고점 %.1f%%)"%regime_dd,0.5,None)  # 점수 0.5 → 주의 기여, 축 미세팅이라 위험엔 X
    # 다이버전스 엔진: 지수 고점권인데 내부(폭·금융·HY) 2+ 미확인 — JS 미러 (보조 0.5·slow축)
    _divN=(1 if _falling(ch.get("rsp_spy")) else 0)+(1 if _falling(ch.get("xlf_spy")) else 0)+(1 if _rising(ch.get("hyoas")) else 0)
    if (not regime_active) and _divN>=2: add("다이버전스(지수↑·내부↓)",0.5,"slow")
    score += min(lead_score,1.0)   # P1: 선행약세 합산 최대 1.0 (상관된 추세 신호 과대계상 방지, JS와 동일)
    axisCount=(1 if fast else 0)+(1 if slow else 0)+(1 if price_ax else 0)
    guard_warn=(score>=2.5 and axisCount>=2 and strong>=1) or strong>=2  # E1(절충 v2.23)
    risk = axisCount>=3 and score>=3 and strong>=3        # E2(v2.23): 위험 = 폭+깊이+질(강한3)
    if risk: st="r"
    elif guard_warn: st="r"                              # 경계
    elif score>=1: st="a"
    elif len(early_hits)>=2: st="a"
    else: st="g"
    if regime_active and st=="g": st="a"   # 레짐 지속 floor: 조정 진행 중이면 최소 주의 (JS와 동일)
    return {"score":round(score,1),"axisCount":axisCount,"st":st,"hits":hits,"early":early_hits,"strong":strong,"risk":risk}

def update_history(prev, ew):
    """일별 조기경보 이력 누적 (하루 1개, 최신값으로 갱신 · 최근 400일 보존)"""
    hist = (prev or {}).get("history",[]) if prev else []
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    entry={"d":today,"score":ew["score"],"st":ew["st"],"axis":ew["axisCount"],"risk":bool(ew.get("risk")),"hits":ew["hits"]}
    if hist and hist[-1].get("d")==today:
        hist[-1]=entry  # 오늘 것 갱신
    else:
        hist.append(entry)
    return hist[-400:]  # v2.26.3: 30→400(≈13개월) — 그림자 판정(history[].comp) 4~8주 관찰용 보존 · 화면 타임라인은 index.html이 최근 30개만 표시

IPO_DENY_DEFAULT=["OAIW","ANTW"]   # Harbor ETF Trust 테마 ETF — 야후가 quoteType=EQUITY(PCX)로 표기하지만 상장 본체 아님
IPO_NAME_EXCL=re.compile(r"(ETF|Fund|Trust|Ecosystem|Index|Tokenized|Pre-?IPO|Derivatives|\d+x\s*(Long|Short))",re.I)
IPO_EXCH_OK={"NMS","NYQ","NGM","NCM"}    # 나스닥 GS/GM/CM · NYSE 본시장 — PCX(NYSE Arca, ETF 거래소) 제외
def check_ipo_watch(prev):
    """OpenAI/Anthropic 상장 자동 감지(v2.6 도입 · v2.23.6 재설계).
    필터: quoteType=EQUITY ∧ 본시장 거래소 ∧ 이름 ^OpenAI\\b / ^Anthropic\\b ∧ ETF·Fund·Trust·Ecosystem 제외 ∧ denylist 제외.
    상태: candidates(필터 통과·최초 발견일) · alerted(1회 통지한 티커) · denylist(수동 제외).
    배경: 야후 검색 상위 8개가 사이클마다 달라 OAIW/ANTW가 들락날락 → found false↔true 재발화(8/15~9/24 ~600회). 실패=None(체크불가).
    반환: (ipo_watch dict, [(label, cand), ...] 신규 통지 대상)"""
    pi=((prev or {}).get("ipo_watch") or {}) if isinstance((prev or {}).get("ipo_watch"),dict) else {}
    alerted=[t for t in (pi.get("alerted") or []) if isinstance(t,str)]
    deny=sorted(set([t for t in (pi.get("denylist") or []) if isinstance(t,str)]+IPO_DENY_DEFAULT))
    cands={c.get("ticker"):c for c in (pi.get("candidates") or []) if isinstance(c,dict) and c.get("ticker")}
    today=datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out={"checked":datetime.now(timezone.utc).isoformat(timespec="seconds")}
    new_alerts=[]
    for key,label in (("openai","OpenAI"),("anthropic","Anthropic")):
        rx=re.compile(r"^"+label+r"\b",re.I)
        try:
            j=json.loads(get(f"https://query1.finance.yahoo.com/v1/finance/search?q={label}&quotesCount=8&newsCount=0"))
            found=None
            for q in j.get("quotes",[]):
                sym=q.get("symbol") or ""; sn=(q.get("shortname") or "").strip(); ln=(q.get("longname") or "").strip()
                if q.get("quoteType")!="EQUITY": continue
                if not (rx.match(sn) or rx.match(ln)): continue
                if IPO_NAME_EXCL.search(sn+" "+ln): continue
                if q.get("exchange") not in IPO_EXCH_OK: continue
                if sym in deny: continue
                found={"ticker":sym,"name":sn or ln,"quoteType":"EQUITY","exchange":q.get("exchange")}; break
            if found:
                c=cands.get(found["ticker"]) or {**found,"first_seen":today}
                cands[found["ticker"]]=c
                if found["ticker"] not in alerted:
                    alerted.append(found["ticker"]); new_alerts.append((label,found))
            out[key]={"found":bool(found),**(found or {})}
        except Exception:
            out[key]=None
    out["candidates"]=sorted(cands.values(),key=lambda c:c.get("first_seen") or "")[-20:]
    out["alerted"]=alerted; out["denylist"]=deny
    return out,new_alerts

EARN_WATCH=["MSFT","META","GOOGL","AMZN","NVDA","AVGO","TSM","MU","ORCL","005930.KS","000660.KS"]
_YCRUMB={"crumb":None,"opener":None}
def _yahoo_crumb():
    """야후 v7/v10 엔드포인트 — '26.7 이후 쿠키+crumb 없으면 401 Unauthorized → fc.yahoo.com 쿠키 → getcrumb. 실패 (None,None)."""
    if _YCRUMB["crumb"]: return _YCRUMB["crumb"],_YCRUMB["opener"]
    try:
        import http.cookiejar
        op=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        op.addheaders=[("User-Agent",BROWSER_UA["User-Agent"]),("Accept","*/*"),("Accept-Language","en-US,en;q=0.9")]
        try: op.open("https://fc.yahoo.com",timeout=15).read()
        except Exception: pass   # 404여도 쿠키는 설정됨(쿠키 처리기가 오류 처리기보다 먼저 실행)
        cr=op.open("https://query2.finance.yahoo.com/v1/test/getcrumb",timeout=15).read().decode("utf-8","replace").strip()
        if cr and "<" not in cr and len(cr)<64:
            _YCRUMB.update(crumb=cr,opener=op); return cr,op
    except Exception as e:
        print("[yahoo] crumb 확보 실패:",repr(e)[:80])
    return None,None

def fetch_earnings_events():
    """워치리스트 실적일 확정치 — v7 quote 배치 1콜(earningsTimestamp). 무쿠키 401 시 crumb 재시도(v2.23.6 · 7/23·8/27 시즌 내내 실패했던 결함). 실패 시 [] (정적 예상치로 폴백)."""
    syms=",".join(EARN_WATCH)
    def _load():
        try: return json.loads(get("https://query1.finance.yahoo.com/v7/finance/quote?symbols="+syms))
        except Exception as e:
            if "401" not in str(e) and "403" not in str(e): raise
        cr,op=_yahoo_crumb()
        if not cr: raise Exception("v7 401 + crumb 없음")
        return json.loads(op.open("https://query2.finance.yahoo.com/v7/finance/quote?symbols="+syms+"&crumb="+urllib.parse.quote(cr),timeout=25).read().decode("utf-8","replace"))
    try:
        qj=_load()
        out=[]; now=datetime.now(timezone.utc)
        for r in (qj.get("quoteResponse",{}).get("result") or []):
            # v2.24.0 정정: earningsTimestamp는 '직전 발표'일 수 있음(MSFT 실측 9/24: Timestamp=7/29 과거, Start/End=10/28 차기)
            #   → 세 필드 중 [−12h, +45d] 창 안의 가장 이른 시각 채택 · isEarningsDateEstimate면 "(예상)" 라벨
            cands=[t for t in (r.get("earningsTimestamp"),r.get("earningsTimestampStart"),r.get("earningsTimestampEnd")) if t]
            cands=[t for t in cands if -12*3600 <= (datetime.fromtimestamp(t,tz=timezone.utc)-now).total_seconds() <= 45*86400]
            if not cands: continue
            at=datetime.fromtimestamp(min(cands),tz=timezone.utc)
            out.append({"date":at.astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d"),
                        "name":(r.get("symbol") or "").replace(".KS","")+" 실적"+("(예상)" if r.get("isEarningsDateEstimate") else ""),
                        "at":at.isoformat(),"dday":max(0,(at.date()-now.date()).days)})
        return out
    except Exception as e:
        print("[events] 실적일 배치 실패:",repr(e)); return []

def merge_events(base, earn):
    """확정 실적이 있으면 '(예상)' 실적 플레이스홀더 제거 · (date,name) 중복 제거 · at 정렬 · 14건 캡"""
    if earn: base=[e for e in base if not ("실적" in e["name"] and "예상" in e["name"])]
    seen=set(); out=[]
    for e in sorted(base+earn, key=lambda x:x.get("at") or x["date"]):
        k=(e["date"],e["name"])
        if k in seen: continue
        seen.add(k); out.append(e)
    return out[:14]

def upcoming_events():
    """주요 거시 이벤트 — 발표 '시각'(미 동부)까지 반영해 24시간 이내면 D-DAY로 계산."""
    from zoneinfo import ZoneInfo
    ET=ZoneInfo("America/New_York")
    # (날짜, 이름, ET 발표시각). CPI·고용보고서 08:30 · FOMC 14:00 · 실적 16:00(장 마감 후)
    EVENTS=[
        # FOMC 성명 발표일(2일차) — 연준 공식 캘린더 검증(2026-06-10)
        ("2026-06-17","FOMC 금리결정","14:00"),
        ("2026-07-29","FOMC 금리결정","14:00"),
        ("2026-09-16","FOMC 금리결정","14:00"),
        ("2026-10-28","FOMC 금리결정","14:00"),
        ("2026-12-09","FOMC 금리결정","14:00"),
        # v2.26.3: 2027 FOMC — 연준 공식 캘린더 확인(2026-12-12 조회, 페이지 Last Update 2026-12-09 · 각 일정은 직전 회의 확정 전까지 잠정)
        ("2027-01-27","FOMC 금리결정","14:00"),
        ("2027-03-17","FOMC 금리결정","14:00"),
        ("2027-04-28","FOMC 금리결정","14:00"),
        ("2027-06-09","FOMC 금리결정","14:00"),
        ("2027-07-28","FOMC 금리결정","14:00"),
        ("2027-09-15","FOMC 금리결정","14:00"),
        ("2027-10-27","FOMC 금리결정","14:00"),   # 10/26~27: 페이지에 'Monetary Policy Strategy Meeting' 병기·SEP 표시 없음 — 정례 8회 중 하나라 금리결정 라벨 유지[추정]
        ("2027-11-17","FOMC 금리결정","14:00"),
        # 2028 첫 회의(1/25~26) — 같은 페이지 기재(잠정). 소진 경고 시작 2027-09-18 → 2027-11-27
        ("2028-01-26","FOMC 금리결정","14:00"),
        # 미 CPI — BLS 공식 일정표 검증(2026-06-10)
        ("2026-06-10","미 CPI(5월)","08:30"),
        ("2026-07-14","미 CPI(6월)","08:30"),
        ("2026-08-12","미 CPI(7월)","08:30"),
        ("2026-09-11","미 CPI(8월)","08:30"),
        ("2026-10-14","미 CPI(9월)","08:30"),
        ("2026-11-10","미 CPI(10월)","08:30"),
        ("2026-12-10","미 CPI(11월)","08:30"),
        # v2.26.3: 2027 CPI — BLS 공식 일정표 확인(2026-12-12 조회 · 괄호=기준월, 27년 12월분은 2028-01 발표라 미포함)
        ("2027-01-13","미 CPI(12월)","08:30"),
        ("2027-02-11","미 CPI(1월)","08:30"),
        ("2027-03-10","미 CPI(2월)","08:30"),
        ("2027-04-13","미 CPI(3월)","08:30"),
        ("2027-05-12","미 CPI(4월)","08:30"),
        ("2027-06-10","미 CPI(5월)","08:30"),
        ("2027-07-14","미 CPI(6월)","08:30"),
        ("2027-08-11","미 CPI(7월)","08:30"),
        ("2027-09-14","미 CPI(8월)","08:30"),
        ("2027-10-14","미 CPI(9월)","08:30"),
        ("2027-11-10","미 CPI(10월)","08:30"),
        ("2027-12-10","미 CPI(11월)","08:30"),
        # v2.26.3: 미 고용보고서 — BLS 공식 일정표(schedule/news_release/empsit.htm, 2026-12-12 조회) 2027 발표 12건(기준월 26년 12월~27년 11월)
        #   첫 금요일 관례와 다른 달: 1/8(1/1 신정 이월) · 10/8(기준주 규칙) — 관례 대신 공식값 고정
        ("2027-01-08","미 고용보고서","08:30"),
        ("2027-02-05","미 고용보고서","08:30"),
        ("2027-03-05","미 고용보고서","08:30"),
        ("2027-04-02","미 고용보고서","08:30"),
        ("2027-05-07","미 고용보고서","08:30"),
        ("2027-06-04","미 고용보고서","08:30"),
        ("2027-07-02","미 고용보고서","08:30"),
        ("2027-08-06","미 고용보고서","08:30"),
        ("2027-09-03","미 고용보고서","08:30"),
        ("2027-10-08","미 고용보고서","08:30"),
        ("2027-11-05","미 고용보고서","08:30"),
        ("2027-12-03","미 고용보고서","08:30"),
        # 실적 — 회사 공시 전(통상 2~3주 전 확정)이라 예상치
        ("2026-07-23","하이퍼스케일러 실적 시작(예상)","16:00"),
        ("2026-08-27","NVDA 실적(예상)","16:00"),
        # 한은 금통위 — 통방일 10:00 KST (2026-07-06 검색 검증: 7/16 기대 지배적)
        ("2026-07-16","한은 금통위(기준금리)","10:00","KST"),
    ]
    _today=datetime.now(timezone.utc).date()   # (EVENTS 정의 시점 — 함수 하단 today보다 먼저 필요)
    # v2.26.3: 정적 FOMC·CPI·고용보고서 목록이 60일 이내 소진되면 로그 경고(텔레그램·화면·판정 무변경) · 항목별 try — 오타 날짜 1행이 수집 전체를 멈추지 않게
    _last={}
    for _k in ("FOMC","CPI","고용보고서"):
        try:
            _lst=_last[_k]=max((r[0] for r in EVENTS if _k in r[1]),default="")
            if not _lst or (datetime.strptime(_lst,"%Y-%m-%d").date()-_today).days<=60: print(f"[events] 정적 캘린더 {_k} 마지막 {_lst or '없음'} — 60일 이내 소진, 연준·BLS 공식 일정으로 갱신 필요")
        except Exception as _e: print(f"[events] 정적 캘린더 {_k} 점검 실패: {_e!r}")
    # 미 고용보고서 폴백 — 정적 공식 목록의 마지막 날짜 이후에만, 당월 발표분부터. '(관례)' 라벨
    #   BLS 관례: 기준주(12일이 든 일~토) 종료 후 셋째 금요일 08:30 ET · 연초 이월: 1/1~1/3 → 1주 뒤(2016·2020·2021·2025·2026·2027 선례)
    #   · 7/3·7/4 금요일(독립기념일·대체휴일) → 전날 목요일(2015·2020·2025·2026) — BLS 아카이브 132건(2015-07~2026-12 발표) 중 129건 재현(불일치 3건 = 2025 예산 공백 여파)
    try:
        _ref=(_today.replace(day=1)-timedelta(days=1)).replace(day=1)   # 전월 기준월 = 당월 발표분
        for _ in range(3):
            _d12=_ref.replace(day=12)
            _rel=_d12+timedelta(days=(5-_d12.weekday())%7+20)   # 기준주 토요일 + 20일 = 셋째 금요일
            if _rel.month==1 and _rel.day<=3: _rel+=timedelta(days=7)
            elif (_rel.month,_rel.day) in ((7,3),(7,4)): _rel-=timedelta(days=1)
            if _rel.isoformat()>_last.get("고용보고서",""): EVENTS.append((_rel.isoformat(),"미 고용보고서(관례)","08:30"))
            _ref=(_ref+timedelta(days=32)).replace(day=1)
    except Exception as _e: print(f"[events] 고용보고서 관례 계산 실패: {_e!r}")
    now=datetime.now(timezone.utc); today=now.date()
    out=[]
    for row in EVENTS:
        d,name,t=row[0],row[1],row[2]; _tz=row[3] if len(row)>3 else "ET"
        try:
            ed=datetime.strptime(d,"%Y-%m-%d").date()
            hh,mm=map(int,t.split(":"))
            _zone=timezone(timedelta(hours=9)) if _tz=="KST" else ET
            rel=datetime(ed.year,ed.month,ed.day,hh,mm,tzinfo=_zone).astimezone(timezone.utc)
            if (now-rel).total_seconds() > 12*3600:  # 발표 12시간 경과 → 제외
                continue
            out.append({"date":d,"name":name,"at":rel.isoformat(),"dday":max(0,(ed-today).days)})
        except Exception: pass
    out.sort(key=lambda x:x.get("at") or x["date"])
    return out[:14]


TG_TOKEN=os.environ.get("TELEGRAM_TOKEN","")
TG_CHAT=os.environ.get("TELEGRAM_CHAT_ID","")
NOTIFY_LOG={}        # {sha1[:16](본문): ISO시각} — data.json.notify_log 로 영속 (main에서 prev 복원)
NOTIFY_TTL_H=24
def tg_send(text, force=False, key=None):
    """텔레그램 발송 — 공통 dedup 계층(v2.23.6, HANDOFF §7.7): 동일 본문 24h 내 재송신 금지. force=True(🎯 적중 등)만 TTL 무시."""
    if not TG_TOKEN or not TG_CHAT: return False
    now=datetime.now(timezone.utc)
    for k,ts in list(NOTIFY_LOG.items()):   # TTL 만료 정리
        try:
            if (now-datetime.fromisoformat(ts)).total_seconds()>NOTIFY_TTL_H*3600: NOTIFY_LOG.pop(k,None)
        except Exception: NOTIFY_LOG.pop(k,None)
    h=hashlib.sha1((key or text).encode("utf-8")).hexdigest()[:16]   # v2.26.3: key 지정 시 본문 대신 key로 24h 중복 차단(🚨 본문은 hits·VIX·요약이 섞여 매번 달라 본문 해시로는 안 걸림)
    if not force and h in NOTIFY_LOG:
        print("텔레그램 dedup 억제(24h 내 동일 본문):",text[:40].replace("\n"," ")); return False
    try:
        data=urllib.parse.urlencode({"chat_id":TG_CHAT,"text":text,"parse_mode":"HTML","disable_web_page_preview":"true"}).encode()
        req=urllib.request.Request(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",data=data)
        urllib.request.urlopen(req,timeout=10).read()
        NOTIFY_LOG[h]=now.isoformat(timespec="seconds")
        return True
    except Exception as e:
        print("텔레그램 발송 실패:",str(e)[:100]); return False

def maybe_alert(prev, ew, summary, prices, fred, base_ew=None):
    """위험 단계가 '상향 전환'될 때만 알림 (스팸 방지)."""
    # 조기경보 단계: g<a<r 순서 + 3축이면 최상
    order={"g":0,"a":1,"r":2}
    def tier(e):
        if not e: return 0
        if e.get("risk"): return 3                       # 위험 = 3축+점수3+강한2 (calc_early와 동일 기준)
        return order.get(e.get("st","g"),0)
    prev_ew=(prev or {}).get("early",{}) if prev else {}
    if isinstance(base_ew,dict): prev_ew=base_ew   # v2.26.3: 직전이 피드 장애 사이클이면 main이 넘긴 마지막 정상 사이클 단계와 비교(복구 직후 가짜 🚨 차단)
    cur_t, prev_t = tier(ew), tier(prev_ew)
    label={0:"안정",1:"주의",2:"경계",3:"위험"}
    # 상향 전환(악화)일 때만 — 완화는 알림 안 함(스팸 방지)
    if cur_t>prev_t and cur_t>=1:
        hits=ew.get("hits",[])
        vix=(prices.get("^VIX") or {}).get("price")
        hy=(fred.get("hyoas") or {}).get("value") if fred and fred.get("ok") else None
        lines=[
            f"🚨 <b>폭락탐지기</b> — 단계 상향",
            f"<b>{label[prev_t]} → {label[cur_t]}</b>",
        ]
        if hits: lines.append("신호: "+" · ".join(html.escape(str(h),quote=False) for h in hits[:4]))   # v2.26.3: parse_mode=HTML — 동적 텍스트 &<> 이스케이프(미처리 시 400 can't parse entities로 조용히 실패)
        meta=[]
        if vix is not None: meta.append(f"VIX {vix:.0f}")
        if hy is not None: meta.append(f"HY {hy:.2f}%")
        if meta: lines.append(" / ".join(meta))
        if summary and summary.get("text"): lines.append("\n"+html.escape(str(summary["text"])[:120],quote=False))
        lines.append("\n<a href='https://jisk.net/'>대시보드 열기</a>")
        lines.append("<i>보조 경보입니다. 단독 매매 근거로 삼지 마세요.</i>")
        sent=tg_send("\n".join(lines),key=f"🚨 {label[prev_t]}→{label[cur_t]}")   # v2.26.3: 같은 전환은 NOTIFY_TTL_H(24h) 쿨다운
        print("알림 발송:" , "성공" if sent else "실패/미설정", f"({label[prev_t]}→{label[cur_t]})")

def _gc_get(path, start, end):
    url = GC_SITE.rstrip("/") + path + "?start=" + start + "&end=" + end + "&limit=100"
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + GC_TOKEN,
        "Content-Type": "application/json",
        "User-Agent": "ai-monitor"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8", "replace"))

def fetch_visit_stats(prev):
    """GoatCounter /stats/hits 로 누적 방문자 + 시간대(0~23시) 분포. 실패 시 직전 값 유지."""
    cv = (prev or {}).get("visitors")
    ch = (prev or {}).get("visit_hours")
    if not GC_TOKEN:
        print("[방문자] GOATCOUNTER_API_TOKEN 비어있음 → 시크릿(Repository/이름) 확인. 유지:", cv)
        return cv, ch
    start = "2020-01-01T00:00:00Z"
    end = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00:00Z")
    try:
        j = _gc_get("/api/v0/stats/hits", start, end)
    except Exception as e:
        code = getattr(e, "code", ""); body = ""
        try:
            if hasattr(e, "read"): body = e.read().decode("utf-8", "replace")[:160]
        except Exception: pass
        print("[방문자] API 오류 /stats/hits:", code, str(e)[:100], body)
        return cv, ch
    # 총 방문자
    t = j.get("total")
    if isinstance(t, str): t = int(t.replace(",", "").strip() or 0)
    visitors = int(t) if isinstance(t, (int, float)) else cv
    # 시간대 합산 (경로별 stats[].hourly 24칸, 사이트 타임존 기준)
    hh = [0] * 24; got = False
    for hit in j.get("hits", []):
        for st in hit.get("stats", []):
            hr = st.get("hourly")
            if isinstance(hr, list) and len(hr) >= 24:
                for i in range(24):
                    try: hh[i] += int(hr[i] or 0)
                    except Exception: pass
                got = True
    hours = hh if got else ch
    print("[방문자] 수집:", visitors, "| 시간대합:", (sum(hh) if got else "응답에 hourly 없음"))
    return visitors, hours

KLR_OLD_BASIS="장중(구 규칙)"   # v2.26.3: 사용자 결정①(12/12) 이전 진입 — 장중 10분 표본 진입·채점 그대로(사후조정 금지), 감사 필드만 병기
KLR_EOD_KNOWN={"2026-07-07":"주의","2026-11-13":"주의"}   # v2.26.3: 기존 2건 진입일 EOD 상태 [확정: data.json 이력 — 07-07 마감 후 2.0·강1, 11-13 22:22Z~ 1.5·강0]
def _klr_eod_after(mkt_date):
    """v2.26.3: 마감 확정 시각 = 그날 17:40 ET(정규장 마감 +100분, 반일장 포함 안전) — [확정: data.json 8/17~12/11 실측] SPY 일봉 종가는 마감 후 ~30분까지 정정,
    SKEW 등 조기경보 입력은 ~+80분(드물게 +100분)까지 갱신 · 17~18 ET는 CME 정비시간(선물 정지). tz DB 부재 시 22:40Z(EST 기준 — EDT엔 1시간 늦을 뿐)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.strptime(mkt_date+" 17:40","%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
    except Exception:
        return datetime.strptime(mkt_date+" 22:40","%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
def _klr_spy_daily():
    """v2.26.3: 감사 소급용 SPY 일봉 종가 [(거래소 날짜, 종가)] 1년 — 구 규칙 항목의 spx0_close·min_close_pct 1회 산출에만 사용(실패 시 다음 사이클 재시도)."""
    last=None
    for host in ("query1","query2"):
        try:
            res=json.loads(get(f"https://{host}.finance.yahoo.com/v8/finance/chart/SPY?range=1y&interval=1d"))["chart"]["result"][0]
            off=(res.get("meta") or {}).get("gmtoffset") or 0
            cl=res["indicators"]["quote"][0].get("close") or []
            return [(time.strftime("%Y-%m-%d",time.gmtime(t+off)),c) for t,c in zip(res.get("timestamp") or [],cl) if c is not None]
        except Exception as ex: last=ex
    raise last or Exception("SPY daily fetch failed")
def _klr_audit_close(e, bars, cut):
    """v2.26.3: 구 규칙 항목 감사 — spx0_close(진입일 일봉 종가) · min_close_pct(진입일 종가 대비 추적 구간 일봉 종가 최저, 0 상한). 판정·통계·적중 미사용.
    추적 구간 = 구 규칙이 실제로 추적한 날과 동일: 진행 중이면 확정 종가(cut)까지, 적중이면 적중일 전날까지, 종결(90일차 첫 사이클)이면 89일차까지."""
    c0=dict(bars).get(e.get("entry_date"))
    e["spx0_close"]=round(c0,2) if c0 else None; e["min_close_pct"]=None
    if not c0: return
    win=[c for d,c in bars if e["entry_date"]<d<=cut]
    if e.get("hit_date"): win=[c for d,c in bars if e["entry_date"]<d<e["hit_date"]]
    elif e.get("status")=="미적중(종결)": win=win[:89]
    e["min_close_pct"]=round(min([0.0]+[(round(c,2)/e["spx0_close"]-1)*100 for c in win]),2)

# v2.26.5(T2 표시 전용): KLR 비교 기준 — 리플레이 2007~2026(in-sample) · 조기경보 경계+ 날 → 60거래일 안 SPX 종가 −10%(HY +150bp 경로는 HY 이력 3년창이라 제외)
#   base60 = 아무 날 · sig60 = 경계+ 날 · rule60 = 단순 규칙 '63거래일 고점 대비 −7%' 날(같은 사건 정의) — 판정·진입·채점·게이트 무관
KLR_REF_P={"base60":14.7,"base60_2010":11.4,"sig60":28.0,"sig60_2010":16.3,"rule60":29.8}
def _ansr(p, b):
    """aNSR(KLR 조정 잡음/신호비) = 헛경보율 ÷ 적중률 = [(1−p)/(1−b)]·[b/p] (p = 신호 뒤 사건 확률, b = 기준율).
    1 미만 = 무작위보다 나음 · 1 = 정보 없음 · p=0(적중 0) → None(무한대)."""
    return round(((1-p)/(1-b))*(b/p),2) if p and 0<b<1 and 0<p<=1 else None
KLR_REF={**KLR_REF_P,"ansr":_ansr(KLR_REF_P["sig60"]/100,KLR_REF_P["base60"]/100),"ansr_2010":_ansr(KLR_REF_P["sig60_2010"]/100,KLR_REF_P["base60_2010"]/100),
         "src":"리플레이 2007~2026(in-sample) · 조기경보 경계+ 날 → 60거래일 안 S&P500 종가 −10%만(HY +150bp 경로는 이력 3년창이라 제외) · 단순 규칙 = 63거래일 고점 대비 −7%"}
def update_klr(prev, ew, prices, fred, now=None):
    """KLR 원장(사전등록 자동 집행) — 사람 손 개입 없이:
    ① '경계'+ 최초 진입일의 SPY 종가·HY OAS를 박제 ② 60거래일(민감도 40/90) 창에서
    SPX −10%(종가) 또는 HY +150bp(매 사이클) 적중을 자동 채점 ③ 재점등 30거래일 쿨다운 관리.
    v2.26.3: 진입 판정은 마감 확정 후 첫 사이클의 EOD 조기경보 상태로만, SPX 채점은 일봉 종가로만(이전 진입 2건은 장중 구 규칙 그대로 + 감사 필드).
    전향(prospective) 전용 — 과거 소급 없음. SPY 결측 시 원장 동결(전진·진입 모두 정지) · HY 결측일 진입은 hy0=None → SPX 경로만 채점."""
    now=now or datetime.now(timezone.utc)
    k=(prev or {}).get("klr") or {"entries":[],"since_last_td":None,"last_mkt":None,
       "proto":"경계+ 진입(마감 확정 후 EOD 상태·SPY 종가 박제) → 60거래일 · SPX 종가 −10% ∨ HY +150bp = 적중 · 쿨다운 30거래일 · 민감도 40/90 병기 · n<5 유보"}
    spy=(prices or {}).get("SPY") or {}
    px=spy.get("regClose") or spy.get("price"); mt=spy.get("mt")
    hyo=((fred or {}).get("hyoas") or {}); hy=hyo.get("value")
    if not (spy.get("ok") and px and mt):
        return k                                   # 원장 동결
    mkt_date=datetime.fromtimestamp(mt,tz=timezone.utc).strftime("%Y-%m-%d")
    # 가드(v2.23.6): 야후가 전일 regularMarketTime을 되돌려주는 사이클(8/6 실측 — last_mkt 8/05↔8/06 4회 왕복 → td +4 과다계수)
    #   → 시장일 '역행'이면 이 사이클 원장 동결(전진·진입 정지). 거래일 = 시장일 전진 횟수만 계수.
    if k.get("last_mkt") and mkt_date<k["last_mkt"]:
        print("[klr] 시장일 역행 감지:",k["last_mkt"],"→",mkt_date,"— 원장 동결"); return k
    # 1회성 보정(v2.23.6): 위 결함으로 2026-07-07 진입건 td·since_last_td가 NYSE 실거래일보다 +4 → −4. 감사 필드 td_corr 박제(append-only 유지)
    if not k.get("td_corr_v2236"):
        for e in k["entries"]:
            if e.get("entry_date")=="2026-07-07" and not e.get("hit_date") and e.get("status") in ("추적중","60미적중·90추적"):
                e["td"]=max(0,e.get("td",0)-4)
                e["td_corr"]={"delta":-4,"reason":"8/6 last_mkt 역행 4회(data.json 커밋 239fbea7·482a0677·e5788e7c·c7ecb354)","applied":mkt_date}
                if e["td"]<=60 and e["status"]=="60미적중·90추적": e["status"]="추적중"
        if k.get("since_last_td") is not None: k["since_last_td"]=max(0,k["since_last_td"]-4)
        k["td_corr_v2236"]=True
    # v2.26.3: 규칙 개정 기록(1회) — 기존 항목엔 entry_basis·eod_state만 추가(기존 필드 불변, append-only)
    if not k.get("basis"):
        for e in k["entries"]:
            e.setdefault("entry_basis",KLR_OLD_BASIS); e.setdefault("eod_state",KLR_EOD_KNOWN.get(e.get("entry_date")))
        k["basis"]={"entry_basis":"종가","since":now.strftime("%Y-%m-%d"),"ver":"v2.26.3",
                    "rule":"진입 = 마감 확정(17:40 ET) 후 첫 사이클의 EOD 조기경보 경계+ · 박제 = 그날 SPY 일봉 종가 · SPX 채점 = 일봉 종가만 · HY +150bp 경로 불변 · 이전 진입은 장중(구 규칙) 채점 유지"}
    eod_ok=now>=_klr_eod_after(mkt_date)
    close=spy.get("regClose") or spy.get("reg")
    eod_now=bool(eod_ok and close and k.get("eod_mkt")!=mkt_date)   # v2.26.3: 그날 마감 확정 후 첫 사이클(1회) — 종가 결측이면 다음 사이클 재시도
    if any(e.get("entry_basis")==KLR_OLD_BASIS and "spx0_close" not in e for e in k["entries"]):   # v2.26.3: 구 규칙 항목 감사 소급(1회)
        try:
            _bars=_klr_spy_daily(); _cut=mkt_date if eod_ok else (datetime.strptime(mkt_date,"%Y-%m-%d")-timedelta(days=1)).strftime("%Y-%m-%d")
            for e in k["entries"]:
                if e.get("entry_basis")==KLR_OLD_BASIS and "spx0_close" not in e: _klr_audit_close(e,_bars,_cut)
        except Exception as ex: print("[klr] 감사 소급 실패(다음 사이클 재시도):",str(ex)[:80])
    new_day=(k.get("last_mkt")!=mkt_date)
    if new_day:
        k["last_mkt"]=mkt_date
        if k.get("since_last_td") is not None: k["since_last_td"]+=1
    for e in k["entries"]:
        if e.get("status") in ("추적중","60미적중·90추적"):
            if new_day and mkt_date>e["entry_date"]: e["td"]=e.get("td",0)+1
            if e.get("entry_basis")=="종가":   # v2.26.3: 종가 기준 항목 — 마감 확정 사이클의 일봉 종가로만 SPX 채점(장중 표본 미사용)
                if eod_now and mkt_date>e["entry_date"]:
                    pct=round((close/e["spx0"]-1)*100,2); e["spx_now_pct"]=pct
                    e["min_spx_pct"]=min(e.get("min_spx_pct",0.0),pct)
            else:
                pct=round((px/e["spx0"]-1)*100,2); e["spx_now_pct"]=pct
                e["min_spx_pct"]=min(e.get("min_spx_pct",0.0),pct)
                if eod_now and e.get("spx0_close") and mkt_date>e["entry_date"]:   # v2.26.3: 구 규칙 항목 감사 — 종가 기준 최저 병기(채점 미사용)
                    e["min_close_pct"]=min(e.get("min_close_pct") or 0.0,round((close/e["spx0_close"]-1)*100,2))
            if hy is not None and e.get("hy0") is not None:
                bp=round((hy-e["hy0"])*100,1); e["hy_now_bp"]=bp
                e["max_hy_bp"]=max(e.get("max_hy_bp",0.0),bp)
            hit_spx=e["min_spx_pct"]<=-10; hit_hy=e.get("max_hy_bp",0.0)>=150
            if (hit_spx or hit_hy) and not e.get("hit_date"):
                e["hit_date"]=mkt_date; e["hit_td"]=e["td"]
                e["hit_reason"]="SPX -10%" if hit_spx else "HY +150bp"
                e["hit40"]=e["td"]<=40; e["hit60"]=e["td"]<=60
                e["status"]="적중" if e["td"]<=60 else "90일내 적중(60기준 미적중)"
            elif e["td"]>=90 and (e.get("entry_basis")!="종가" or eod_now or e["td"]>90):   # v2.26.3: 종가 항목은 90일차 종가 채점 후 종결
                e["status"]="미적중(종결)"
            elif e["td"]>60 and e["status"]=="추적중":
                e["status"]="60미적중·90추적"
    tier=3 if ew.get("risk") else (2 if ew.get("st")=="r" else (1 if ew.get("st")=="a" else 0))
    open_exists=any(e.get("status") in ("추적중","60미적중·90추적") for e in k["entries"])
    cd_ok=(k.get("since_last_td") is None) or (k["since_last_td"]>=30)
    dup=any(e.get("entry_date")==mkt_date for e in k["entries"])
    if eod_now and tier>=2 and not open_exists and cd_ok and not dup:   # v2.26.3: 진입은 마감 확정 사이클의 EOD 상태로만(장중 일시 경계는 진입 안 함)
        k["entries"].append({"entry_date":mkt_date,"tier":("위험" if tier==3 else "경계"),
            "spx0":close,"inst":"SPY종가","entry_basis":"종가","eod_state":("위험" if tier==3 else "경계"),"hy0":hy,"hy0_date":hyo.get("date"),
            "td":0,"min_spx_pct":0.0,"max_hy_bp":0.0,"status":"추적중"})
        k["since_last_td"]=0
    if eod_now: k["eod_mkt"]=mkt_date
    adj=[e for e in k["entries"] if e.get("hit60") is True or e.get("td",0)>60 and not e.get("hit60")]
    hit60=sum(1 for e in adj if e.get("hit60"))
    k["stats"]={"n":len(adj),"hit60":hit60,"miss60":len(adj)-hit60,
                "near7":sum(1 for e in k["entries"] if e.get("td",0)>60 and not e.get("hit_date") and (e.get("min_spx_pct") or 0)<=-7),
                "open":sum(1 for e in k["entries"] if e.get("status")=="추적중"),
                "hold":("n<5 결론 유보" if len(adj)<5 else "")}
    _p=(hit60/len(adj)) if adj else None   # v2.26.5: 전향 적중률·aNSR(기준율 = 리플레이 base60, 전향 적중엔 HY 경로 포함 → aNSR 약간 유리) — 표시 전용
    k["stats"]["prec60"]=round(_p*100,1) if _p is not None else None
    k["stats"]["ansr"]=_ansr(_p,KLR_REF_P["base60"]/100) if _p else None
    k["ref"]=KLR_REF
    _bb=k["stats"]["by_basis"]={}   # v2.26.3: n≥5 게이트는 전체 건수 — 진입 기준별 내역만 병기
    for e in adj:
        _b=_bb.setdefault(e.get("entry_basis") or KLR_OLD_BASIS,{"n":0,"hit60":0}); _b["n"]+=1; _b["hit60"]+=1 if e.get("hit60") else 0
    return k

def main():
    # 이전 data.json 로드 (요약 캐싱 + 이력 누적용)
    prev=None
    prev_exists=os.path.exists("data.json")
    try:
        with open("data.json","r",encoding="utf-8") as f: prev=json.load(f)
    except Exception: prev=None
    # v2.23.6: 텔레그램 dedup 로그 복원(24h TTL) — 모든 발송이 tg_send 한 곳을 거침
    NOTIFY_LOG.clear()
    if isinstance((prev or {}).get("notify_log"),dict): NOTIFY_LOG.update(prev["notify_log"])
    if prev_exists and prev is None:   # v2.26.3: 파싱 실패면 게이트 ②가 어차피 저장을 막음 → 수집·통지 전에 중단(prev=None 기준 🚀·📋·🎯·🔌 허위 재통지·모델 호출 차단)
        print("⛔ 스키마 게이트 차단: ['이전 data.json 파싱 실패'] — 수집 생략")
        try: tg_send("⛔ <b>스키마 게이트</b>\n이전 data.json 파싱 실패\ndata.json 미갱신 — 이전 상태 보존, Actions 로그 확인 필요")
        except Exception: pass
        return
    news=fetch_news()
    prices=fetch_prices()
    vix_ts_sync(prices,prev)                                          # v2.26.3: VIX 기간구조 비율 동기화(mt 차 >15분 → 마지막 동기 비율)
    fred=fetch_fred()
    cape_adjust(fred,prices)                                          # v2.26.0 T1: 수동 CAPE 가격조정 + ECY (charts·버블·AI v3가 조정값 사용)
    # 피드 건강: 침묵 실패 방어 — 실패 종목·코어 생존 여부를 데이터에 동봉
    _failed=[k for k,v in prices.items() if not (isinstance(v,dict) and v.get("ok"))]
    _core_dead=[k for k in ("^VIX","SPY","QQQ","HYG") if k in _failed]
    feed={"fail":len(_failed),"failed":_failed[:12],"core_dead":_core_dead}
    if _core_dead or len(_failed)>=8:
        print("⚠ 피드 이상:", len(_failed), "실패", ("· 코어 사망: "+",".join(_core_dead)) if _core_dead else "")
    _pf=(prev or {}).get("feed",{}) if prev else {}
    _was_bad=bool(_pf.get("core_dead")) or _pf.get("fail",0)>=8
    _now_bad=bool(_core_dead) or len(_failed)>=8
    if _now_bad and not _was_bad:
        tg_send("🔌 <b>데이터 수집 이상</b>\n실패 "+str(len(_failed))+"종목"
                +(" · 코어 사망: "+", ".join(_core_dead) if _core_dead else "")
                +"\n대시보드 판정 신뢰 불가 — Actions 로그 확인 필요")
    ipo,_ipo_new=check_ipo_watch(prev)
    for _lb,_c in _ipo_new:   # 필터 통과 + 미통지 티커만 1회 (v2.23.6 — OAIW/ANTW 테마 ETF 재발화 차단)
        _q=lambda v: html.escape(str(v),quote=False)   # v2.26.3: 야후 종목명 등 외부 문자열 HTML 이스케이프
        tg_send(f"🚀 <b>{_lb} 상장 감지</b>\n티커: {_q(_c.get('ticker'))} ({_q(_c.get('name'))}) · {_q(_c.get('exchange'))}\n야후 EQUITY 등록 확인 — 검증 필요 · 이 티커는 재통지하지 않음")
    charts=fetch_charts(fred)
    fragility=build_fragility(prev)
    ebp=fetch_ebp(prev)
    ew=calc_early(prices,fred,charts)
    ew["inputs"]=ew_inputs(prices,fred,charts)   # R3 출석부
    _hp=(prev or {}).get("history") if isinstance((prev or {}).get("history"),list) else []
    _last_good=dict(_hp[-1]) if (_was_bad and _hp and isinstance(_hp[-1],dict)) else None   # v2.26.3: 직전 장애 사이클이면 🚨 비교 기준 = 동결된 history[-1](마지막 정상) — update_history가 prev를 제자리 수정하므로 먼저 떠 둠
    _hist_frz=_now_bad and bool(_hp)
    history=list(_hp) if _hist_frz else update_history(prev,ew)   # v2.26.3: 피드 장애 사이클은 이력 동결(history[-1]·comp 덮어쓰기 금지 — 일별 표본·다음 🚨 기준 오염 방지)
    _pk0=[dict(e) for e in ((((prev or {}).get("klr") or {}).get("entries")) or []) if isinstance(e,dict)]   # v2.26.3: update_klr가 prev.klr를 제자리 수정 → 📋·🎯 비교용 직전 원장을 먼저 떠 둠(이전: 같은 객체 비교라 한 번도 발송 안 됨)
    klr=update_klr(prev,ew,prices,fred)
    # KLR 원장 이벤트 알림 — 사전등록 집행 통지 (드문 이벤트만)
    try:
        _pk=_pk0; _ck=klr.get("entries",[])
        if len(_ck)>len(_pk):
            _e=_ck[-1]; tg_send(f"📋 <b>KLR 원장 진입</b>\n{_e['entry_date']} {_e['tier']} · 기준 SPY {_e['spx0']} · HY {_e['hy0']}%\n60거래일 자동 채점 시작 (SPX −10% ∨ HY +150bp)")
        _ps={e.get("entry_date"):e.get("status") for e in _pk}
        for _e in _ck:
            if "적중"==(_e.get("status") or "")[:2] and (_ps.get(_e.get("entry_date")) or "")[:2]!="적중":
                tg_send(f"🎯 <b>KLR 적중</b> {_e['entry_date']} 진입건 — {_e.get('hit_reason')} ({_e.get('hit_td')}거래일차)",force=True)
    except Exception: pass
    gpu=fetch_gpu_price(prev)
    # S2 전이 통지(1회 · v2.23.6, A7 피드장애 알림 사각 보강): 48h+ 수집 중단 → AI 앵커 판정 제외 진입/해제
    _pg=((prev or {}).get("gpu") or {}) if prev else {}
    if gpu.get("excluded") and not _pg.get("excluded"):
        tg_send("🔌 <b>GPU 시세 수집 중단 48h+</b>\nH100 임대가 마지막 실수집 "+str(gpu.get("last_ok"))+"Z · 유지값 $"+str(gpu.get("median"))
                +"\nS2 규칙: AI 앵커는 종합 판정에서 제외(체인 단독 모드) — computeprices 401 → COMPUTEPRICES_KEY 시크릿 확인")
    elif _pg.get("excluded") and not gpu.get("excluded"):
        tg_send("✅ <b>GPU 시세 수집 복구</b>\nH100 $"+str(gpu.get("median"))+"/시간 · AI 앵커 판정 복귀")
    obs=fetch_obs(prices)                                              # v2.24.0 관찰전용 5종(판정 무영향)
    try: ai3=fetch_ai3(prev,prices,fred,charts,fragility)             # v2.26.0 AI v3 관찰 · v2.26.9 종합 AI 칸 입력 — 예외가 수집을 죽이지 않게
    except Exception as _e:
        print("[ai3] 예외 → 직전 유지:",type(_e).__name__,_e); ai3=(prev or {}).get("ai3") if isinstance((prev or {}).get("ai3"),dict) else None
    if history and not _hist_frz and isinstance(ai3,dict) and isinstance(ai3.get("verdict"),dict): history[-1]["ai3"]=ai3["verdict"].get("lv")   # v2.26.6: AI 관찰 판정 이력(편입 검토용)
    comp=composite_verdict(prices,fred,charts,ew,klr,gpu,obs,ebp,ai3)     # v2.26.9: ai3 뒤로 이동(AI 칸 입력) · v2.26.0 종합 판정 PY 미러(현행+그림자 b+게이지 a) — 판정 주체는 index.html, 여기선 이력·병기·드리프트 검출
    if history and not _hist_frz: history[-1]["comp"]={k:comp.get(k) for k in ("cur","shadow","credit","ai","sys","regime","stress","tot")}
    try: summary=summarize_engine(prev,prices,fred,charts,ew,klr,gpu,obs,news)   # v2.24.0 엔진 실측 접지 요약 · v2.25.0 4행(변화·진단·시나리오·스탠스)
    except Exception as _e:                                                         # 요약 예외가 전체 수집을 죽이지 않게 — 직전 요약 유지 + 오류 표기
        print("[summary] 예외 → 직전 요약 유지:",type(_e).__name__,_e)
        summary=dict((prev or {}).get("summary") or {}) if isinstance((prev or {}).get("summary"),dict) else {}
        summary.update({"change":"요약 생성 오류("+type(_e).__name__+") — 직전 문장 유지","by":"engine"}); summary.setdefault("regime",""); summary.setdefault("text",summary["change"])
    _psum=(prev or {}).get("summary")
    if _now_bad and isinstance(_psum,dict) and isinstance(_psum.get("_today"),dict): summary["_today"]=_psum["_today"]   # v2.26.3: 피드 장애 사이클은 _today(다음 날 '전일' 비교 기준) 갱신 생략 — 마지막 정상 팩트 유지
    visitors, visit_hours = fetch_visit_stats(prev)
    data={"updated":datetime.now(timezone.utc).isoformat(timespec="seconds"),"version":VERSION,
          "prices":prices,"news":news,"edgar":fetch_edgar(prev),"notify_log":dict(NOTIFY_LOG),
          "fred":fred,"charts":charts,"summary":summary,
          "early":ew,"history":history,"events":merge_events(upcoming_events(), fetch_earnings_events()),"gpu":gpu,"visitors":visitors,"visit_hours":visit_hours,"feed":feed,"breadth":dict(zip(("pct50","n"),_breadth(prices))),"ipo_watch":ipo,"fragility":fragility,"ebp":ebp,"klr":klr,"obs":obs,"comp":comp,"ai3":ai3}
    _gate=schema_gate(prev_exists,prev,ew,history,klr,ipo)   # R3 현관 검문
    if _gate:
        print("⛔ 스키마 게이트 차단:",_gate)
        try: tg_send("⛔ <b>스키마 게이트</b>\n"+" · ".join(_gate)+"\ndata.json 미갱신 — 이전 상태 보존, Actions 로그 확인 필요")
        except Exception: pass
        try:   # v2.26.3: 차단 중에도 발송 기록만 영속 — 디스크의 이전 data.json 원본에 notify_log만 교체(그 외 상태 불변) → 같은 ⛔·🚀 24h 재발송 억제(이전: 매 사이클)
            if prev is not None:
                with open("data.json","r",encoding="utf-8") as f: _raw=json.load(f)
                if isinstance(_raw,dict) and _raw.get("notify_log")!=NOTIFY_LOG:
                    _raw["notify_log"]=dict(NOTIFY_LOG)
                    with open("data.json","w",encoding="utf-8") as f: json.dump(_raw,f,ensure_ascii=False,indent=1)
        except Exception as e: print("[gate] notify_log 영속 실패:",str(e)[:80])
        return
    # v2.26.3: 위험 단계 상향 🚨 알림을 저장 뒤 → 저장 전으로 이동(발송 기록이 notify_log에 영속 · 이전엔 한 번도 기록 안 됨)
    try: maybe_alert(prev, ew, summary, prices, fred, base_ew=_last_good)
    except Exception as e: print("알림 처리 오류:",str(e)[:100])
    data["notify_log"]=dict(NOTIFY_LOG)
    with open("data.json","w",encoding="utf-8") as f:
        json.dump(data,f,ensure_ascii=False,indent=1)
    # 월간 아카이브: 이달 스냅샷 없으면 1회 저장 — FRED 3년창 제한 우회 + 자체 히트율/거짓경보율 데이터 축적 (워크플로가 archive/ 커밋)
    try:
        os.makedirs("archive",exist_ok=True)
        _arc=os.path.join("archive",datetime.now(timezone.utc).strftime("%Y-%m")+".json")
        if not os.path.exists(_arc):
            import shutil; shutil.copyfile("data.json",_arc)
            print("[archive] 월간 스냅샷 저장:",_arc)
    except Exception as e:
        print("[archive] 실패:",str(e)[:80])
    cached=" (캐시재사용)" if summary.get("_cached") else ""
    print("data.json 저장:",data["updated"],"| summary:",data["summary"]["by"]+cached,"| 조기경보:",ew["st"],ew["score"],"| 이력:",len(history),"일")

if __name__=="__main__":
    main()
