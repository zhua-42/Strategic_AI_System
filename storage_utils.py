# -*- coding: utf-8 -*-
"""
存储健康与安全写入（Storage Utilities）
========================================
解决 Streamlit Cloud 等托管环境的存储问题：
1. 文件系统可能是**只读**或**临时**的（重新部署即重置）；
2. 写入失败会直接抛 OSError，中断页面；
3. 多进程/多线程写 SQLite / JSON 可能冲突。

本模块提供：
  - writable(path)            判断目录/文件是否可写（带缓存）
  - safe_write_bytes/text/... 安全写入，失败自动降级到内存（session_state）
  - safe_makedirs()           安全建目录
  - storage_status()          存储健康摘要（供页面展示）
  - mem_get/mem_set           进程级内存兜底存储

原则：**存储不可用时功能降级，绝不抛异常中断主流程**。
"""
import os
import json
import tempfile

# 进程级内存兜底（同一进程内的会话共享；重启即丢失，但保证不崩）
_MEM_STORE = {}

# 可写性探测缓存：{path: bool}
_WRITABLE_CACHE = {}

# 关键可写目录（相对应用根目录）
_APP_ROOT = os.path.dirname(os.path.abspath(__file__))
KEY_DIRS = ["data", "knowledge", "knowledge/learning", "knowledge/gap_uploads",
            "knowledge/financial_report", "vector_db"]


def writable(path=None, force_check=False):
    """
    判断目标目录是否可写。
    path 为 None 时检测应用根目录。结果缓存（进程内），避免反复 IO。
    """
    target = path or _APP_ROOT
    if not force_check and target in _WRITABLE_CACHE:
        return _WRITABLE_CACHE[target]
    ok = False
    try:
        d = target if os.path.isdir(target) else os.path.dirname(target) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".wtest_")
        os.close(fd)
        os.remove(tmp)
        ok = True
    except Exception:
        ok = False
    _WRITABLE_CACHE[target] = ok
    return ok


def safe_makedirs(path):
    """安全建目录：失败返回 False，不抛异常。"""
    try:
        os.makedirs(path, exist_ok=True)
        return True
    except Exception:
        return False


def safe_write_bytes(path, data):
    """
    安全写入二进制文件。
    成功返回 True；失败（只读/无权限/磁盘满）返回 False 并把内容存内存。
    """
    try:
        d = os.path.dirname(path) or "."
        if not safe_makedirs(d):
            raise OSError("目录不可创建")
        with open(path, "wb") as f:
            f.write(data)
        return True
    except Exception as e:
        print(f"[storage] 写入失败（已降级内存）：{path} -> {type(e).__name__}: {e}")
        try:
            _MEM_STORE["file:" + os.path.basename(path)] = data
        except Exception:
            pass
        return False


def safe_write_text(path, text, encoding="utf-8"):
    """安全写入文本文件。"""
    try:
        return safe_write_bytes(path, str(text).encode(encoding))
    except Exception:
        return False


def safe_read_text(path, default="", encoding="utf-8"):
    """安全读取文本：文件不存在或不可读时返回 default（先查内存兜底）。"""
    try:
        if os.path.exists(path):
            with open(path, "r", encoding=encoding) as f:
                return f.read()
    except Exception:
        pass
    key = "file:" + os.path.basename(path)
    if key in _MEM_STORE:
        try:
            return _MEM_STORE[key].decode(encoding)
        except Exception:
            pass
    return default


def safe_write_json(path, obj):
    """安全写 JSON：失败降级内存。"""
    try:
        text = json.dumps(obj, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[storage] JSON 序列化失败: {e}")
        return False
    ok = safe_write_text(path, text)
    if not ok:
        _MEM_STORE["json:" + os.path.basename(path)] = obj
    return ok


def safe_read_json(path, default=None):
    """安全读 JSON：优先文件，其次内存兜底。"""
    default = default if default is not None else {}
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    key = "json:" + os.path.basename(path)
    if key in _MEM_STORE:
        return _MEM_STORE[key]
    # 文本兜底解析
    text = safe_read_text(path, "")
    if text:
        try:
            return json.loads(text)
        except Exception:
            pass
    return default


def mem_set(key, value):
    _MEM_STORE[key] = value


def mem_get(key, default=None):
    return _MEM_STORE.get(key, default)


def storage_status():
    """
    返回存储健康摘要：
    {"root": "...", "writable": bool, "dirs": {path: bool},
     "ephemeral_warning": str, "advice": str}
    """
    root_ok = writable()
    dirs = {}
    for d in KEY_DIRS:
        full = os.path.join(_APP_ROOT, d)
        dirs[d] = writable(full)
    advice = ""
    warn = ""
    if not root_ok:
        warn = "应用目录不可写（可能是只读文件系统）"
        advice = ("已自动降级为「内存存储」模式：收藏/使用统计等在本会话内有效，"
                  "重启后丢失；文件上传的解析结果仍可用于本次研究。"
                  "如需持久化，可改用数据库（Supabase/Neon）或对象存储（S3/R2）。")
    elif not all(dirs.values()):
        bad = [k for k, v in dirs.items() if not v]
        warn = f"部分目录不可写：{', '.join(bad)}"
        advice = "相关功能将降级为内存存储，不影响研究主流程。"
    else:
        warn = ""
        advice = ("文件系统为托管环境的临时存储：重新部署后会重置。"
                  "收藏与统计建议定期导出备份。")
    return {"root": _APP_ROOT, "writable": root_ok, "dirs": dirs,
            "ephemeral_warning": warn, "advice": advice}


def ensure_storage_dirs():
    """启动时预建关键目录（失败静默）。"""
    for d in KEY_DIRS:
        safe_makedirs(os.path.join(_APP_ROOT, d))
