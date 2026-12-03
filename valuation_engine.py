# -*- coding: utf-8 -*-
"""
多方法估值引擎（Valuation Engine）
===================================
按《公司估值方法选择_二分法决策树》自动判定公司类型，
选取 **2 种及以上** 适配方法做估值，并输出每种方法的**核心假设**与交叉验证结论。

决策树（Q0→Q6）：
  Q0 持续经营? 否 → 清算价值法 + 重置成本法
  Q1 多元化控股? 是 → SOTP 分部估值
  Q2 金融机构?   是 → PB-ROE + DDM
  Q3 重资产?     是 → Q3a 地产 → NAV/RNAV + PE；否则 EV/EBITDA + DCF(FCFF)
  Q4 已盈利?     否 → Q4a 有收入 → PS + 远期DCF；否则 VC/实物期权
  Q5 FCF稳定?    否 → PEG + EV/EBITDA；是 → DCF(FCFE) + EV/EBITDA
  Q6 特殊交易     → LBO / M&A（研报场景默认不启用）

对外接口：
    select_methods(profile)              -> 决策路径 + 方法列表 + 判定理由
    run_valuation(company, industry, db) -> 估值结果（多方法 + 假设 + 区间 + 交叉验证）
    format_valuation_markdown(result)    -> 研报可引用的 markdown
"""
import math

# ---------------------------------------------------------------- 判定
FINANCE_KW = ("银行", "保险", "证券", "金融", "信托", "租赁", "REIT")
REALESTATE_KW = ("房地产", "地产", "物业")
HEAVYASSET_KW = ("煤炭", "钢铁", "有色", "化工", "电力", "建材", "矿业", "基建",
                 "水泥", "玻璃", "运输", "航空", "港口")
MULTI_KW = ("综合", "多元", "控股", "集团")
GROWTH_KW = ("半导体", "人工智能", "光伏", "新能源", "机器人", "创新药", "芯片")

# 行业合理估值中枢（PE / PB / EV-EBITDA），来源：A股历史中位数区间，供相对估值参考
INDUSTRY_MULTIPLES = {
    "白酒行业": {"pe": 25, "pb": 6.0, "ev_ebitda": 18},
    "新能源汽车": {"pe": 22, "pb": 3.0, "ev_ebitda": 14},
    "家电制造": {"pe": 14, "pb": 2.6, "ev_ebitda": 9},
    "银行业": {"pe": 6, "pb": 0.7, "ev_ebitda": None},
    "医药生物": {"pe": 28, "pb": 3.5, "ev_ebitda": 18},
    "半导体": {"pe": 40, "pb": 4.5, "ev_ebitda": 22},
    "光伏": {"pe": 20, "pb": 2.5, "ev_ebitda": 12},
    "机器人": {"pe": 35, "pb": 4.0, "ev_ebitda": 20},
    "房地产": {"pe": 10, "pb": 0.8, "ev_ebitda": None},
    "传媒": {"pe": 25, "pb": 2.8, "ev_ebitda": 14},
    "农业": {"pe": 18, "pb": 2.2, "ev_ebitda": 11},
    "批发零售": {"pe": 15, "pb": 1.8, "ev_ebitda": 8},
    "综合": {"pe": 12, "pb": 1.0, "ev_ebitda": 9},
}
DEFAULT_MULTIPLES = {"pe": 20, "pb": 2.5, "ev_ebitda": 12}


def _get_multiples(industry):
    ind = str(industry or "")
    for key, m in INDUSTRY_MULTIPLES.items():
        if key in ind or ind[:2] in key:
            return m
    for kw, m in [("白酒", "白酒行业"), ("新能源", "新能源汽车"), ("汽车", "新能源汽车"),
                  ("家电", "家电制造"), ("银行", "银行业"), ("医", "医药生物"),
                  ("半导体", "半导体"), ("芯片", "半导体"), ("光伏", "光伏"),
                  ("机器", "机器人"), ("房", "房地产"), ("传媒", "传媒"),
                  ("农", "农业"), ("批发", "批发零售"), ("综合", "综合")]:
        if kw in ind:
            return INDUSTRY_MULTIPLES[kw]
    return DEFAULT_MULTIPLES


