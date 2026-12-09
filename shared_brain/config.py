# -*- coding: utf-8 -*-
"""配置层：所有路径与模型来源都从这里取，代码里不再出现任何个人路径。

优先级：环境变量 > 默认值。默认值面向"clone 下来直接跑"：

    SB_DATA_DIR   数据目录，默认 ./data（放 db 与 jsonl）
    SB_DB         SQLite 主库路径，默认 $SB_DATA_DIR/shared_brain.db
    SB_JSONL      审计镜像路径，默认 $SB_DATA_DIR/events.jsonl
    SB_EMBED_MODEL  嵌入模型名，默认 BAAI/bge-small-zh-v1.5
    SB_EMBED_DIR    本地模型目录（可选，给了就不联网、也不查 HF 缓存）
    SB_ARCHIVE_SOURCES  归档源，格式 "标签=路径;标签=路径"，不给则用 examples/demo_corpus
    SB_USE_IDF    重排是否用 IDF 加权覆盖度，默认关（见下）
"""
import os

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(PKG_DIR)


def _env(name, default=""):
    v = os.environ.get(name)
    return v if v else default


DATA_DIR = _env("SB_DATA_DIR", os.path.join(os.getcwd(), "data"))
DB_PATH = _env("SB_DB", os.path.join(DATA_DIR, "shared_brain.db"))
JSONL_PATH = _env("SB_JSONL", os.path.join(DATA_DIR, "events.jsonl"))

EMBED_MODEL = _env("SB_EMBED_MODEL", "BAAI/bge-small-zh-v1.5")
LOCAL_MODEL_DIR = _env("SB_EMBED_DIR", "")
# bge 系列检索时要加的查询指令；换其他模型请置空
QUERY_INSTRUCTION = _env("SB_QUERY_INSTRUCTION",
                         "为这个句子生成表示以用于检索相关文章：")

DEMO_CORPUS = os.path.join(REPO_DIR, "examples", "demo_corpus")

# 参与者与监督者：默认值配合自带 demo 语料，保证 clone 下来即跑。
# 换成自己的：SB_PARTICIPANTS="张三,助手A,助手B" SB_SUPERVISOR="监督者"
PARTICIPANTS = [x.strip() for x in _env("SB_PARTICIPANTS", "张三,助手A,助手B,助手C").split(",") if x.strip()]
SUPERVISOR = [x.strip() for x in _env("SB_SUPERVISOR", "").split(",") if x.strip()]
AUTHORS = PARTICIPANTS + [x for x in SUPERVISOR if x not in PARTICIPANTS]

# 重排是否用 IDF 加权覆盖度（2026-12-09）。
#   开（SB_USE_IDF=1）：命中稀有实词权重更大，适合查询词大多能在语料里命中的场景。
#   关（默认）：退回"命中词数占比"，适合查询词大量不在语料里的场景——
#              此时分母只剩一两个实词，命中任意一个 cover 就满分，反而会盖掉
#              命中更多词的文档。自带 demo 语料实测：关 57.5% / 开 55.0%（hit@1）。
# 注意：无论开关，整句短语命中和元事件降权都照常生效。
USE_IDF = str(_env("SB_USE_IDF", "0")).strip().lower() in ("1", "true", "yes", "on")


def archive_sources():
    """归档源列表：[{file, label, kind}]。

    默认指向 examples/demo_corpus 里的两份虚构语料，保证 clone 下来即可跑通。
    换成自己的语料就设 SB_ARCHIVE_SOURCES="交接文档=/abs/path.md;画像=/abs/path.md"。
    kind 固定：交接文档类走 sections（按 ## 切），画像类走 entries（按行切）。
    """
    raw = _env("SB_ARCHIVE_SOURCES", "")
    if raw:
        out = []
        for part in raw.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            label, path = part.split("=", 1)
            out.append({"file": path.strip(), "label": label.strip(),
                        "kind": "entries" if "画像" in label or "profile" in label.lower()
                                else "sections"})
        return out
    return [
        {"file": os.path.join(DEMO_CORPUS, "handover_demo.md"),
         "label": "示例交接文档", "kind": "sections"},
        {"file": os.path.join(DEMO_CORPUS, "profile_demo.md"),
         "label": "示例画像", "kind": "entries"},
    ]


def describe():
    """给使用者看的一行配置摘要（体检与启动时打印）。"""
    return {
        "data_dir": DATA_DIR,
        "db": DB_PATH,
        "jsonl": JSONL_PATH,
        "embed_model": EMBED_MODEL,
        "embed_local_dir": LOCAL_MODEL_DIR or "(未设置，走模型名)",
        "participants": PARTICIPANTS,
        "supervisor": SUPERVISOR,
        "archive_sources": [s["file"] for s in archive_sources()],
    }
