# -*- coding: utf-8 -*-
"""共享大脑·检索层评测

四组基线同台比较，同一批问题、同一套判分：
  1. grep       —— 人工 grep 的做法：对原始 JSONL 行做子串匹配（最朴素基线）
  2. fts        —— 只用 FTS5 关键词路
  3. vec        —— 只用向量语义路
  4. hybrid     —— 现状：关键词 + 向量 RRF 融合，事件流与归档层双路（系统真实行为）

指标：
  hit@1 / hit@5 / MRR  —— 正例题上算
  abstain             —— 负例题上算：正确率 = 结果里没有强相关命中（即系统自己说"没命中"）

判分方式（不看模型输出，只看检索层，避免 LLM 评判的主观性）：
  正例题给 gold：event_ids（事件 id 列表）或 sections（归档节标题关键字列表）。
  命中 = top-k 结果里出现任一 gold event id，或任一归档 section 包含任一 gold 关键字。
"""
import io
import json
import os
import re
import shutil
import sys
import time
import argparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from shared_brain import store as brain_db      # noqa: E402
from shared_brain import archive as archive_db  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
EVALSET = os.environ.get("SB_EVALSET") or os.path.join(HERE, "evalset_demo.jsonl")
REPORT = os.path.join(HERE, "eval_report.md")


# ---------------- 四组检索器 ----------------

def retrieve_grep(query, k=5):
    """最朴素：在库里按子串找。取前 k 条命中。"""
    hits = []
    if not os.path.exists(brain_db.JSONL_PATH):
        return {"events": [], "archives": []}
    # 用整句和它的长词分别试，模拟人 grep 时挑关键词
    toks = [query] + [t for t in re.split(r"[\s，。？；：、]+", query) if len(t) >= 3][:4]
    conn = brain_db.connect()
    seen = set()
    for tok in toks:
        rows = conn.execute(
            "SELECT id FROM events WHERE content LIKE ? OR topic LIKE ? LIMIT ?",
            ("%" + tok + "%", "%" + tok + "%", k * 3)).fetchall()
        for r in rows:
            if r[0] not in seen:
                seen.add(r[0])
                hits.append(r[0])
    conn.close()
    return {"events": hits[:k], "archives": []}


def retrieve_fts(query, k=5):
    conn = brain_db.connect()
    ids = brain_db._keyword_ids(conn, query, limit=k * 4)
    conn.close()
    # _keyword_ids 是集合顺序，按 id 升序截断
    return {"events": sorted(ids)[:k], "archives": []}


def retrieve_vec(query, k=5):
    conn = brain_db.connect()
    pairs = brain_db._vector_scored(conn, query, limit=k)
    conn.close()
    return {"events": [i for i, _ in pairs], "archives": [],
            "cos_list": [c for _, c in pairs]}


def retrieve_hybrid(query, k=5, use_prf=False, use_rerank=True):
    """系统真实行为：事件流混合检索 + 归档层检索。
    两路都返回给用户，所以判分时 rank 取两路中的最优（不假装哪一路优先）。"""
    try:
        pack = brain_db.search(query, k=k, use_prf=use_prf, use_rerank=use_rerank)
        evs = [e["id"] for e in pack["hits"]]
        hit_events = pack["hit"]
    except Exception:
        evs, hit_events = [], False
    arches = []
    arch_hit = False
    try:
        a = archive_db.search(query, k=k)
        arches = a
        strong = [x for x in a if x.get("cos", 0) >= brain_db.COS_STRONG]
        arch_hit = bool(strong)
    except Exception:
        pass
    return {"events": evs, "archives": arches, "hit": hit_events or arch_hit}


def retrieve_hybrid_norerank(query, k=5):
    """对照组：关掉启发式重排，其余完全一样。用来量重排的净收益。"""
    return retrieve_hybrid(query, k=k, use_rerank=False)


# ---------------- 判分 ----------------

def score_one(retriever_out, item, k):
    """返回 (hit_at_k, rank_of_first_gold or None)。
    事件路与归档路各自算 rank，取最优——真实使用时两路同时呈现，
    把事件路强行排在前面会让归档命中被误判为差。"""
    gold_events = set(item.get("gold", {}).get("event_ids") or [])
    gold_sections = item.get("gold", {}).get("sections") or []

    best = None
    for rank, eid in enumerate(retriever_out["events"][:k], 1):
        if eid in gold_events:
            best = rank if best is None else min(best, rank)
            break
    for rank, a in enumerate((retriever_out.get("archives") or [])[:k], 1):
        sec = a.get("section") or ""
        if any(s in sec for s in gold_sections):
            best = rank if best is None else min(best, rank)
            break
    return (best is not None), best


