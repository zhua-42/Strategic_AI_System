# -*- coding: utf-8 -*-
"""
年报 / 季报自动下载器（Report Downloader）
==========================================
让网站自己把研究所需的定期报告（年报/半年报/季报）下载下来并解析入库。

下载源（按优先级自动回退）：
1. 东方财富公告 PDF 直链：https://pdf.dfcfw.com/pdf/H2_{art_code}_1.pdf
2. 巨潮资讯网 PDF：http://static.cninfo.com.cn/{adjunctUrl}
3. 东方财富公告详情页（解析页面内 PDF 链接）

能力：
- 按公司名/代码自动查最新一期年报 + 最近季报
- 下载 PDF → 保存到 knowledge/financial_report/ → 解析文本入库（知识库与上传通道复用）
- 全部带超时与容错，失败不阻断主流程

对外接口：
    download_company_reports(company_name, kinds=("年报","季报"), limit=2) -> {...}
    download_and_index(company_name, client=None) -> {"files": [...], "text": "...", "note": ""}
"""
import io
import os
import re
import json
import datetime

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SAVE_DIR = os.path.join(BASE_DIR, "knowledge", "financial_report")

UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 东财公告类型（A=全部）；定期报告关键字
_ANNUAL_KEYS = ("年度报告", "年报")
_QUARTER_KEYS = ("季度报告", "季报", "半年度报告", "半年报")

# 巨潮全市场 orgId 缓存
_ORG_CACHE = {"ts": 0, "map": {}}
_ORG_TTL = 24 * 3600


def _log(msg):
    print(f"[report_downloader] {msg}")


def _get_stock_code_info(company_name):
    """
    公司名 -> {"market": "A"/"HK"/"US", "code": ...}（统一走多市场识别）。
    关键：**优先用 global_company_data.lookup_code_any**，它能正确解析申万表的
    市场后缀（JD.O=美股 / 0700.HK=港股 / 000725.SZ=A股），避免"京东"被误判成"京东方A"。
    """
    name = str(company_name or "").strip()
    if not name:
        return None
    try:
        import global_company_data as _gcd
        return _gcd.lookup_code_any(name)
    except Exception:
        pass
    # 兜底：仅 A 股
    code = _get_stock_code_a_share(name)
    return {"market": "A", "code": code, "name": name} if code else None


def _get_stock_code_a_share(company_name):
    """公司名 -> A 股 6 位代码（精确优先，避免模糊误匹配）。"""
    name = str(company_name or "").strip()
    if not name:
        return ""
    # 1) 本地库**精确匹配**
    try:
        import sqlite3
        conn = sqlite3.connect(os.path.join(BASE_DIR, "financial_research.db"))
        cur = conn.cursor()
        row = cur.execute(
            "SELECT stkcd FROM financial_statements WHERE short_name = ? LIMIT 1", (name,)).fetchone()
        if row and row[0]:
            conn.close()
            return str(row[0]).zfill(6)
        conn.close()
    except Exception:
        pass
    # 2) 申万映射表**精确匹配**（解析市场后缀，只返回 A 股）
    try:
        import pandas as pd
        mp = os.path.join(BASE_DIR, "knowledge", "industry", "最新个股申万行业分类(完整版-截至7月末).xlsx")
        if os.path.exists(mp):
            df = pd.read_excel(mp, dtype=str)
            df.columns = [c.strip() for c in df.columns]
            code_col = "股票代码" if "股票代码" in df.columns else None
            name_col = next((c for c in df.columns if "简称" in c or "名称" in c), None)
            if code_col and name_col:
                hit = df[df[name_col].astype(str).str.strip() == name]
                if not hit.empty:
                    raw = str(hit.iloc[0][code_col]).strip().upper()
                    if "." in raw:
                        code, suffix = raw.rsplit(".", 1)
                        if suffix in ("SZ", "SH", "BJ"):
                            return code.zfill(6)
                        return ""   # 港股/美股不返回 A 股代码
                    if raw.isdigit():
                        return raw.zfill(6)
    except Exception:
        pass
    # 3) 在线查询（akshare 全市场 A 股名单）
    try:
        from news_fetcher import lookup_stock_code
        return lookup_stock_code(company_name)
    except Exception:
        return ""


def _get_stock_code(company_name):
    """公司名 -> A 股 6 位代码（兼容旧调用；非 A 股返回空）。"""
    info = _get_stock_code_info(company_name)
    if info and info.get("market") == "A":
        return info.get("code", "")
    return ""