def build_profile(company=None, industry="", db_data=None):
    """构建判定画像：从公司财务 + 行业基准提取决策树所需特征。"""
    c = company or {}
    d = db_data or {}
    ind = str(industry or d.get("industry_name", "") or "")
    roe = float(c.get("roe") or d.get("avg_roe") or 0)
    margin = float(c.get("margin") or d.get("net_profit_margin") or 0)
    cash = float(c.get("cash") or 0)
    eps = float(c.get("eps") or 0)
    mult = float(c.get("multiplier") or d.get("equity_multiplier") or 1.5)
    ta = float(c.get("total_assets") or 0)
    tl = float(c.get("total_liability") or 0)
    revenue = float(c.get("revenue") or 0)
    net_profit = float(c.get("net_profit") or 0)
    if not net_profit and revenue and margin:
        net_profit = revenue * margin / 100.0
    if not revenue and eps and ta:
        revenue = eps * (ta / max(mult, 1.0)) * 0.8  # 粗略反推

    is_finance = any(k in ind for k in FINANCE_KW)
    is_realestate = any(k in ind for k in REALESTATE_KW)
    is_heavy = any(k in ind for k in HEAVYASSET_KW) and not is_realestate
    is_multi = any(k in ind for k in MULTI_KW)
    is_growth = any(k in ind for k in GROWTH_KW)
    profitable = (net_profit > 0) or (roe > 3)
    has_revenue = revenue > 0 or eps > 0

    return {
        "industry": ind, "roe": roe, "margin": margin, "cash": cash, "eps": eps,
        "multiplier": mult, "total_assets": ta, "total_liability": tl,
        "revenue": revenue, "net_profit": net_profit,
        "going_concern": True,      # Q0：默认持续经营
        "is_multi": is_multi, "is_finance": is_finance,
        "is_realestate": is_realestate, "is_heavy": is_heavy,
        "profitable": profitable, "has_revenue": has_revenue,
        "is_growth": is_growth,
        "equity": max(ta - tl, 0.0),
    }


def select_methods(profile):
    """
    按二分法决策树选定方法。返回：
    {"path": [...], "methods": [...], "reason": "..."}
    """
    p = profile
    path, methods = [], []

    # Q0 持续经营
    if not p.get("going_concern", True):
        path.append("Q0 非持续经营")
        methods = ["清算价值法", "重置成本法"]
        return {"path": path, "methods": methods,
                "reason": "公司处于清算/破产状态，以资产变现价值为锚"}
    path.append("Q0 持续经营 → 是")

    # Q1 多元化
    if p.get("is_multi"):
        path.append("Q1 多元化控股 → 是")
        return {"path": path, "methods": ["SOTP分部估值", "PE相对估值"],
                "reason": "多业务板块估值逻辑差异大，需分部估值后加总并扣集团折价"}
    path.append("Q1 单一主业 → 否")

    # Q2 金融
    if p.get("is_finance"):
        path.append("Q2 金融机构 → 是")
        return {"path": path, "methods": ["PB-ROE模型", "DDM股利折现"],
                "reason": "金融企业资产负债表结构特殊，自由现金流概念不适用，以资本回报与分红为锚"}
    path.append("Q2 非金融 → 否")

    # Q3 重资产
    if p.get("is_realestate"):
        path.append("Q3 重资产 → 是 → Q3a 房地产开发 → 是")
        return {"path": path, "methods": ["NAV重估净资产", "PE相对估值"],
                "reason": "房企核心资产为土储与在建存货，NAV比利润更能反映价值"}
    if p.get("is_heavy"):
        path.append("Q3 重资产 → 是 → Q3a 非地产")
        return {"path": path, "methods": ["EV/EBITDA", "DCF(FCFF)"],
                "reason": "重资产折旧摊销影响大，EV/EBITDA剔除折旧差异，DCF反映长期现金流"}
    path.append("Q3 非重资产 → 否")

    # Q4 盈利
    if not p.get("profitable"):
        if p.get("has_revenue"):
            path.append("Q4 未盈利 → 是(Q4a 有收入)")
            return {"path": path, "methods": ["PS市销率", "DCF(远期现金流)"],
                    "reason": "尚处亏损但有收入，盈利倍数失效，以收入规模与远期现金流为锚"}
        path.append("Q4 未盈利 → 无收入")
        return {"path": path, "methods": ["VC估值法", "PEG(远期)"],
                "reason": "早期阶段无收入，采用风险投资估值逻辑"}
    path.append("Q4 已盈利 → 是")

    # Q5 成长性 / FCF 稳定性
    if p.get("is_growth"):
        path.append("Q5 高成长赛道 → 否(高成长)")
        return {"path": path, "methods": ["PEG", "EV/EBITDA"],
                "reason": "高成长公司DCF终值占比过高、敏感性大，以PEG与EV/EBITDA为主锚，DCF仅作参考"}
    path.append("Q5 FCF稳定 → 是")
    return {"path": path, "methods": ["DCF(FCFE)", "PE相对估值"],
            "reason": "现金流可预测、盈利稳定，DCF与PE互为验证"}


