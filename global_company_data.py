# -*- coding: utf-8 -*-
"""
全市场公司数据获取（A股 / 港股 / 美股 / 未上市）
=================================================
解决「京东、阿里、腾讯等非 A 股公司查不到数据」的问题。

数据源优先级：
  1) A 股：本地库 → 巨潮官方 API → 东财/akshare
  2) 港股：akshare 港股财务指标（stock_financial_hk_analysis_indicator_em）
  3) 美股：akshare 美股财务指标（stock_financial_us_analysis_indicator_em）
  4) 兜底：**网络搜索年报/财务信息**（搜狗搜索 PDF + 网页正文）

对外接口：
    lookup_code_any(name)           -> {"market","code","name"} 或 None
    fetch_company_any(name)         -> 标准化财务指标 dict 或 None
    search_annual_report(name)      -> {"pdfs":[{title,url}], "text": "...", "note": ""}
    search_industry_info(keyword)   -> {"items":[...], "text": "...", "note": ""}
"""
import os
import re

import requests

UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 常见港美股代码映射（在线接口不可用时的兜底）
KNOWN_CODES = {
    # 港股
    "腾讯控股": ("HK", "00700"), "腾讯": ("HK", "00700"),
    "阿里巴巴": ("HK", "09988"), "阿里": ("HK", "09988"),
    "京东集团": ("HK", "09618"), "京东": ("HK", "09618"),
    "美团": ("HK", "03690"), "美团点评": ("HK", "03690"),
    "小米集团": ("HK", "01810"), "小米": ("HK", "01810"),
    "快手": ("HK", "01024"), "百度集团": ("HK", "09888"), "百度": ("HK", "09888"),
    "网易": ("HK", "09999"), "哔哩哔哩": ("HK", "09626"), "B站": ("HK", "09626"),
    "比亚迪股份": ("HK", "01211"), "中国移动": ("HK", "00941"),
    "建设银行": ("HK", "00939"), "工商银行": ("HK", "01398"),
    "招商银行": ("HK", "03968"), "中国平安": ("HK", "02318"),
    "农夫山泉": ("HK", "09633"), "海底捞": ("HK", "06862"),
    "安踏体育": ("HK", "02020"), "药明生物": ("HK", "02269"),
    "理想汽车": ("HK", "02015"), "小鹏汽车": ("HK", "09868"),
    "蔚来": ("HK", "09866"), "商汤": ("HK", "00020"),
    # 美股
    "京东": ("US", "JD"), "阿里巴巴": ("US", "BABA"), "百度": ("US", "BIDU"),
    "拼多多": ("US", "PDD"), "网易": ("US", "NTES"), "哔哩哔哩": ("US", "BILI"),
    "腾讯音乐": ("US", "TME"), "中通快递": ("US", "ZTO"), "理想汽车": ("US", "LI"),
    "小鹏汽车": ("US", "XPEV"), "蔚来": ("US", "NIO"), "新东方": ("US", "EDU"),
    # 美股知名公司（中英文/代码均可查，避免在线查询被墙时卡住）
    "苹果": ("US", "AAPL"), "苹果公司": ("US", "AAPL"), "APPLE": ("US", "AAPL"), "AAPL": ("US", "AAPL"),
    "微软": ("US", "MSFT"), "微软公司": ("US", "MSFT"), "MICROSOFT": ("US", "MSFT"), "MSFT": ("US", "MSFT"),
    "英伟达": ("US", "NVDA"), "英伟达公司": ("US", "NVDA"), "NVIDIA": ("US", "NVDA"), "NVDA": ("US", "NVDA"),
    "特斯拉": ("US", "TSLA"), "TESLA": ("US", "TSLA"), "TSLA": ("US", "TSLA"),
    "亚马逊": ("US", "AMZN"), "AMAZON": ("US", "AMZN"), "AMZN": ("US", "AMZN"),
    "谷歌": ("US", "GOOGL"), "ALPHABET": ("US", "GOOGL"), "GOOGLE": ("US", "GOOGL"), "GOOGL": ("US", "GOOGL"),
    "脸书": ("US", "META"), "META": ("US", "META"), "FACEBOOK": ("US", "META"),
    "台积电": ("US", "TSM"), "TSM": ("US", "TSM"),
    "英特尔": ("US", "INTC"), "INTC": ("US", "INTC"),
    "超威半导体": ("US", "AMD"), "AMD": ("US", "AMD"),
    "高通": ("US", "QCOM"), "QCOM": ("US", "QCOM"),
    "博通": ("US", "AVGO"), "AVGO": ("US", "AVGO"),
    "奈飞": ("US", "NFLX"), "网飞": ("US", "NFLX"), "NETFLIX": ("US", "NFLX"), "NFLX": ("US", "NFLX"),
    "可口可乐": ("US", "KO"), "KO": ("US", "KO"),
    "麦当劳": ("US", "MCD"), "MCD": ("US", "MCD"),
    "星巴克": ("US", "SBUX"), "SBUX": ("US", "SBUX"),
    "波音": ("US", "BA"), "BA": ("US", "BA"),
    "摩根大通": ("US", "JPM"), "JPMORGAN": ("US", "JPM"), "JPM": ("US", "JPM"),
    "伯克希尔": ("US", "BRK.B"), "BERKSHIRE": ("US", "BRK.B"),
    "沃尔玛": ("US", "WMT"), "WMT": ("US", "WMT"),
    "迪士尼": ("US", "DIS"), "DIS": ("US", "DIS"),
    "甲骨文": ("US", "ORCL"), "ORCL": ("US", "ORCL"),
    "思科": ("US", "CSCO"), "CSCO": ("US", "CSCO"),
    "IBM": ("US", "IBM"),
}

