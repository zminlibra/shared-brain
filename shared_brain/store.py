# -*- coding: utf-8 -*-
"""共享大脑记忆服务·存储层
SQLite(FTS5 trigram 关键词) + bge-small-zh-v1.5 向量(余弦) + JSONL 双写镜像。
append-only 纪律：本模块只 INSERT，不提供 UPDATE/DELETE。
"""
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import threading
from datetime import date, datetime

from . import config as _cfg

# 三个路径保持模块级变量：评测脚本与测试要用 monkeypatch 换到临时库
DB_PATH = _cfg.DB_PATH
JSONL_PATH = _cfg.JSONL_PATH

# 参与方与监督者的名字来自配置（SB_PARTICIPANTS / SB_SUPERVISOR）。
# 刻意把两者拆开：监督者可以写，但不占参与方名额、不计入参与者统计。
PARTICIPANTS = set(_cfg.PARTICIPANTS)
SUPERVISOR = set(_cfg.SUPERVISOR)
AUTHORS = PARTICIPANTS | SUPERVISOR
# source 必填口径：原话照录 / AI 归纳。缺省或空串按 AI归纳 入库（兼容老写入方），
# 显式写了别的值一律拒（此前任意字符串都能进库）。
SOURCE_ENUM = {"原话", "AI归纳"}
TYPES = {"decision", "milestone", "pitfall", "correction", "todo", "deliverable", "protocol", "baseline"}
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

BGE_QUERY_INSTRUCTION = _cfg.QUERY_INSTRUCTION
BGE_LOCAL_PATH = _cfg.LOCAL_MODEL_DIR
BGE_MODEL = _cfg.EMBED_MODEL

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  author TEXT NOT NULL,
  type TEXT NOT NULL,
  topic TEXT NOT NULL,
  content TEXT NOT NULL,
  source TEXT,
  ref TEXT,
  vec BLOB,
  dup_key TEXT,
  from_jsonl INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_dup ON events(dup_key);
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
  topic, content, content='events', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS events_adi AFTER INSERT ON events BEGIN
  INSERT INTO events_fts(rowid, topic, content) VALUES (new.id, new.topic, new.content);
