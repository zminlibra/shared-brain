# -*- coding: utf-8 -*-
"""共享大脑·历史归档层
把 2026-12-06 之前的散文历史（交接文档、个人画像）切块入 archives 表，
补上事件日志只覆盖近期这个盲区。只读派生数据：不往 events 写、不参与编译水位。

简历：
- 每块 ≤350 字正文 + 节标题前缀（bge-small-zh 输入上限 512 token，中文约 400 字）
- 独立 archives 表，不污染 events 的事实流与 stats
- 按文件内容哈希增量重建：源文件没变就跳过
"""
import hashlib
import io
import os
import re

from . import config as _cfg

ARCHIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS archives (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  section TEXT NOT NULL DEFAULT '',
  seq INTEGER NOT NULL DEFAULT 0,
  chunk TEXT NOT NULL,
  body TEXT NOT NULL,
  ts_hint TEXT NOT NULL DEFAULT '',
  vec BLOB,
  content_hash TEXT NOT NULL,
  built_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_arch_hash ON archives(content_hash);
CREATE INDEX IF NOT EXISTS idx_arch_src ON archives(source);
CREATE VIRTUAL TABLE IF NOT EXISTS archives_fts USING fts5(
  chunk, content='archives', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS archives_ai AFTER INSERT ON archives BEGIN
  INSERT INTO archives_fts(rowid, chunk) VALUES (new.id, new.chunk);
END;
CREATE TRIGGER IF NOT EXISTS archives_ad AFTER DELETE ON archives BEGIN
  INSERT INTO archives_fts(archives_fts, rowid, chunk) VALUES('delete', old.id, old.chunk);
END;
"""

# 归档源：默认是 examples/demo_corpus 里的虚构语料，用 SB_ARCHIVE_SOURCES 换成自己的
SOURCES = _cfg.archive_sources()

MAX_BODY = 350      # 正文上限，给节标题前缀留余量
DATE_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")

# ---------- 脱敏（归档层隐私边界；维护者 2026-12-08 定口径） ----------
# 口径：只掩凭据与身份证；联系方式（手机/邮箱/固话）故意不掩——它们是工作联络信息，
# 掩掉会让“搜投稿邮箱”这类查询失效。完整理由见 docs/protocol.md §5。
# 2026-12-08 把规则从“掩联系方式”改为“只掩凭据 + 身份证”：
#   - 手机/固话/邮箱：**不再屏蔽**。它们是工作联络信息，掩掉反而降低检索可用性（搜“投稿邮箱”拿不到东西）。
#   - 身份证：继续屏（不是工作必需信息，盗用风险实存）；若不需可再调。
#   - 凭据：新增，这才是真该掩的——API key、GitHub 令牌、AWS 密钥、私钥块、显式 password=xxx。
#   - 不掩银行卡、不掩长 hash：与样本号/经费号/commit hash 分不开，误伤代价高。
IDCARD_RE = re.compile(
    r"(?<!\d)\d{6}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)")

SCRUB_RULES = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]{0,4000}?-----END [A-Z ]*PRIVATE KEY-----"),
     "[私钥已屏蔽]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"), "[API密钥已屏蔽]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
     "[GitHub令牌已屏蔽]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[AWS访问密钥已屏蔽]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"), "[Slack令牌已屏蔽]"),
    (re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token|secret[_-]?key|password|passwd)\s*[:=]\s*[\"']?[A-Za-z0-9_\-\.]{12,}"),
     "[凭据已屏蔽]"),
    (IDCARD_RE, "[身份证号已屏蔽]"),
]


def scrub(text):
    """把凭据类内容与身份证换成占位符。幂等：已屏蔽的占位符不再匹配。
    手机/邮箱/固话**故意不掩**（维护者 2026-12-08 定，见 docs/protocol.md §5）。"""
    if not text:
        return text
    for pat, rep in SCRUB_RULES:
        text = pat.sub(rep, text)
    return text


def find_private(text):
    """返回命中的受保护类型列表（给体检用，不改文本）。"""
    hits = []
    if not text:
        return hits
    for pat, rep in SCRUB_RULES:
        if pat.search(text):
            hits.append(rep.strip("[]").replace("已屏蔽", ""))
    return hits


def _init(conn):
    conn.executescript(ARCHIVE_SCHEMA)


def _norm(text):
    """块去空白，用于哈希。"""
    return re.sub(r"\s+", " ", text or "").strip()


def _hash(text):
    return hashlib.sha1(_norm(text).encode("utf-8")).hexdigest()


def split_sections(text, label):
    """按二级标题切节，节内按段落贪心切到 ≤MAX_BODY 字。返回 [(section, seq, body, ts_hint)]。"""
    out = []
    parts = re.split(r"^## ", text, flags=re.M)
    for part in parts[1:]:
        lines = part.split("\n")
        title = lines[0].strip()
        body_text = "\n".join(lines[1:])
        # 从标题里扒日期当 ts_hint
        m = DATE_RE.search(title)
        ts_hint = m.group(1) if m else ""
        # 段落切：空行分段，再按长度贪心合并
        paras = [re.sub(r"\s+", " ", p).strip()
                 for p in re.split(r"\n\s*\n", body_text) if p.strip()]
        buf, seq = "", 0
        for p in paras:
            if len(buf) + len(p) + 1 <= MAX_BODY:
                buf = (buf + " " + p).strip() if buf else p
            else:
                if buf:
                    seq += 1
                    out.append((title, seq, buf, ts_hint))
                # 单段本身超长：按句号硬切
                while len(p) > MAX_BODY:
                    cut = p.rfind("。", 0, MAX_BODY)
                    cut = cut + 1 if cut > MAX_BODY // 2 else MAX_BODY
                    seq += 1
                    out.append((title, seq, p[:cut], ts_hint))
                    p = p[cut:].strip()
                buf = p
        if buf:
            seq += 1
            out.append((title, seq, buf, ts_hint))
    return out


def split_entries(text, label):
    """画像文件：## 分类 + 每行一条 [日期] - "内容"。返回 [(section, seq, body, ts_hint)]。"""
    out = []
    cur_section = ""
    seq = 0
    for line in text.split("\n"):
        if line.startswith("## "):
            cur_section = line[3:].strip()
            seq = 0
            continue
        s = line.strip()
        if not s or s.startswith("#") or s.startswith(">"):
            continue
        m = DATE_RE.search(s)
        ts_hint = m.group(1) if m else ""
        seq += 1
        body = s if len(s) <= MAX_BODY else s[:MAX_BODY]
        out.append((cur_section, seq, body, ts_hint))
    return out


def _prefix(label, section):
    return "【%s §%s】" % (label, section) if section else "【%s】" % label


def build(files=None, force=False, verbose=True):
    """把源文件切块入 archives。

    两层增量：
      1. 文件层：源文件内容哈希没变就整份跳过（force 可强制复查）
      2. 块层（2026-12-08 新增）：比对 content_hash，只嵌入新增块、删除消失块。
         原来是把 source 整表 DELETE 再重灌 682 块全算嵌入，编译一次要一两分钟；
         现在通常十几块，几秒钟。

    注意：hash 基于脱敏后的 chunk，所以脱敏规则一改，旧块 hash 全变，等价于全量重建，
    这是故意的——规则变了旧块就不再可信。
    """
    from . import store as brain_db
    files = files or SOURCES
    conn = brain_db.connect()
    _init(conn)
    # meta 表可能还不存在（新库 init_db 后直接 rebuild 会在这里挂）
    conn.executescript(brain_db.META_SCHEMA)
    report = []
    for spec in files:
        path = spec["file"]
        label = spec["label"]
        if not os.path.exists(path):
            report.append({"source": label, "status": "缺失", "file": path})
            continue
        raw = io.open(path, encoding="utf-8").read()
        fhash = hashlib.sha1(raw.encode("utf-8")).hexdigest()
        prev = conn.execute("SELECT v FROM meta WHERE k=?",
                            ("archive_hash:" + label,)).fetchone()
        if prev and prev[0] == fhash and not force:
            n = conn.execute("SELECT COUNT(*) FROM archives WHERE source=?",
                             (label,)).fetchone()[0]
            report.append({"source": label, "status": "未变，跳过", "chunks": n})
            continue

        splitter = split_entries if spec.get("kind") == "entries" else split_sections
        items = splitter(raw, label)
        if verbose:
            print("  切块：%s → %d 块" % (label, len(items)))

        rows = []
        for section, seq, body, ts_hint in items:
            # 入库前脱敏（第一道）；哈希用脱敏后的 chunk，保证重复构建幂等
            body = scrub(body)
            chunk = _prefix(label, section) + body
            rows.append((label, section, seq, chunk, body, ts_hint, _hash(chunk)))

        # 块层增量：已有 hash → id
        existing = {r[0]: r[1] for r in conn.execute(
            "SELECT content_hash, id FROM archives WHERE source=?", (label,)).fetchall()}
        new_hashes = {r[6] for r in rows}
        to_insert = [r for r in rows if r[6] not in existing]
        to_delete = [aid for h, aid in existing.items() if h not in new_hashes]

        if to_delete:
            conn.executemany("DELETE FROM archives WHERE id=?", [(i,) for i in to_delete])
        if to_insert:
            vecs = brain_db.embed_docs([r[3] for r in to_insert])
            for r, v in zip(to_insert, vecs):
                conn.execute(
                    "INSERT OR IGNORE INTO archives(source,section,seq,chunk,body,ts_hint,vec,content_hash) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (r[0], r[1], r[2], r[3], r[4], r[5],
                     brain_db._vec_blob(v), r[6]))
        conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                     ("archive_hash:" + label, fhash))
        conn.commit()
        n = conn.execute("SELECT COUNT(*) FROM archives WHERE source=?", (label,)).fetchone()[0]
        report.append({"source": label,
                       "status": "首次" if not existing else "增量",
                       "chunks": n, "added": len(to_insert), "removed": len(to_delete)})
        if verbose:
            print("  %s：%s，共 %d 块（+%d / -%d）"
                  % (label, report[-1]["status"], n, len(to_insert), len(to_delete)))
    conn.close()
    return report


