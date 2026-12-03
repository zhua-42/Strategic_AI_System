# -*- coding: utf-8 -*-
"""
轻量检索模块（BM25 + 关键词混合）
=================================
替代 sentence-transformers + chromadb 的语义检索，**零第三方依赖、内存占用极低**
（仅存放文档块文本，不加载向量模型），专为 Streamlit Community 1GB 内存限制优化。

能力：
  - 自动索引 knowledge/ 下的 .md/.txt/.pdf（PDF 只取前 N 页，控制内存）
  - BM25 打分 + 关键词加权（中文按 2-gram 切分，无需分词库）
  - 返回带来源文件名的片段，便于证据链引用

对外接口：
    build_index(force=False)     构建/复用索引（进程级缓存）
    search(query, top_k=3)       检索，返回 [{"text","source","score"}]
    search_text(query, top_k=3)  联接到一段可直接注入 prompt 的文本
    index_stats()                索引统计
"""
import os
import re
import math
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
KNOWLEDGE_DIR = os.path.join(BASE_DIR, "knowledge")

# 索引配置（内存优化：限制单文件页数/字符数）
MAX_PDF_PAGES = 25
MAX_FILE_CHARS = 120000
CHUNK_MIN_LEN = 20

# 进程级索引缓存
_INDEX = {"docs": [], "df": {}, "built": False, "ts": 0, "files": 0, "sources": []}
_INDEX_TTL = 3600  # 1 小时重建一次（knowledge 目录可能有新上传）


def _tokenize(text):
    """
    中文/英文混合切分（无需分词库）：
    - 中文按 1-gram + 2-gram 切分（兼顾召回与精度）
    - 英文/数字按词切分
    """
    if not text:
        return []
    s = str(text)
    tokens = []
    # 英文词与数字
    for w in re.findall(r"[A-Za-z][A-Za-z0-9_\-]{1,}", s):
        tokens.append(w.lower())
    # 中文片段 -> 1gram + 2gram
    for seg in re.findall(r"[\u4e00-\u9fa5]+", s):
        if len(seg) <= 2:
            tokens.append(seg)
        else:
            for i in range(len(seg) - 1):
                tokens.append(seg[i:i + 2])
            # 少量 1-gram（仅保留高频实词位置信息）
            if len(seg) <= 6:
                tokens.extend(list(seg))
    return tokens


def _read_pdf_text(path, max_pages=MAX_PDF_PAGES):
    """读取 PDF 文本（限制页数，控制内存）。"""
    try:
        import pdfplumber
        parts = []
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages[:max_pages]:
                t = page.extract_text() or ""
                if t:
                    parts.append(t)
        return "\n".join(parts)
    except Exception as e:
        print(f"[retriever] PDF 读取失败 {os.path.basename(path)}: {e}")
        return ""


def _iter_files():
    """遍历 knowledge 目录下的可检索文件。"""
    if not os.path.isdir(KNOWLEDGE_DIR):
        return
    for root, dirs, files in os.walk(KNOWLEDGE_DIR):
        for fn in files:
            if fn.endswith((".md", ".txt", ".pdf")):
                yield os.path.join(root, fn), fn


def _chunk_text(text, source):
    """切块：按段落/句号切分，控制单块长度。"""
    chunks = []
    text = (text or "")[:MAX_FILE_CHARS]
    # 先按空行/换行分，再按句号细分
    for block in re.split(r"\n{2,}|\r\n{2,}", text):
        block = block.strip()
        if not block:
            continue
        if len(block) <= 400:
            if len(block) >= CHUNK_MIN_LEN:
                chunks.append({"text": block, "source": source})
            continue
        # 长块按句号切分
        buf = ""
        for sent in re.split(r"(?<=[。！？；])", block):
            if not sent.strip():
                continue
            if len(buf) + len(sent) > 400 and len(buf) >= CHUNK_MIN_LEN:
                chunks.append({"text": buf.strip(), "source": source})
                buf = sent.strip()
            else:
                buf += sent
        if len(buf.strip()) >= CHUNK_MIN_LEN:
            chunks.append({"text": buf.strip(), "source": source})
    return chunks


