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
    # ---------- 港股（同一平台 hk/* 分组，非 A 股接口） ----------
    "hk_profile": ("/hk/p_hk4001", "港股公司概况", "free"),
    "hk_indicators": ("/hk/p_hk4025", "港股重要指标表(非银行)", "free"),
    "hk_dividend": ("/hk/p_hk4018", "港股分红派息表", "free"),
    "hk_income": ("/hk/p_hk4024", "港股综合损益表(非银行)", "free"),
    "hk_balance": ("/hk/p_hk4023", "港股资产负债表(非银行)", "free"),
    "hk_cashflow": ("/hk/p_hk4019", "港股现金流量表(通用)", "free"),
    "hk_indicators_bank": ("/hk/p_hk4022", "港股重要指标表(银行)", "free"),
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
    """在进程内设置 access_token（优先级最高，会覆盖 Secrets / 本地配置）。
    返回 True 表示已写入。巨潮 token 是短时效令牌，前端用它实现"过期即贴新的"。"""
    if not token:
        return False
    tok = "".join(str(token).split())
    if len(tok) < 32:
        return False
    os.environ["CNINFO_ACCESS_TOKEN"] = tok
    return True


def invalidate_status():
    """清掉 config_status 的缓存，让界面立刻按新 token 重新体检。"""
    _STATUS.update({"checked": False, "token_expired": False, "free_ok": [],
                    "vip_blocked": [], "note": ""})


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


def _map_strict(row, mapping, keep=("SECCODE", "SECNAME")):
    """只保留映射表内的字段（港股接口字段很多，避免 prompt 里塞满无关编码）。"""
    out = {}
    for k, v in (row or {}).items():
        if k in mapping:
            out[mapping[k]] = v
        elif k in keep:
            out["股票代码" if k == "SECCODE" else "公司简称"] = v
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


# ================================================================
# 港股官方数据（hk/p_hk40xx 分组，同一 access_token 即可调用）
# ================================================================
# 港股公司概况字段（hk/p_hk4001）
HK_PROFILE_FIELDS = {
    "SECNAME": "公司简称",
    "F002V": "主要股东",
    "F004V": "董事会成员",
    "F006V": "公司秘书",
    "F008V": "主要往来银行",
    "F010V": "律师",
    "F012V": "合资格会计师",
    "F013V": "公司网址",
    "F015V": "电话号码",
    "F017V": "公司分类",
    "F018V": "行业分类",
    "F019V": "币种",
    "F027V": "相关上市公司",
}
# 港股分红派息字段（hk/p_hk4018）
HK_DIV_FIELDS = {
    "F001D": "公告日期",
    "F002D": "分红年度",
    "F003V": "事项类型",
    "F004V": "事项",
    "F005D": "股权登记日",
    "F006D": "除净日",
    "F009D": "股息应付日期",
    "F010N": "派息金额",
    "F011V": "派息币种",
    "F013N": "派息金额(港元)",
    "F055V": "分红方案",
}
# 港股重要指标表字段（hk/p_hk4025，非银行口径；已用腾讯控股实测校验）
# 注意：银行口径（hk/p_hk4022）字段含义不同，不可复用本映射。
HK_IND_FIELDS = {
    "SECNAME": "公司简称",
    "F001V": "报表类别",
    "F002V": "币种编码",
    "F003V": "币种",
    "F005N": "每股基本盈利(港元)",
    "F006N": "每股摊薄盈利(港元)",
    "F007N": "总资产",
    "F008N": "非流动资产",
    "F009N": "流动资产",
    "F010N": "流动负债",
    "F011N": "非流动负债",
    "F012N": "总债项",
    "F014N": "股东权益",
    "F015N": "股本",
    "F017N": "营业额",
    "F018N": "经营溢利",
    "F020N": "融资成本",
    "F021N": "应占联营公司溢利",
    "F022N": "除税前经营溢利",
    "F023N": "税项",
    "F024N": "除税后经营溢利",
    "F025N": "少数股东损益",
    "F026N": "股东应占溢利(调整后)",
    "F028N": "股息总额",
    "F029N": "扣非后溢利",
    "F030N": "经营活动现金流量",
    "F031N": "投资活动现金流量",
    "F032N": "融资活动现金流量",
    "F033N": "现金流量净额",
    "F036N": "年末现金",
    "F037N": "毛利率(%)",
    "F038N": "税前利润率(%)",
    "F039N": "销售净利率(%)",
    "F040N": "产权比率",
    "F041N": "资产报酬率(%)",
    "F042N": "权益报酬率ROE(%)",
    "F043N": "流动比率",
    "F044N": "速动比率",
    "F046N": "资产负债率(%)",
    "F049N": "总资产周转率",
    "F051N": "应收账款周转率",
    "F052N": "存货周转率",
    "F053N": "EBIT",
    "F055N": "EBITDA",
    "F056N": "息税折旧前利润率(%)",
    "F057N": "息税折旧摊销前利润率(%)",
    "F060N": "管理费用比例(%)",
    "F067N": "经营现金净流量/净利润",
    "F069N": "股东权益合计",
    "F071N": "毛利润",
    "F072V": "核数师意见",
    "F073N": "平均股东权益回报率(%)",
    "F074N": "平均资产回报率(%)",
    "F083N": "利息保障倍数",
    "F090N": "总资产增长率(%)",
    "F092N": "营业收入增长率(%)",
    "F093N": "净利润增长率(%)",
    "DECLAREDATE": "公布日期",
    "STARTDATE": "起始日期",
    "ENDDATE": "截止日期",
}


