"""Public read-only sources. Unknown schemas and incomplete lists fail closed."""
import hashlib
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from domain import EXCHANGES, FRAMES, num, stamp
from memory_guard import BrowserMemoryGuard, release_memory


def public_json(base, path, headers=None, _deadline=None, _max_bytes=8*1024*1024, **params):
    url = base+path+("?"+urlencode(params) if params else "")
    for attempt in range(2):
        remaining=(_deadline-time.monotonic()) if _deadline else 30
        if remaining<=0: raise ValueError("SCAN_BUDGET_EXCEEDED")
        try:
            request = Request(url, headers={"User-Agent":"CryptoWatchlist/1.0 public market data", "Accept":"application/json",**(headers or {})})
            with urlopen(request, timeout=min(8,remaining)) as response:
                raw=response.read(_max_bytes+1)
                if len(raw)>_max_bytes: raise ValueError("RESPONSE_TOO_LARGE")
                payload = json.loads(raw)
            if isinstance(payload, dict):
                code = str(payload.get("code", payload.get("retCode", "0")))
                if code not in ("0", "00000", "200000", "200"):
                    raise ValueError("API_ERROR_"+code[:20])
            return payload
        except HTTPError as error:
            if error.code in (429,500,502,503,504) and attempt == 0:
                time.sleep(1.5)
                continue
            raise ValueError("HTTP_"+str(error.code)) from None
        except (TimeoutError, OSError):
            if attempt == 0:
                time.sleep(1)
                continue
            raise ValueError("NETWORK_UNAVAILABLE") from None


# Binance spot market-data host matches BinanceProvider in the user's attached
# square_desk/providers.py. The separate USDT-futures host is not a spot alias.
_BINANCE_PROXY = os.getenv("BINANCE_PROXY_URL", "").strip().rstrip("/")
BASES = {"Binance":(_BINANCE_PROXY or os.getenv("BINANCE_FUTURES_BASE", "https://fapi.binance.com").rstrip("/"),
                    _BINANCE_PROXY or os.getenv("BINANCE_SPOT_BASE", "https://data-api.binance.vision").rstrip("/")),
    "Bybit":((os.getenv("BYBIT_PROXY_URL", "").strip() or _BINANCE_PROXY or "https://api.bybit.com").rstrip("/"),)*2, "OKX":("https://www.okx.com",)*2,
    "Bitget":("https://api.bitget.com",)*2, "Gate":("https://api.gateio.ws/api/v4",)*2,
    "KuCoin":("https://api-futures.kucoin.com","https://api.kucoin.com")}


def candle(t, o, h, l, c, v, tb=None):
    values = [num(x) for x in (t,o,h,l,c,v)]
    if any(x is None for x in values):
        raise ValueError("INVALID_OHLCV")
    t,o,h,l,c,v = values
    if t > 100000000000: t /= 1000
    if min(o,h,l,c) <= 0 or v < 0 or h < max(o,l,c) or l > min(o,h,c):
        raise ValueError("INVALID_OHLCV_RANGE")
    row = dict(t=int(t),o=o,h=h,l=l,c=c,v=v)
    tb_v = num(tb)
    if tb_v is not None and tb_v >= 0:
        row["tb"] = tb_v
    return row


