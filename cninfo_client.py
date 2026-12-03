# -*- coding: utf-8 -*-
"""
巨潮资讯官方 API 客户端（CNINFO Data Service Client）
=====================================================
数据源：https://webapi.cninfo.com.cn（深证信数据服务平台·官方）
接口文档：本地 `巨潮资讯API文档/`（2469 个接口，2081 唯一）

**优先策略**：研报需要的数据先走巨潮官方 API；未配置 token 或调用失败时，
自动降级到现有免费源（akshare 东方财富 / 东财公告 / 新浪等），绝不断链。

配置方式（任选其一）：
  1) 环境变量  CNINFO_ACCESS_TOKEN=xxx
  2) Streamlit Secrets  CNINFO_ACCESS_TOKEN = "xxx"
  3) 代码调用  set_token("xxx")

注意：官方 API 需在平台申请账号与 access_token（`?access_token=xxx` +
请求头 `Accept-EncKey`）。本模块只做调用封装，不含任何密钥。

已接入的研报核心接口：
  p_stock2300  个股报告期资产负债表
  p_stock2301  个股报告期利润表
  p_stock2328  业绩快报
  p_stock2201  分红转增信息
  p_stock2217  主要股东持股变化
  p_stock2336  主营业务收入行业分布
  p_stock2399  沪深股票最新财务报告日期
  p_info3015   公告基本信息
  p_info3005   公告分类信息
  p_ods3302    公司主要行业收入数据
"""
import os
import json
import time

import requests

BASE = "http://webapi.cninfo.com.cn/api"
UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "http://webapi.cninfo.com.cn/",
}

# 研报核心接口注册表：key -> (路径, 中文名, 关键参数说明)
ENDPOINTS = {
    "balance_sheet": ("/stock/p_stock2300", "个股报告期资产负债表", "scode, sdate"),
    "income_statement": ("/stock/p_stock2301", "个股报告期利润表", "scode, sdate"),
    "performance_express": ("/stock/p_stock2328", "业绩快报", "scode"),
    "dividend": ("/stock/p_stock2201", "分红转增信息", "scode"),
    "main_holders": ("/stock/p_stock2217", "主要股东持股变化", "scode"),
    "biz_income_dist": ("/stock/p_stock2336", "主营业务收入行业分布", "scode"),
    "latest_report_date": ("/stock/p_stock2399", "最新财务报告日期", "scode"),
    "notice_basic": ("/info/p_info3015", "公告基本信息", "scode"),
    "notice_category": ("/info/p_info3005", "公告分类信息", ""),
    "industry_income": ("/ods/p_ods3302", "公司主要行业收入数据", "scode"),
}

_TOKEN_CACHE = {"token": None, "ts": 0, "ok": None}
_STATUS_CACHE = {"ts": 0, "available": None, "note": ""}


def _read_token():
    """读取 access_token：环境变量 → Streamlit Secrets → 已设置值。"""
    tok = os.environ.get("CNINFO_ACCESS_TOKEN") or ""
    if tok:
        return tok.strip()
    try:
        import streamlit as st
        if "CNINFO_ACCESS_TOKEN" in st.secrets:
            return str(st.secrets["CNINFO_ACCESS_TOKEN"]).strip()
    except Exception:
        pass
    return (_TOKEN_CACHE.get("token") or "").strip()


def set_token(token):
    """手动设置 access_token（也写入环境变量供本次进程使用）。"""
    _TOKEN_CACHE["token"] = (token or "").strip()
    _TOKEN_CACHE["ts"] = time.time()
    _TOKEN_CACHE["ok"] = None
    if token:
        os.environ["CNINFO_ACCESS_TOKEN"] = token.strip()


def has_token():
    return bool(_read_token())