# 在线名单查询的一次性保护（东财全市场快照在受限网络下可能长时间挂起）
_SNAPSHOT = {"done": False, "df": None}
_LOOKUP_GUARD = {"depth": 0}

# 港股财务指标字段映射（akshare stock_financial_hk_analysis_indicator_em）
HK_FIELD_MAP = {
    "OPERATE_INCOME": "营业收入(元)",
    "OPERATE_INCOME_YOY": "营业收入同比(%)",
    "GROSS_PROFIT": "毛利(元)",
    "GROSS_PROFIT_RATIO": "毛利率(%)",
    "HOLDER_PROFIT": "归母净利润(元)",
    "HOLDER_PROFIT_YOY": "归母净利润同比(%)",
    "BASIC_EPS": "每股收益(元)",
    "DILUTED_EPS": "稀释每股收益(元)",
    "BPS": "每股净资产(元)",
    "PER_OI": "每股营收(元)",
    "PER_NETCASH_OPERATE": "每股经营现金流(元)",
}
# 美股财务指标字段映射（东财美股接口字段名不固定，用关键字模糊匹配）
US_FIELD_MAP = {
    "OPERATE_INCOME": "营业收入(元)",
    "OPERATE_INCOME_YOY": "营业收入同比(%)",
    "GROSS_PROFIT": "毛利(元)",
    "PARENT_HOLDER_NETPROFIT": "归母净利润(元)",
    "PARENT_HOLDER_NETPROFIT_YOY": "归母净利润同比(%)",
    "BASIC_EPS": "每股收益(元)",
}
# 美股模糊匹配规则：字段中文名 -> 列名关键字候选（按顺序）
US_FUZZY = {
    "ROE(%)": ("ROE_WEIGHT", "ROE_AVG", "ROE_DILUTED", "ROE"),
    "ROA(%)": ("ROA_WEIGHT", "ROA"),
    "毛利率(%)": ("GROSS_PROFIT_RATIO", "GROSS_MARGIN", "GROSS_PROFIT_RATE"),
    "净利率(%)": ("NET_PROFIT_RATIO", "NET_MARGIN", "PARENT_NETPROFIT_RATIO"),
    "每股净资产(元)": ("BPS", "NET_ASSET_PS"),
    "资产负债率(%)": ("DEBT_RATIO", "DEBT_ASSET_RATIO"),
    "总资产(元)": ("TOTAL_ASSETS",),
    "股东权益(元)": ("TOTAL_EQUITY", "TOTAL_PARENT_EQUITY"),
}


def _log(msg):
    print(f"[global_data] {msg}")


# ---------------------------------------------------------------- 代码查询
def _parse_code_with_market(raw):
    """
    解析申万表的完整股票代码（带市场后缀）→ (market, code)。
    形如：
      000725.SZ / 600519.SH  -> ("A", "000725"/"600519")
      0700.HK / 9618.HK      -> ("HK", "00700"/"09618")
      JD.O / BABA.N          -> ("US", "JD"/"BABA")
    """
    s = str(raw or "").strip().upper()
    if not s or s in ("NAN", "NONE", ""):
        return None, ""
    if "." in s:
        code, suffix = s.rsplit(".", 1)
        if suffix in ("SZ", "SH", "BJ"):
            return "A", code.zfill(6)
        if suffix == "HK":
            return "HK", code.zfill(5)
        if suffix in ("O", "N", "A", "P", "US"):
            return "US", code
        return "A", code.split(".")[0].zfill(6)
    # 无后缀：A 股 6 位数字
    if s.isdigit():
        return "A", s.zfill(6)
    return "US", s