def utc_days_from_4h(rows):
    days = {}
    for row in rows:
        days.setdefault(row["t"]//86400*86400, {})[row["t"]] = row
    result = []
    for start,group in sorted(days.items()):
        expected = [start+i*14400 for i in range(6)]
        if sorted(group) != expected: continue
        ordered = [group[t] for t in expected]
        result.append(candle(start,ordered[0]["o"],max(r["h"] for r in ordered),min(r["l"] for r in ordered),ordered[-1]["c"],sum(r["v"] for r in ordered)))
    return result


class Exchange:
    def __init__(self, name):
        self.name = name
        self.catalog = {"futures":{},"spot":{}}
        self.errors = {}
        self.observed = {}
        self.deadline = None

    def get(self, market, path, **params):
        if self.deadline is not None: params["_deadline"]=self.deadline
        return public_json(BASES[self.name][market=="spot"], path, **params)

    def refresh(self):
        for market in ("futures","spot"):
            try:
                self.catalog[market] = self.load(market)
                if not self.catalog[market]: raise ValueError("EMPTY_USDT_CATALOG")
                self.errors.pop(market,None)
                self.observed[market] = time.time()
            except Exception as error:
                self.catalog[market] = {}
                self.errors[market] = str(error)[:80] if isinstance(error,ValueError) else type(error).__name__
        return self

    def load(self, market):
        future = market == "futures"
        found = {}

        def add(base, symbol, price, turnover, factor=1, funding=None, oi_usd=None, funding_interval_h=None):
            base = "BTC" if base == "XBT" else base
            price, turnover, funding, oi_usd = num(price), num(turnover), num(funding), num(oi_usd)
            if not base: return
            if price is not None and price <= 0: price = None
            if oi_usd is not None and oi_usd <= 0: oi_usd = None
            fi_h = int(num(funding_interval_h)) if num(funding_interval_h) and num(funding_interval_h) > 0 else None
            # Same-symbol identities are checked against the CMC universe separately.
            if base in found: raise ValueError("DUPLICATE_BASE_INSTRUMENT_"+base)
            found[base] = {"exchange":self.name,"market":market,"symbol":symbol,"coin":base,
                "price":price,"turnover":turnover,"funding_rate":funding,"funding_interval_h":fi_h,"oi_usd":oi_usd,"factor":num(factor),
                "status":"OK" if price else "TICKER_MISSING","captured_at":stamp()}

        if self.name == "Binance":
            prefix = "/fapi/v1" if future else "/api/v3"
            metadata_params={} if future else {"permissions":"SPOT","showPermissionSets":"false","symbolStatus":"TRADING"}
            instruments = self.get(market,prefix+"/exchangeInfo",**metadata_params)["symbols"]
            prices = {x["symbol"]:x for x in self.get(market,prefix+"/ticker/24hr")}
            fi_map = {}
            prem_map = {}
            if future:
                try:
                    for fi in self.get(market, "/fapi/v1/fundingInfo"):
                        sym_f = fi.get("symbol")
                        hrs = num(fi.get("fundingIntervalHours"))
                        if sym_f and hrs and hrs > 0:
                            fi_map[sym_f] = int(hrs)
                except Exception:
                    pass
                try:
                    for pm in self.get(market, "/fapi/v1/premiumIndex"):
                        sym_p = pm.get("symbol")
                        if sym_p:
                            prem_map[sym_p] = pm
                except Exception:
                    pass
            for x in instruments:
                if x.get("quoteAsset") != "USDT" or x.get("status") != "TRADING": continue
                if future and x.get("contractType") != "PERPETUAL": continue
                p = prices.get(x["symbol"],{})
                pm = prem_map.get(x["symbol"],{}) if future else {}
                add(x["baseAsset"],x["symbol"],p.get("lastPrice"),p.get("quoteVolume"),
                    funding=pm.get("lastFundingRate") if future else None,
                    funding_interval_h=fi_map.get(x["symbol"], 8) if future else None)
        elif self.name == "Bybit":
            category = "linear" if future else "spot"
            instruments, cursor = [], ""
            for _ in range(10):
                params = {"category":category,"limit":1000}
                if cursor: params["cursor"] = cursor
                data = self.get(market,"/v5/market/instruments-info",**params)["result"]
                instruments.extend(data["list"])
                cursor = data.get("nextPageCursor")
                if not cursor: break
            else: raise ValueError("INCOMPLETE_INSTRUMENT_PAGINATION")
            prices = {x["symbol"]:x for x in self.get(market,"/v5/market/tickers",category=category)["result"]["list"]}
            for x in instruments:
                if x.get("quoteCoin") != "USDT" or x.get("status") != "Trading": continue
                if future and x.get("contractType") != "LinearPerpetual": continue
                p = prices.get(x["symbol"],{})
                fi_min = num(x.get("fundingInterval")) if future else None
                fi_h = max(1, int(round(fi_min / 60))) if (fi_min and fi_min > 0) else (8 if future else None)
                add(x["baseCoin"],x["symbol"],p.get("lastPrice"),p.get("turnover24h"),funding=p.get("fundingRate") if future else None,oi_usd=p.get("openInterestValue") if future else None,funding_interval_h=fi_h)
        elif self.name == "OKX":
            kind = "SWAP" if future else "SPOT"
            instruments = self.get(market,"/api/v5/public/instruments",instType=kind)["data"]
            prices = {x["instId"]:x for x in self.get(market,"/api/v5/market/tickers",instType=kind)["data"]}
            oi_map = {}
            if future:
                try:
                    oi_map = {x["instId"]:x for x in self.get(market,"/api/v5/public/open-interest",instType="SWAP")["data"]}
                except Exception:
                    oi_map = {}
            for x in instruments:
                if x.get("state") != "live": continue
                if future and (x.get("settleCcy") != "USDT" or x.get("ctType") != "linear"): continue
                if not future and x.get("quoteCcy") != "USDT": continue
                base = x["instId"].split("-")[0] if future else x["baseCcy"]
                p = prices.get(x["instId"],{})
                # SWAP volCcy24h is base units (multiply by last price for USDT turnover); SPOT volCcy24h is quote turnover.
                lp = num(p.get("last"))
                vc = num(p.get("volCcy24h"))
                turn = (vc * lp if (vc is not None and lp is not None) else None) if future else vc
                oi_okx = None
                if future:
                    oi_r = oi_map.get(x["instId"],{})
                    oi_ccy = num(oi_r.get("oiCcy"))
                    oi_okx = num(oi_r.get("oiUsd")) or ((oi_ccy * lp) if (oi_ccy is not None and lp is not None) else None)
                add(base,x["instId"],p.get("last"),turn,oi_usd=oi_okx)
        elif self.name == "Bitget":
            category = "USDT-FUTURES" if future else "SPOT"
            instruments = self.get(market,"/api/v3/market/instruments",category=category)["data"]
            prices = {x["symbol"]:x for x in self.get(market,"/api/v3/market/tickers",category=category)["data"]}
            for x in instruments:
                if x.get("quoteCoin") != "USDT": continue
                if str(x.get("isRwa","")).lower() == "yes" or str(x.get("isReality","")).lower() == "yes": continue
                if x.get("instrumentType",x.get("symbolType","crypto")) not in ("crypto",""): continue
                if future and x.get("type") != "perpetual": continue
                if x.get("status") not in (None,"online","normal","live"): continue
                p = prices.get(x["symbol"],{})
                lp, oi_raw = num(p.get("lastPrice")), num(p.get("openInterest"))
                oi_val = num(p.get("openInterestUsd")) or (oi_raw * lp if (oi_raw and lp) else None)
                add(x["baseCoin"],x["symbol"],p.get("lastPrice"),p.get("turnover24h"),funding=p.get("fundingRate") if future else None,oi_usd=oi_val if future else None)
        elif self.name == "Gate":
            instruments = self.get(market,"/futures/usdt/contracts" if future else "/spot/currency_pairs")
            prices = {x["contract" if future else "currency_pair"]:x for x in self.get(market,"/futures/usdt/tickers" if future else "/spot/tickers")}
            for x in instruments:
                symbol = x["name" if future else "id"]
                if not symbol.endswith("_USDT") or x.get("in_delisting"): continue
                if not future and x.get("trade_status") != "tradable": continue
                if future and x.get("type") != "direct": continue
                p = prices.get(symbol,{})
                lp_g, qm_g, ts_g = num(p.get("last")), num(x.get("quanto_multiplier",1)) or 1.0, num(p.get("total_size") or x.get("position_size"))
                oi_g = (ts_g * qm_g * lp_g) if (future and ts_g and lp_g) else None
                add(symbol[:-5],symbol,p.get("last"),p.get("volume_24h_quote" if future else "quote_volume"),x.get("quanto_multiplier",1),funding=(p.get("funding_rate") or x.get("funding_rate")) if future else None,oi_usd=oi_g)
        elif self.name == "KuCoin":
            if future:
                for x in self.get(market,"/api/v1/contracts/active")["data"]:
                    if x.get("quoteCurrency") != "USDT" or x.get("settleCurrency") != "USDT" or x.get("isInverse"): continue
                    if x.get("status") != "Open" or x.get("marketType","CRYPTO") != "CRYPTO": continue
                    if x.get("assetClass","CRYPTO") != "CRYPTO": continue
                    lp_k, mult_k, oi_k = num(x.get("lastTradePrice")), num(x.get("multiplier")) or 1.0, num(x.get("openInterest"))
                    oi_usd_k = (oi_k * mult_k * lp_k) if (oi_k and lp_k) else None
                    add(x["baseCurrency"],x["symbol"],x.get("lastTradePrice"),x.get("turnoverOf24h"),x.get("multiplier"),funding=x.get("fundingFeeRate"),oi_usd=oi_usd_k)
            else:
                prices = {x["symbol"]:x for x in self.get(market,"/api/v1/market/allTickers")["data"]["ticker"]}
                for x in self.get(market,"/api/v2/symbols")["data"]:
                    if x.get("quoteCurrency") != "USDT" or not x.get("enableTrading"): continue
                    p = prices.get(x["symbol"],{})
                    add(x["baseCurrency"],x["symbol"],p.get("last"),p.get("volValue"))
        return found

    def fill_binance_oi(self, symbols):
        if self.name != "Binance" or "futures" in self.errors:
            return
        targets = [
            (s, self.catalog["futures"][s])
            for s in symbols
            if s in self.catalog["futures"]
            and self.catalog["futures"][s].get("price")
            and self.catalog["futures"][s].get("oi_usd") is None
        ]
        if not targets:
            return
        def one(item):
            _, row = item
            try:
                res = self.get("futures", "/fapi/v1/openInterest", symbol=row["symbol"])
                qty = num(res.get("openInterest"))
                if qty is not None and qty > 0 and row.get("price"):
                    row["oi_usd"] = qty * row["price"]
            except Exception:
                pass
        with ThreadPoolExecutor(max_workers=6, thread_name_prefix="bn_oi") as pool:
            list(pool.map(one, targets))

    def select(self, coin, pinned=None):
        allow_spot_fallback = os.getenv("ALLOW_SPOT_FALLBACK", "true").lower() == "true"
        if pinned:
            market, symbol = pinned
            row = self.catalog[market].get(coin)
            if market in self.errors:
                if market == "futures" and allow_spot_fallback and "spot" not in self.errors and coin in self.catalog["spot"]:
                    return {**self.catalog["spot"][coin], "fallback_reason": "FUTURES_" + str(self.errors["futures"])}
                return {"status":"ACCESS_ERROR","error":self.errors[market]}
            return row if row and row["symbol"] == symbol else {"status":"NOT_LISTED"}
        if "futures" in self.errors:
            if allow_spot_fallback and "spot" not in self.errors and coin in self.catalog["spot"]:
                return {**self.catalog["spot"][coin], "fallback_reason": "FUTURES_" + str(self.errors["futures"])}
            return {"status":"ACCESS_ERROR","error":self.errors["futures"]}
        if coin in self.catalog["futures"]: return self.catalog["futures"][coin]
        if "spot" in self.errors: return {"status":"ACCESS_ERROR","error":self.errors["spot"]}
        return self.catalog["spot"].get(coin,{"status":"NOT_LISTED"})

    def candles(self, instrument, frame, now):
        market,symbol = instrument["market"],instrument["symbol"]
        future = market == "futures"
        if self.name == "Binance":
            data = self.get(market,("/fapi/v1" if future else "/api/v3")+"/klines",symbol=symbol,interval=frame,limit=200)
            return [candle(*x[:6], tb=x[9] if len(x) > 9 else None) for x in data]
        if self.name == "Bybit":
            data = self.get(market,"/v5/market/kline",category="linear" if future else "spot",symbol=symbol,
                interval={"1h":"60","4h":"240","1d":"D","1w":"W"}[frame],limit=200)["result"]["list"]
            return [candle(*x[:6]) for x in data]
        if self.name == "OKX":
            data = self.get(market,"/api/v5/market/candles",instId=symbol,bar={"1h":"1H","4h":"4H","1d":"1Dutc","1w":"1Wutc"}[frame],limit=200)["data"]
            live_rsi = os.getenv("LIVE_CANDLE_RSI", "true").lower() == "true"
            return [candle(x[0],*x[1:5],x[6]) for x in data if live_rsi or x[8] == "1"]
        if self.name == "Bitget":
            interval = {"1h":"1H","4h":"4H","1d":"1Dutc","1w":"1Wutc"}[frame]
            if frame == "1w":
                data = self.get(market,"/api/v3/market/history-candles",category="USDT-FUTURES" if future else "SPOT",symbol=symbol,
                    interval=interval,limit=100,endTime=int(now*1000))["data"]
                return [candle(*x[:6]) for x in data]
            data = self.get(market,"/api/v3/market/candles",category="USDT-FUTURES" if future else "SPOT",symbol=symbol,
                interval=interval,limit=200)["data"]
            return [candle(*x[:6]) for x in data]
        if self.name == "Gate":
            gate_interval = {"1h":"1h","4h":"4h","1d":"1d","1w":"7d"}[frame]
            if future:
                data = self.get(market,"/futures/usdt/candlesticks",contract=symbol,interval=gate_interval,limit=200)
                factor = instrument.get("factor")
                if factor is None: raise ValueError("CONTRACT_MULTIPLIER_MISSING")
                return [candle(x["t"],x["o"],x["h"],x["l"],x["c"],float(x["v"])*factor) for x in data]
            data = self.get(market,"/spot/candlesticks",currency_pair=symbol,interval=gate_interval,limit=200)
            return [candle(x[0],x[5],x[3],x[4],x[2],x[6]) for x in data]
        if self.name == "KuCoin":
            if future:
                data = self.get(market,"/api/v1/kline/query",symbol=symbol,granularity=FRAMES[frame]//60,
                    **{"from":int((now-201*FRAMES[frame])*1000),"to":int(now*1000)})["data"]
                factor = instrument.get("factor")
                if factor is None: raise ValueError("CONTRACT_MULTIPLIER_MISSING")
                return [candle(x[0],*x[1:5],float(x[5])*factor) for x in data]
            data = self.get(market,"/api/v1/market/candles",symbol=symbol,type={"1h":"1hour","4h":"4hour","1d":"1day","1w":"1week"}[frame],
                startAt=int(now-201*FRAMES[frame]),endAt=int(now))["data"]
            return [candle(x[0],x[1],x[3],x[4],x[2],x[5]) for x in data]
        raise ValueError("UNKNOWN_EXCHANGE")


def markets():
    with ThreadPoolExecutor(max_workers=6) as pool:
        # Different exchanges can load in parallel, each exchange remains sequential.
        return dict(zip(EXCHANGES,pool.map(lambda name:Exchange(name).refresh(),EXCHANGES)))


def cmc_rows(payload,include_stocks=False):
    data = payload.get("data",{}).get("cryptoCurrencyList")
    if not isinstance(data,list): raise ValueError("CMC_LISTING_SCHEMA_CHANGED")
    result = []
    for x in data:
        tags = json.dumps(x.get("tags",[])).lower()
        text = (tags+" "+str(x.get("slug", ""))+" "+str(x.get("name", ""))).lower()
        is_stock=any(t in text for t in ("tokenized-stock","tokenized stock","tokenized-equit","stock-token","stock token","equity-token","tokenized etf","tokenized bond","tokenized fund","tokenized-index","tokenized index"))
        if is_stock and not include_stocks: continue
        quotes = x.get("quotes",[])
        quote = next((q for q in quotes if q.get("name") == "USD"),None) if isinstance(quotes,list) else quotes.get("USD")
        volume = num((quote or {}).get("volume24h"))
        if not x.get("id") or not x.get("symbol") or volume is None: raise ValueError("CMC_ROW_SCHEMA_CHANGED")
        q = quote or {}
        mcap = num(q.get("marketCap")) or num(x.get("selfReportedMarketCap"))
        fdv = num(q.get("fullyDilluttedMarketCap")) or num(q.get("fullyDilutedMarketCap")) or num(q.get("marketCapByTotalSupply"))
        circ_s = num(x.get("circulatingSupply")) or num(x.get("selfReportedCirculatingSupply"))
        max_s = num(x.get("maxSupply")) or num(x.get("totalSupply"))
        result.append({"id":int(x["id"]),"symbol":x["symbol"].upper(),"name":x["name"],"volume24h_usd":volume,
            "mcap":mcap,"fdv":fdv,"circ_supply":circ_s,"max_supply":max_s})
    return result


def volume_order_verified(rows,tolerance=.02):
    # Small adjacent reversals can occur between quote updates. Grossly different
    # ordering (such as a market-cap page with volume sort ignored) is rejected.
    return bool(rows) and all(row["volume24h_usd"]>=0 for row in rows) and all(
        b["volume24h_usd"]<=a["volume24h_usd"]*(1+tolerance)
        for a,b in zip(rows,rows[1:]))


class Browser:
    """Created and called only by the engine worker; Playwright is thread-affine."""
    def __init__(self):
        self.runtime = self.context = self.page = None
        self.browser = None
        self.xhr = {}
        self.diagnostics = {}

    def start(self):
        if self.page and not self.page.is_closed(): return
        from playwright.sync_api import sync_playwright
        self.runtime = sync_playwright().start()
        kwargs = {"headless":True,"args":["--disable-dev-shm-usage","--no-sandbox","--renderer-process-limit=1","--disable-extensions","--disable-background-networking",
            "--disable-gpu","--disable-webgl","--js-flags=--max-old-space-size=128"]}
        if os.getenv("BROWSER_CHANNEL"): kwargs["channel"] = os.environ["BROWSER_CHANNEL"]
        self.browser = self.runtime.chromium.launch(**kwargs)
        self.context = self.browser.new_context(locale="en-US",timezone_id="Asia/Kolkata",viewport={"width":1680,"height":800},service_workers="block")
        def route_request(route):
            host=urlsplit(route.request.url).hostname or ""
            analytics=("google-analytics.com","googletagmanager.com","doubleclick.net","googlesyndication.com","clarity.ms")
            blocked=route.request.resource_type in ("image","media","font") or any(host==d or host.endswith("."+d) for d in analytics)
            route.abort() if blocked else route.continue_()
        self.context.route("**/*",route_request)
        self.page = self.context.new_page()
        self.page.on("response",self.observe)

    def observe(self,response):
        if urlsplit(response.url).hostname != "capi.coinglass.com" or "/api/index/rsi/list" not in urlsplit(response.url).path: return
        try:
            data = response.json()
            raw = json.dumps(data,separators=(",",":"))
            self.xhr = {"path":"/api/index/rsi/list","http":response.status,"data_type":type(data.get("data")).__name__,
                "sha256":hashlib.sha256(raw.encode()).hexdigest(),"captured_at":stamp(),"payload":data}
        except Exception:
            self.xhr = {"status":"XHR_NOT_JSON","captured_at":stamp()}

    def universe(self):
        api_key=os.getenv("CMC_API_KEY","").strip()
        if api_key: return self.official_universe(api_key)
        full_error=None
        try: return self.complete_universe()
        except ValueError as error: full_error=str(error)[:100]
        # Same public CMC listing JSON; no SPA, Chromium or retained APIResponse bodies.
        all_rows = {}
        checked_rows = []
        seen_ids = set()
        duplicate_count=0
        cutoff_closed=False
        # CMC has used different public sort parameter spellings. Only accept one
        # when its returned values prove a globally descending volume page.
        base = "https://api.coinmarketcap.com"
        path = "/data-api/v3/cryptocurrency/listing"
        sort_key = None
        probe=None
        probe_notes=[]
        for candidate in ("volume_24h","volume24h"):
            params = {"start":1,"limit":100,"sortBy":candidate,"sortType":"desc","convert":"USD","cryptoType":"all","tagType":"all"}
            try: payload=public_json(base,path,**params)
            except ValueError as error:
                if str(error)=="HTTP_400":
                    probe_notes.append(candidate+":HTTP400")
                    continue
                raise
            rows=cmc_rows(payload,include_stocks=True)
            largest=max([1.0]+[b["volume24h_usd"]/a["volume24h_usd"] for a,b in zip(rows,rows[1:]) if a["volume24h_usd"]>0])
            probe_notes.append(candidate+":"+str(len(rows))+"rows/"+str(round((largest-1)*100,2))+"%up")
            if len(rows)>=2 and volume_order_verified(rows):
                sort_key = candidate
                probe=payload
                break
        if not sort_key: raise ValueError("CMC_VOLUME_SORT_NOT_VERIFIED ["+";".join(probe_notes)+"]")
        for offset in range(1,2001,100):
            payload=probe if offset==1 else public_json(base,path,start=offset,limit=100,sortBy=sort_key,sortType="desc",convert="USD",cryptoType="all",tagType="all")
            raw=cmc_rows(payload,include_stocks=True)
            if not raw: raise ValueError("CMC_INCOMPLETE_TOP500")
            fresh={r["id"] for r in raw}-seen_ids
            if len({r["id"] for r in raw})!=len(raw) or len(fresh)<len(raw)*.9:
                raise ValueError("CMC_DUPLICATE_PAGINATION")
            duplicate_count+=len(raw)-len(fresh)
            seen_ids.update(r["id"] for r in raw)
            checked_rows.extend(raw)
            if not volume_order_verified(checked_rows): raise ValueError("CMC_VOLUME_SORT_NOT_VERIFIED")
            rows=cmc_rows(payload)
            all_rows.update((r["id"],r) for r in rows)
            # Fetch an extra eligible page past the cutoff, then re-sort locally.
            # This handles small quote-order reversals and stock exclusions.
            if len(all_rows)>=600:
                ranked=sorted(all_rows.values(),key=lambda r:r["volume24h_usd"],reverse=True)
                cutoff=ranked[499]["volume24h_usd"]
                if max(r["volume24h_usd"] for r in raw)<cutoff:
                    cutoff_closed=True
                    break
            if len(raw)<100:
                cutoff_closed=len(all_rows)>=500
                break
            time.sleep(.3)
        ids = [r["id"] for r in all_rows.values()]
        if len(set(ids)) != len(ids): raise ValueError("CMC_DUPLICATE_PAGINATION")
        # Re-sort small changes occurring between paged requests, reject ambiguous symbols.
        selected = sorted(all_rows.values(),key=lambda r:r["volume24h_usd"],reverse=True)[:500]
        if len(selected) != 500: raise ValueError("CMC_INCOMPLETE_TOP500")
        if not cutoff_closed: raise ValueError("CMC_CUTOFF_NOT_VERIFIED")
        duplicate = {r["symbol"] for r in selected if sum(x["symbol"]==r["symbol"] for x in selected)>1}
        return {"coins":selected,"ambiguous_symbols":sorted(duplicate),"captured_at":stamp(),"epoch":time.time(),
            "source":"CMC public listing JSON; reported 24h USD volume; stock-tag filter; symbol collisions excluded from admission",
            "verification":{"sort_parameter":sort_key,"adjacent_tolerance_percent":2,"raw_rows_checked":len(checked_rows),
                "eligible_rows_resorted":len(all_rows),"page_overlap_deduplicated":duplicate_count,"selected":500,"exchange_universe_fallback":False}}

    def complete_universe(self):
        # Do not infer membership from a loosely sorted first page. A single
        # full public response is accepted only when totalCount == unique IDs.
        # It can be locally sorted even if individual source ranks are stale.
        payload=public_json("https://api.coinmarketcap.com","/data-api/v3/cryptocurrency/listing",
            start=1,limit=10000,sortBy="volume_24h",sortType="desc",convert="USD",cryptoType="all",tagType="all",
            _max_bytes=32*1024*1024)
        try: expected=int(payload["data"]["totalCount"])
        except (KeyError,ValueError,TypeError): raise ValueError("CMC_COMPLETE_COUNT_UNAVAILABLE") from None
        if not 500<=expected<=10000: raise ValueError("CMC_COMPLETE_COUNT_OUT_OF_RANGE")
        raw=cmc_rows(payload,include_stocks=True)
        ids={r["id"] for r in raw}
        if len(raw)!=expected or len(ids)!=expected: raise ValueError("CMC_COMPLETE_INVENTORY_NOT_VERIFIED")
        if any(r["volume24h_usd"]<0 for r in raw): raise ValueError("CMC_INVALID_VOLUME")
        eligible=cmc_rows(payload)
        selected=sorted(eligible,key=lambda r:(-r["volume24h_usd"],r["id"]))[:500]
        if len(selected)!=500: raise ValueError("CMC_INCOMPLETE_TOP500")
        duplicate={r["symbol"] for r in selected if sum(c["symbol"]==r["symbol"] for c in selected)>1}
        return {"coins":selected,"ambiguous_symbols":sorted(duplicate),"captured_at":stamp(),"epoch":time.time(),
            "source":"Complete CMC public inventory, exact totalCount/unique ID check; locally ranked by reported USD 24h volume; stock/ETF/bond exclusions",
            "verification":{"mode":"COMPLETE_INVENTORY","reported_total":expected,"unique_ids":len(ids),"eligible_crypto":len(eligible),
                "selected":500,"source_rank_used":False,"exchange_universe_fallback":False}}

    def official_universe(self,api_key):
        # Optional documented CMC API. The key travels in a header, never in URLs,
        # report content or the stored universe. No exchange-derived substitute.
        payload=public_json("https://pro-api.coinmarketcap.com","/v1/cryptocurrency/listings/latest",
            headers={"X-CMC_PRO_API_KEY":api_key},start=1,limit=1000,sort="volume_24h",sort_dir="desc",convert="USD")
        status=payload.get("status",{})
        if status.get("error_code",0)!=0: raise ValueError("CMC_API_ERROR_"+str(status.get("error_code")))
        data=payload.get("data")
        if not isinstance(data,list): raise ValueError("CMC_API_SCHEMA_CHANGED")
        converted={"data":{"cryptoCurrencyList":[{"id":row.get("id"),"symbol":row.get("symbol"),"name":row.get("name"),
            "slug":row.get("slug",""),"tags":row.get("tags",[]),
            "circulatingSupply":row.get("circulating_supply"),"totalSupply":row.get("total_supply"),"maxSupply":row.get("max_supply"),
            "quotes":[{"name":"USD",
            "volume24h":row.get("quote",{}).get("USD",{}).get("volume_24h"),
            "marketCap":row.get("quote",{}).get("USD",{}).get("market_cap"),
            "fullyDilutedMarketCap":row.get("quote",{}).get("USD",{}).get("fully_diluted_market_cap")}]} for row in data]}}
        raw=cmc_rows(converted,include_stocks=True)
        if not volume_order_verified(raw): raise ValueError("CMC_API_VOLUME_SORT_NOT_VERIFIED")
        if len({r["id"] for r in raw})!=len(raw): raise ValueError("CMC_API_DUPLICATE_IDS")
        eligible=cmc_rows(converted)
        ranked=sorted(eligible,key=lambda r:r["volume24h_usd"],reverse=True)
        if len(ranked)<500: raise ValueError("CMC_API_INCOMPLETE_TOP500")
        # Require a verified lower-volume tail beyond the500 crypto cutoff.
        if len(raw)>=1000 and raw[-1]["volume24h_usd"]>=ranked[499]["volume24h_usd"]:
            raise ValueError("CMC_API_CUTOFF_NOT_VERIFIED")
        selected=ranked[:500]
        duplicate={r["symbol"] for r in selected if sum(x["symbol"]==r["symbol"] for x in selected)>1}
        return {"coins":selected,"ambiguous_symbols":sorted(duplicate),"captured_at":stamp(),"epoch":time.time(),
            "source":"CMC official listings/latest; quote.USD.volume_24h; stock-tag exclusions; selected500",
            "verification":{"provider":"CMC official API","raw_rows_checked":len(raw),"eligible_rows_resorted":len(eligible),
                "selected":500,"exchange_universe_fallback":False}}

    def coinglass(self):
        guard=BrowserMemoryGuard().start()
        try:
            if guard.exceeded: raise ValueError("COINGLASS_MEMORY_BUDGET_EXCEEDED")
            result=self._coinglass()
            if guard.exceeded: raise ValueError("COINGLASS_MEMORY_BUDGET_EXCEEDED")
            return result
        except Exception:
            if guard.exceeded: raise ValueError("COINGLASS_MEMORY_BUDGET_EXCEEDED") from None
            raise
        finally:
            self.close()
            guard.stop()
            self.diagnostics=guard.summary()
            release_memory()

    def _coinglass(self):
        from playwright.sync_api import expect
        self.start()
        page = self.page
        self.xhr = {}
        page.goto("https://www.coinglass.com/RsiHeatMap",wait_until="domcontentloaded",timeout=60000)
        accept = page.get_by_role("button",name="Accept",exact=True)
        if accept.is_visible(): accept.click()
        expect(page.get_by_role("button",name="24h %",exact=True)).to_be_enabled(timeout=90000)
        page.get_by_role("combobox",name="Coin range",exact=True).click()
        page.get_by_text("Crypto",exact=True).last.click()
        count = page.get_by_role("combobox",name="Coins shown",exact=True)
        if count.inner_text().strip() != "All coins":
            count.click()
            page.get_by_text("All coins",exact=True).last.click()
        page.wait_for_timeout(1000)
        # Pagination is bounded; a partial table is never advertised as the full feed.
        text = page.locator("#rsi-table").inner_text()
        match = re.search(r"([\d,]+) items",text)
        if not match: raise ValueError("CG_TOTAL_COUNT_MISSING")
        total = int(match[1].replace(",",""))
        if total < 20 or total > 3000: raise ValueError("CG_UNEXPECTED_COUNT")
        feed = page.get_by_role("button",name=re.compile(r"^Updated ")).first
        label = feed.get_attribute("aria-label") or feed.inner_text()
        clock = re.search(r"Updated (\d{1,2}):(\d{2}):(\d{2})",label)
        if not clock: raise ValueError("CG_SOURCE_TIME_MISSING")
        local_seconds = (time.time()+19800)%86400
        age = (local_seconds-(int(clock[1])*3600+int(clock[2])*60+int(clock[3])))%86400
        if age > 600: raise ValueError("CG_STALE_FEED")
        headers=page.locator("#rsi-table thead th").all_inner_texts()
        indexes=cg_header_indexes(headers)
        result = {}
        for _ in range(160):
            raw = page.locator("#rsi-table tbody tr").evaluate_all("rows => rows.map(r => ({cells:Array.from(r.querySelectorAll('td')).map(c=>c.innerText),label:r.querySelector('button[aria-label^=\"Show \"]')?.getAttribute('aria-label')}))")
            added = 0
            for row in raw:
                symbol = re.fullmatch(r"Show (.+) on the chart",row.get("label") or "")
                cells = row["cells"]
                if not symbol or len(cells)<=max(indexes): continue
                symbol = symbol[1]
                if symbol in result: continue
                values = [num(cells[i].replace(",", "").replace("%", "")) for i in indexes]
                if any(v is not None and not 0<=v<=100 for v in values): raise ValueError("CG_INVALID_RSI")
                result[symbol] = dict(zip(("rsi_1h","rsi_4h","rsi_1d"),values),captured_at=stamp(),feed_age_seconds=round(age),bar_state="displayed/live; not used for entry")
                added += 1
            if len(result) >= total: break
            next_page = page.get_by_role("button",name="Next page",exact=True)
            if next_page.is_disabled() or not added: break
            old_first = raw[0].get("label") if raw else None
            next_page.click()
            page.wait_for_function("old => document.querySelector('#rsi-table tbody tr button[aria-label^=\"Show \" ]')?.getAttribute('aria-label') !== old",arg=old_first,timeout=15000)
        if len(result) != total: raise ValueError("CG_INCOMPLETE_PAGINATION_"+str(len(result))+"_OF_"+str(total))
        return result, self.xhr

    def close(self):
        # Release every layer even when a browser crashes or an earlier close fails.
        context,browser,runtime=self.context,self.browser,self.runtime
        self.page=self.context=self.browser=self.runtime=None
        for obj,method in ((context,"close"),(browser,"close"),(runtime,"stop")):
            if obj:
                try: getattr(obj,method)()
                except Exception: pass


def cg_header_indexes(headers):
    normalized=[re.sub(r"[^a-z0-9]","",h.lower()) for h in headers]
    result=[]
    for tf in ("1h","4h","1d"):
        aliases=(tf,"24h") if tf=="1d" else (tf,)
        matches=[i for i,label in enumerate(normalized) if any(label in (alias,"rsi"+alias,alias+"rsi") for alias in aliases)]
        if len(matches)!=1: raise ValueError("CG_HEADER_SCHEMA_CHANGED_"+tf.upper())
        result.append(matches[0])
    return result


def fear_and_greed():
    try:
        payload = public_json("https://api.alternative.me", "/fng/", limit=1)
        row = (payload.get("data") or [{}])[0]
        val = num(row.get("value"))
        if val is not None:
            return {"value": int(val), "label": str(row.get("value_classification") or "")}
    except Exception:
        pass
    return None


_CHAIN_LABELS = {
    "ethereum": "Ethereum", "solana": "Solana", "bsc": "BSC", "base": "Base",
    "arbitrum": "Arbitrum", "optimism": "Optimism", "polygon": "Polygon",
    "avalanche": "Avalanche", "sui": "Sui", "ton": "TON", "aptos": "Aptos",
    "near": "NEAR", "tron": "Tron", "fantom": "Fantom", "linea": "Linea",
    "scroll": "Scroll", "blast": "Blast", "mantle": "Mantle", "berachain": "Berachain",
    "sonic": "Sonic", "hyperliquid": "Hyperliquid", "hyperliquid_l1": "Hyperliquid",
}


def fetch_onchain_macro(_deadline=None):
    """Lightweight, 100% free macro on-chain metrics (Mempool.space; heavy DeFiLlama opt-in via DEFILLAMA_BULK_ENABLED=true)."""
    macro = {}
    if os.getenv("DEFILLAMA_BULK_ENABLED", "false").lower() == "true":
        # 1. Global Stablecoins MCap & 7d net mint/burn flow (DeFiLlama - multi-MB payload)
        try:
            stables = public_json("https://stablecoins.llama.fi", "/stablecoins",
                                  _deadline=_deadline, _max_bytes=8*1024*1024, includePrices="false")
            assets = stables.get("peggedAssets") if isinstance(stables, dict) else None
            if isinstance(assets, list):
                cur_tot = prev_tot = 0.0
                for a in assets:
                    cur = num((a.get("circulating") or {}).get("peggedUSD"))
                    prv = num((a.get("circulatingPrevWeek") or {}).get("peggedUSD"))
                    if cur and cur > 0:
                        cur_tot += cur
                        if prv and prv > 0:
                            prev_tot += prv
                if cur_tot > 0:
                    macro["stable_mcap"] = cur_tot
                    if prev_tot > 0:
                        macro["stable_7d_chg"] = cur_tot / prev_tot - 1.0
                        macro["stable_7d_net"] = cur_tot - prev_tot
        except Exception:
            pass
        # 2. Global DEX 24h volume & change (DeFiLlama - multi-MB payload)
        try:
            dexs = public_json("https://api.llama.fi", "/overview/dexs",
                               _deadline=_deadline, _max_bytes=4*1024*1024,
                               excludeTotalDataChart="true", excludeTotalDataChartBreakdown="true")
            if isinstance(dexs, dict):
                t24 = num(dexs.get("total24h"))
                c1d = num(dexs.get("change_1d"))
                if t24 and t24 > 0:
                    macro["dex_vol_24h"] = t24
                if c1d is not None:
                    macro["dex_vol_1d_chg"] = c1d / 100.0
        except Exception:
            pass
    # 3. BTC Mempool recommended fee & pending tx count (Mempool.space)
    try:
        fees = public_json("https://mempool.space", "/api/v1/fees/recommended",
                           _deadline=_deadline, _max_bytes=64*1024)
        if isinstance(fees, dict) and num(fees.get("halfHourFee")) is not None:
            macro["btc_fee_sat"] = int(num(fees.get("halfHourFee")))
    except Exception:
        pass
    try:
        mp = public_json("https://mempool.space", "/api/mempool",
                         _deadline=_deadline, _max_bytes=64*1024)
        if isinstance(mp, dict) and num(mp.get("count")) is not None:
            macro["btc_mempool_tx"] = int(num(mp.get("count")))
    except Exception:
        pass
    return macro


def fetch_defillama_protocols(_deadline=None):
    """Map ticker symbol -> {tvl, tvl_7d_chg, fees_24h, chain, protocol} from free DeFiLlama bulk APIs (opt-in to save bandwidth)."""
    if os.getenv("DEFILLAMA_BULK_ENABLED", "false").lower() != "true":
        return {}
    by_sym, by_name = {}, {}
    try:
        protos = public_json("https://api.llama.fi", "/protocols",
                             _deadline=_deadline, _max_bytes=16*1024*1024)
        if isinstance(protos, list):
            for x in protos:
                sym = str(x.get("symbol") or "").strip().upper()
                tvl = num(x.get("tvl"))
                if not sym or sym == "-" or tvl is None or tvl <= 0:
                    continue
                if sym not in by_sym or tvl > by_sym[sym]["tvl"]:
                    c7 = num(x.get("change_7d"))
                    rec = {
                        "tvl": tvl,
                        "tvl_7d_chg": (c7 / 100.0) if c7 is not None else None,
                        "chain": str(x.get("chain") or ""),
                        "protocol": str(x.get("name") or ""),
                        "slug": str(x.get("slug") or "").lower(),
                        "fees_24h": None,
                    }
                    by_sym[sym] = rec
                    if rec["slug"]:
                        by_name[rec["slug"]] = sym
                    if rec["protocol"]:
                        by_name[rec["protocol"].lower()] = sym
        release_memory()
    except Exception:
        pass
    try:
        fees = public_json("https://api.llama.fi", "/overview/fees",
                           _deadline=_deadline, _max_bytes=6*1024*1024,
                           excludeTotalDataChart="true", excludeTotalDataChartBreakdown="true")
        for x in (fees.get("protocols") or []) if isinstance(fees, dict) else []:
            f24 = num(x.get("total24h"))
            if f24 is None or f24 <= 0:
                continue
            slug = str(x.get("slug") or "").lower()
            name = str(x.get("name") or "").lower()
            sym = by_name.get(slug) or by_name.get(name)
            if sym and sym in by_sym:
                prev = by_sym[sym].get("fees_24h") or 0.0
                by_sym[sym]["fees_24h"] = max(prev, f24)
    except Exception:
        pass
    return by_sym



_EVM_CHAIN_IDS = {
    "ethereum": "1", "bsc": "56", "polygon": "137", "arbitrum": "42161",
    "optimism": "10", "avalanche": "43114", "base": "8453", "fantom": "250",
    "linea": "59144", "scroll": "534352", "blast": "81457", "mantle": "5000",
    "sonic": "146", "berachain": "80094", "cronos": "25",
}


def _free_json(url, post_body=None, _deadline=None, _max_bytes=512*1024):
    """Lightweight GET/POST JSON helper for GoPlus & Solana RPC (accepts code=1)."""
    remaining = (_deadline - time.monotonic()) if _deadline else 10
    if remaining <= 0:
        return None
    data = json.dumps(post_body).encode("utf-8") if post_body is not None else None
    headers = {"User-Agent": "CryptoWatchlist/1.0 public market data", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers)
    with urlopen(req, timeout=min(6, remaining)) as resp:
        raw = resp.read(_max_bytes + 1)
        if len(raw) > _max_bytes:
            return None
        return json.loads(raw)


def fetch_top10_holders_pct(chain_id, token_address, _deadline=None):
    """Return top-10 on-chain holder concentration (0.0..1.0) via free GoPlus API / Solana RPC."""
    if not chain_id or not token_address:
        return None
    ch = str(chain_id).lower().strip()
    addr = str(token_address).strip()
    # 1. GoPlus EVM / Solana / Sui
    try:
        if ch in _EVM_CHAIN_IDS:
            url = f"https://api.gopluslabs.io/api/v1/token_security/{_EVM_CHAIN_IDS[ch]}?contract_addresses={addr}"
            payload = _free_json(url, _deadline=_deadline)
            res = (payload or {}).get("result") or {}
            info = res.get(addr.lower()) or next(iter(res.values()), None) if isinstance(res, dict) else None
            holders = (info or {}).get("holders") if isinstance(info, dict) else None
            if isinstance(holders, list) and holders:
                pcts = [num(h.get("percent")) for h in holders[:10] if num(h.get("percent")) is not None]
                if pcts:
                    return min(1.0, max(0.0, sum(pcts)))
        elif ch == "solana":
            url = f"https://api.gopluslabs.io/api/v1/solana/token_security?contract_addresses={addr}"
            payload = _free_json(url, _deadline=_deadline)
            res = (payload or {}).get("result") or {}
            info = res.get(addr) or next(iter(res.values()), None) if isinstance(res, dict) else None
            holders = (info or {}).get("holders") if isinstance(info, dict) else None
            if isinstance(holders, list) and holders:
                pcts = [num(h.get("percent")) for h in holders[:10] if num(h.get("percent")) is not None]
                if pcts:
                    return min(1.0, max(0.0, sum(pcts)))
    except Exception:
        pass
    # 2. Fallback for Solana via public mainnet RPC
    if ch == "solana":
        try:
            rpc = "https://api.mainnet-beta.solana.com"
            sup_res = _free_json(rpc, {"jsonrpc": "2.0", "id": 1, "method": "getTokenSupply", "params": [addr]}, _deadline=_deadline)
            total_s = num((((sup_res or {}).get("result") or {}).get("value") or {}).get("uiAmount"))
            if total_s and total_s > 0:
                acc_res = _free_json(rpc, {"jsonrpc": "2.0", "id": 2, "method": "getTokenLargestAccounts", "params": [addr]}, _deadline=_deadline)
                accs = (((acc_res or {}).get("result") or {}).get("value")) or []
                if isinstance(accs, list) and accs:
                    top10 = sum(num(a.get("uiAmount")) or 0.0 for a in accs[:10])
                    if top10 > 0:
                        return min(1.0, max(0.0, top10 / total_s))
        except Exception:
            pass
    return None


_BAD_DEX_CHAINS = {"robinhood", "hyperliquid", "polymarket"}


def fetch_dexscreener_coin(symbol, ref_price=None, mcap=None, _deadline=None):
    """Fetch price- & mcap-verified on-chain DEX liquidity, 24h volume & buy/sell txns for one coin."""
    try:
        data = public_json("https://api.dexscreener.com", "/latest/dex/search",
                           _deadline=_deadline, _max_bytes=512*1024, q=symbol)
        pairs = data.get("pairs") if isinstance(data, dict) else None
        if not isinstance(pairs, list):
            return None
        sym_u = symbol.upper()
        mcap_f = num(mcap)
        max_valid_liq = (mcap_f * 0.85) if (mcap_f and mcap_f > 0) else None
        seen = set()
        total_liq = total_vol = 0.0
        buys = sells = 0
        top_liq = 0.0
        top_chain = top_dex = top_chain_raw = token_address = None
        matched = 0
        for p in pairs:
            ch_check = str(p.get("chainId") or "").lower()
            if ch_check in _BAD_DEX_CHAINS:
                continue
            base_sym = str((p.get("baseToken") or {}).get("symbol") or "").strip().upper()
            if base_sym != sym_u:
                continue
            p_usd = num(p.get("priceUsd"))
            if ref_price and ref_price > 0:
                if not p_usd or p_usd <= 0 or abs(p_usd - ref_price) / ref_price > 0.15:
                    continue
            liq = num((p.get("liquidity") or {}).get("usd")) or 0.0
            if liq < 1000:
                continue
            if max_valid_liq and liq > max_valid_liq:
                continue
            pid = (str(p.get("chainId") or ""), str(p.get("pairAddress") or ""))
            if pid in seen:
                continue
            seen.add(pid)
            matched += 1
            total_liq += liq
            vol24 = num((p.get("volume") or {}).get("h24")) or 0.0
            total_vol += vol24
            tx24 = (p.get("txns") or {}).get("h24") or {}
            buys += int(num(tx24.get("buys")) or 0)
            sells += int(num(tx24.get("sells")) or 0)
            if liq > top_liq:
                top_liq = liq
                ch_raw = str(p.get("chainId") or "").lower()
                top_chain_raw = ch_raw or None
                token_address = str((p.get("baseToken") or {}).get("address") or "").strip() or None
                top_chain = _CHAIN_LABELS.get(ch_raw, ch_raw.title() if ch_raw else None)
                dex_raw = str(p.get("dexId") or "").replace("-", " ").replace("_", " ").strip()
                top_dex = dex_raw.title() if dex_raw else None
        if not matched:
            return None
        tot_tx = buys + sells
        return {
            "dex_liq": total_liq,
            "dex_vol_24h": total_vol,
            "buys_24h": buys,
            "sells_24h": sells,
            "buy_pct": (buys / tot_tx) if tot_tx > 0 else None,
            "top_chain": top_chain,
            "top_chain_raw": top_chain_raw,
            "token_address": token_address,
            "top_dex": top_dex,
            "pair_count": matched,
        }
    except Exception:
        return None


def fetch_onchain_bundle(symbols, prices_map=None, mcap_map=None, _deadline=None):
    """Fetch bounded, fail-soft on-chain snapshot (macro + DeFiLlama TVL/Fees + DexScreener pools)."""
    prices_map = prices_map or {}
    mcap_map = mcap_map or {}
    sub_deadline = min(_deadline, time.monotonic() + 45) if _deadline else (time.monotonic() + 45)
    macro = fetch_onchain_macro(_deadline=sub_deadline)
    protos = fetch_defillama_protocols(_deadline=sub_deadline)
    target_syms = sorted({str(s).upper() for s in (symbols or []) if s})[:60]
    dex_map = {}

    def one(sym):
        if time.monotonic() >= sub_deadline:
            return sym, None
        res = fetch_dexscreener_coin(sym, prices_map.get(sym), mcap=mcap_map.get(sym), _deadline=sub_deadline)
        if res and res.get("top_chain_raw") and res.get("token_address") and time.monotonic() < sub_deadline:
            t10 = fetch_top10_holders_pct(res["top_chain_raw"], res["token_address"], _deadline=sub_deadline)
            if t10 is not None:
                res["top10_pct"] = t10
        time.sleep(0.12)
        return sym, res

    if target_syms and time.monotonic() < sub_deadline:
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="dex_oc") as pool:
            for sym, res in pool.map(one, target_syms):
                if res:
                    dex_map[sym] = res

    coins_out = {}
    for sym in target_syms:
        d = dex_map.get(sym) or {}
        pr = protos.get(sym) or {}
        if d or pr:
            coins_out[sym] = {
                "top_chain": d.get("top_chain") or (pr.get("chain") or None),
                "top_dex": d.get("top_dex"),
                "dex_liq": d.get("dex_liq"),
                "dex_vol_24h": d.get("dex_vol_24h"),
                "buys_24h": d.get("buys_24h"),
                "sells_24h": d.get("sells_24h"),
                "buy_pct": d.get("buy_pct"),
                "top10_pct": d.get("top10_pct"),
                "tvl": pr.get("tvl"),
                "tvl_7d_chg": pr.get("tvl_7d_chg"),
                "fees_24h": pr.get("fees_24h"),
            }
    return {"captured_at": stamp(), "epoch": time.time(), "macro": macro, "coins": coins_out}
