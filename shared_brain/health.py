# -*- coding: utf-8 -*-
"""共享大脑·日常体检
只做确定性检查，不调用模型、不写事件、不改数据。全绿输出一行 OK。
用法：python -X utf8 -m shared_brain.health [--quiet]
退出码：0 全部正常 / 1 有异常
报告：数据目录（SB_DATA_DIR，默认 ./data）下 health_report.md（每次覆盖），
历史留最近 30 条摘要于同目录 health_history.jsonl。
"""
import hashlib
import io
import json
import os
import sys
from datetime import datetime, timedelta

from . import config as _cfg

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# 报告写到数据目录，不污染代码树
REPORT_MD = os.path.join(_cfg.DATA_DIR, "health_report.md")
HISTORY_JSONL = os.path.join(_cfg.DATA_DIR, "health_history.jsonl")

sys.path.insert(0, BASE_DIR)
from . import store as brain_db  # noqa: E402

QUIET = "--quiet" in sys.argv


def check():
    """返回 (problems, warnings, info)。problems 非空即异常。"""
    problems, warnings, info = [], [], {}
    today = datetime.now().strftime("%Y-%m-%d")

    # 全新数据目录里还没有表：先建库（幂等），否则下面第一条 SELECT 就报 no such table
    brain_db.init_db()

    # ---- 1. JSONL 与 DB 条数一致性 ----
    jsonl_rows, bad_lines = [], []
    if os.path.exists(brain_db.JSONL_PATH):
        with io.open(brain_db.JSONL_PATH, encoding="utf-8") as f:
            for lineno, raw in enumerate(f, 1):
                s = raw.strip()
                if not s or s.startswith("#"):
                    continue
                try:
                    ev = json.loads(s)
                except Exception as e:
                    bad_lines.append((lineno, str(e)[:60]))
                    continue
                if not isinstance(ev, dict):
                    bad_lines.append((lineno, "不是 JSON 对象"))
                    continue
                jsonl_rows.append(ev)
    conn = brain_db.connect()
    db_total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    info["jsonl_lines"] = len(jsonl_rows)
    info["db_total"] = db_total
    if bad_lines:
        problems.append("JSONL 有 %d 行非法 JSON（行号：%s）——需隔离到 .quarantine"
                        % (len(bad_lines), ", ".join(str(b[0]) for b in bad_lines[:10])))
    if len(jsonl_rows) != db_total:
        # 逐条比对，找出差在哪
        db_keys = {r[0] for r in conn.execute("SELECT dup_key FROM events").fetchall()}
        missing_in_db = [ev for ev in jsonl_rows if brain_db.dup_key_of(ev) not in db_keys]
        if missing_in_db:
            problems.append("JSONL 有 %d 条未入库（如「%s」，可调 sync_jsonl）"
                            % (len(missing_in_db), missing_in_db[0].get("topic", "?")))
        else:
            warnings.append("JSONL(%d) 与 DB(%d) 条数不一致，但无未入库行——可能有事件只进了库"
                            % (len(jsonl_rows), db_total))

    # ---- 2. author / type 越界 ----
    bad_author = conn.execute(
        "SELECT id, author FROM events WHERE author NOT IN (%s)"
        % ",".join("?" * len(brain_db.AUTHORS)), tuple(brain_db.AUTHORS)).fetchall()
    if bad_author:
        problems.append("author 越界：%s" % ", ".join("id%s=%s" % (r[0], r[1]) for r in bad_author[:8]))
    bad_type = conn.execute(
        "SELECT id, type FROM events WHERE type NOT IN (%s)"
        % ",".join("?" * len(brain_db.TYPES)), tuple(brain_db.TYPES)).fetchall()
    if bad_type:
        problems.append("type 越界：%s" % ", ".join("id%s=%s" % (r[0], r[1]) for r in bad_type[:8]))
    # 监督者事件：允许存在，只出 info，不进参与方统计（方案 A）
    sup_n = conn.execute(
        "SELECT COUNT(*) FROM events WHERE author IN (%s)"
        % ",".join("?" * len(brain_db.SUPERVISOR)), tuple(brain_db.SUPERVISOR)).fetchone()[0]
    info["supervisor_events"] = sup_n

    # ---- 2b. source 越界 ----
    # 写入侧已拦，历史行只追加不能改，所以报 warning 不报 problem，否则永久红灯。
    bad_src = conn.execute(
        "SELECT id, source FROM events WHERE source IS NULL OR source NOT IN (%s)"
        % ",".join("?" * len(brain_db.SOURCE_ENUM)), tuple(brain_db.SOURCE_ENUM)).fetchall()
    info["bad_source_rows"] = len(bad_src)
    if bad_src:
        warnings.append("source 越界/为空 %d 条（历史行不改，按 AI归纳 看待即可）：%s"
                        % (len(bad_src), ", ".join("id%s=%r" % (r[0], r[1]) for r in bad_src[:8])))

    # ---- 3. 必填字段空值/非字符串（历史遗留）----
    empties = conn.execute(
        "SELECT id, author FROM events WHERE content IS NULL OR trim(content)='' "
        "OR topic IS NULL OR trim(topic)=''").fetchall()
    if empties:
        problems.append("必填空值 %d 条：%s"
                        % (len(empties), ", ".join("id%s(%s)" % (r[0], r[1]) for r in empties[:8])))

    # ---- 4. 编译增量 ----
    st = brain_db.stats()
    info["pending_since_compile"] = st["pending_since_compile"]
    if st["pending_since_compile"] >= 20:
        problems.append("未编译事件已达 %d 条（阈值 20），该编译交接文档了"
                        % st["pending_since_compile"])
    elif st["pending_since_compile"] >= 15:
        warnings.append("未编译事件 %d 条，逼近 20 阈值" % st["pending_since_compile"])

    # ---- 5. 向量覆盖率 ----
    novec = conn.execute("SELECT id, author FROM events WHERE vec IS NULL").fetchall()
    info["with_vector"] = st["with_vector"]
    # 无向量降为 warning：嵌入不可用时写入照常入库是设计意图，
    # 不能把“降级成功”报成异常；但检索语义路会漏，必须能看到并可补。
    if novec:
        warnings.append("无向量 %d 条：%s（检索语义路会漏；嵌入恢复后补向量）"
                        % (len(novec), ", ".join("id%s(%s)" % (r[0], r[1]) for r in novec[:8])))

    # ---- 6. 时间戳异常（未来日期 / harness 日期）----
    future = conn.execute("SELECT id, ts FROM events WHERE ts > ?", (today,)).fetchall()
    if future:
        problems.append("ts 是未来日期：%s" % ", ".join("id%s=%s" % (r[0], r[1]) for r in future[:8]))
    bad_ts = conn.execute(
        "SELECT id, ts FROM events WHERE ts NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'"
    ).fetchall()
    if bad_ts:
        problems.append("ts 格式异常：%s" % ", ".join("id%s=%s" % (r[0], r[1]) for r in bad_ts[:8]))

    # ---- 7. 换行符混用 ----
    if os.path.exists(brain_db.JSONL_PATH):
        raw = io.open(brain_db.JSONL_PATH, "rb").read()
        crlf = raw.count(b"\r\n")
        if crlf:
            problems.append("JSONL 有 %d 行是 CRLF（应为 LF），读取方 json.loads 会报 Extra data" % crlf)

    # ---- 8. 重复 dup_key ----
    dup = conn.execute(
        "SELECT dup_key, COUNT(*) c FROM events GROUP BY dup_key HAVING c>1").fetchall()
    if dup:
        problems.append("重复 dup_key %d 组" % len(dup))

    # ---- 附：内容长度越界（历史遗留）----
    too_long = conn.execute("SELECT id, author, length(content) L FROM events WHERE length(content)>800").fetchall()
    if too_long:
        warnings.append("content 超 800 字硬上限 %d 条：%s"
                        % (len(too_long), ", ".join("id%s(%s字)" % (r[0], r[2]) for r in too_long[:5])))

    conn.close()

    # ---- 9. 历史归档层 ----
    try:
        from . import archive as archive_db
        arch_conn = brain_db.connect()
        archive_db._init(arch_conn)
        n_arch = arch_conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0]
        arch_conn.close()
        info["archive_chunks"] = n_arch
        # 事件流隐私扫（原来只扫归档，事件流无兜底）
        # 注意：外层 conn 已在前面的检查里关闭，这里必须另开连接
        priv_ev = []
        econn = brain_db.connect()
        for r in econn.execute("SELECT id, author, topic, content FROM events").fetchall():
            if archive_db.find_private((r["topic"] or "") + " " + (r["content"] or "")):
                priv_ev.append((r[0], r[1]))
        econn.close()
        info["event_private_rows"] = len(priv_ev)
        if priv_ev:
            warnings.append("事件流命中隐私 %d 条（只追加不改，新写入请避开）：%s"
                            % (len(priv_ev), ", ".join("id%s(%s)" % (i, a) for i, a in priv_ev[:8])))
        # 归档隐私：存量块里命中凭据/身份证即告警（口径见 docs/protocol.md §5）
        if n_arch:
            aconn = brain_db.connect()
            priv = []
            for r in aconn.execute("SELECT id, source, body FROM archives").fetchall():
                hits = archive_db.find_private(r["body"])
                if hits:
                    priv.append((r["id"], r["source"], hits[0]))
            aconn.close()
            info["archive_private_blocks"] = len(priv)
            if priv:
                problems.append(
                    "归档块命中隐私 %d 块（如 id%s/%s %s）——调 rebuild_archive(force=True) 脱敏重建"
                    % (len(priv), priv[0][0], priv[0][1], priv[0][2]))
        if n_arch == 0:
            problems.append("历史归档为空（archives 表 0 块）——12-06 前的交接文档/画像检索不到")
        else:
            # 源文件变了但没重建
            for spec in archive_db.SOURCES:
                if not os.path.exists(spec["file"]):
                    warnings.append("归档源缺失：%s" % spec["file"])
                    continue
                raw_src = io.open(spec["file"], encoding="utf-8").read()
                cur_hash = hashlib.sha1(raw_src.encode("utf-8")).hexdigest()
                aconn = brain_db.connect()
                row = aconn.execute("SELECT v FROM meta WHERE k=?",
                                    ("archive_hash:" + spec["label"],)).fetchone()
                aconn.close()
                if not row or row[0] != cur_hash:
                    warnings.append("归档源《%s》已变更，需调 rebuild_archive 重建" % spec["label"])
    except Exception as e:
        problems.append("历史归档层检查失败：%s" % str(e)[:100])

    return problems, warnings, info