def _fetch_em_announcements(stock_code, page_size=50):
    """东方财富公告列表接口（含 art_code，可拼 PDF 直链）。"""
    try:
        url = "https://np-anotice-stock.eastmoney.com/api/security/ann"
        params = {"sr": "-1", "page_size": str(page_size), "page_index": "1",
                  "ann_type": "A", "client_source": "web", "stock_list": stock_code}
        r = requests.get(url, params=params, headers=UA, timeout=20)
        if r.status_code != 200:
            return []
        d = r.json()
        return (d.get("data") or {}).get("list") or []
    except Exception as e:
        _log(f"东财公告列表失败 {stock_code}: {e}")
        return []


def _fetch_em_periodic(stock_code, page_size=30):
    """
    东方财富公告"财务报告"分类（f_node=1）：只返回定期报告/业绩预告等，
    比通用公告列表更容易直接命中年度/季度报告。
    """
    try:
        url = "https://np-anotice-stock.eastmoney.com/api/security/ann"
        params = {"sr": "-1", "page_size": str(page_size), "page_index": "1",
                  "ann_type": "A", "client_source": "web",
                  "stock_list": stock_code, "f_node": "1"}
        r = requests.get(url, params=params, headers=UA, timeout=20)
        if r.status_code != 200:
            return []
        d = r.json()
        return (d.get("data") or {}).get("list") or []
    except Exception as e:
        _log(f"东财财务报告分类失败 {stock_code}: {e}")
        return []


def _cninfo_org_map():
    """巨潮 code -> orgId 映射（缓存 24 小时）。"""
    import time
    now = time.time()
    if _ORG_CACHE["map"] and now - _ORG_CACHE["ts"] < _ORG_TTL:
        return _ORG_CACHE["map"]
    mp = {}
    for url in ["http://www.cninfo.com.cn/new/data/szse_stock.json",
                "http://www.cninfo.com.cn/new/data/sse_stock.json"]:
        try:
            r = requests.get(url, headers=UA, timeout=20)
            if r.status_code != 200:
                continue
            for it in (r.json().get("stockList") or []):
                code = str(it.get("code", "")).strip()
                org = str(it.get("orgId", "")).strip()
                if code and org:
                    mp[code] = org
        except Exception as e:
            _log(f"巨潮 orgId 拉取失败 {url}: {e}")
    _ORG_CACHE["map"] = mp
    _ORG_CACHE["ts"] = now
    return mp


def _fetch_cninfo_announcements(stock_code, page_size=30, category=""):
    """
    巨潮公告查询（含 adjunctUrl，可拼 PDF 直链）。
    category 支持定期报告分类码（实测命中率最高）：
      category_ndbg_szsh（年度报告）/ category_bndbg_szsh（半年度报告）/
      category_yjdbg_szsh（一季度报告）/ category_sjdbg_szsh（三季度报告）
    """
    try:
        org = _cninfo_org_map().get(stock_code, "")
        if not org:
            return []
        url = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
        data = {
            "pageNum": 1, "pageSize": page_size, "column": "szse", "tabName": "fulltext",
            "plate": "", "stock": f"{stock_code},{org}", "searchkey": "", "secid": "",
            "category": category, "trade": "", "seDate": "", "sortName": "",
            "sortType": "", "isHLtitle": "true",
        }
        r = requests.post(url, data=data,
                          headers={**UA, "Referer": "http://www.cninfo.com.cn/new/disclosure/stock"},
                          timeout=20)
        if r.status_code != 200:
            return []
        return r.json().get("announcements") or []
    except Exception as e:
        _log(f"巨潮公告查询失败 {stock_code}: {e}")
        return []


def _pick_periodic(ann_items, source="em"):
    """
    从公告列表里挑出定期报告（年报/半年报/季报），返回:
    [{"title","date","url","kind"}]
    """
    out = []
    for it in ann_items:
        title = str(it.get("title") or it.get("announcementTitle") or "").strip()
        if not title:
            continue
        is_annual = any(k in title for k in _ANNUAL_KEYS)
        is_quarter = any(k in title for k in _QUARTER_KEYS)
        if not (is_annual or is_quarter):
            continue
        # 排除摘要/英文版/审计报告等非正文
        if any(x in title for x in ("摘要", "英文", "审计报告", "意见", "公告$")):
            continue
        date = ""
        url = ""
        if source == "em":
            art = str(it.get("art_code") or "").strip()
            if art:
                url = f"https://pdf.dfcfw.com/pdf/H2_{art}_1.pdf"
            date = str(it.get("notice_date") or "")[:10]
        else:
            adj = str(it.get("adjunctUrl") or "").strip()
            if adj:
                url = "http://static.cninfo.com.cn/" + adj.lstrip("/")
            date = str(it.get("announcementTime") or "")[:10]
            if date.isdigit():
                date = datetime.datetime.fromtimestamp(int(it.get("announcementTime")) / 1000).strftime("%Y-%m-%d")
        out.append({"title": title, "date": date, "url": url,
                    "kind": "年报" if is_annual else "季报",
                    "src": "东财公告" if source == "em" else "巨潮网页公告"})
    # 按日期倒序
    out.sort(key=lambda x: x.get("date", ""), reverse=True)
    return out