def _hk_famous_snapshot(timeout=6):
    """
    东财港股知名公司名单（**带超时的一次性查询**）。
    受限网络下该接口可能长时间无响应，用线程 + 超时兜底，且整进程只试一次。
    """
    if _SNAPSHOT["done"]:
        return _SNAPSHOT["df"]
    _SNAPSHOT["done"] = True
    try:
        from concurrent.futures import ThreadPoolExecutor

        def _load():
            import akshare as ak
            return ak.stock_hk_famous_spot_em()

        with ThreadPoolExecutor(max_workers=1) as ex:
            df = ex.submit(_load).result(timeout=timeout)
        _SNAPSHOT["df"] = df
    except Exception as e:
        _log(f"港股名单在线查询跳过（{type(e).__name__}: {str(e)[:40]}）")
        _SNAPSHOT["df"] = None
    return _SNAPSHOT["df"]


def lookup_code_any(name):
    """
    查询公司代码，优先级：
      1) 申万映射表精确匹配（**覆盖 A股+港股+美股**，代码带市场后缀最准确）
      2) 港美股已知映射（严格精确，含常见美股中英文名）
      3) A 股本地库精确匹配
      4) 港美股在线名单（带超时，一次性）
      5) A 股模糊匹配（最后兜底）
    返回 {"market": "A"/"HK"/"US", "code": "...", "name": "..."} 或 None

    注意：内部加**重入保护**——步骤 5 会回调 report_downloader，而后者又会调用本函数，
    没有保护时会无限递归（表现为页面卡死）。
    """
    if _LOOKUP_GUARD["depth"] > 0:
        return None
    _LOOKUP_GUARD["depth"] += 1
    try:
        return _lookup_code_any_inner(name)
    finally:
        _LOOKUP_GUARD["depth"] -= 1


def _lookup_code_any_inner(name):
    text = str(name or "").strip()
    if not text:
        return None

    # 1) 申万映射表（最权威，含港美股）—— 精确匹配优先，再唯一包含匹配
    try:
        import pandas as pd
        mp = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "knowledge", "industry",
                          "最新个股申万行业分类(完整版-截至7月末).xlsx")
        if os.path.exists(mp):
            df = pd.read_excel(mp, dtype=str)
            df.columns = [c.strip() for c in df.columns]
            name_col = next((c for c in df.columns if "简称" in c), None)
            code_col = ("股票代码" if "股票代码" in df.columns
                        else next((c for c in df.columns if "代码" in c), None))
            if name_col and code_col:
                # 1a) 精确
                hit = df[df[name_col].astype(str).str.strip() == text]
                if len(hit) == 0:
                    # 1b) 包含匹配（仅当唯一时采用，避免"京东"命中"京东方A"）
                    cand = df[df[name_col].astype(str).str.contains(text, na=False)]
                    cand_exactish = cand[cand[name_col].astype(str).str.replace(
                        r"(-SW|-W|-U|-S|集团|控股|股份)$", "", regex=True).str.strip() == text]
                    hit = cand_exactish if len(cand_exactish) == 1 else (cand if len(cand) == 1 else hit)
                if len(hit) >= 1:
                    market, code = _parse_code_with_market(hit.iloc[0][code_col])
                    if code:
                        return {"market": market, "code": code,
                                "name": str(hit.iloc[0][name_col]).strip()}
    except Exception:
        pass

    # 2) 港美股已知映射（严格精确；英文名大小写不敏感）
    up = text.upper()
    for key, (mkt, code) in KNOWN_CODES.items():
        if text == key or up == key.upper():
            return {"market": mkt, "code": code, "name": key}
    for key, (mkt, code) in KNOWN_CODES.items():
        if text in (key + "集团", key + "控股", key + "股份", key + "有限公司"):
            return {"market": mkt, "code": code, "name": key}

    # 3) A 股本地库精确匹配
    try:
        import sqlite3
        db = os.path.join(os.path.dirname(os.path.abspath(__file__)), "financial_research.db")
        if os.path.exists(db):
            conn = sqlite3.connect(db)
            row = conn.execute(
                "SELECT stkcd, short_name FROM financial_statements WHERE short_name = ? LIMIT 1",
                (text,)).fetchone()
            conn.close()
            if row:
                return {"market": "A", "code": str(row[0]).zfill(6), "name": row[1]}
    except Exception:
        pass

    # 4) 港美股在线名单（带超时；失败则自动跳过，不再重复尝试）
    try:
        df = _hk_famous_snapshot()
        if df is not None and "名称" in df.columns and "代码" in df.columns:
            hit = df[df["名称"].astype(str).str.strip() == text]
            if not hit.empty:
                return {"market": "HK", "code": str(hit.iloc[0]["代码"]).zfill(5),
                        "name": str(hit.iloc[0]["名称"])}
    except Exception:
        pass

    # 5) A 股模糊匹配兜底
    try:
        import report_downloader as rd
        a_code = rd._get_stock_code(text)
        if a_code:
            return {"market": "A", "code": a_code, "name": text}
    except Exception:
        pass
    return None


