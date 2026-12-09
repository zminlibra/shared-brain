# -*- coding: utf-8 -*-
"""共享大脑记忆服务·MCP stdio 服务器
工具：log_event / search_events / recent_events / stats / sync_jsonl /
      mark_compiled / rebuild_archive / rebuild_vectors（八个）
纪律：只追加不改删；本服务对 SQLite 与 JSONL 均只 INSERT/append。
例外：rebuild_vectors 只改派生索引列 vec，不动事件内容（v1.4 定义，见 brain_db.backfill_vectors）。
"""
import asyncio
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from . import store as brain_db  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402

server = MCPServer("shared_brain")


@server.tool(description="向共享大脑事件日志追加一条事件（decision/milestone/pitfall/correction/todo/deliverable/protocol/baseline）。决策发生当下就调用，不等会话结束。同时写入 SQLite 主库与 JSONL 审计镜像。")
def log_event(ts: str, author: str, type: str, topic: str, content: str,
              source: str = "AI归纳", ref: str = "") -> dict:
    """记录一条事件。ts=YYYY-MM-DD（事件发生日）；
    author：参与方固定值由 SB_PARTICIPANTS 配置（默认 张三/助手A/助手B/助手C），
    监督者由 SB_SUPERVISOR 配置（非参与方，可写但不计入参与方统计、不作为权威记录）；
    写错会被拒，报错信息里会列出当前允许值。
    type 见枚举；topic 建议≤20字（硬上限 40）；content 建议≤300字（硬上限 800）。
    source=原话（用户原话照录）/AI归纳（转述）；ref=出处。"""
    conn = brain_db.connect()
    try:
        ev = {"ts": ts, "author": author, "type": type, "topic": topic,
              "content": content, "source": source, "ref": ref}
        text = topic + " " + content
        try:
            vec = brain_db.embed_docs([text])[0]
        except Exception as e:
            vec = None  # 模型不可用时降级为纯关键词检索，不阻塞写入
            err_note = "向量嵌入失败(%s)，已降级为关键词入库" % e
        else:
            err_note = None
        ok, res, warnings = brain_db.insert_event(conn, ev, vec=vec, from_jsonl=0,
                                                  mirror_jsonl=True)
        if not ok:
            return {"ok": False, "error": res}
        out = {"ok": True, "id": res, "warnings": warnings}
        if err_note:
            out["note"] = err_note
        return out
    finally:
        conn.close()


@server.tool(description="检索共享大脑：同时查事件流（近期事实）与历史归档（12-06 前的交接文档/画像切块），结果分开返回。查共享记忆优先用这个，不要全文通读交接文档。hit=false 只代表本次无强相关命中，不代表库里没这件事。")
def search_events(query: str, k: int = 8, author: str = "", type: str = "",
                  since: str = "", snippet: int = 0,
                  scope: str = "all") -> dict:
    """query=自然语言或关键词；k=每路返回条数；author/type/since 过滤（仅对事件流生效）；
    snippet>0 时只返回命中词附近的片段；scope=all/events/archive 控制查哪层。"""
    from . import archive as archive_db
    sn = snippet if snippet and snippet > 0 else None
    out = {"ok": True}

    events_pack = None
    if scope in ("all", "events"):
        try:
            events_pack = brain_db.search(query, k=max(1, min(k, 50)),
                                          author=author or None, etype=type or None,
                                          since=since or None, snippet=sn)
        except Exception as e:
            conn = brain_db.connect()
            ids = brain_db._keyword_ids(conn, query, limit=k)
            rows = [conn.execute("SELECT * FROM events WHERE id=?", (i,)).fetchone()
                    for i in ids]
            conn.close()
            hits = [brain_db.row_to_event(r, query=query, snippet=sn)
                    for r in rows if r is not None]
            events_pack = {"hits": hits, "hit": bool(hits), "max_score": 0.0,
                           "max_cos": max((h.get("cos", 0) for h in hits), default=0.0),
                           "degraded": str(e)}

    archives = []
    if scope in ("all", "archive"):
        try:
            archives = archive_db.search(query, k=max(1, min(k, 20)))
        except Exception as e:
            out["archive_error"] = str(e)

    # 归档层也要判 hit/weak：
    # 不判的话查一个库里根本没有的东西，也会返回 3 块 cos≈0.32 的弱相关却提示“以 archives 为准”。
    # 兜口条件同事件流（2026-12-08 评测后收紧）：归档块是长文，余弦天然偏高，
    # 再给关键词兜底会把“冻干机保修期”这种无关查询也判成强命中（实测 cos 0.47 靠关键词通关）。
    # 所以归档层只看绝对余弦门槛，不再让关键词单独救场。
    strong_ids = {id(a) for a in archives
                  if a.get("cos", 0.0) >= brain_db.COS_STRONG}
    archives_hit = bool(strong_ids)
    for a in archives:
        if id(a) not in strong_ids:
            a["weak"] = True
    archives_max_cos = max((a.get("cos", 0.0) for a in archives), default=0.0)

    if events_pack is not None:
        # hit=False 时把兜底结果标出来，否则容易把弱相关当答案
        evs = events_pack["hits"]
        if not events_pack["hit"]:
            for e in evs:
                e["weak"] = True
        if events_pack["hit"]:
            note = "score 为 RRF 相对分，仅限同次查询内排序；cos 为真实余弦，可跨查询比较。"
        elif archives_hit:
            note = ("事件流本次无强相关命中，下面 events 均标 weak=true 仅为兜底；"
                    "archives 有强命中，答案以 archives 为准。")
        elif archives:
            note = ("两层都无强相关命中：events 与 archives 均为兜底候选，全部带 weak=true。"
                    "这不代表库里没有，只代表本次查询没接上；换个说法、拆关键词再查，"
                    "或按作者/日期直接看 recent_events。")
        else:
            note = ("两层均无候选。注意覆盖区间（事件流看 coverage，归档看 archives 的 ts_hint），"
                    "查不到不等于不存在。")
        out.update({"count": len(evs),
                    "hit": events_pack["hit"],
                    "events_weak": not events_pack["hit"],
                    "max_score": events_pack.get("max_score", 0.0),
                    "max_cos": events_pack.get("max_cos", 0.0),
                    "note": note,
                    "coverage": brain_db.coverage(),
                    "events": evs})
        if "degraded" in events_pack:
            out["degraded"] = events_pack["degraded"]
    else:
        out["note"] = ("本次只查了归档层。archives 有强命中，答案以 archives 为准。" if archives_hit
                        else "本次只查了归档层，且无强相关命中，返回项均为 weak 兜底。")
    out["archive_count"] = len(archives)
    out["archives_hit"] = archives_hit
    out["archives_weak"] = not archives_hit
    out["archives_max_cos"] = round(archives_max_cos, 4)
    out["archives"] = [{k2: v for k2, v in a.items() if k2 != "body"} | {
        "snippet": brain_db.make_snippet(a["body"], query, sn or 300)} for a in archives]
    return out