def _download_pdf(url, timeout=45):
    """下载 PDF，返回 bytes 或 None（巨潮静态站需带 Referer；失败重试一次）。"""
    low = str(url).lower()
    headers = dict(UA)
    if "cninfo.com.cn" in low:
        headers["Referer"] = "http://www.cninfo.com.cn/"
    elif "eastmoney" in low or "dfcfw" in low:
        headers["Referer"] = "https://data.eastmoney.com/"
    for attempt in range(2):
        try:
            r = requests.get(url, headers=headers, timeout=timeout, allow_redirects=True)
            if r.status_code != 200:
                if attempt == 0:
                    continue
                return None
            content = r.content
            if content[:4] == b"%PDF":
                return content
            # 部分源返回 HTML 跳转页，尝试提取内嵌 PDF 链接
            if b"<html" in content[:200].lower():
                m = re.search(rb'(https?://[^\s"\']+\.pdf)', content[:8000], re.I)
                if m:
                    return _download_pdf(m.group(1).decode("utf-8", "ignore"), timeout=timeout)
            return None
        except Exception as e:
            if attempt == 0:
                continue
            _log(f"PDF 下载失败 {url[:60]}: {e}")
            return None
    return None


# SEC 要求 User-Agent 带联系方式，否则返回非 JSON（会解析失败）
_SEC_HEADERS = {
    "User-Agent": "StrategicAIResearch/1.0 (research prototype; contact: dev@example.com)",
    "Accept": "application/json,text/plain,*/*",
}


def _download_doc(url, timeout=60):
    """下载非 PDF 文档（SEC 的 10-K/20-F 是 .htm），返回 bytes 或 None。"""
    headers = dict(UA)
    headers.update(_SEC_HEADERS)
    for attempt in range(2):
        try:
            r = requests.get(url, headers=headers, timeout=timeout, allow_redirects=True)
            if r.status_code == 200 and len(r.content) > 2000:
                return r.content
            if attempt == 0:
                continue
            return None
        except Exception as e:
            if attempt == 0:
                continue
            _log(f"文档下载失败 {url[:70]}: {type(e).__name__} {str(e)[:60]}")
            return None
    return None


def _hkex_stock_id(code5):
    """港交所披露易：股票代码 → 内部 stockId（prefix.do，无需 token）。"""
    try:
        r = requests.get("https://www1.hkexnews.hk/search/prefix.do",
                         params={"callback": "cb", "lang": "ZH", "type": "A",
                                 "name": str(code5).zfill(5), "market": "SEHK"},
                         headers=UA, timeout=25)
        txt = r.text
        if "stockInfo" not in txt:
            return None
        j = json.loads(txt[txt.index("{"):txt.rindex("}") + 1])
        info = (j.get("stockInfo") or [])
        # 优先代码完全一致的那一条
        for it in info:
            if str(it.get("code", "")).zfill(5) == str(code5).zfill(5):
                return it.get("stockId")
        return info[0].get("stockId") if info else None
    except Exception as e:
        _log(f"HKEX stockId 查询失败 {code5}: {type(e).__name__} {str(e)[:50]}")
        return None


def _hkex_periodic_reports(code5, kinds=("年报", "季报"), limit=3):
    """
    港交所披露易（HKEXnews）定期报告（年报/中期报告/季报）PDF 直链。
    分类：t1code=40000（财务报表/ESG资料），t2code=40100（年报）/40200（中报）/40300（季报）
    实测（00700 腾讯）：返回「2025 年報 → /listedco/listconews/sehk/2026/0409/2026040901232_c.pdf」
    """
    sid = _hkex_stock_id(code5)
    if not sid:
        return []
    want_codes = []
    if "年报" in kinds:
        want_codes.append("40100")
    if "季报" in kinds:
        want_codes += ["40200", "40300"]
    out = []
    for t2 in (want_codes or ["40100"]):
        try:
            r = requests.get("https://www1.hkexnews.hk/search/titleSearchServlet.do",
                             params={"sortDir": "0", "sortByOptions": "DateTime",
                                     "category": "0", "market": "SEHK", "stockId": sid,
                                     "documentType": "-1", "fromDate": "20150101",
                                     "toDate": "20991231", "title": "", "searchType": "1",
                                     "t1code": "40000", "t2Gcode": "-2", "t2code": t2,
                                     "rowRange": "40", "lang": "ZH"},
                             headers=UA, timeout=30)
            j = r.json()
            rows = j.get("result")
            if isinstance(rows, str):
                rows = json.loads(rows)
            for row in (rows or []):
                link = str(row.get("FILE_LINK") or "").strip()
                title = str(row.get("TITLE") or "").strip()
                if not link:
                    continue
                url = link if link.startswith("http") else "https://www1.hkexnews.hk" + link
                date = str(row.get("DATE_TIME") or "")[:10]
                kind = "年报" if t2 == "40100" else "季报"
                out.append({"title": title or f"{code5} 定期报告", "date": date, "url": url,
                            "kind": kind, "src": "港交所披露易(HKEXnews)"})
                if len(out) >= limit:
                    break
        except Exception as e:
            _log(f"HKEX 定期报告查询失败 {code5}/{t2}: {type(e).__name__} {str(e)[:50]}")
    return out