def build_index(force=False):
    """
    构建 BM25 索引（进程级缓存，1 小时自动刷新）。
    内存占用：仅存文档块文本 + 词频表，通常 < 20MB。
    """
    now = time.time()
    if (not force and _INDEX["built"]
            and now - _INDEX["ts"] < _INDEX_TTL):
        return _INDEX

    docs, sources = [], []
    df = {}
    n_files = 0
    for path, fn in _iter_files():
        text = ""
        try:
            if fn.lower().endswith(".pdf"):
                text = _read_pdf_text(path)
            else:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    text = f.read(MAX_FILE_CHARS)
        except Exception as e:
            print(f"[retriever] 读取失败 {fn}: {e}")
            continue
        if not text or len(text.strip()) < CHUNK_MIN_LEN:
            continue
        n_files += 1
        for ch in _chunk_text(text, fn):
            toks = _tokenize(ch["text"])
            if not toks:
                continue
            tf = {}
            for t in toks:
                tf[t] = tf.get(t, 0) + 1
            ch["tf"] = tf
            ch["len"] = len(toks)
            docs.append(ch)
            sources.append(fn)
            for t in tf:
                df[t] = df.get(t, 0) + 1

    _INDEX.update({"docs": docs, "df": df, "built": True, "ts": now,
                   "files": n_files, "sources": sorted(set(sources))})
    print(f"[retriever] BM25 索引构建完成：{n_files} 个文件 / {len(docs)} 个文本块")
    return _INDEX


def search(query, top_k=3):
    """
    BM25 检索。返回 [{"text","source","score"}]，按相关度降序。
    """
    idx = build_index()
    docs = idx["docs"]
    if not docs:
        return []
    q_toks = _tokenize(query)
    if not q_toks:
        return []
    # 去重并保留顺序
    seen = set()
    q_uniq = []
    for t in q_toks:
        if t not in seen:
            seen.add(t)
            q_uniq.append(t)

    N = len(docs)
    avg_len = sum(d["len"] for d in docs) / max(N, 1)
    k1, b = 1.5, 0.75
    scored = []
    for d in docs:
        score = 0.0
        for term in q_uniq:
            tf = d["tf"].get(term, 0)
            if tf <= 0:
                continue
            dfi = idx["df"].get(term, 0)
            if dfi <= 0:
                continue
            idf = math.log(1 + (N - dfi + 0.5) / (dfi + 0.5))
            denom = tf + k1 * (1 - b + b * d["len"] / max(avg_len, 1e-6))
            score += idf * (tf * (k1 + 1)) / max(denom, 1e-6)
        if score > 0:
            scored.append({"text": d["text"], "source": d["source"],
                           "score": round(score, 3)})
    scored.sort(key=lambda x: -x["score"])
    return scored[:top_k]


def search_text(query, top_k=3, max_chars=3000):
    """检索并格式化为可注入 prompt 的文本（带来源标注）。"""
    hits = search(query, top_k=top_k)
    if not hits:
        return "本地知识库暂无直接关联的底稿或法规数据。"
    parts = []
    for h in hits:
        parts.append(f"📖 [知识库来源: {h['source']} | 相关度 {h['score']}] {h['text']}")
    return "\n".join(parts)[:max_chars]


def index_stats():
    idx = build_index()
    return {"files": idx["files"], "chunks": len(idx["docs"]),
            "sources": idx["sources"], "built": idx["built"]}


if __name__ == "__main__":
    print("索引统计:", index_stats())
    for q in ["新能源汽车 政策支持", "DCF 估值 假设", "财务报表 毛利率"]:
        print(f"\n=== 查询: {q} ===")
        for h in search(q, top_k=2):
            print(f"  [{h['score']}] {h['source']}: {h['text'][:70]}...")
