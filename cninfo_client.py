# -*- coding: utf-8 -*-
"""
巨潮资讯 / 深证信 官方 API 客户端（CNINFO Data Service Client）
================================================================
数据源：https://webapi.cninfo.com.cn（深证信数据服务平台·深交所旗下官方）
接口文档：本地 `巨潮资讯API文档/`（2469 个接口）

**优先策略**：研报需要的数据先走巨潮官方 API；未配置 token、无权限或失败时，
自动降级到既有免费源（akshare 东财 / 东财公告 / 本地库），绝不断链。

访问凭证（access_token）配置顺序：
  1) 环境变量          CNINFO_ACCESS_TOKEN
  2) Streamlit Secrets CNINFO_ACCESS_TOKEN
  3) 本地配置文件      data/cninfo_config.json

已实测可用的免费接口（含字段映射）：
  ✅ performance_express (p_stock2328) 业绩快报
       净利润 F003N / 总资产 F004N / 股东权益 F005N / EPS F006N /
       每股净资产 F007N / ROE F008N / ROE加权 F009N
  ✅ notice_basic (p_info3015) 公告基本信息 **含 PDF 直链 F003V**
       标题 F002V / 日期 F001D / PDF链接 F003V / 类型 F004V / 板块 F010V
  ✅ dividend (p_stock2201) 分红转增（F010N派息/F012N送股/F044V分红类型）
  ✅ biz_income_dist (p_stock2336) 主营业务收入行业分布
  ✅ latest_report_date (p_stock2399) 最新财务报告日期
  🔒 VIP：个股利润表 p_stock2301 / 资产负债表 p_stock2300 / 公司概况 p_stock2110
"""
import os
import json

import requests

BASE = "http://webapi.cninfo.com.cn/api"
UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "http://webapi.cninfo.com.cn/",
}

_APP_ROOT = os.path.dirname(os.path.abspath(__file__))
_LOCAL_CONF = os.path.join(_APP_ROOT, "data", "cninfo_config.json")

ENDPOINTS = {
    "performance_express": ("/stock/p_stock2328", "业绩快报", "free"),
    "dividend": ("/stock/p_stock2201", "分红转增信息", "free"),
    "biz_income_dist": ("/stock/p_stock2336", "主营业务收入行业分布", "free"),
    "latest_report_date": ("/stock/p_stock2399", "最新财务报告日期", "free"),
    "notice_basic": ("/info/p_info3015", "公告基本信息", "free"),
    "notice_category": ("/info/p_info3005", "公告分类信息", "free"),
    "income_statement": ("/stock/p_stock2301", "个股报告期利润表", "vip"),
    "balance_sheet": ("/stock/p_stock2300", "个股报告期资产负债表", "vip"),
    "company_profile": ("/stock/p_stock2110", "公司概况", "vip"),
}

# 业绩快报字段映射（已用平安银行 2018 年报数据校验）
PERF_FIELDS = {
    "F003N": "净利润(元)",
    "F004N": "总资产(元)",
    "F005N": "股东权益(元)",
    "F006N": "每股收益(元)",
    "F007N": "每股净资产(元)",
    "F008N": "净资产收益率(%)",
    "F009N": "净资产收益率-加权(%)",
}
# 公告字段映射
NOTICE_FIELDS = {
    "F002V": "公告标题",
    "F001D": "公告日期",
    "F003V": "PDF链接",
    "F004V": "文件类型",
    "F010V": "所属板块",
    "F008V": "股份类别",
}
# 分红字段映射
DIV_FIELDS = {
    "F001D": "分红报告期",
    "F010N": "派息比例(元/10股)",
    "F012N": "送股比例",
    "F044V": "分红类型",
    "F036V": "方案状态",
}
# 主营构成字段（候选，字段名随接口返回而定）
BIZ_FIELDS = {
    "F002V": "业务内容",
    "F003N": "主营业务收入",
    "F004N": "主营业务成本",
    "F005N": "主营业务毛利",
    "F006N": "毛利率(%)",
    "F007N": "占主营收入比重(%)",
    "F008D": "截止日期",
}

_STATUS = {"checked": False, "token": "", "free_ok": [], "vip_blocked": [], "note": "",
           "token_expired": False, "last_code": None, "last_msg": ""}