def _edgar_cik(ticker):
    """美股代码 → SEC CIK（company_tickers.json，官方公开）。"""
    try:
        r = requests.get("https://www.sec.gov/files/company_tickers.json",
                         headers={**_SEC_HEADERS},
                         timeout=30)
        data = r.json()
        t = str(ticker).upper().strip()
        for item in data.values():
            if str(item.get("ticker", "")).upper() == t:
                return int(item["cik_str"])
    except Exception as e:
        _log(f"EDGAR CIK 查询失败 {ticker}: {type(e).__name__} {str(e)[:50]}")
    return None


def _edgar_periodic_reports(ticker, kinds=("年报", "季报"), limit=3):
    """
    SEC EDGAR 定期报告（10-K / 20-F / 10-Q / 6-K）主文档直链（无需 token，仅需 UA）。
    注意：SEC 的原始文件多为 .htm，不是 PDF（下载时按 HTML 处理）。
    """
    cik = _edgar_cik(ticker)
    if not cik:
        return []
    forms_want = []
    if "年报" in kinds:
        forms_want += ["10-K", "20-F", "40-F"]
    if "季报" in kinds:
        forms_want += ["10-Q", "6-K"]
    try:
        r = requests.get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json",
                         headers={**_SEC_HEADERS},
                         timeout=30)
        j = r.json()
        recent = j.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        accs = recent.get("accessionNumber", [])
        docs = recent.get("primaryDocument", [])
        dates = recent.get("filingDate", [])
        out = []
        for i, f in enumerate(forms):
            if f not in forms_want:
                continue
            acc = str(accs[i]).replace("-", "")
            doc = str(docs[i])
            if not doc:
                continue
            url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"
            out.append({"title": f"{j.get('name','')} {f}",
                        "date": str(dates[i]), "url": url,
                        "kind": "年报" if f in ("10-K", "20-F", "40-F") else "季报",
                        "src": "SEC EDGAR"})
            if len(out) >= limit:
                break
        return out
    except Exception as e:
        _log(f"EDGAR 定期报告查询失败 {ticker}: {type(e).__name__} {str(e)[:60]}")
        return []