END;
"""

_jsonl_lock = threading.Lock()
_model = None
_model_lock = threading.Lock()


# ---------- 嵌入模型（懒加载，CPU，全离线） ----------

def get_model():
    global _model
    if _model is None:
        with _model_lock:
            if _model is None:
                src = BGE_LOCAL_PATH if BGE_LOCAL_PATH and os.path.isdir(BGE_LOCAL_PATH) else BGE_MODEL
                if BGE_LOCAL_PATH and os.path.isdir(BGE_LOCAL_PATH):
                    # 给了本地目录就完全离线，不碰网络
                    os.environ.setdefault("HF_HUB_OFFLINE", "1")
                    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
                from sentence_transformers import SentenceTransformer
                try:
                    _model = SentenceTransformer(src, device="cpu")
                except Exception as e:
                    raise RuntimeError(
                        "嵌入模型加载失败：%s\n"
                        "模型来源：%s\n"
                        "任选一种解决：\n"
                        "  1) 网络受限时用镜像：export HF_ENDPOINT=https://hf-mirror.com\n"
                        "  2) 用本地已下载的模型：export SB_EMBED_DIR=/path/to/bge-small-zh-v1.5\n"
                        "  3) 先手动下载：huggingface-cli download %s"
                        % (e, src, BGE_MODEL)) from e
    return _model


def embed_docs(texts):
    return get_model().encode(texts, normalize_embeddings=True, batch_size=16)


def embed_query(text):
    return get_model().encode([BGE_QUERY_INSTRUCTION + text], normalize_embeddings=True)[0]


# ---------- 数据库 ----------

def connect():
    # 数据目录可能还不存在（全新 clone 的默认 ./data）：sqlite3 不会自动建目录，
    # 少了这一行，server 与 health 会在启动时直接抛 "unable to open database file"。
    _db_dir = os.path.dirname(os.path.abspath(DB_PATH))
    if _db_dir:
        os.makedirs(_db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = connect()
    conn.executescript(SCHEMA)
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    conn.close()
    if n == 0:
        return ingest_jsonl()  # 首次启动：把现有 JSONL 全部灌入
    return {"inserted": 0, "skipped": 0, "rejected": 0, "invalid": 0, "errors": 0}


def dup_key_of(ev):
    raw = "|".join(str(ev.get(k, "")) for k in ("ts", "author", "type", "topic", "content"))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _vec_blob(vec):
    import numpy as np
    return np.asarray(vec, dtype="float32").tobytes()


def validate_event(ev):
    """只校验不写库。返回 (ok, msg, warnings)。
    抽出来是为了让 ingest_jsonl 在花掉一次嵌入计算之前先滤掉坏行
    （坏行不该浪费一次嵌入计算）。"""
    warnings = []
    if not isinstance(ev, dict):
        return False, "事件必须是 JSON 对象，收到 %s" % type(ev).__name__, []
    # 先验类型再验非空（null/数字/数组不能进 len()）
    for field in ("ts", "author", "type", "topic", "content"):
        val = ev.get(field)
        if not isinstance(val, str):
            return False, ("必填字段 %s 必须是字符串，收到 %s（%r）。"
                           % (field, type(val).__name__, val)), []
        if not val.strip():
            return False, ("必填字段 %s 为空。ts/author/type/topic/content 五个字段都不允许空值或纯空白。"
                           % field), []
    for field, allowed in (("author", AUTHORS), ("type", TYPES)):
        if ev.get(field) not in allowed:
            hint = ""
            if field == "author":
                v = str(ev.get("author", "")).strip().lower().replace(" ", "")
                # 提示写入方用允许值，不要用近似写法
                hint = "。author 是身份主键，请用允许值之一，不要用近似写法。"
            return False, "非法 %s: %r（允许: %s）%s" % (
                field, ev.get(field), "/".join(sorted(allowed)), hint), []
    if not TS_RE.match(str(ev.get("ts", ""))):
        return False, "ts 必须是 YYYY-MM-DD 日期: %r" % ev.get("ts"), []
    # source：键不存在或空白→按 AI归纳 入库（兼容老写入方）；显式传 null→拒（与 content 口径一致）；
    # 显式写了别的值→拒。null 曾被跳过检查直接入库，已修正。
    if "source" in ev:
        src = ev.get("source")
        if src is None:
            return False, ("source 不能为 null。要么不传这个键（按 AI归纳 入库），"
                           "要么传 原话 / AI归纳。"), []
        if not isinstance(src, str):
            return False, "source 必须是字符串，收到 %s（%r）" % (type(src).__name__, src), []
        if src.strip() and src not in SOURCE_ENUM:
            return False, ("非法 source: %r（允许: 原话/AI归纳）。用户的决定、红线、偏好能照录就照录标原话，"
                           "转述的一律标 AI归纳。" % src), []
    topic_len = len(ev.get("topic", ""))
    content_len = len(ev.get("content", ""))
    if topic_len > 40:
        return False, "topic %d 字，超硬上限 40 字（协议建议 ≤20）" % topic_len, []
    if content_len > 800:
        return False, "content %d 字，超硬上限 800 字（协议建议 ≤300）" % content_len, []
    # warnings 给可操作的具体数字，不只说"超了"
    # 建议值 300（2026-12-08 上修，原 200）：实测多条超 200，多为技术细节密集的 bug 复现与更正，
    # 200 字装不下导致长期告警麻木。硬上限 800 不变。
    if topic_len > 20:
        warnings.append("topic %d 字，超建议值 20 字（硬上限 40，已写入）。建议压缩到 20 字内。" % topic_len)
    if content_len > 300:
        warnings.append("content %d 字，超建议值 300 字（硬上限 800，已写入）。建议拆成多条。" % content_len)
    return True, "ok", warnings


def insert_event(conn, ev, vec=None, from_jsonl=0, mirror_jsonl=False):
    """校验并插入一条事件。返回 (ok, id_or_error, warnings)。

    vec 可为 None（嵌入模型不可用、或调用方主动只写关键词路）：此时 vec 列写 NULL，
    事件照常入库。理由：本函数原先 vec is None 直接拒写，
    而 log_event 嵌入失败时正是传 None，于是嵌入模型一挂整个写入就断，
    与协议 §六「写入路径永不被检索层阻塞」相反。缺向量是检索能力问题，不是数据错误。"""
    ok, msg, warnings = validate_event(ev)
    if not ok:
        return False, msg, []
    # 归一化就地落到同一个 dict 再镜像：否则会出 DB='AI归纳'、JSONL='' 的两库不一致
    # （实测复现过 DB 与 JSONL 两库不一致）。复制一份，不改调用方对象。
    ev = dict(ev)
    ev["source"] = (ev.get("source") or "AI归纳")
    if vec is None:
        warnings.append("本条未带向量（vec=NULL）：关键词路可检索，语义路会漏。"
                        "嵌入恢复后需补向量（体检会把它列为警告）。")

    dk = dup_key_of(ev)
    try:
        cur = conn.execute(
            "INSERT INTO events(ts,author,type,topic,content,source,ref,vec,dup_key,from_jsonl) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (ev["ts"], ev["author"], ev["type"], ev["topic"], ev["content"],
             ev.get("source") or "AI归纳", ev.get("ref", ""), _vec_blob(vec) if vec is not None else None,
             dk, from_jsonl))
        conn.commit()
    except sqlite3.IntegrityError:
        return True, "duplicate", warnings  # 幂等：重复事件不报错
    new_id = cur.lastrowid
    if mirror_jsonl:
        append_jsonl(ev)
    return True, new_id, warnings


def append_jsonl(ev):
    """把事件镜像追加到 JSONL（审计层）。只追加，不改删。"""
    line = json.dumps({k: ev.get(k, "") for k in
                       ("ts", "author", "type", "topic", "content", "source", "ref")},
                      ensure_ascii=False)
    with _jsonl_lock:
        _jl_dir = os.path.dirname(os.path.abspath(JSONL_PATH))
        if _jl_dir:
            os.makedirs(_jl_dir, exist_ok=True)
        # newline='\n' 必须显式指定：文本模式在 Windows 下会把 \n 改写成 CRLF，
        # 导致日志行尾混用、读取方 json.loads 报 Extra data
        with io.open(JSONL_PATH, "a", encoding="utf-8", newline="\n") as f:
            f.write(line + "\n")


def ingest_jsonl():
    """扫描 JSONL，把尚未入库的合法事件灌入 SQLite。容错：非法行跳过并计数。
    计数语义分开：inserted=新入库 / skipped=已存在 /
    rejected=校验拒收 / invalid=JSON 坏了。任何单行异常都不能中断整轮。"""
    conn = connect()
    inserted = skipped = rejected = invalid = errors = 0
    if not os.path.exists(JSONL_PATH):
        conn.close()
        return {"inserted": 0, "skipped": 0, "rejected": 0, "invalid": 0, "errors": 0}
    with io.open(JSONL_PATH, encoding="utf-8") as f:
        for lineno, raw in enumerate(f, 1):
            raw = raw.strip()
            if not raw or raw.startswith("#"):
                continue
            try:
                ev = json.loads(raw)
            except Exception:
                invalid += 1
                continue
            if not isinstance(ev, dict):
                invalid += 1
                continue
            try:
                dk = dup_key_of(ev)
                exists = conn.execute("SELECT 1 FROM events WHERE dup_key=?", (dk,)).fetchone()
                if exists:
                    skipped += 1
                    continue
                topic = ev.get("topic") if isinstance(ev.get("topic"), str) else ""
                content = ev.get("content") if isinstance(ev.get("content"), str) else ""
                # 先校验再嵌入：坏行不该花掉一次嵌入计算
                ok_v, _msg_v, _w = validate_event(ev)
                if not ok_v:
                    rejected += 1
                    continue
                vec = embed_docs([ev["topic"] + " " + ev["content"]])[0]
                ok, res, _ = insert_event(conn, ev, vec=vec, from_jsonl=1)
            except Exception as e:
                # 单行异常不能拖垮整轮，但也绝不能和“校验拒收”共用一个计数器：
                # 嵌入模型不可用会让每一行都走到这里，对外表现为“全部被拒”，
                # 用户看到的数字是对的、原因是错的（公开后第一次陌生环境验证就这么踩的）。
                errors += 1
                if errors <= 3:
                    print("[ingest] 第 %d 行处理异常：%s: %s"
                          % (lineno, type(e).__name__, e), file=sys.stderr)
                continue
            if not ok:
                rejected += 1
            elif res == "duplicate":
                skipped += 1
            else:
                inserted += 1
    conn.close()
    return {"inserted": inserted, "skipped": skipped, "rejected": rejected,
            "invalid": invalid, "errors": errors}


# ---------- 检索 ----------

def _tokenize(query):
    """切词：空白/标点分段 + jieba（可用时）。"""
    parts = [t for t in re.split(r"[\s，。？！、；：·「」『』“”‘’（）《》]+", query.strip()) if t]
    tokens = []
    for p in parts:
        if len(p) >= 3:
            tokens.append(p)
        elif len(p) == 2:
            tokens.append(p)
        else:
            tokens.append(p)
    try:
        import jieba
        extra = [t for t in jieba.lcut(query) if len(t) >= 2]
        tokens.extend(extra)
    except Exception:
        pass
    seen, out = set(), []
    for t in tokens:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _keyword_hits(conn, query, limit=50):
    """关键词路。返回 (ranked_ids, specific_ids)。

    2026-12-09 两处重构：

    1) **泛词降权**。此前任何切词命中都算数，一个泛词可能命中几十条事件、
       把候选池淹没；而真正有信息量的实词命中数极少，反而得不到体现。
       现在整句命中 +10、实词命中 +3、泛词命中 +0.5，按累计分排序。

    2) **返回有序列表**。原实现 `list(ids)[:limit*2]` 的顺序取决于 set 哈希，
       而下游 `_rrf_merge` 把列表下标当 rank 用——等于给关键词路随机排序，
       同一查询在不同进程里可能得到不同结果。现在按 (得分降序, id 升序) 输出。

    specific_ids 只含"由实词命中"的文档，供上层判断这算不算强证据。
    """
    q = query.strip().replace('"', "")
    if not q:
        return [], set()

    score = {}
    specific = set()

    def _bump(rows, w, is_specific):
        for r in rows:
            eid = r[0]
            score[eid] = score.get(eid, 0.0) + w
            if is_specific:
                specific.add(eid)

    # 整句短语命中优先：用户原话自带上下文，天然具体
    if len(q) >= 3:
        rows = conn.execute(
            "SELECT rowid FROM events_fts WHERE events_fts MATCH ? LIMIT ?",
            ('"%s"' % q, limit)).fetchall()
        _bump(rows, 10.0, True)

    for t in _tokenize(q)[:12]:
        tt = t.replace('"', "")
        generic = (tt in GENERIC_TOKENS) or len(tt) < 2
        w = 0.5 if generic else 3.0
        if len(tt) >= 3:
            rows = conn.execute(
                "SELECT rowid FROM events_fts WHERE events_fts MATCH ? LIMIT ?",
                ('"%s"' % tt, limit)).fetchall()
        else:
            like = "%" + tt + "%"
            rows = conn.execute(
                "SELECT id FROM events WHERE topic LIKE ? OR content LIKE ? LIMIT ?",
                (like, like, limit)).fetchall()
        _bump(rows, w, not generic)

    ranked = sorted(score.items(), key=lambda kv: (-kv[1], kv[0]))
    return [eid for eid, _ in ranked][: limit * 2], specific


def _keyword_ids(conn, query, limit=50):
    """兼容旧签名：只要有序 id 列表。"""
    return _keyword_hits(conn, query, limit)[0]


def _vector_sims(conn):
    """一次取出全库向量矩阵，返回 (ids, mat)。矩阵化比逐条 frombuffer 快一个量级。"""
    import numpy as np
    rows = conn.execute("SELECT id, vec FROM events WHERE vec IS NOT NULL").fetchall()
    if not rows:
        return [], None
    ids = [r["id"] for r in rows]
    mat = np.vstack([np.frombuffer(r["vec"], dtype="float32") for r in rows])
    return ids, mat


def _vector_scored(conn, query, limit=None):
    """返回 [(id, cos)]，按余弦降序。cos 是真实语义相似度（可与跨查询比较）。

    2026-12-09：limit 默认由 50 改为 None（全库）。
    原默认 50 会把排名 50 之后的事件整个踢出向量候选池，它只能靠关键词单边进 RRF，
    被"关键词+向量"双边命中的事件碾压，最终连 k 名都挤不进。
    实测某次语义匹配很弱、但字面命中唯一的查询：目标事件 cos 排在第 100 名开外，
    原实现直接让它落榜。当前规模全算一遍只是一次矩阵乘，成本可忽略；上万条再引入 ANN。
    """
    import numpy as np
    ids, mat = _vector_sims(conn)
    if mat is None:
        return []
    qv = np.asarray(embed_query(query), dtype="float32")
    sims = mat @ qv
    order = np.argsort(-sims)
    if limit:
        order = order[:limit]
    return [(ids[i], float(sims[i])) for i in order]


def _vector_ids(conn, query, limit=None):
    return [i for i, _ in _vector_scored(conn, query, limit)]


def _rrf_merge(lists, weights=None):
    """Reciprocal Rank Fusion。lists: 若干有序 id 列表。"""
    weights = weights or [1.0] * len(lists)
    scores = {}
    for lst, w in zip(lists, weights):
        for rank, eid in enumerate(lst, 1):
            scores[eid] = scores.get(eid, 0.0) + w / (60.0 + rank)
    return sorted(scores.items(), key=lambda kv: -kv[1])


def make_snippet(text, query, width=120):
    """截取以命中词为中心的窗口，避免整条 content 涌进上下文。"""
    text = (text or "").strip()
    if len(text) <= width:
        return text
    pos = -1
    for tok in _tokenize(query):
        pos = text.find(tok)
        if pos >= 0:
            break
    if pos < 0:
        return text[:width] + "…"
    start = max(0, pos - width // 3)
    end = min(len(text), start + width)
    return ("…" if start > 0 else "") + text[start:end] + ("…" if end < len(text) else "")


def row_to_event(r, query=None, snippet=None):
    ev = {"id": r["id"], "ts": r["ts"], "author": r["author"], "type": r["type"],
          "topic": r["topic"], "content": r["content"], "source": r["source"],
          "ref": r["ref"], "created_at": r["created_at"]}
    if snippet:
        ev["snippet"] = make_snippet(r["content"], query or "", snippet)
        ev["content_len"] = len(r["content"] or "")
        ev.pop("content")  # snippet 模式下不返回全文，省上下文
    return ev


# 余弦相似度门限：bge-small-zh 中文短句实测，相关约 0.55+，勉强相关 0.45~0.55，弱相关 <0.45
COS_STRONG = 0.55
COS_WEAK = 0.45

# 重排候选池上限。与返回条数 k 解耦：否则同一查询换个 k 就换一套排序。
# 当前规模下全取；上万条量级时再按 (cos 下界 / ANN) 收敛。
CANDIDATE_POOL = 200

# 泛词表（2026-12-09）。
# 压测暴露的假阳性源头：一段 8 字的口语查询（不含任何专有名词）里，
# jieba 切出的"工具"在语料中命中 29 条事件，而真正带信息量的实词全库只有 1 条命中。
# 泛词在任何语料里都高频、不携带检索信息，所以：
#   - 不参与"实词命中"计数（不产生 hit 证据）
#   - 只以极低权重留在候选池里（万一整句只由泛词构成，仍要有兜底结果）
# 只收"脱离语境后无区分度"的词；领域实词一律不收。
GENERIC_TOKENS = {
    "那个", "这个", "那些", "这些", "那种", "这种", "什么", "怎么", "为什么",
    "如何", "哪个", "哪些", "多少", "几个",
    "工具", "问题", "事情", "东西", "时候", "情况", "内容", "方法", "方式",
    "功能", "部分", "方面", "地方", "意思", "结果",
    "一下", "一点", "一些", "我们", "你们", "他们", "自己", "大家",
    "可以", "需要", "应该", "进行", "使用", "以及", "但是", "而且", "然后",
    "因为", "所以", "如果", "就是", "还有", "没有", "不是", "已经", "现在",
    "之前", "之后", "以前", "以后", "关于", "对于", "通过", "根据",
}

# 元事件降权（2026-12-09）。
# 现象：写入一条描述检索层修复的事件后，其正文原样复述了触发该修复的用户查询，
# 整句命中把它顶到第 1，原始目标掉到第 2；同类记录累积会持续恶化。
# 这叫自指污染——讨论某事的记录，抢了那件事本身的排序。
# 系数只作用于重排分数，不改 hit 判定（hit 看的是重排前的原始余弦）。
# 实测 0.85 足以翻转一次典型污染，再低会让 protocol 类事件整体退出排序。
PROTOCOL_PENALTY = 0.85


# 疑问句式剥离：提问与语料的语义距离是评测里最大的误差项（正例 max_cos 中位 0.551、
# 负例 0.438，严重重叠）。做法是最小介入——只去疑问词，不动实词，不注入领域词表
# （注词表就会变成把答案喂给系统，评测不再诚实）。
QUESTION_RE = re.compile(
    r"(是什么|是哪些|是哪个|有哪些|有没有|多少|怎么|如何|能不能|可不可以|是否|为什么|哪里|哪个|哪些|什么时候|几[个条块种]|吗|呢|吧)")


def _strip_question_words(q):
    core = QUESTION_RE.sub(" ", q or "")
    core = re.sub(r"\s+", " ", core).strip()
    return core or (q or "")


def _prf_terms(conn, ids, exclude="", limit=8):
    """伪相关反馈：从第一轮命中的文档里抽高频实词，当作查询扩展。
    不靠人工词表，只靠“检索结果自己告诉系统这块语料怎么说话”。"""
    texts = []
    for i in ids:
        r = conn.execute("SELECT topic, content FROM events WHERE id=?", (i,)).fetchone()
        if r:
            texts.append((r["topic"] or "") + " " + (r["content"] or ""))
    if not texts:
        return ""
    counts = {}
    for t in texts:
        for tok in set(_tokenize(t[:800])):
            if len(tok) >= 2 and tok not in exclude:
                counts[tok] = counts.get(tok, 0) + 1
    if not counts:
        return ""
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], -len(kv[0])))[:limit]
    if len(ranked) < 2:
        return ""
    return " ".join(w for w, _ in ranked)


def _vector_scored_prf(conn, query, limit=50, pool=3, alpha=0.6):
    """带伪相关反馈的向量路：原查询向量与“查询+扩展词”向量加权融合后重排。
    矩阵只算一次（融合向量直接乘），多出来的成本只是一次单条嵌入。"""
    import numpy as np
    ids, mat = _vector_sims(conn)
    if mat is None:
        return []
    qv = np.asarray(embed_query(query), dtype="float32")
    sims = mat @ qv
    order = np.argsort(-sims)[:pool]
    terms = _prf_terms(conn, [ids[i] for i in order], exclude=set(_tokenize(query)))
    if not terms:
        return [(ids[i], float(sims[i])) for i in np.argsort(-sims)[:limit]]
    ext = np.asarray(embed_docs([query + " " + terms])[0], dtype="float32")
    fused = alpha * qv + (1.0 - alpha) * ext
    n = float(np.linalg.norm(fused))
    if n > 0:
        fused = fused / n
    sims2 = mat @ fused.astype("float32")
    order2 = np.argsort(-sims2)[:limit]
    return [(ids[i], float(sims2[i])) for i in order2]


def _term_idf(conn, terms):
    """给查询词算库内 IDF。df 用子串计数，与关键词路 LIKE 口径一致。

    2026-12-09 新增。动机：语料里一个泛词可能命中几十条，而一个关键实词只命中 1 条，
    但重排里的 cover 把两者等权计算，等于让噪声词和强证据同票。
    IDF 是"这个词在这套语料里有多能区分"的直接度量，不需要外部语料。
    """
    import math
    N = (conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] or 1)
    out = {}
    for t in terms:
        like = "%" + t + "%"
        df = conn.execute(
            "SELECT COUNT(*) FROM events WHERE content LIKE ? OR topic LIKE ?",
            (like, like)).fetchone()[0]
        # df=0：库里没有任何文档含这个词，它不可能成为证据。
        # 返回 0 而不是高 idf，否则它会以"最稀有词"的身份独占分母权重（谁都得 0 分）。
        out[t] = math.log((N + 1.0) / (df + 0.5)) if df > 0 else 0.0
    return out


def _rerank_heuristic(mq, hits, k, idf=None):
    """不依赖模型的重排：在 RRF 排序上叠加两项廉价信号。

    依据（2026-12-08 评测）：正例 hit@5 90.9% 但 hit@1 只有 50%——候选择够了，瓶颈在排序。
    余弦是主信号；词覆盖用于纠正“语义漂移但字面不相关”；主题词命中给更高权重，
    因为 topic 是人工提炼的短标题，命中它比命中正文长句里的词更难、也更有信息量。

    2026-12-09：cover / in_topic 由“词数占比”改为 **IDF 加权占比**。
    词数口径下，一个只被泛词命中的文档与命中关键实词的文档等权。
    改成 IDF 加权后，实测某次口语查询里目标事件的覆盖从 0.25 抬到 0.75，
    只命中泛词的噪声事件从 0.25 降到 0.15。
    同时 cos 权重由 0.55 降到 0.50——模糊查询下余弦全挤在 0.40~0.45，不应压过字面强证据。
    df=0 的词不进分母：它不可能成为证据，留着只会稀释全部候选。

    另：整句本身不算“词”，只用于 FTS 短语匹配。否则一旦库里有事件原样复述了这句查询，
    分母就永久变大，所有只命中实词的文档 cover 全被腰斩。
    """
    _mq = (mq or "").strip()
    q_terms = [t for t in _tokenize(mq) if len(t) >= 2 and t != _mq]
    if not q_terms:
        return hits[:k]

    weights = {}
    if idf:
        for t in q_terms:
            w = idf.get(t, 0.0)
            # 泛词不进分母：它们在任何候选里都可能出现，计入权重总额只会稀释真正的证据
            if w > 0 and t not in GENERIC_TOKENS:
                weights[t] = w
    total = sum(weights.values())
    # 权重与开关联动：用 IDF 时把 cover 抬到 0.35（语义余弦在模糊查询下区分度差）；
    # 不用 IDF 时严格保持 2026-12-08 的原始权重，等价于关闭本次重排改动。
    w_cos, w_cover = (0.50, 0.35) if total > 0 else (0.55, 0.30)

    for h in hits:
        topic = h.get("topic") or ""
        text = topic + " " + (h.get("content") or h.get("_full") or "")
        if total > 0:
            cover = sum(w for t, w in weights.items() if t in text) / total
            in_topic = sum(w for t, w in weights.items() if t in topic) / total
        else:
            # 无 IDF 可用时退回朴素的词数覆盖
            cover = sum(1 for t in q_terms if t in text) / len(q_terms)
            in_topic = sum(1 for t in q_terms if t in topic) / len(q_terms)
        h["_rank"] = w_cos * h.get("cos", 0.0) + w_cover * cover + 0.15 * in_topic
        # 元事件降权：protocol 类记录常在正文里复述查询原句，靠字面重合抢排位
        if h.get("type") == "protocol":
            h["_rank"] *= PROTOCOL_PENALTY
    ranked = sorted(hits, key=lambda h: -h["_rank"])
    for h in ranked:
        h.pop("_rank", None)
    return ranked[:k]


def search(query, k=8, author=None, etype=None, since=None, snippet=None,
           cos_threshold=COS_STRONG, use_prf=False, use_rerank=True,
           use_idf=None):
    """混合检索。返回 dict：hits / max_score / max_cos / hit / coverage / note。

    use_prf：伪相关反馈，**默认关**。2026-12-08 实测：正例零提升、负例拒答从 83.3% 降到 50%，
             它把查询向量往语料方向拉，无关查询也被拉得像相关，反而抬高误报。参数保留供日后重测。
    use_rerank：启发式重排（不依赖模型），默认开。
    use_idf：重排时是否用 IDF 加权覆盖度。None 表示跟随配置（config.USE_IDF，默认关）。
             关闭时退回"命中词数占比"——在查询词大量不在语料里的场景更稳，原因见 config.py。
    """
    if use_idf is None:
        use_idf = _cfg.USE_IDF
    conn = connect()
    core_q = _strip_question_words(query)
    # 关键词路保留有序列表：set 会把顺序丢掉，而 RRF 正是按顺序打分的
    kw_list, kw_spec = _keyword_hits(conn, core_q)
    kw_ids = set(kw_list)
    vec_pairs = (_vector_scored_prf(conn, query, 50) if use_prf
                 else _vector_scored(conn, query))
    vec_cos = dict(vec_pairs)
    vec_ids = [i for i, _ in vec_pairs]
    merged = _rrf_merge([kw_list, vec_ids], [1.0, 1.0])

    results = []
    for eid, score in merged:
        r = conn.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
        if r is None:
            continue
        if author and r["author"] != author:
            continue
        if etype and r["type"] != etype:
            continue
        if since and r["ts"] < since:
            continue
        ev = row_to_event(r, query=query, snippet=snippet)
        if snippet:
            # snippet 模式在 row_to_event 里把 content 弹掉了，但重排还要全文：
            # 暂存一份，返回前统一剥掉，避免 snippet 模式下排序退化成只看 topic
            ev["_full"] = r["content"]
        ev["score"] = round(score, 5)
        ev["cos"] = round(vec_cos.get(eid, 0.0), 4)
        ev["matched_by"] = ("关键词+向量" if eid in kw_ids and eid in vec_cos
                            else "关键词" if eid in kw_ids else "向量")
        results.append(ev)
        # 候选池不按 k*3 截断：k 小的时候目标事件会在重排前就被切掉，
        # 同一个查询换个 k 就换一套排序，这不该发生。当前规模全取，重排成本可忽略。
        if len(results) >= CANDIDATE_POOL:
            break

    # IDF 要在关连接前算（重排发生在 close 之后）；use_idf 关时不计算，重排走朴素覆盖
    idf_map = (_term_idf(conn, [t for t in _tokenize(core_q) if len(t) >= 2])
               if use_idf else None)
    conn.close()

    # hit 判定用重排前的原始余弦：重排是把候选提上来，不该反过来改变“这题算不算有命中”
    raw_max_cos = round(max((e["cos"] for e in results), default=0.0), 4)
    if use_rerank and results:
        results = _rerank_heuristic(core_q, results, k, idf_map)
    else:
        results = results[:k]

    max_score = round(results[0]["score"], 5) if results else 0.0
    max_cos = raw_max_cos
    # 命中判定（2026-12-09 再收紧）：关键词证据必须来自**实词**。
    # 原条件只看 matched_by 含"关键词"，而"关键词"可能只来自泛词——
    # 一个泛词命中几十条事件、余弦又恰在 0.45 上沿，两个弱信号相乘就凑出了 hit=True。
    # 现在要求 e["id"] 在 kw_spec 里（只由实词命中的文档），泛词不再能独立支撑命中声明。
    kw_strong = any(e["id"] in kw_spec and e.get("cos", 0.0) >= COS_WEAK
                    for e in results)
    hit = bool(results) and (max_cos >= cos_threshold or kw_strong)
    if not results:
        note = "库内无任何候选。注意：检索层只覆盖事件日志区间，查不到不等于不存在。"
    elif not hit:
        note = ("无强相关命中，以下为弱相关兜底（最高余弦 %.2f < 门限 %.2f，无关键词命中）。"
                "score 是 RRF 相对分，仅用于同一次查询内排序，不可跨查询比较、不可当置信度。"
                % (max_cos, cos_threshold))
    else:
        note = "score 为 RRF 相对分，仅限同一次查询内排序。"
    for e in results:
        e.pop("_full", None)
    return {"hits": results, "max_score": max_score, "max_cos": max_cos,
            "hit": hit, "note": note,
            "coverage": coverage()}


def coverage():
    """检索层覆盖区间。新接入方必须先看这个，避免把检索结果当事实全集。"""
    conn = connect()
    row = conn.execute("SELECT MIN(ts), MAX(ts), COUNT(*) FROM events").fetchone()
    # baseline 事件用的是 2026-08-14 的日期（分界标记），不算真实覆盖起点
    first_real = conn.execute(
        "SELECT MIN(ts) FROM events WHERE type<>'baseline'").fetchone()[0]
    conn.close()
    start = first_real or row[0]
    return {"earliest_ts": start, "latest_ts": row[1], "total": row[2],
            "note": "仅覆盖事件日志建立后的区间（真实事件从 %s 起；更早历史只在交接文档与画像文件里）。"
                    "检索查不到 ≠ 不存在。" % start}


def recent(limit=10, author=None, since=None):
    conn = connect()
    sql, args = "SELECT * FROM events", []
    conds = []
    if author:
        conds.append("author=?")
        args.append(author)
    if since:
        conds.append("ts>=?")
        args.append(since)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return [row_to_event(r) for r in rows]


# ---------- 编译元数据（librarian 用） ----------

META_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


def get_meta(key, default=None):
    conn = connect()
    conn.executescript(META_SCHEMA)
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    conn.close()
    return row[0] if row else default


def set_meta(key, value):
    conn = connect()
    conn.executescript(META_SCHEMA)
    conn.execute("INSERT INTO meta(k,v) VALUES(?,?) "
                 "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, str(value)))
    conn.commit()
    conn.close()


def mark_compiled(note="", to_id=None):
    """librarian 编译交接文档后调一次，记下编译到的最大事件 id 与日期。
    to_id 不传则取当前 MAX(id)；补登历史水位时传具体值。"""
    conn = connect()
    conn.executescript(META_SCHEMA)
    row = conn.execute("SELECT MAX(id) FROM events").fetchone()
    target = int(to_id) if to_id else (row[0] or 0)
    set_meta("last_compiled_event_id", target)
    set_meta("last_compiled_at", datetime.now().strftime("%Y-%m-%d %H:%M"))
    if note:
        set_meta("last_compiled_note", note)
    conn.close()
    return {"last_compiled_event_id": target,
            "last_compiled_at": get_meta("last_compiled_at")}


def stats():
    conn = connect()
    conn.executescript(META_SCHEMA)
    out = {}
    out["total"] = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    out["by_type"] = dict(conn.execute("SELECT type, COUNT(*) FROM events GROUP BY type").fetchall())
    by_author = dict(conn.execute("SELECT author, COUNT(*) FROM events GROUP BY author").fetchall())
    out["by_author"] = by_author
    # 参与方与监督者分开：监督意见保留、可检索，但不进参与方统计、不作为权威记录
    # （方案 A）。by_author 仍给全量，不破已有读取方。
    out["supervisor"] = {a: n for a, n in by_author.items() if a in SUPERVISOR}
    out["participants_total"] = sum(n for a, n in by_author.items() if a in PARTICIPANTS)
    out["with_vector"] = conn.execute("SELECT COUNT(*) FROM events WHERE vec IS NOT NULL").fetchone()[0]
    out["without_vector"] = out["total"] - out["with_vector"]
    out["latest_ts"] = conn.execute("SELECT MAX(ts) FROM events").fetchone()[0]
    # 编译增量：编译触发条件是「未编译事件 ≥ 20 条」
    meta = dict(conn.execute("SELECT k,v FROM meta").fetchall())
    last_id = int(meta.get("last_compiled_event_id", 0) or 0)
    out["last_compiled_event_id"] = last_id
    out["last_compiled_at"] = meta.get("last_compiled_at")
    out["pending_since_compile"] = conn.execute(
        "SELECT COUNT(*) FROM events WHERE id>?", (last_id,)).fetchone()[0]
    out["compile_trigger"] = ("未达 20 条，无需编译" if out["pending_since_compile"] < 20
                               else "已达 20 条阈值，建议编译")
    # coverage 口径与 coverage()/search_events 保持一致：起点排除 baseline 分界事件，
    # 否则 stats 报 2026-08-14、search_events 报 2026-09-01，同名不同义
    # baseline 日期另场给 earliest_any_ts。
    first_real = conn.execute(
        "SELECT MIN(ts) FROM events WHERE type<>'baseline'").fetchone()[0]
    out["coverage"] = {"earliest_ts": first_real or conn.execute("SELECT MIN(ts) FROM events").fetchone()[0],
                       "latest_ts": out["latest_ts"],
                       "earliest_any_ts": conn.execute("SELECT MIN(ts) FROM events").fetchone()[0],
                       "note": "earliest_ts 不含 baseline 分界事件，与 search_events 的 coverage 一致。"}
    conn.close()
    return out


def backfill_vectors(verbose=False):
    """给 vec IS NULL 的事件补向量。**全库唯一的 UPDATE 例外，仅改 vec 列**。

    纪律说明：append-only 约束的是事件“事实内容”
    （ts/author/type/topic/content/source/ref），vec 是派生检索索引，与 FTS 索引同级，
    不是事实，所以补向量不破纪律。仍禁止碰其他列，仍不提供通用 UPDATE 入口。
    """
    conn = connect()
    rows = conn.execute("SELECT id, topic, content FROM events WHERE vec IS NULL").fetchall()
    if not rows:
        conn.close()
        return {"backfilled": 0, "remaining": 0}
    vecs = embed_docs([(r["topic"] or "") + " " + (r["content"] or "") for r in rows])
    for r, v in zip(rows, vecs):
        conn.execute("UPDATE events SET vec=? WHERE id=?", (_vec_blob(v), r["id"]))
    conn.commit()
    left = conn.execute("SELECT COUNT(*) FROM events WHERE vec IS NULL").fetchone()[0]
    conn.close()
    if verbose:
        print("backfilled %d, remaining %d" % (len(rows), left))
    return {"backfilled": len(rows), "remaining": left}