def available(force=False):
    """
    检测巨潮 API 是否可用（有 token + 网络可达）。
    返回 (bool, note)。结果缓存 10 分钟。
    """
    if not force and _STATUS_CACHE["available"] is not None and time.time() - _STATUS_CACHE["ts"] < 600:
        return _STATUS_CACHE["available"], _STATUS_CACHE["note"]
    tok = _read_token()
    if not tok:
        _STATUS_CACHE.update({"ts": time.time(), "available": False,
                              "note": "未配置 CNINFO_ACCESS_TOKEN（可在 Streamlit Secrets 或环境变量配置后启用巨潮官方数据优先）"})
        return False, _STATUS_CACHE["note"]
    try:
        r = requests.get(f"{BASE}/stock/p_stock2399",
                         params={"access_token": tok, "scode": "600519"},
                         headers={**UA, "Accept-EncKey": token_hint(tok)},
                         timeout=15)
        ok = r.status_code == 200 and "records" in r.text
        note = ("巨潮官方 API 可用" if ok
                else f"巨潮 API 返回 {r.status_code}：{r.text[:80]}")
    except Exception as e:
        ok, note = False, f"巨潮 API 不可达：{type(e).__name__}"
    _STATUS_CACHE.update({"ts": time.time(), "available": ok, "note": note})
    return ok, note


def token_hint(tok):
    """Accept-EncKey 头（官方要求；部分接口可不传）。"""
    try:
        import hashlib
        return hashlib.md5(str(tok).encode()).hexdigest()
    except Exception:
        return ""


def call(endpoint_key, params=None, timeout=20):
    """
    调用巨潮接口。成功返回 list[dict]（records）；失败/无 token 返回 None。
    调用结果不抛异常，便于上层降级。
    """
    if endpoint_key not in ENDPOINTS:
        print(f"[cninfo] 未知接口: {endpoint_key}")
        return None
    tok = _read_token()
    if not tok:
        return None
    path, name, _ = ENDPOINTS[endpoint_key]
    p = {"access_token": tok}
    if params:
        p.update(params)
    try:
        r = requests.get(BASE + path, params=p,
                         headers={**UA, "Accept-EncKey": token_hint(tok)},
                         timeout=timeout)
        if r.status_code != 200:
            print(f"[cninfo] {name} HTTP {r.status_code}")
            return None
        data = r.json()
        recs = data.get("records") or data.get("data") or []
        if isinstance(recs, dict):
            recs = recs.get("records") or []
        return recs if isinstance(recs, list) else None
    except Exception as e:
        print(f"[cninfo] {name} 调用失败: {type(e).__name__}: {str(e)[:100]}")
        return None


# ---------------------------------------------------------------- 业务封装
def fetch_financial_statements(company_code):
    """
    获取三大报表（资产负债表 + 利润表）。返回 dict 或 None。
    """
    result = {"balance": None, "income": None, "source": "巨潮官方API(p_stock2300/2301)"}
    b = call("balance_sheet", {"scode": str(company_code)})
    i = call("income_statement", {"scode": str(company_code)})
    if b:
        result["balance"] = b[-1] if isinstance(b, list) else b
    if i:
        result["income"] = i[-1] if isinstance(i, list) else i
    return result if (result["balance"] or result["income"]) else None


def fetch_performance_express(company_code):
    """业绩快报（营收/净利润/同比）。"""
    recs = call("performance_express", {"scode": str(company_code)})
    return (recs[-1] if recs else None)


def fetch_notices(company_code, limit=20):
    """公告基本信息列表。"""
    recs = call("notice_basic", {"scode": str(company_code)})
    if not recs:
        return []
    return recs[:limit]


def fetch_latest_report_date(company_code):
    recs = call("latest_report_date", {"scode": str(company_code)})
    return (recs[0] if recs else None)


def status_markdown():
    """供页面展示的巨潮 API 状态说明。"""
    ok, note = available()
    if ok:
        return f"✅ 巨潮官方 API 已启用（数据优先取自巨潮）：{note}"
    return f"ℹ️ 巨潮官方 API 未启用：{note}。当前使用东方财富/akshare 等公开数据源，功能不受影响。"


if __name__ == "__main__":
    print("token 已配置:", has_token())
    ok, note = available()
    print("available:", ok, "|", note)
    print(status_markdown())
    for k, v in ENDPOINTS.items():
        print(f"  {k:20s} {v[0]:28s} {v[1]}")