# ---------------------------------------------------------------- 凭证
def _read_token():
    tok = (os.environ.get("CNINFO_ACCESS_TOKEN") or "").strip()
    if tok:
        return tok
    try:
        import streamlit as st
        if "CNINFO_ACCESS_TOKEN" in st.secrets:
            return str(st.secrets["CNINFO_ACCESS_TOKEN"]).strip()
    except Exception:
        pass
    try:
        if os.path.exists(_LOCAL_CONF):
            with open(_LOCAL_CONF, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            tok = str(cfg.get("access_token") or "").strip()
            if tok:
                return tok
    except Exception:
        pass
    return ""


def has_token():
    return bool(_read_token())


def set_token(token):
    if token:
        os.environ["CNINFO_ACCESS_TOKEN"] = str(token).strip()


# ---------------------------------------------------------------- 调用
def call(endpoint_key, params=None, timeout=25, retries=2):
    """成功返回 list[dict]；无 token/无权限/失败返回 None（不抛异常，带重试）。"""
    if endpoint_key not in ENDPOINTS:
        return None
    tok = _read_token()
    if not tok:
        return None
    path, name, level = ENDPOINTS[endpoint_key]
    p = {"access_token": tok}
    if params:
        p.update(params)
    import time as _t
    for attempt in range(retries + 1):
        try:
            r = requests.get(BASE + path, params=p, headers=UA, timeout=timeout)
            if r.status_code in (502, 503, 504) and attempt < retries:
                _t.sleep(1.2 * (attempt + 1))
                continue
            if r.status_code != 200:
                print(f"[cninfo] {name} HTTP {r.status_code}")
                return None
            data = r.json()
            code = data.get("resultcode")
            _STATUS["last_code"] = code
            _STATUS["last_msg"] = str(data.get("resultmsg") or "")
            if code == 200:
                recs = data.get("records") or []
                return recs if isinstance(recs, list) else None
            if code in (415, 416):
                return None   # 未购买/VIP：静默跳过
            if code == 405 or "过期" in _STATUS["last_msg"]:
                # access_token 过期（巨潮/深证信 token 有效期通常很短，需在官网重新获取）
                _STATUS["token_expired"] = True
                print(f"[cninfo] {name} token过期（405）：请在 webapi.cninfo.com.cn 重新获取 access_token "
                      f"并更新 CNINFO_ACCESS_TOKEN")
                return None
            print(f"[cninfo] {name} 返回 {code}: {_STATUS['last_msg'][:50]}")
            return None
        except Exception as e:
            if attempt < retries:
                _t.sleep(1.2 * (attempt + 1))
                continue
            print(f"[cninfo] {name} 调用失败: {type(e).__name__}: {str(e)[:70]}")
            return None
    return None


def config_status(force=False):
    if _STATUS["checked"] and not force:
        return {"token_configured": bool(_STATUS["token"]),
                "free_ok": _STATUS["free_ok"],
                "vip_blocked": _STATUS["vip_blocked"],
                "token_expired": _STATUS.get("token_expired", False),
                "note": _STATUS["note"]}
    tok = _read_token()
    if not tok:
        note = ("未配置 CNINFO_ACCESS_TOKEN（巨潮/深证信官方 access_token）："
                "配置后研报数据将优先取自巨潮官方 API。")
        _STATUS.update({"checked": True, "token": "", "free_ok": [],
                        "vip_blocked": [], "token_expired": False, "note": note})
        return {"token_configured": False, "free_ok": [], "vip_blocked": [],
                "token_expired": False, "note": note}
    _STATUS["token_expired"] = False
    test = call("latest_report_date", {"scode": "000001"})
    if test:
        free_ok = [k for k, v in ENDPOINTS.items() if v[2] == "free"]
        note = f"巨潮官方 API 已启用（{len(free_ok)} 个免费接口可用）"
    elif _STATUS.get("token_expired"):
        free_ok = []
        note = ("巨潮 API token 已过期（resultcode 405 / token过期）。"
                "请到 webapi.cninfo.com.cn 个人中心重新获取 access_token，"
                "更新 Streamlit Secrets 的 CNINFO_ACCESS_TOKEN；期间系统自动降级为免费数据源，不影响出报告。")
    else:
        free_ok = []
        note = "巨潮 API 已配置 token，但调用失败（网络受限或 token 过期）"
    vip_blocked = [] if call("income_statement", {"scode": "000001"}) else \
        [k for k, v in ENDPOINTS.items() if v[2] == "vip"]
    _STATUS.update({"checked": True, "token": tok, "free_ok": free_ok,
                    "vip_blocked": vip_blocked, "note": note})
    return {"token_configured": True, "free_ok": free_ok,
            "vip_blocked": vip_blocked,
            "token_expired": _STATUS.get("token_expired", False), "note": note}


def token_expired():
    """最近一次调用是否因 token 过期（405）失败。"""
    return bool(_STATUS.get("token_expired"))


def status_markdown():
    st = config_status()
    if not st["token_configured"]:
        return f"ℹ️ {st['note']}"
    if st.get("token_expired"):
        return f"⚠️ {st['note']}"
    if st["free_ok"]:
        return (f"✅ 巨潮官方 API 已启用：{st['note']}"
                f"（覆盖 A 股全市场；VIP 接口 {len(st['vip_blocked'])} 个无权限，自动跳过）")
    return f"⚠️ {st['note']}"


# ---------------------------------------------------------------- 业务
def _map(row, mapping):
    """按映射表转换字段，保留原字段名兜底。"""
    out = {}
    for k, v in (row or {}).items():
        out[mapping.get(k, k)] = v
    return out


def fetch_performance_express(company_code):
    """业绩快报（已映射中文字段）。"""
    recs = call("performance_express", {"scode": str(company_code)})
    return [_map(r, PERF_FIELDS) for r in (recs or [])]


def fetch_notices(company_code, limit=200):
    """
    公告列表（已映射中文字段，含 PDF 直链）。
    返回按日期倒序的列表。
    """
    recs = call("notice_basic", {"scode": str(company_code)})
    if not recs:
        return []
    mapped = [_map(r, NOTICE_FIELDS) for r in recs]
    mapped.sort(key=lambda x: str(x.get("公告日期", "")), reverse=True)
    return mapped[:limit]


def fetch_periodic_reports_pdf(company_code, kinds=("年度报告", "季度报告", "半年度报告"), limit=6):
    """
    获取定期报告的 **PDF 直链**（研报自动下载年报/季报用）。
    返回 [{"title","date","url","kind"}]
    """
    notices = fetch_notices(company_code, limit=400)
    out = []
    for n in notices:
        title = str(n.get("公告标题", ""))
        url = str(n.get("PDF链接", "") or "")
        if not url.lower().startswith("http"):
            continue
        kind = None
        for k in kinds:
            if k in title:
                kind = k
                break
        if not kind:
            continue
        # 排除摘要/英文版/审计报告等非正文
        if any(x in title for x in ("摘要", "英文", "审计报告", "意见", "更正", "问询")):
            continue
        out.append({"title": title, "date": str(n.get("公告日期", ""))[:10],
                    "url": url, "kind": kind})
        if len(out) >= limit:
            break
    return out


def fetch_biz_income_dist(company_code):
    """主营业务收入行业分布（业务结构）。"""
    recs = call("biz_income_dist", {"scode": str(company_code)})
    return [_map(r, BIZ_FIELDS) for r in (recs or [])]


def fetch_dividend(company_code, limit=15):
    """分红转增信息（按报告期倒序）。"""
    recs = call("dividend", {"scode": str(company_code)})
    if not recs:
        return []
    mapped = [_map(r, DIV_FIELDS) for r in recs]
    mapped.sort(key=lambda x: str(x.get("分红报告期", "")), reverse=True)
    return mapped[:limit]


def fetch_latest_report_date(company_code):
    recs = call("latest_report_date", {"scode": str(company_code)})
    return recs[0] if recs else None


def build_cninfo_context(company_code, company_name=""):
    """汇总巨潮数据为可注入研报 prompt 的文本。"""
    if not _read_token():
        return {"text": "", "sections": [], "ok": False}
    parts, sections = [], []

    rd = fetch_latest_report_date(company_code)
    if rd:
        parts.append(f"【最新财务报告期（巨潮官方）】{rd.get('RPTDATE') or rd.get('ENDDATE') or rd}")
        sections.append("latest_report_date")

    perf = fetch_performance_express(company_code)
    if perf:
        parts.append(f"【业绩快报（巨潮官方，共 {len(perf)} 期，按报告期倒序）】")
        for row in sorted(perf, key=lambda x: str(x.get("公告日期", x.get("DECLAREDATE", ""))),
                          reverse=True)[:5]:
            kv = "；".join(f"{k}={v}" for k, v in row.items()
                          if v not in (None, "") and k not in ("F001V", "F002V"))
            parts.append("  • " + kv)
        sections.append("performance_express")

    biz = fetch_biz_income_dist(company_code)
    if biz:
        parts.append(f"【主营业务收入行业分布（巨潮官方，共 {len(biz)} 条）】")
        for row in biz[:8]:
            kv = "；".join(f"{k}={v}" for k, v in row.items() if v not in (None, ""))
            parts.append("  • " + kv)
        sections.append("biz_income_dist")

    div = fetch_dividend(company_code, limit=5)
    if div:
        parts.append("【分红转增（巨潮官方，最近 5 期）】")
        for row in div:
            kv = "；".join(f"{k}={v}" for k, v in row.items() if v not in (None, ""))
            parts.append("  • " + kv)
        sections.append("dividend")

    notices = fetch_notices(company_code, limit=10)
    if notices:
        parts.append("【最新公告（巨潮官方，含 PDF 直链）】")
        for row in notices[:10]:
            parts.append(f"  • {row.get('公告日期','')} {row.get('公告标题','')} | PDF: {row.get('PDF链接','')}")
        sections.append("notice_basic")

    text = "\n".join(parts)
    return {"text": text, "sections": sections, "ok": bool(text)}


if __name__ == "__main__":
    print("token 已配置:", has_token())
    print(status_markdown())
    print("\n定期报告 PDF 直链（平安银行）:")
    for r in fetch_periodic_reports_pdf("000001", limit=3):
        print(f"  [{r['kind']}] {r['date']} {r['title'][:36]}")
        print(f"        {r['url']}")
    ctx = build_cninfo_context("000001", "平安银行")
    print("\n数据节:", ctx["sections"])
    print(ctx["text"][:600])