def _hk_call(key, code):
    """港股接口调用（hk 分组 502 空响应较常见，加重试；scode 统一 5 位）。"""
    scode = str(code).strip().zfill(5) if str(code).strip().isdigit() else str(code).strip()
    return call(key, {"scode": scode}, retries=3)


def fetch_hk_profile(company_code):
    """港股公司概况（行业分类/主要股东/董事会/网址）。"""
    recs = _hk_call("hk_profile", company_code)
    if not recs:
        return None
    return _map_strict(recs[0], HK_PROFILE_FIELDS)


def fetch_hk_indicators(company_code, limit=6):
    """
    港股重要指标（非银行口径）。返回按截止日期倒序的映射记录。
    银行股该接口返回空，由调用方降级到东财港股财务接口。
    """
    recs = _hk_call("hk_indicators", company_code)
    if not recs:
        return []
    mapped = [_map_strict(r, HK_IND_FIELDS) for r in recs]
    mapped.sort(key=lambda x: str(x.get("截止日期", "")), reverse=True)
    return mapped[:limit]


def fetch_hk_dividend(company_code, limit=8):
    """港股分红派息（按公告日期倒序，优先保留真正有派息金额的期次）。"""
    recs = _hk_call("hk_dividend", company_code)
    if not recs:
        return []
    mapped = [_map_strict(r, HK_DIV_FIELDS) for r in recs]
    mapped.sort(key=lambda x: str(x.get("公告日期", "")), reverse=True)

    def _has_pay(x):
        for k in ("派息金额", "派息金额(港元)"):
            try:
                if float(x.get(k) or 0) > 0:
                    return True
            except (TypeError, ValueError):
                pass
        return bool(x.get("分红方案"))

    paid = [x for x in mapped if _has_pay(x)]
    return (paid or mapped)[:limit]


def _pick_annual(rows):
    """优先取"年报"口径（含完整资产负债项目），否则取最新一期。
    注意"半年报"里也含"年报"二字，必须排除半年/季度口径。"""
    for r in rows:
        kind = str(r.get("报表类别", ""))
        if ("年度报告" in kind or "年报" in kind) and "半年" not in kind and "季" not in kind:
            return r
    return rows[0] if rows else None


def fetch_hk_financials(company_code):
    """
    港股官方财务摘要 → 供研报使用的标准指标字典。
    返回 {"name","code","roe","margin","gross_margin","eps","net_profit","revenue",
          "total_assets","equity","debt_ratio","period","cash_flow","source"} 或 None
    """
    rows = fetch_hk_indicators(company_code, limit=12)
    if not rows:
        return None
    r = _pick_annual(rows) or {}

    def _f(key):
        try:
            v = r.get(key)
            return float(v) if v not in (None, "") else 0.0
        except (TypeError, ValueError):
            return 0.0

    # 净利润：优先"股东应占溢利(调整后)"，其次"扣非后溢利"
    net_profit = _f("股东应占溢利(调整后)") or _f("扣非后溢利")
    return {
        "name": r.get("公司简称", ""),
        "code": str(company_code).zfill(5) if str(company_code).isdigit() else str(company_code),
        "roe": _f("权益报酬率ROE(%)") or _f("平均股东权益回报率(%)"),
        "margin": _f("销售净利率(%)"),
        "gross_margin": _f("毛利率(%)"),
        "eps": _f("每股基本盈利(港元)"),
        "net_profit": net_profit,
        "revenue": _f("营业额"),
        "total_assets": _f("总资产"),
        "equity": _f("股东权益") or _f("股东权益合计"),
        "debt_ratio": _f("资产负债率(%)"),
        "op_cash_flow": _f("经营活动现金流量"),
        "period": str(r.get("截止日期", "") or r.get("ENDDATE", "")),
        "report_kind": r.get("报表类别", ""),
        "currency": r.get("币种", ""),
        "auditor_note": r.get("核数师意见", ""),
        "source": "巨潮官方API·港股重要指标表(p_hk4025)",
    }


def build_hk_cninfo_context(company_code, company_name=""):
    """汇总港股官方数据为可注入研报 prompt 的文本。"""
    if not _read_token():
        return {"text": "", "sections": [], "ok": False}
    parts, sections = [], []
    label = company_name or ""

    prof = fetch_hk_profile(company_code)
    if prof:
        kv = "；".join(f"{k}={v}" for k, v in prof.items() if v not in (None, ""))
        parts.append(f"【港股公司概况（巨潮官方）】{label} {kv}".strip())
        sections.append("hk_profile")

    rows = fetch_hk_indicators(company_code, limit=6)
    if rows:
        parts.append(f"【港股财务与经营指标（巨潮官方，共 {len(rows)} 期，倒序）】")
        for r in rows:
            head = f"{r.get('截止日期','')} {r.get('报表类别','')}（{r.get('币种','')}）"
            kv = "；".join(f"{k}={v}" for k, v in r.items()
                          if v not in (None, "") and k in (
                              "毛利率(%)", "销售净利率(%)", "权益报酬率ROE(%)",
                              "每股基本盈利(港元)", "营业额", "经营溢利",
                              "股东应占溢利(调整后)", "总资产", "股东权益",
                              "资产负债率(%)", "总资产周转率", "经营活动现金流量",
                              "利息保障倍数", "核数师意见"))
            parts.append(f"  • {head}：{kv}")
        sections.append("hk_indicators")

    div = fetch_hk_dividend(company_code, limit=5)
    if div:
        parts.append("【港股分红派息（巨潮官方，最近 5 期）】")
        for row in div:
            kv = "；".join(f"{k}={v}" for k, v in row.items() if v not in (None, ""))
            parts.append("  • " + kv)
        sections.append("hk_dividend")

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