# ---------------------------------------------------------------- 港股/美股财务
def fetch_a_financial(stock_code, start_year=None):
    """
    A 股财务指标兜底（新浪「财务分析指标」，**不需要任何 token / 付费 API**）。
    返回标准化 dict：
      {"market","code","roe","net_margin","gross_margin","eps","turnover","multiplier",
       "debt_ratio","total_assets","net_profit","report_period","source"} 或 None

    数据实测（000725 京东方A，2026-09-30）：
      净资产收益率 3.23%、销售净利率 2.23%、总资产周转率 0.3522、
      股东权益比率 46.74%（→ 权益乘数 2.14）、资产负债率 53.26%、总资产 4256.10 亿
    """
    code = str(stock_code or "").strip()
    if not code:
        return None
    try:
        import akshare as ak
        import datetime as _dt

        sy = start_year or str(_dt.date.today().year - 3)
        df = ak.stock_financial_analysis_indicator(symbol=code, start_year=str(sy))
        if df is None or len(df) == 0:
            return None
        if "日期" in df.columns:
            df = df.sort_values("日期", ascending=False)

        def _v(col, rows=5):
            """取该列最近 rows 期里第一个有效值（最新一期经常缺字段）。"""
            try:
                if col not in df.columns:
                    return None
                for i in range(min(rows, len(df))):
                    val = df.iloc[i][col]
                    f = float(val)
                    if f == f:                    # 过滤 NaN
                        return f
                return None
            except Exception:
                return None

        equity_ratio = _v("股东权益比率(%)")
        total_assets = _v("总资产(元)")
        roa = _v("总资产净利润率(%)")
        net_profit = None
        if total_assets and roa:
            net_profit = total_assets * roa / 100.0
        period = ""
        try:
            period = str(df.iloc[0]["日期"])[:10]
        except Exception:
            pass

        # 毛利率：优先"销售毛利率"，缺失时用「100 − 主营业务成本率」折算（同一报告期口径）
        gm = _v("销售毛利率(%)")
        gm_src = "销售毛利率(%)"
        if gm is None:
            cost_ratio = _v("主营业务成本率(%)")
            if cost_ratio is not None:
                gm = max(0.0, min(100.0, 100.0 - cost_ratio))
                gm_src = "100−主营业务成本率(%)"
            else:
                gm = _v("主营业务利润率(%)")
                gm_src = "主营业务利润率(%)"

        out = {
            "market": "A",
            "code": code,
            "roe": _v("净资产收益率(%)") or _v("加权净资产收益率(%)") or 0.0,
            "roe_weighted": _v("加权净资产收益率(%)") or 0.0,
            "net_margin": _v("销售净利率(%)") or 0.0,
            "gross_margin": gm or 0.0,
            "gross_margin_src": gm_src,
            "eps": _v("摊薄每股收益(元)") or _v("加权每股收益(元)") or 0.0,
            "turnover": _v("总资产周转率(次)") or 0.0,
            "multiplier": (100.0 / equity_ratio) if equity_ratio else 0.0,
            "debt_ratio": _v("资产负债率(%)") or 0.0,
            "total_assets": total_assets or 0.0,
            "net_profit": net_profit or 0.0,
            "report_period": period,
            "source": "新浪·财务分析指标（公开数据，无需 token）",
        }
        if not out["roe"] and not out["net_margin"]:
            return None
        return out
    except Exception as e:
        _log(f"A股财务指标获取失败 {code}: {type(e).__name__}: {str(e)[:60]}")
        return None


def _pick_first(df, col):
    try:
        if col in df.columns and len(df):
            v = df.iloc[0][col]
            return float(v) if v is not None and str(v) != "nan" else None
    except Exception:
        pass
    return None