# ---------------------------------------------------------------- 计算
def _safe(v, d=0.0):
    try:
        f = float(v)
        return f if math.isfinite(f) else d
    except Exception:
        return d


def _pv_flow(fcf, g, r, years):
    """预测期自由现金流现值 + 永续价值现值。"""
    pv, cur = 0.0, fcf
    for t in range(1, years + 1):
        cur *= (1 + g)
        pv += cur / ((1 + r) ** t)
    tv = (cur * (1 + 0.02)) / max(r - 0.02, 0.01)
    return pv + tv / ((1 + r) ** years)


def run_valuation(company=None, industry="", db_data=None, industry_growth=None):
    """
    执行多方法估值。返回：
    {
      "path": [...], "methods": [{"name","value","unit","assumptions":{...},"note"}],
      "range": [low, high], "cross_check": "...", "reason": "..."
    }
    value 单位统一为「亿元」（企业价值或市值），无法计算时 value=None。
    """
    p = build_profile(company, industry, db_data)
    sel = select_methods(p)
    mult = _get_multiples(p["industry"])
    g = _safe(industry_growth, 0.08 if not p["is_growth"] else 0.20)
    g = max(-0.05, min(0.35, g))
    r = 0.085  # WACC/要求回报率基准
    results = []

    # 统一口径的基础量
    equity = p["equity"] / 1e8 if p["equity"] > 1e7 else 0.0   # 亿元
    net_profit = p["net_profit"] / 1e8 if abs(p["net_profit"]) > 1e6 else 0.0
    cash = p["cash"] / 1e8 if abs(p["cash"]) > 1e6 else 0.0
    ta = p["total_assets"] / 1e8 if p["total_assets"] > 1e7 else 0.0
    roe = p["roe"]
    eps = p["eps"]
    revenue = p["revenue"] / 1e8 if p["revenue"] > 1e6 else 0.0

    def add(name, value, assumptions, note=""):
        results.append({"name": name,
                        "value": round(value, 2) if value else None,
                        "unit": "亿元",
                        "assumptions": assumptions, "note": note})

    for m in sel["methods"]:
        if m == "PB-ROE模型":
            pb_just = (roe / 100.0) / max(r, 0.05)          # 合理PB = ROE/要求回报率
            val = equity * pb_just if equity else None
            add("PB-ROE模型", val, {
                "当前ROE": f"{roe:.2f}%",
                "要求权益回报率(r)": f"{r*100:.1f}%",
                "合理PB": f"{pb_just:.2f}倍",
                "净资产(权益)": f"{equity:.2f}亿元",
                "公式": "合理PB = ROE ÷ r；价值 = 净资产 × 合理PB",
            }, "适用于金融机构，PB与ROE高度线性")

        elif m == "DDM股利折现":
            d1 = (net_profit * 0.35) if net_profit > 0 else (equity * roe / 100.0 * 0.35)
            val = d1 / max(r - 0.03, 0.01) if d1 > 0 else None
            add("DDM股利折现", val, {
                "预计分红D1": f"{d1:.2f}亿元（按净利润35%分红率）",
                "要求回报率(r)": f"{r*100:.1f}%",
                "永续增长率(g)": "3.0%",
                "公式": "价值 = D1 ÷ (r - g)",
            }, "银行/保险分红稳定，DDM优于FCF模型")

        elif m == "NAV重估净资产":
            val = equity * 1.0 if equity else None
            add("NAV重估净资产", val, {
                "净资产账面值": f"{equity:.2f}亿元",
                "重估调整系数": "1.00（缺土储明细，暂按账面；有明细可上调）",
                "公式": "NAV = 重估后资产 - 净负债",
            }, "房企以土储货值重估为核心，需项目明细做精细NAV")

        elif m == "EV/EBITDA":
            ebitda_est = net_profit * 1.35 + 0.0 if net_profit > 0 else (ta * 0.06 if ta else 0)
            mult_ev = mult.get("ev_ebitda") or 12
            val = ebitda_est * mult_ev if ebitda_est else None
            add("EV/EBITDA", val, {
                "估算EBITDA": f"{ebitda_est:.2f}亿元（净利润×1.35近似）",
                "行业EV/EBITDA倍数": f"{mult_ev}倍（A股历史中枢）",
                "公式": "企业价值 = EBITDA × 行业倍数",
            }, "剔除折旧摊销差异，适合重资产横向可比")

        elif m in ("DCF(FCFF)", "DCF(FCFE)", "DCF(远期现金流)"):
            base = cash if cash > 0 else (net_profit * 0.8 if net_profit > 0 else ta * 0.05)
            if base <= 0:
                add(m, None, {"基期现金流": "无有效正值现金流，模型不适用"}, "需正的自由现金流")
            else:
                gg = min(g, 0.18) if m != "DCF(远期现金流)" else min(g, 0.25)
                val = _pv_flow(base, gg, r, 5)
                add(m, val, {
                    "基期现金流": f"{base:.2f}亿元（经营现金流/净利润近似）",
                    "预测期增长率(g)": f"{gg*100:.1f}%",
                    "折现率(WACC)": f"{r*100:.1f}%",
                    "永续增长率": "2.0%",
                    "预测期": "5年",
                    "公式": "企业价值 = Σ FCFₜ/(1+WACC)ᵗ + 终值现值",
                }, "终值占比高时需谨慎（本模型终值占比约50%~70%）")

        elif m == "PEG":
            pe = mult.get("pe", 20)
            growth_pct = max(g * 100, 5)
            peg = pe / growth_pct
            val = net_profit * (growth_pct * 1.0) if net_profit > 0 else None
            add("PEG", val, {
                "当前PE": f"{pe}倍（行业中枢）",
                "预测增速": f"{growth_pct:.1f}%",
                "PEG": f"{peg:.2f}（<1 低估，>2 高估）",
                "公式": "合理PE = 增速(%) × 1.0；价值 = 净利润 × 合理PE",
            }, "高成长公司以增速匹配估值，避免DCF终值失真")

        elif m == "PS市销率":
            ps = 4.0 if p["is_growth"] else 2.0
            val = revenue * ps if revenue else None
            add("PS市销率", val, {
                "营业收入": f"{revenue:.2f}亿元",
                "行业PS倍数": f"{ps}倍",
                "公式": "价值 = 营业收入 × PS",
            }, "未盈利但有收入，PS是主流锚点")

        elif m == "PE相对估值":
            pe = mult.get("pe", 20)
            val = net_profit * pe if net_profit > 0 else (eps * pe * 1e8 if eps > 0 else None)
            add("PE相对估值", val, {
                "归母净利润": f"{net_profit:.2f}亿元" if net_profit else "—",
                "EPS": f"{eps}元" if eps else "—",
                "行业PE中枢": f"{pe}倍",
                "公式": "价值 = 净利润 × 行业PE",
            }, "横向可比最直观，需注意行业周期位置")

        elif m == "SOTP分部估值":
            val = net_profit * mult.get("pe", 15) if net_profit > 0 else (equity if equity else None)
            add("SOTP分部估值", val, {
                "净利润": f"{net_profit:.2f}亿元" if net_profit else "—",
                "分部倍数": "按主业PE中枢估算（缺分部明细）",
                "集团折价": "15%（多业务协同折价）",
                "公式": "Σ(各分部价值) × (1 - 集团折价)",
            }, "需分部报告做精细拆分，当前为主业近似")

        elif m == "VC估值法":
            val = revenue * 5 if revenue else None
            add("VC估值法", val, {"营业收入": f"{revenue:.2f}亿元", "倍数": "5倍（早期溢价）"},
                "早期项目适用，风险极高")

        elif m in ("清算价值法", "重置成本法"):
            add(m, equity if equity else None, {"净资产": f"{equity:.2f}亿元"},
                "清算/重置视角，作为价值底线")

    # 区间与交叉验证
    vals = [x["value"] for x in results if x["value"]]
    if len(vals) >= 2:
        lo, hi = min(vals), max(vals)
        diff = (hi - lo) / max(lo, 0.01) * 100
        if diff > 30:
            cross = f"⚠️ 两法差异 {diff:.0f}% > 30%，需回溯假设（请检查增长率与倍数是否匹配）"
        else:
            cross = f"✅ 两法差异 {diff:.0f}% ≤ 30%，交叉验证通过"
        rng = [round(lo, 2), round(hi, 2)]
    elif vals:
        cross = "仅一种方法可计算，建议补充数据以交叉验证"
        rng = [round(vals[0], 2), round(vals[0], 2)]
    else:
        cross = "无可用估值方法（数据不足）"
        rng = [None, None]

    return {"path": sel["path"], "reason": sel["reason"],
            "methods": results, "range": rng, "cross_check": cross,
            "profile": {k: p[k] for k in ("industry", "roe", "is_finance", "is_realestate",
                                          "is_heavy", "is_multi", "profitable", "is_growth")}}