def download_company_reports(company_name, kinds=("年报", "季报"), max_files=2, save=True):
    """
    下载某公司最新定期报告 PDF（支持 A 股 / 港股 / 美股）。
    数据源优先级：
      A 股：巨潮官方 API（PDF直链）→ 东财公告直链 → 巨潮网页公告
      港股：港交所披露易 → 网络搜索年报 PDF
      美股：SEC EDGAR → 网络搜索年报 PDF
    返回 {"ok", "code", "files": [...], "note", "source", "market"}
    """
    result = {"ok": False, "code": "", "files": [], "note": "", "source": "", "market": ""}
    info = _get_stock_code_info(company_name)
    if not info:
        result["note"] = f"未找到「{company_name}」的股票代码（A股/港股/美股均未匹配）"
        return result
    market = info.get("market", "A")
    code = info.get("code", "")
    result["code"] = code
    result["market"] = market

    # ============ 港股 / 美股：交易所官方接口 → 网络搜索 ============
    if market in ("HK", "US"):
        picked = []
        # 1) 交易所官方公开接口（不需要任何 token）
        #    港股：港交所披露易 HKEXnews 标题搜索（prefix.do 取 stockId → titleSearchServlet 取 PDF 直链）
        #    美股：SEC EDGAR submissions JSON（CIK → 最新 10-K/20-F 主文档）
        try:
            if market == "HK":
                for r in _hkex_periodic_reports(code, kinds=kinds, limit=max_files + 2):
                    picked.append(r)
                if picked:
                    _log(f"港交所披露易返回 {len(picked)} 份定期报告 PDF 直链")
            else:
                for r in _edgar_periodic_reports(code, kinds=kinds, limit=max_files + 2):
                    picked.append(r)
                if picked:
                    _log(f"SEC EDGAR 返回 {len(picked)} 份定期报告文件直链")
        except Exception as e:
            _log(f"交易所官方接口获取失败：{type(e).__name__}: {str(e)[:80]}")

        # 2) 网络搜索年报 PDF（官方接口没命中时兜底）
        if not picked:
            try:
                import global_company_data as _gcd
                _ar = _gcd.search_annual_report(company_name)
                for p in _ar.get("pdfs", [])[:max_files + 2]:
                    title = p.get("title", "")
                    kind = "年报" if ("年报" in title or "年度报告" in title or "annual" in title.lower()) else "季报"
                    if kind not in kinds:
                        continue
                    picked.append({"title": title, "date": "", "url": p["url"],
                                   "kind": kind, "src": "网络搜索年报PDF"})
                if picked:
                    _log(f"网络搜索到 {len(picked)} 份 {market} 定期报告 PDF")
            except Exception as e:
                _log(f"港美股年报搜索失败: {e}")

        # 下载（PDF 与 HTML 都支持：SEC 的 10-K/20-F 原始文件是 .htm）
        os.makedirs(SAVE_DIR, exist_ok=True)
        downloaded = []
        for p in picked:
            if len(downloaded) >= max_files:
                break
            if not p.get("url"):
                continue
            blob = _download_pdf(p["url"])
            ext = ".pdf"
            if not blob and p.get("url", "").lower().endswith((".htm", ".html")) or (
                    blob is None and "sec.gov" in p.get("url", "")):
                blob = _download_doc(p["url"])
                ext = ".htm"
            if not blob:
                continue
            safe_title = re.sub(r'[\\/:*?"<>|]', "_", p["title"])[:80]
            fname = f"{company_name}_{safe_title}{ext}"
            path = os.path.join(SAVE_DIR, fname)
            try:
                with open(path, "wb") as f:
                    f.write(blob)
                downloaded.append({"path": path, "title": p["title"], "date": p.get("date", ""),
                                   "kind": p["kind"], "size": len(blob), "source": p.get("src", "")})
                _log(f"已下载 {fname} ({len(blob)/1024:.0f} KB) 来源={p.get('src','')}")
            except Exception as e:
                _log(f"保存失败 {fname}: {e}")

        result["files"] = downloaded
        result["ok"] = bool(downloaded)
        result["source"] = (downloaded[0].get("source", "") if downloaded else "")
        if downloaded:
            result["note"] = (f"成功下载 {len(downloaded)} 份报告（{market}，"
                              f"来源：{result['source'] or '交易所官方接口'}）")
        else:
            # 提供官方入口指引
            if market == "HK":
                result["note"] = (f"港股「{company_name}」({code}) 年报请到港交所披露易下载："
                                  f"https://www.hkexnews.hk/search/titlesearch.xhtml?lang=ZH")
            else:
                result["note"] = (f"美股「{company_name}」({code}) 年报（10-K）请到 SEC EDGAR 下载："
                                  f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={code}&type=10-K")
        return result

    # ============ A 股：巨潮官方 API → 东财 → 巨潮网页 ============
    picked = []
    # ---------- 1) 巨潮官方 API：PDF 直链（最优） ----------
    try:
        import cninfo_client as cnii
        if cnii.has_token():
            _kinds_cn = []
            for k in kinds:
                if k == "年报":
                    _kinds_cn += ["年度报告"]
                elif k == "季报":
                    _kinds_cn += ["季度报告", "半年度报告", "中期报告"]
            _reports = cnii.fetch_periodic_reports_pdf(code, kinds=tuple(_kinds_cn),
                                                       limit=max_files + 2)
            for r in _reports:
                kind = "年报" if "年度报告" in r["title"] else "季报"
                picked.append({"title": r["title"], "date": r["date"],
                               "url": r["url"], "kind": kind, "src": "巨潮官方API"})
            if picked:
                _log(f"巨潮官方 API 返回 {len(picked)} 份定期报告 PDF 直链")
    except Exception as e:
        _log(f"巨潮 API 获取报告失败: {e}")

    # ---------- 2/3) 巨潮网页（定期报告分类，最稳） → 东财（补充候选） ----------
    _CN_PERIODIC_CATS = ("category_ndbg_szsh;category_bndbg_szsh;"
                         "category_yjdbg_szsh;category_sjdbg_szsh")
    if not picked:
        # 2a) 巨潮网页公告：按"定期报告"分类精准查询，直接给 PDF 直链
        #     （实测 category_ndbg_szsh 能直接返回「2025年年度报告」这类链接）
        for _cat in (_CN_PERIODIC_CATS, ""):
            try:
                _ann = _fetch_cninfo_announcements(code, page_size=40, category=_cat)
            except Exception as _ce:
                _log(f"巨潮网页公告获取失败（category={_cat[:22]}）: {str(_ce)[:50]}")
                _ann = []
            picked += _pick_periodic(_ann, "cninfo")
            if picked:
                break
        # 2b) 东财"财务报告"分类（f_node=1）：pdf.dfcfw.com 直链常被反爬拦成 HTML，
        #     因此只作补充候选；下载时会自动跳过失败项并换下一个来源。
        if len(picked) < max_files:
            try:
                picked += _pick_periodic(_fetch_em_periodic(code, page_size=30), "em")
            except Exception:
                pass
        # 2c) 东财全部公告（最后兜底）
        if not picked:
            try:
                picked += _pick_periodic(_fetch_em_announcements(code), "em")
            except Exception:
                pass
    if picked:
        result["source"] = picked[0].get("src", "东财/巨潮网页")

    # 按 kind 过滤 + 去重（同一份报告可能同时出现在东财与巨潮，按标题去重）
    seen = set()
    final = []
    for p in picked:
        if p["kind"] not in kinds:
            continue
        key = re.sub(r"^[^:：]{1,8}[:：]", "", p["title"])[:24]
        if key in seen:
            continue
        seen.add(key)
        final.append(p)
    if not final:
        result["note"] = "公告列表中未找到年度/季度报告"
        return result
    if not result["source"] and final and final[0].get("src"):
        result["source"] = final[0]["src"]

    os.makedirs(SAVE_DIR, exist_ok=True)
    downloaded = []
    for p in final:
        if len(downloaded) >= max_files:
            break
        if not p.get("url"):
            continue
        pdf = _download_pdf(p["url"])
        if not pdf:
            _log(f"PDF 下载失败（跳过，换下一来源）：{p['title'][:32]} | {p.get('src','')}")
            continue
        safe_title = re.sub(r'[\\/:*?"<>|]', "_", p["title"])[:80]
        fname = f"{company_name}_{p['date']}_{safe_title}.pdf" if p.get("date") else f"{company_name}_{safe_title}.pdf"
        path = os.path.join(SAVE_DIR, fname)
        try:
            with open(path, "wb") as f:
                f.write(pdf)
            downloaded.append({"path": path, "title": p["title"], "date": p.get("date", ""),
                               "kind": p["kind"], "size": len(pdf),
                               "source": p.get("src", result["source"])})
            _log(f"已下载 {fname} ({len(pdf)/1024:.0f} KB) 来源={p.get('src', result['source'])}")
        except Exception as e:
            _log(f"保存失败 {fname}: {e}")

    result["files"] = downloaded
    result["ok"] = bool(downloaded)
    result["note"] = (f"成功下载 {len(downloaded)} 份定期报告（来源：{result['source'] or '自动'}）"
                      if downloaded else "找到报告但 PDF 下载失败（数据源限制）")
    return result


def _local_financial_digest(company_name, code=""):
    """
    本地兜底：从 456 导入的 financial_statements / company_financial 提取财务摘要文本，
    即使年报 PDF 下载失败，也能为研报提供真实财务数据。
    """
    try:
        import sqlite3
        conn = sqlite3.connect(os.path.join(BASE_DIR, "financial_research.db"))
        cur = conn.cursor()
        # 1) 公司聚合指标
        row = cur.execute(
            "SELECT company_name, year, roe, margin, gross_margin, eps, total_assets, "
            "total_liability, data_as_of, data_source FROM company_financial "
            "WHERE company_name LIKE ? LIMIT 1", (f"%{company_name}%",)).fetchone()
        lines = []
        if row:
            lines.append(f"【{row[0]} 财务指标快照（{row[8] or row[1]}）】")
            lines.append(f"- ROE: {row[2]}%")
            lines.append(f"- 净利率: {row[3]}%")
            lines.append(f"- 毛利率: {row[4]}%")
            lines.append(f"- EPS: {row[5]} 元")
            lines.append(f"- 总资产: {(row[6] or 0)/1e8:.2f} 亿元 / 总负债: {(row[7] or 0)/1e8:.2f} 亿元")
            lines.append(f"- 数据来源: {row[9] or '本地库'}")
        # 2) 三表最新明细（按科目取值）
        if code:
            latest = cur.execute(
                "SELECT MAX(accper) FROM financial_statements WHERE stkcd=?", (code,)).fetchone()[0]
            if latest:
                rows = cur.execute(
                    "SELECT stmt_type, item, value FROM financial_statements "
                    "WHERE stkcd=? AND accper=?", (code, latest)).fetchall()
                if rows:
                    lines.append(f"\n【三大报表关键科目（报告期 {latest}）】")
                    from collections import defaultdict
                    grouped = defaultdict(list)
                    for stmt, item, val in rows:
                        grouped[stmt].append((item, val))
                    stmt_names = {"balance": "资产负债表", "income": "利润表", "cashflow": "现金流量表"}
                    for stmt, items in grouped.items():
                        lines.append(f"{stmt_names.get(stmt, stmt)}：")
                        for item, val in items[:12]:
                            lines.append(f"  · {item}: {val:,.2f} 元")
        conn.close()
        return "\n".join(lines)
    except Exception as e:
        _log(f"本地财务摘要生成失败: {e}")
        return ""


def fetch_stock_quotes(company_name, days=60):
    """
    获取个股日 K 线行情（支持 A股 / 港股 / 美股）：
      1) 本地库（456 导入的 A 股行情）
      2) 在线：A股 stock_zh_a_hist / 港股 stock_hk_daily / 美股 stock_us_daily
    返回 [{"date","open","high","low","close","volume"}]。
    """
    info = _get_stock_code_info(company_name)
    if not info:
        _log(f"未识别「{company_name}」的股票代码（A股/港股/美股）")
        return []
    market = info.get("market", "A")
    code = info.get("code", "")

    # 1) 本地库（仅 A 股行情表）
    if market == "A":
        try:
            import sqlite3
            conn = sqlite3.connect(os.path.join(BASE_DIR, "financial_research.db"))
            rows = conn.execute(
                "SELECT trade_date, open, high, low, close, volume FROM stock_daily_quotes "
                "WHERE code=? ORDER BY trade_date DESC LIMIT ?", (code, int(days))).fetchall()
            conn.close()
            if rows:
                out = []
                for d, o, h, lo, c, v in rows:
                    out.append({"date": _norm_date_inline(d), "open": o, "high": h,
                                "low": lo, "close": c, "volume": v})
                _log(f"本地库获取 {company_name} 行情 {len(out)} 条")
                return sorted(out, key=lambda x: x["date"])
        except Exception as e:
            _log(f"本地行情读取失败: {e}")

    # 2) 在线接口（按市场分发，多接口依次尝试，任一成功即返回）
    try:
        import akshare as ak
        import datetime as _dt
        _end = _dt.date.today().strftime("%Y%m%d")
        _start = (_dt.date.today() - _dt.timedelta(days=max(int(days) * 2, 120))).strftime("%Y%m%d")
        _code5 = str(code).zfill(5)
        _code_us = str(code).upper()

        attempts = []
        if market == "A":
            attempts.append(("stock_zh_a_hist",
                             {"symbol": code, "period": "daily",
                              "start_date": _start, "end_date": _end, "adjust": "qfq"}, 100))
            # 新浪日线兜底：东财接口偶发 RemoteDisconnected 时仍能出 K 线
            _pfx = ("sh" if str(code).startswith(("6", "9"))
                    else ("bj" if str(code).startswith(("4", "8")) else "sz"))
            attempts.append(("stock_zh_a_daily",
                             {"symbol": f"{_pfx}{code}", "start_date": _start,
                              "end_date": _end, "adjust": "qfq"}, 1))
        elif market == "HK":
            attempts.append(("stock_hk_hist",
                             {"symbol": _code5, "period": "daily",
                              "start_date": _start, "end_date": _end, "adjust": "qfq"}, 1))
            attempts.append(("stock_hk_daily", {"symbol": _code5, "adjust": "qfq"}, 1))
        else:
            # 美股：东财 hist 需要市场前缀（105=纳斯达克 / 106=纽交所 / 107=美交所）
            for _mk in ("105", "106", "107"):
                attempts.append(("stock_us_hist",
                                 {"symbol": f"{_mk}.{_code_us}", "period": "daily",
                                  "start_date": _start, "end_date": _end, "adjust": "qfq"}, 1))
            attempts.append(("stock_us_daily", {"symbol": _code_us, "adjust": "qfq"}, 1))

        _errs = []
        for _fn_name, _kwargs, _vol_mult in attempts:
            try:
                _fn = getattr(ak, _fn_name, None)
                if _fn is None:
                    continue
                _df = _fn(**_kwargs)
                _quotes = _df_to_quotes(_df, days=int(days), vol_mult=_vol_mult)
                if _quotes:
                    _log(f"在线获取 {company_name}（{market} {code}）日线 {len(_quotes)} 条"
                         f"（{_fn_name}）")
                    return _quotes
                _errs.append(f"{_fn_name}:空")
            except Exception as _e:
                _errs.append(f"{_fn_name}:{type(_e).__name__}")
        _log(f"{market} 行情接口均未返回数据（{company_name}/{code}）: {'；'.join(_errs[:4])}")
        return []
    except Exception as e:
        _log(f"在线行情获取失败 {company_name}（{market} {code}）: {type(e).__name__}: {str(e)[:80]}")
        return []


def _df_to_quotes(df, days=60, vol_mult=1):
    """把 akshare 返回的日线 DataFrame（中英文列名均可）统一转成行情字典列表。"""
    if df is None or getattr(df, "empty", True):
        return []
    _cand = {
        "date": ("日期", "date", "Date", "时间", "trade_date"),
        "open": ("开盘", "open", "Open"),
        "high": ("最高", "high", "High"),
        "low": ("最低", "low", "Low"),
        "close": ("收盘", "close", "Close"),
        "volume": ("成交量", "volume", "Volume", "amount", "成交额"),
    }
    cols = {str(c) for c in df.columns}
    pick = {}
    for k, options in _cand.items():
        for o in options:
            if o in cols:
                pick[k] = o
                break
    if "close" not in pick or "date" not in pick:
        return []
    _tail = df.tail(int(days))
    out = []
    for _, r in _tail.iterrows():
        try:
            _d = str(r.get(pick["date"]))[:10]
            _c = float(r.get(pick["close"]) or 0)
        except Exception:
            continue
        if not _d or _c == 0:
            continue
        def _f(key):
            try:
                return float(r.get(pick[key]) or 0) if key in pick else _c
            except Exception:
                return _c
        out.append({
            "date": _d,
            "open": _f("open") or _c,
            "high": _f("high") or _c,
            "low": _f("low") or _c,
            "close": _c,
            "volume": (_f("volume") or 0) * vol_mult,
        })
    return sorted(out, key=lambda x: x["date"])


def _norm_date_inline(v):
    """兼容 Excel 序列号日期。"""
    import datetime as _dt
    s = str(v or "").strip()
    try:
        f = float(s)
        if 20000 < f < 80000:
            return (_dt.date(1899, 12, 30) + _dt.timedelta(days=int(f))).strftime("%Y-%m-%d")
    except Exception:
        pass
    return s[:10]


def download_and_index(company_name, kinds=("年报", "季报"), max_files=2):
    """
    下载并解析年报文本（供研报引用）。
    下载失败时自动回退到「本地财务数据摘要」，保证研报始终有真实财务数据可用。
    返回 {"ok", "files", "text", "note", "fallback"}
    """
    dl = download_company_reports(company_name, kinds=kinds, max_files=max_files)
    texts = []
    for f in dl.get("files", []):
        path = f["path"]
        try:
            if str(path).lower().endswith((".htm", ".html")):
                # SEC 的 10-K / 20-F 是 HTML，直接抽文本（去掉标签/脚本/样式）
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    raw = fh.read(3_000_000)
                raw = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", raw)
                raw = re.sub(r"(?s)<[^>]+>", " ", raw)
                raw = re.sub(r"&nbsp;?", " ", raw)
                raw = re.sub(r"&amp;", "&", raw)
                raw = re.sub(r"\s{2,}", " ", raw)
                if raw.strip():
                    texts.append(raw[:300_000])
                _log(f"解析 {os.path.basename(path)}（HTML）完成，{len(raw)} 字符")
            else:
                import pdfplumber
                with pdfplumber.open(path) as pdf:
                    for page in pdf.pages[:40]:
                        t = page.extract_text() or ""
                        if t:
                            texts.append(t)
                _log(f"解析 {os.path.basename(path)} 完成")
        except Exception as e:
            _log(f"解析失败 {f.get('path')}: {e}")
    text = "\n".join(texts).strip()
    fallback_used = False
    if not text:
        # 本地兜底：从 456 导入的财务数据生成摘要
        text = _local_financial_digest(company_name, dl.get("code", ""))
        fallback_used = bool(text)
    return {"ok": dl["ok"] or fallback_used, "code": dl.get("code", ""),
            "files": dl.get("files", []), "text": text,
            "fallback": fallback_used,
            "note": dl.get("note", "") + ("；已用本地财务数据兜底" if fallback_used else "")}


if __name__ == "__main__":
    import sys
    name = sys.argv[1] if len(sys.argv) > 1 else "贵州茅台"
    r = download_and_index(name, max_files=1)
    print("ok:", r["ok"], "| code:", r["code"], "| note:", r["note"])
    for f in r["files"]:
        print("  -", os.path.basename(f["path"]), f"{f['size']/1024:.0f} KB", f["kind"], f["date"])
    print("text len:", len(r["text"]))