def fetch_hk_financial(code):
    """港股财务指标（akshare）。返回标准化 dict 或 None。"""
    try:
        import akshare as ak
        df = ak.stock_financial_hk_analysis_indicator_em(symbol=str(code))
        if df is None or len(df) == 0:
            return None
        # 取最新报告期（REPORT_DATE 倒序）
        if "REPORT_DATE" in df.columns:
            df = df.sort_values("REPORT_DATE", ascending=False)
        out = {}
        for k, label in HK_FIELD_MAP.items():
            v = _pick_first(df, k)
            if v is not None:
                out[label] = v
        out["报告期"] = str(df.iloc[0].get("REPORT_DATE", ""))[:10]
        out["公司"] = str(df.iloc[0].get("SECURITY_NAME_ABBR", ""))
        out["市场"] = "港股"
        out["数据来源"] = "东方财富·港股财务指标"
        return out if len(out) > 2 else None
    except Exception as e:
        _log(f"港股财务失败 {code}: {type(e).__name__}: {str(e)[:80]}")
        return None


def fetch_us_financial(code):
    """美股财务指标（akshare）。返回标准化 dict 或 None。"""
    # akshare 仅接受：年报 / 单季报 / 累计季报
    for indicator in ("年报", "单季报", "累计季报"):
        try:
            import akshare as ak
            df = ak.stock_financial_us_analysis_indicator_em(symbol=str(code), indicator=indicator)
            if df is None or len(df) == 0:
                continue
            if "REPORT_DATE" in df.columns:
                df = df.sort_values("REPORT_DATE", ascending=False)
            out = {}
            # 1) 固定字段映射
            for k, label in US_FIELD_MAP.items():
                v = _pick_first(df, k)
                if v is not None:
                    out[label] = v
            # 2) 模糊匹配补充（ROE/毛利率/净利率等）
            cols = list(df.columns)
            for label, candidates in US_FUZZY.items():
                if label in out:
                    continue
                found = None
                for cand in candidates:
                    if cand in cols:
                        found = cand
                        break
                if found is None:
                    # 关键字兜底：找包含关键片段的列
                    key = label.split("(")[0]
                    for c in cols:
                        cs = str(c).upper()
                        if key == "ROE" and "ROE" in cs:
                            found = c
                            break
                        if key == "毛利率" and ("GROSS" in cs and "RATIO" in cs):
                            found = c
                            break
                        if key == "净利率" and ("NET" in cs and "RATIO" in cs):
                            found = c
                            break
                if found:
                    v = _pick_first(df, found)
                    if v is not None:
                        out[label] = v
            out["报告期"] = str(df.iloc[0].get("REPORT_DATE", ""))[:10]
            out["公司"] = str(df.iloc[0].get("SECURITY_NAME_ABBR", ""))
            out["市场"] = "美股"
            out["数据来源"] = "东方财富·美股财务指标"
            return out if len(out) > 2 else None
        except Exception as e:
            _log(f"美股财务失败 {code}({indicator}): {type(e).__name__}: {str(e)[:60]}")
    return None


def fetch_company_any(name):
    """
    统一入口：任何市场公司财务数据。
    返回 {"market","code","name","metrics":{...},"roe"/"gross_margin"/"net_margin"/"eps",...}
    或 None。
    """
    info = lookup_code_any(name)
    if not info:
        return None
    mkt, code = info["market"], info["code"]
    metrics = None
    if mkt == "HK":
        metrics = fetch_hk_financial(code)
    elif mkt == "US":
        metrics = fetch_us_financial(code)
    if not metrics:
        return None
    # 提取关键指标（供研报/估值使用）
    def _get(key_options):
        for k in key_options:
            if k in metrics and metrics[k] is not None:
                return metrics[k]
        return None
    roe = _get(["净资产收益率(%)", "ROE(%)", "ROE"])
    gm = _get(["毛利率(%)"])
    npm = None
    rev = _get(["营业收入(元)"])
    profit = _get(["归母净利润(元)"])
    if rev and profit:
        try:
            npm = round(profit / rev * 100, 2)
        except Exception:
            npm = None
    eps = _get(["每股收益(元)"])
    bps = _get(["每股净资产(元)"])
    # 港股若无 ROE，尝试用 EPS/BPS 估算
    if roe is None and eps and bps:
        try:
            roe = round(eps / bps * 100, 2)
        except Exception:
            roe = None
    return {"market": mkt, "code": code, "name": metrics.get("公司") or info["name"],
            "metrics": metrics, "roe": roe, "gross_margin": gm, "net_margin": npm,
            "eps": eps, "revenue": rev, "net_profit": profit,
            "report_period": metrics.get("报告期", ""),
            "source": metrics.get("数据来源", "")}


