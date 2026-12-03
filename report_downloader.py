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


def _get_stock_code(company_name):
    """公司名 -> 6 位代码：优先本地库（456导入/申万映射），其次 news_fetcher 在线查询。"""
    name = str(company_name or "").strip()
    if not name:
        return ""
    # 1) 本地 financial_statements / company_financial（如有代码列）
    try:
        import sqlite3
        conn = sqlite3.connect(os.path.join(BASE_DIR, "financial_research.db"))
        cur = conn.cursor()
        for table, name_col, code_col in [
            ("financial_statements", "short_name", "stkcd"),
            ("company_financial", "company_name", None),
        ]:
            try:
                if code_col:
                    row = cur.execute(
                        f"SELECT {code_col} FROM {table} WHERE {name_col} LIKE ? LIMIT 1",
                        (f"%{name}%",)).fetchone()
                    if row and row[0]:
                        conn.close()
                        return str(row[0]).zfill(6)
            except Exception:
                continue
        conn.close()
    except Exception:
        pass
    # 2) 申万行业映射表（本地 xlsx，含公司简称与股票代码）
    try:
        import pandas as pd
        mp = os.path.join(BASE_DIR, "knowledge", "industry", "最新个股申万行业分类(完整版-截至7月末).xlsx")
        if os.path.exists(mp):
            df = pd.read_excel(mp, dtype=str)
            df.columns = [c.strip() for c in df.columns]
            # 关键：优先精确匹配「股票代码」，避免误取「行业代码」等列
            code_col = None
            for cand in ("股票代码", "证券代码", "代码", "Code"):
                if cand in df.columns:
                    code_col = cand
                    break
            name_col = next((c for c in df.columns if "简称" in c or "名称" in c), None)
            if code_col and name_col:
                hit = df[df[name_col].astype(str).str.contains(name, na=False)]
                if not hit.empty:
                    raw = str(hit.iloc[0][code_col]).split(".")[0].strip()
                    if raw and raw.lower() not in ("nan", "none", ""):
                        return raw.zfill(6)
    except Exception:
        pass
    # 3) 在线查询（akshare 全市场名单，带缓存）
    try:
        from news_fetcher import lookup_stock_code
        return lookup_stock_code(company_name)
    except Exception:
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


def _fetch_cninfo_announcements(stock_code, page_size=30):
    """巨潮公告查询（含 adjunctUrl，可拼 PDF 直链）。"""
    try:
        org = _cninfo_org_map().get(stock_code, "")
        if not org:
            return []
        url = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
        data = {
            "pageNum": 1, "pageSize": page_size, "column": "szse", "tabName": "fulltext",
            "plate": "", "stock": f"{stock_code},{org}", "searchkey": "", "secid": "",
            "category": "", "trade": "", "seDate": "", "sortName": "",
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
                    "kind": "年报" if is_annual else "季报"})
    # 按日期倒序
    out.sort(key=lambda x: x.get("date", ""), reverse=True)
    return out


def _download_pdf(url, timeout=45):
    """下载 PDF，返回 bytes 或 None。"""
    try:
        r = requests.get(url, headers=UA, timeout=timeout, allow_redirects=True)
        if r.status_code != 200:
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
        _log(f"PDF 下载失败 {url[:60]}: {e}")
        return None


def download_company_reports(company_name, kinds=("年报", "季报"), max_files=2, save=True):
    """
    下载某公司最新定期报告 PDF。
    数据源优先级：
      1) 巨潮官方 API（p_info3015 返回 PDF 直链，最可靠、最权威）
      2) 东方财富公告 PDF 直链
      3) 巨潮资讯公告查询（adjunctUrl）
    返回 {"ok", "code", "files": [...], "note", "source"}
    """
    result = {"ok": False, "code": "", "files": [], "note": "", "source": ""}
    code = _get_stock_code(company_name)
    if not code:
        result["note"] = f"未找到「{company_name}」的股票代码"
        return result
    result["code"] = code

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

    # ---------- 2/3) 东财 + 巨潮网页（回退） ----------
    if not picked:
        candidates = []
        em_list = _fetch_em_announcements(code)
        candidates += [(it, "em") for it in em_list]
        if not candidates or not _pick_periodic(em_list, "em"):
            cn_list = _fetch_cninfo_announcements(code)
            candidates += [(it, "cninfo") for it in cn_list]
        for it, src in candidates:
            picked += _pick_periodic([it], src)
        if picked:
            result["source"] = "东财/巨潮网页"

    # 按 kind 过滤 + 去重
    seen = set()
    final = []
    for p in picked:
        if p["kind"] not in kinds:
            continue
        key = p["title"][:30]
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
    for p in final[:max_files]:
        if not p.get("url"):
            continue
        pdf = _download_pdf(p["url"])
        if not pdf:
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
    获取个股日 K 线行情：优先本地库（456 导入），其次东方财富在线接口（akshare）。
    返回 [{"date","open","high","low","close","volume"}]。
    """
    code = _get_stock_code(company_name)
    if not code:
        return []
    # 1) 本地库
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
            return sorted(out, key=lambda x: x["date"])
    except Exception as e:
        _log(f"本地行情读取失败: {e}")
    # 2) 在线接口（akshare 东方财富日线）
    try:
        import akshare as ak
        import datetime as _dt
        end = _dt.date.today().strftime("%Y%m%d")
        start = (_dt.date.today() - _dt.timedelta(days=int(days) * 2)).strftime("%Y%m%d")
        df = ak.stock_zh_a_hist(symbol=code, period="daily",
                                start_date=start, end_date=end, adjust="qfq")
        if df is None or len(df) == 0:
            return []
        df = df.tail(int(days))
        out = []
        for _, r in df.iterrows():
            out.append({
                "date": str(r.get("日期"))[:10],
                "open": float(r.get("开盘") or 0), "high": float(r.get("最高") or 0),
                "low": float(r.get("最低") or 0), "close": float(r.get("收盘") or 0),
                "volume": float(r.get("成交量") or 0) * 100,
            })
        _log(f"在线获取 {company_name} 日线 {len(out)} 条")
        return out
    except Exception as e:
        _log(f"在线行情获取失败 {company_name}: {e}")
        return []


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
        try:
            import pdfplumber
            with pdfplumber.open(f["path"]) as pdf:
                for page in pdf.pages[:40]:
                    t = page.extract_text() or ""
                    if t:
                        texts.append(t)
            _log(f"解析 {os.path.basename(f['path'])} 完成")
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