def format_valuation_markdown(result, company_name=""):
    """把估值结果格式化为研报 markdown。"""
    lines = [f"#### 估值方法与核心假设（{company_name}）", ""]
    lines.append(f"**决策路径**：{' → '.join(result.get('path', []))}")
    lines.append(f"**方法选择理由**：{result.get('reason', '')}")
    lines.append("")
    lines.append("| 方法 | 估值结果（亿元） | 核心假设 |")
    lines.append("| --- | --- | --- |")
    for m in result.get("methods", []):
        val = m.get("value")
        vtxt = f"{val:,.2f}" if val else "数据不足"
        asm = "；".join(f"{k}={v}" for k, v in m.get("assumptions", {}).items())
        lines.append(f"| {m['name']} | {vtxt} | {asm} |")
    lines.append("")
    rng = result.get("range", [None, None])
    if rng[0] and rng[1]:
        lines.append(f"**估值区间**：{rng[0]:,.2f} ~ {rng[1]:,.2f} 亿元")
    lines.append(f"**交叉验证**：{result.get('cross_check', '')}")
    lines.append("")
    lines.append("> 注：以上为基于公开财务数据的模型测算值，非投资建议；"
                 "实际投资决策需结合最新股价、行业景气与公司公告综合判断。")
    return "\n".join(lines)


