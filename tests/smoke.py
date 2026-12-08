# -*- coding: utf-8 -*-
"""冒烟测试：在一个临时数据目录里建库、灌示例事件、建归档、做一次检索。

用法：
    python tests/smoke.py

不依赖任何个人数据与环境变量，跑完不留痕迹（临时目录在系统 temp 下）。
"""
import os
import shutil
import sys
import tempfile
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 必须在 import shared_brain 之前指定数据目录，config 在 import 时读取环境变量
TMP = tempfile.mkdtemp(prefix="sb_smoke_")
os.environ["SB_DATA_DIR"] = TMP
sys.path.insert(0, ROOT)

from shared_brain import archive, config, store  # noqa: E402


def main():
    print("数据目录：%s" % TMP)
    os.makedirs(TMP, exist_ok=True)
    shutil.copy(os.path.join(ROOT, "examples", "seed_events.jsonl"),
                os.path.join(TMP, "events.jsonl"))
    print("配置：%s" % config.describe())

    print("\n[1/5] 建库")
    print("  ", store.init_db())

    print("[2/5] 归档切块")
    for r in archive.build(verbose=False):
        print("  ", r)

    print("[3/5] 统计")
    st = store.stats()
    print("  事件 %d 条，向量覆盖 %d，归档 %d 块"
          % (st["total"], st["with_vector"], archive.stats()["chunks"] if True else 0))
    assert st["total"] > 0, "种子事件未入库"
    assert st["with_vector"] == st["total"], "有事件缺向量"

    print("[4/5] 检索")
    for q in ("护色用什么天然方案", "双乙酰过表达做到哪一步了"):
        pack = store.search(q, k=3)
        print("   Q: %s  hit=%s max_cos=%.3f" % (q, pack["hit"], pack["max_cos"]))
        for e in pack["hits"][:2]:
            print("     - [%s] %s" % (e["topic"], (e["content"] or "")[:40]))
        arrh = archive.search(q, k=2)
        print("     归档命中 %d 块" % len(arrh))

    print("[5/5] 负例（库里没有的事）")
    neg = store.search("实验室离心机型号", k=3)
    print("   hit=%s max_cos=%.3f（期望 False / 低余弦）" % (neg["hit"], neg["max_cos"]))

    print("\n冒烟测试通过。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