# ---------------------------------------------------------------- 网络搜索
def _sogou_search(query, limit=8):
    """搜狗网页搜索，返回 [{title,url,source,summary}]。"""
    try:
        from bs4 import BeautifulSoup
        r = requests.get("https://www.sogou.com/web", params={"query": query},
                         headers=UA, timeout=20)
        soup = BeautifulSoup(r.text, "lxml")
        out = []
        for node in (soup.select(".vrwrap") or soup.select(".rb"))[:limit]:
            h3 = node.select_one("h3 a") or node.select_one("h3")
            if h3 is None:
                continue
            title = h3.get_text(strip=True)
            link = h3.get("href", "") if h3.has_attr("href") else ""
            src = node.select_one(".citeurl") or node.select_one(".fz-mid")
            source = src.get_text(strip=True) if src else ""
            summ = node.select_one(".text-layout") or node.select_one(".str_info")
            summary = summ.get_text(strip=True) if summ else ""
            out.append({"title": title, "url": link, "source": source, "summary": summary[:200]})
        return out
    except Exception as e:
        _log(f"搜索失败: {type(e).__name__}: {str(e)[:60]}")
        return []


def search_annual_report(name):
    """
    网络搜索公司年报（PDF 直链 + 可读文本）。
    返回 {"pdfs":[{title,url}], "pages":[{title,url}], "text": "...", "note": ""}
    """
    text = str(name or "").strip()
    result = {"pdfs": [], "pages": [], "text": "", "note": ""}
    if not text:
        return result

    # 多组关键词提高命中率
    queries = [
        f"{text} 年度报告 PDF",
        f"{text} 年报 全文 PDF",
        f"{text} 财务报表 营业收入 净利润",
        f"{text} 港股 年报 港交所",
    ]
    seen = set()
    for q in queries:
        for it in _sogou_search(q, limit=6):
            u = str(it.get("url", ""))
            t = str(it.get("title", ""))
            if not u or t in seen:
                continue
            seen.add(t)
            if u.lower().endswith(".pdf") or ".pdf" in u.lower():
                result["pdfs"].append({"title": t[:80], "url": u})
            else:
                result["pages"].append({"title": t[:80], "url": u, "source": it.get("source", "")})

    # 尝试读取前 2 个页面正文，提取财务信息
    try:
        import web_reader as wr
        texts = []
        for page in result["pages"][:2]:
            u = page["url"]
            if not u.startswith("http") and not u.startswith("/link"):
                continue
            pg = wr.read_webpage(u if u.startswith("http") else "https://www.sogou.com" + u,
                                 timeout=12)
            if pg.get("ok") and pg.get("text"):
                texts.append(pg["text"][:1500])
                if len(texts) >= 2:
                    break
        result["text"] = "\n\n".join(texts)
    except Exception as e:
        _log(f"页面读取失败: {e}")

    result["note"] = (f"搜索命中 {len(result['pdfs'])} 个 PDF + {len(result['pages'])} 个网页"
                      if (result["pdfs"] or result["pages"]) else "未搜索到相关年报页面")
    return result


def search_industry_info(keyword, extra_queries=None):
    """
    网络搜索行业市场信息（规模/增速/竞争格局）。
    返回 {"items":[...], "text": "...", "note": ""}
    """
    kw = str(keyword or "").strip()
    result = {"items": [], "text": "", "note": ""}
    if not kw:
        return result
    queries = extra_queries or [
        f"{kw} 行业 市场规模 2025 增速",
        f"{kw} 行业 竞争格局 市场份额 报告",
        f"{kw} 行业研究 报告 PDF",
    ]
    seen = set()
    for q in queries:
        for it in _sogou_search(q, limit=5):
            t = str(it.get("title", ""))
            if t in seen:
                continue
            seen.add(t)
            result["items"].append(it)

    try:
        import web_reader as wr
        texts = []
        for it in result["items"][:3]:
            u = str(it.get("url", ""))
            if not u.startswith("http"):
                continue
            pg = wr.read_webpage(u, timeout=12)
            if pg.get("ok") and pg.get("text"):
                texts.append(f"【{it['title'][:50]}】\n{pg['text'][:1200]}")
                if len(texts) >= 2:
                    break
        result["text"] = "\n\n".join(texts)
    except Exception:
        pass
    result["note"] = (f"检索到 {len(result['items'])} 条行业信息" if result["items"]
                      else "未检索到行业信息")
    return result