def render(problems, warnings, info):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = ["# 共享大脑体检报告", "",
             "检查时间：%s" % now,
             "结论：**%s**" % ("全部正常" if not problems else "发现 %d 项异常" % len(problems)), ""]
    if problems:
        lines.append("## 异常（需处理）")
        lines += ["%d. %s" % (i, p) for i, p in enumerate(problems, 1)]
        lines.append("")
    if warnings:
        lines.append("## 提醒（不阻塞）")
        lines += ["- %s" % w for w in warnings]
        lines.append("")
    lines.append("## 指标")
    lines.append("| 项 | 值 |")
    lines.append("|---|---|")
    for k, v in info.items():
        lines.append("| %s | %s |" % (k, v))
    lines.append("")
    lines.append("*由 brain_health.py 生成；只做确定性检查，不调用模型、不写事件。*")
    return "\n".join(lines)


def main():
    problems, warnings, info = check()
    md = render(problems, warnings, info)
    os.makedirs(_cfg.DATA_DIR, exist_ok=True)
    io.open(REPORT_MD, "w", encoding="utf-8", newline="\n").write(md)

    rec = {"at": datetime.now().strftime("%Y-%m-%d %H:%M"),
           "ok": not problems, "problems": len(problems),
           "warnings": len(warnings), "detail": problems[:5]}
    with io.open(HISTORY_JSONL, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    if problems:
        print("体检异常 %d 项：" % len(problems))
        for p in problems:
            print("  - " + p)
        if warnings:
            print("另有提醒 %d 项，详见 %s" % (len(warnings), REPORT_MD))
        return 1
    if not QUIET:
        print("OK  共 %d 条事件，未编译 %d 条，向量覆盖 %d 条"
              % (info["db_total"], info["pending_since_compile"], info["with_vector"]))
        if warnings:
            print("提醒 %d 项（不阻塞），详见 %s" % (len(warnings), REPORT_MD))
    return 0


if __name__ == "__main__":
    sys.exit(main())