def is_negative(item):
    return item.get("type") == "negative"


def retriever_says_hit(name, out):
    """统一“这一路有没有强命中”的判定，负例才有可比性：
      grep —— 子串命中本身就是强信号，有结果即算
      fts  —— 关键词命中，有结果即算
      vec  —— 向量检索没有天然阈值，用 cos ≥ COS_STRONG
      hybrid —— 用系统自己的 hit 标记（关键词命中或余弦过阈）
    """
    if name == "grep" or name == "fts":
        return bool(out["events"])
    if name == "vec":
        return any(c >= brain_db.COS_STRONG for c in out.get("cos_list") or [])
    return out.get("hit", False)


def load_evalset():
    items = []
    with io.open(EVALSET, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                items.append(json.loads(line))
    return items


def ensure_dataset():
    """自举：数据目录/库/归档任一缺失就现建。

    目的：全新 clone 下来直接 `python evals/run_eval.py` 就能出数据，
    不依赖读者先手动跑过初始化。CI 里也不用多一步。
    """
    from shared_brain import config
    os.makedirs(config.DATA_DIR, exist_ok=True)
    jsonl_dir = os.path.dirname(brain_db.JSONL_PATH)
    if jsonl_dir:
        os.makedirs(jsonl_dir, exist_ok=True)
    if not os.path.exists(brain_db.DB_PATH):
        seed = os.path.join(ROOT, "examples", "seed_events.jsonl")
        if os.path.exists(seed) and not os.path.exists(brain_db.JSONL_PATH):
            shutil.copy(seed, brain_db.JSONL_PATH)
        report = brain_db.init_db()
        if report.get("errors"):
            raise RuntimeError(
                "初始化时有 %d 条事件处理失败，多半是嵌入模型不可用。\n"
                "先解决模型问题再跑评测——否则会得到一份全 0 的指标，比报错更难诊断。\n"
                "见 README 里 networking-restricted 一节。" % report["errors"])
    try:
        if archive_db.stats()["chunks"] == 0:
            archive_db.build(verbose=False)
    except Exception as e:
        print("归档构建跳过：%s" % e)


def main():
    ap = argparse.ArgumentParser(description="检索层评测：四组基线同台比较")
    ap.add_argument("--min-hit5", type=float, default=0.0,
                    help="hit@5 低于此比例则退出码 1（CI 回归门用，例如 0.75）")
    ap.add_argument("--min-abstain", type=float, default=0.0,
                    help="负例正确拒答率低于此比例则退出码 1")
    ap.add_argument("--json", action="store_true", help="额外输出一行 JSON 摘要")
    args = ap.parse_args()

    items = load_evalset()
    ensure_dataset()
    k = 5
    retrievers = [
        ("grep", retrieve_grep),
        ("fts", retrieve_fts),
        ("vec", retrieve_vec),
        ("hybrid-norerank", retrieve_hybrid_norerank),
        ("hybrid", retrieve_hybrid),
    ]
    results = {name: {"h1": 0, "h5": 0, "mrr": 0.0, "neg_ok": 0, "n_pos": 0, "n_neg": 0,
                      "err": 0, "detail": []}
               for name, _ in retrievers}

    t0 = time.time()
    for it in items:
        q = it["q"]
        neg = is_negative(it)
        for name, fn in retrievers:
            # 每个检索器一次 query 取 top-k
            try:
                out = fn(q, k=k)
            except Exception as e:
                out = {"events": [], "archives": [], "error": str(e)}
            r = results[name]
            if out.get("error"):
                r["err"] += 1
            if neg:
                r["n_neg"] += 1
                ok = not retriever_says_hit(name, out)
                r["neg_ok"] += 1 if ok else 0
                r["detail"].append((it["id"], "abstain", ok, None))
            else:
                r["n_pos"] += 1
                hit, rank = score_one(out, it, k)
                if hit:
                    r["h1"] += 1 if rank == 1 else 0
                    r["h5"] += 1
                    r["mrr"] += 1.0 / rank
                r["detail"].append((it["id"], "pos", hit, rank))

    # 汇总
    lines = ["# 共享大脑·检索层评测报告", ""]
    lines.append("生成时间：%s" % time.strftime("%Y-%m-%d %H:%M"))
    lines.append("评测集：`evalset.jsonl`，共 %d 题（正例 %d / 负例 %d），k=%d"
                 % (len(items), results["hybrid"]["n_pos"], results["hybrid"]["n_neg"], k))
    st = brain_db.stats()
    lines.append("库快照：事件 %d 条、归档 %d 块、嵌入 %d/%d"
                 % (st["total"], st.get("archive", {}).get("chunks", 0)
                    if isinstance(st.get("archive"), dict) else 0,
                    st["with_vector"], st["total"]))
    err_total = sum(r["err"] for r in results.values())
    if err_total:
        detail = "、".join("%s %d 次" % (n, results[n]["err"])
                           for n, _ in retrievers if results[n]["err"])
        lines.append("提醒：%d 次检索抛异常，降级为空结果计未命中（静默降级不进命中率）：%s"
                     % (err_total, detail))
        print("提醒：%d 次检索抛异常，降级为空结果计未命中：%s" % (err_total, detail))
    lines.append("")
    lines.append("## 总表")
    lines.append("")
    lines.append("| 检索方式 | hit@1 | hit@5 | MRR | 负例正确拒答 |")
    lines.append("|---|---|---|---|---|")
    for name, _ in retrievers:
        r = results[name]
        n = r["n_pos"] or 1
        m = r["n_neg"] or 1
        lines.append("| %s | %.1f%% (%d/%d) | %.1f%% (%d/%d) | %.3f | %.1f%% (%d/%d) |"
                     % (name,
                        100.0 * r["h1"] / n, r["h1"], r["n_pos"],
                        100.0 * r["h5"] / n, r["h5"], r["n_pos"],
                        r["mrr"] / n,
                        100.0 * r["neg_ok"] / m, r["neg_ok"], r["n_neg"]))
    lines.append("")
    lines.append("## 逐题明细")
    lines.append("")
    for name, _ in retrievers:
        lines.append("### %s" % name)
        lines.append("")
        lines.append("| 题号 | 类型 | 结果 | 命中位次 |")
        lines.append("|---|---|---|---|")
        for qid, kind, ok, rank in results[name]["detail"]:
            lines.append("| %s | %s | %s | %s |"
                         % (qid, kind, "✓" if ok else "✗", rank if rank else "-"))
        lines.append("")

    # 失败的题（hybrid 视角）
    fails = [d for d in results["hybrid"]["detail"] if not d[2]]
    lines.append("## hybrid 未通过的题")
    lines.append("")
    if fails:
        for qid, kind, ok, rank in fails:
            lines.append("- %s（%s）" % (qid, kind))
    else:
        lines.append("- 无")
    lines.append("")

    io.open(REPORT, "w", encoding="utf-8", newline="\n").write("\n".join(lines))

    # 控制台摘要
    print("评测完成，用时 %.1fs，%d 题" % (time.time() - t0, len(items)))
    summary = {}
    for name, _ in retrievers:
        r = results[name]
        n = r["n_pos"] or 1
        m = r["n_neg"] or 1
        h1 = 100.0 * r["h1"] / n
        h5 = 100.0 * r["h5"] / n
        mrr = r["mrr"] / n
        ab = 100.0 * r["neg_ok"] / m
        summary[name] = {"hit@1": round(h1, 1), "hit@5": round(h5, 1),
                         "mrr": round(mrr, 3), "abstain": round(ab, 1)}
        print("  %-7s hit@1 %5.1f%%  hit@5 %5.1f%%  MRR %.3f  负例 %.1f%%"
              % (name, h1, h5, mrr, ab))
    print("报告：%s" % REPORT)

    if args.json:
        print(json.dumps({"n": len(items), "summary": summary}, ensure_ascii=False))

    # 回归门：指标跌了就让 CI 红，而不是等人去翻报告
    hybrid = summary.get("hybrid", {})
    failed = []
    if args.min_hit5 and hybrid.get("hit@5", 0) < args.min_hit5 * 100:
        failed.append("hit@5 %.1f%% < 门槛 %.1f%%" % (hybrid.get("hit@5", 0), args.min_hit5 * 100))
    if args.min_abstain and hybrid.get("abstain", 0) < args.min_abstain * 100:
        failed.append("负例拒答 %.1f%% < 门槛 %.1f%%" % (hybrid.get("abstain", 0), args.min_abstain * 100))
    if failed:
        print("回归门未通过：" + "；".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