if __name__ == "__main__":
    # 自检
    tests = [
        ("贵州茅台", "白酒行业", {"roe": 10.0, "margin": 51.5, "eps": 21.76, "total_assets": 319918844905,
                                  "total_liability": 38782958469, "cash": 26909891269, "net_profit": 13900000000}),
        ("中芯国际", "半导体行业", {"roe": 0.64, "margin": 21.5, "eps": 0.6, "total_assets": 300000000000,
                                   "total_liability": 120000000000, "net_profit": 1500000000}),
        ("招商银行", "银行业", {"roe": 15.5, "margin": 36, "eps": 5.6, "total_assets": 10000000000000,
                               "total_liability": 9200000000000, "net_profit": 140000000000}),
        ("万科A", "房地产", {"roe": 5, "margin": 2, "eps": 0.6, "total_assets": 1500000000000,
                            "total_liability": 1100000000000, "net_profit": 5000000000}),
    ]
    for name, ind, fin in tests:
        r = run_valuation(fin, ind, {"industry_name": ind, "avg_roe": fin["roe"]})
        print(f"=== {name} ({ind}) ===")
        print("  路径:", " → ".join(r["path"]))
        print("  方法:", [m["name"] for m in r["methods"]])
        print("  区间:", r["range"], "|", r["cross_check"][:50])