@server.tool(description="查看共享大脑最近的事件（按写入顺序倒序），可按作者与时间下界过滤。")
def recent_events(limit: int = 10, author: str = "", since: str = "") -> dict:
    """limit 默认 10；author 精确匹配；since=YYYY-MM-DD 起（含当天）。"""
    evs = brain_db.recent(limit=max(1, min(limit, 100)),
                          author=author or None, since=since or None)
    return {"ok": True, "count": len(evs), "events": evs}


@server.tool(description="共享大脑统计：事件流总条数、分布、编译增量，以及历史归档块数。")
def stats() -> dict:
    from . import archive as archive_db
    out = brain_db.stats()
    try:
        out["archive"] = archive_db.stats()
    except Exception as e:
        out["archive"] = {"error": str(e)}
    return {"ok": True, **out}


@server.tool(description="重建历史归档索引：把交接文档与个人画像重新切块入库。源文件未变则自动跳过（按内容哈希）。")
def rebuild_archive(force: bool = False) -> dict:
    from . import archive as archive_db
    return {"ok": True, "report": archive_db.build(force=force, verbose=False),
            **archive_db.stats()}


@server.tool(description="librarian 专用：编译交接文档后调一次，把编译水位标记到当前最新事件（或指定的 to_id）。之后 stats 的 pending_since_compile 会从 0 重新计。")
def mark_compiled(note: str = "", to_id: int = 0) -> dict:
    return {"ok": True, **brain_db.mark_compiled(note=note, to_id=to_id or None)}


@server.tool(description="给缺向量（vec 为空）的事件补向量。嵌入模型恢复后用，或降级写入事后修复。全库唯一的 UPDATE 例外，仅改 vec 列，不动事件内容。")
def rebuild_vectors() -> dict:
    return {"ok": True, **brain_db.backfill_vectors()}


@server.tool(description="把 JSONL 审计镜像中新出现的事件（如未挂 MCP 的一方手工追加的行）同步进 SQLite 主库。幂等，可重复调用。")
def sync_jsonl() -> dict:
    return {"ok": True, **brain_db.ingest_jsonl()}


def main():
    # 启动即建库；首库为空时自动灌入现有 JSONL
    result = brain_db.init_db()
    # 注意：绝不往 stdout 打印，stdio 协议独占 stdout；诊断信息走 stderr
    print("shared_brain mcp ready; init=%s" % result, file=sys.stderr, flush=True)
    asyncio.run(server.run_stdio_async())


if __name__ == "__main__":
    main()