def format_company_markdown(data):
    """把公司数据格式化为研报可引用的 markdown。"""
    if not data:
        return ""
    lines = [f"**【{data.get('name','')}】{data.get('market','')} 财务数据（{data.get('report_period','')}）**"]
    lines.append(f"- 数据来源：{data.get('source','')}")
    for k, label in [("roe", "ROE(%)"), ("gross_margin", "毛利率(%)"),
                     ("net_margin", "净利率(%)"), ("eps", "每股收益(元)"),
                     ("revenue", "营业收入"), ("net_profit", "归母净利润")]:
        v = data.get(k)
        if v is not None:
            lines.append(f"- {label}：{v:,.2f}" if isinstance(v, (int, float)) else f"- {label}：{v}")
    return "\n".join(lines)


# ================================================================
# 公开免费替代源（不需要任何 token）——补齐"巨潮官方 API"那几类资料
# ================================================================
def _a_symbol_prefix(code):
    """A股代码 → 东财/同花顺需要的带市场前缀写法（SH/SZ）。"""
    c = str(code).strip()
    return ("SH" if c.startswith(("6", "9")) else ("BJ" if c.startswith(("4", "8")) else "SZ")) + c


def fetch_a_profile(code):
    """A股公司概况（巨潮网页 F10 公开数据，akshare: stock_profile_cninfo）。"""
    try:
        import akshare as ak
        df = ak.stock_profile_cninfo(symbol=str(code).strip())
        if df is None or len(df) == 0:
            return None
        row = df.iloc[0].to_dict()
        keep = ["公司名称", "英文名称", "曾用简称", "所属市场", "所属行业", "法人代表",
                "注册资金", "成立日期", "上市日期", "官方网站", "电子邮箱", "入选指数"]
        out = {k: str(row.get(k, "")).strip() for k in keep
               if str(row.get(k, "")).strip() not in ("", "nan", "None")}
        return out or None
    except Exception as e:
        _log(f"A股公司概况失败 {code}: {type(e).__name__} {str(e)[:50]}")
        return None


def fetch_a_main_business(code, limit=8):
    """A股主营业务构成（东财 stock_zygc_em）：最新报告期按行业/产品分类的收入占比与毛利率。"""
    try:
        import akshare as ak
        df = ak.stock_zygc_em(symbol=_a_symbol_prefix(code))
        if df is None or len(df) == 0:
            return []
        latest = str(df["报告日期"].max())[:10] if "报告日期" in df.columns else ""
        sub = df[df["报告日期"].astype(str).str[:10] == latest] if latest else df
        sub = sub.sort_values("收入比例", ascending=False) if "收入比例" in sub.columns else sub
        out = []
        for _, r in sub.head(int(limit)).iterrows():
            out.append({
                "报告期": latest,
                "分类": str(r.get("分类类型", "")),
                "主营构成": str(r.get("主营构成", "")),
                "营业收入": float(r.get("主营收入") or 0),
                "收入占比(%)": round(float(r.get("收入比例") or 0) * 100, 2),
                "毛利率(%)": round(float(r.get("毛利率") or 0) * 100, 2)
                if str(r.get("毛利率", "")) not in ("nan", "None", "") else None,
            })
        return out
    except Exception as e:
        _log(f"A股主营构成失败 {code}: {type(e).__name__} {str(e)[:50]}")
        return []


def fetch_a_dividend(code, limit=6):
    """A股分红送转（新浪 stock_history_dividend_detail）。"""
    try:
        import akshare as ak
        df = ak.stock_history_dividend_detail(symbol=str(code).strip(), indicator="分红")
        if df is None or len(df) == 0:
            return []
        out = []
        for _, r in df.head(int(limit)).iterrows():
            out.append({
                "公告日期": str(r.get("公告日期"))[:10],
                "送股": r.get("送股"), "转增": r.get("转增"),
                "派息(元/10股)": r.get("派息"),
                "进度": str(r.get("进度", "")),
                "除权除息日": str(r.get("除权除息日"))[:10],
                "股权登记日": str(r.get("股权登记日"))[:10],
            })
        return out
    except Exception as e:
        _log(f"A股分红失败 {code}: {type(e).__name__} {str(e)[:50]}")
        return []