def search(query, k=5):
    """归档检索：关键词 + 向量 RRF。返回 [{..., origin:'archive'}]。"""
    import numpy as np
    from . import store as brain_db
    conn = brain_db.connect()
    _init(conn)
    total = conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0]
    if total == 0:
        conn.close()
        return []

    # 关键词路
    kw_ids = set()
    q = query.strip().replace('"', "")
    if q:
        for tok in brain_db._tokenize(q)[:12]:
            tt = tok.replace('"', "")
            if len(tt) >= 3:
                try:
                    rows = conn.execute(
                        "SELECT rowid FROM archives_fts WHERE archives_fts MATCH ? LIMIT 50",
                        ('"%s"' % tt,)).fetchall()
                    kw_ids.update(r[0] for r in rows)
                except Exception:
                    pass
            else:
                like = "%" + tt + "%"
                rows = conn.execute(
                    "SELECT id FROM archives WHERE body LIKE ? LIMIT 50", (like,)).fetchall()
                kw_ids.update(r[0] for r in rows)

    # 向量路
    rows = conn.execute("SELECT id, vec FROM archives WHERE vec IS NOT NULL").fetchall()
    vec_cos = {}
    if rows:
        ids = [r[0] for r in rows]
        mat = np.vstack([np.frombuffer(r[1], dtype="float32") for r in rows])
        qv = np.asarray(brain_db.embed_query(query), dtype="float32")
        sims = mat @ qv
        order = np.argsort(-sims)[:50]
        for i in order:
            vec_cos[ids[i]] = float(sims[i])

    merged = brain_db._rrf_merge([list(kw_ids), sorted(vec_cos, key=lambda i: -vec_cos[i])])
    out = []
    for aid, score in merged:
        r = conn.execute("SELECT * FROM archives WHERE id=?", (aid,)).fetchone()
        if r is None:
            continue
        out.append({
            "id": r["id"], "origin": "archive", "source": r["source"],
            "section": r["section"], "ts_hint": r["ts_hint"],
            # 第二道兜底：即使库里还是未重建的旧块，返回前也把凭据与身份证掩掉（联系方式故意不掩）
            "body": scrub(r["body"]), "score": round(score, 5),
            "cos": round(vec_cos.get(aid, 0.0), 4),
            "matched_by": ("关键词+向量" if aid in kw_ids and aid in vec_cos
                           else "关键词" if aid in kw_ids else "向量"),
        })
        if len(out) >= k:
            break
    conn.close()
    return out


def stats(conn=None):
    from . import store as brain_db
    own = conn is None
    if own:
        conn = brain_db.connect()
        _init(conn)
    out = {"chunks": conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0]}
    out["by_source"] = dict(conn.execute(
        "SELECT source, COUNT(*) FROM archives GROUP BY source").fetchall())
    if own:
        conn.close()
    return out