def build_a_reference_text(code, name=""):
    """把 A股 公开资料拼成可注入研报 prompt 的文本（替代巨潮官方 API 那几类）。"""
    parts = []
    prof = fetch_a_profile(code)
    if prof:
        parts.append("【公司概况（公开披露资料）】" +
                     "；".join(f"{k}={v}" for k, v in prof.items()))
    mb = fetch_a_main_business(code)
    if mb:
        parts.append(f"【主营业务构成（东财·最新报告期 {mb[0]['报告期']}）】")
        for m in mb:
            parts.append(f"  • [{m['分类']}] {m['主营构成']}：收入 {m['营业收入']/1e8:.2f} 亿元，"
                         f"占比 {m['收入占比(%)']}%"
                         + (f"，毛利率 {m['毛利率(%)']}%" if m.get("毛利率(%)") is not None else ""))
    div = fetch_a_dividend(code)
    if div:
        parts.append("【分红送转（新浪，最近若干期）】")
        for d in div:
            parts.append(f"  • {d['公告日期']} 派息 {d['派息(元/10股)']} 元/10股"
                         f"（送股 {d['送股']}、转增 {d['转增']}），进度 {d['进度']}，"
                         f"除权除息日 {d['除权除息日']}")
    return "\n".join(parts)


def fetch_hk_profile(code):
    """港股公司概况（东财 stock_hk_company_profile_em）——对应巨潮 hk/p_hk4001。"""
    try:
        import akshare as ak
        df = ak.stock_hk_company_profile_em(symbol=str(code).zfill(5))
        if df is None or len(df) == 0:
            return None
        row = df.iloc[0].to_dict()
        keep = ["公司名称", "英文名称", "注册地", "公司成立日期", "所属行业", "董事长",
                "公司秘书", "员工人数", "公司网址", "E-MAIL", "年结日", "联系电话"]
        out = {k: str(row.get(k, "")).strip() for k in keep
               if str(row.get(k, "")).strip() not in ("", "nan", "None")}
        return out or None
    except Exception as e:
        _log(f"港股公司概况失败 {code}: {type(e).__name__} {str(e)[:50]}")
        return None


def fetch_hk_dividend(code, limit=6):
    """港股分红派息（东财 stock_hk_dividend_payout_em）——对应巨潮 hk/p_hk4018。"""
    try:
        import akshare as ak
        df = ak.stock_hk_dividend_payout_em(symbol=str(code).zfill(5))
        if df is None or len(df) == 0:
            return []
        out = []
        for _, r in df.head(int(limit)).iterrows():
            out.append({
                "最新公告日期": str(r.get("最新公告日期"))[:10],
                "财政年度": str(r.get("财政年度", "")),
                "分红方案": str(r.get("分红方案", "")),
                "分配类型": str(r.get("分配类型", "")),
                "除净日": str(r.get("除净日", ""))[:10],
                "发放日": str(r.get("发放日", ""))[:10],
            })
        return out
    except Exception as e:
        _log(f"港股分红失败 {code}: {type(e).__name__} {str(e)[:50]}")
        return []


def build_hk_reference_text(code, name=""):
    """把港股公开资料拼成可注入研报 prompt 的文本（替代巨潮 hk/* 那几类）。"""
    parts = []
    prof = fetch_hk_profile(code)
    if prof:
        parts.append(f"【港股公司概况（公开披露资料）】{name} " +
                     "；".join(f"{k}={v}" for k, v in prof.items()))
    div = fetch_hk_dividend(code)
    if div:
        parts.append("【港股分红派息（东财，最近若干期）】")
        for d in div:
            parts.append(f"  • {d['最新公告日期']} 财政年度 {d['财政年度']}：{d['分红方案']}"
                         f"（{d['分配类型']}），除净日 {d['除净日']}，发放日 {d['发放日']}")
    return "\n".join(parts)


if __name__ == "__main__":
    print("=== 1. 代码查询 ===")
    for n in ["京东", "腾讯", "阿里巴巴", "贵州茅台", "比亚迪", "美团"]:
        print(f"  {n} -> {lookup_code_any(n)}")

    print("\n=== 2. 港美股财务 ===")
    for n in ["京东", "腾讯控股"]:
        d = fetch_company_any(n)
        if d:
            print(f"  {n}: market={d['market']} code={d['code']} ROE={d['roe']} "
                  f"毛利率={d['gross_margin']} 净利率={d['net_margin']} EPS={d['eps']} "
                  f"报告期={d['report_period']}")
        else:
            print(f"  {n}: 未获取到")

    print("\n=== 3. 年报搜索（京东） ===")
    r = search_annual_report("京东")
    print("  note:", r["note"])
    for p in r["pdfs"][:3]:
        print("  PDF:", p["title"][:40], "|", p["url"][:70])
    for p in r["pages"][:3]:
        print("  网页:", p["title"][:40], "|", p["url"][:70])
    if r["text"]:
        print("  正文摘录:", r["text"][:200].replace("\n", " "))
