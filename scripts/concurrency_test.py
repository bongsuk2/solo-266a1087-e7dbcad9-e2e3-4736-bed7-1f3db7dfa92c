#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
并发事务边界自测（真实 HTTP 服务器 + 多线程，不只走 test client）。

运行：
    python3 scripts/concurrency_test.py

覆盖需求口径：
  1. 两个值班员同时改同一张单：按实际入库顺序串行化，每笔提交镜像的 old_value
     等于前一笔提交后的真实值，不出现“记错改前值/旧值==新值”的脏镜像；
  2. 维修单 UPDATE 与台账 commits/commit_changes 同事务提交（无半提交、无空 seq 断档）；
  3. 待还原字段在目标提交之后又被改过 -> 撤销整笔 409 拒绝并列出冲突；
  4. 并发撤销同一提交：只还原一次，两边都拿到首次结果（一次 success + 一次 replay），
     undo_records 仅一行；
  5. 撤销与后续编辑竞争：要么编辑先入（撤销 409），要么撤销先入（编辑基于还原后的值），
     两种结局都自洽，绝不出现丢失更新；
  6. 查询交错：首页与 /api/commits 在持续写入期间始终返回同一快照的自洽数据
     （提交列表条数与字段明细条数一致、镜像 old/new 与提交序列链式吻合）。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 真实 HTTP 压测时关闭 werkzeug 访问日志，保持输出可读
logging.getLogger("werkzeug").setLevel(logging.ERROR)

TMP = Path(tempfile.mkdtemp(prefix="repair-concurrency-"))
os.environ["REPAIR_DB_PATH"] = str(TMP / "import-default.db")

import app as repair_app  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0
PORT_LOCK = threading.Lock()
NEXT_PORT = 51000


def check(cond: bool, label: str, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {label}" + (f"  -- {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(f"{label} {detail}")


def free_port() -> int:
    global NEXT_PORT
    with PORT_LOCK:
        NEXT_PORT += 1
        return NEXT_PORT


class ServerHandle:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.application = repair_app.create_app(db_path)
        self.port = free_port()
        self.thread = threading.Thread(
            target=lambda: self.application.run(
                host="127.0.0.1", port=self.port, threaded=True, use_reloader=False
            ),
            daemon=True,
        )

    def __enter__(self) -> "ServerHandle":
        self.thread.start()
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                self.call("GET", "/api/health")
                return self
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("测试服务器未在 15s 内就绪")

    def __exit__(self, *exc) -> None:
        # 守护线程随进程退出；无需显式 shutdown
        pass

    def call(self, method: str, path: str, payload: dict | None = None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def db_query(self, sql: str, args: tuple = ()) -> list[dict]:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 场景 1：并发改同一张单（单张更正 API，不同字段 / 同字段都测）
# ---------------------------------------------------------------------------

def scenario_concurrent_edits(root: Path) -> None:
    print("\n=== 场景 1：两值班员并发改同一维修单 -> 串行化、镜像按入库顺序正确 ===")
    db = root / "c1.db"
    with ServerHandle(db) as srv:
        # 1a. 同字段并发：4 个线程同时把 1 号单优先级改成 4 个不同枚举值，
        # 串行化后每笔都应是真实变更（不会触发“无变化”400）。
        prio_values = ["低", "中", "高", "紧急"]

        def edit_prio(i_val):
            i, val = i_val
            return srv.call("POST", "/api/orders/1/edit",
                            {"priority": val, "note": f"并发优先级-{i}"})

        results = list(ThreadPoolExecutor(max_workers=4).map(
            edit_prio, enumerate(prio_values)))
        codes = [c for c, _ in results]
        check(all(c in (201, 503) for c in codes),
              "并发同字段编辑只出现 201 或可重试 503，无 4xx/500", str(codes))
        committed = [b["commit_no"] for c, b in results if c == 201]
        check(len(committed) == 4 and len(set(committed)) == 4,
              "4 笔并发编辑全部成功且提交号全局唯一", str(committed))

        # 追加一轮：含重复值的并发，允许 400，但只能是“无实际变化”业务错误
        dup = list(ThreadPoolExecutor(max_workers=4).map(
            edit_prio, enumerate(["低", "低", "中", "中"])))
        check(all(c == 201 or (c == 400 and "没有检测到字段变化" in b["error"])
                  for c, b in dup),
              "重复值并发只可能 201 或‘无变化’400，不允许其他错误",
              str([(c, b.get("error", "")) for c, b in dup]))

        # 镜像链：1 号单 priority 的所有后续镜像必须 old/new 首尾相接
        chain = srv.db_query(
            """SELECT c.seq, cc.old_value, cc.new_value
               FROM commit_changes cc JOIN commits c ON c.seq = cc.commit_seq
               WHERE cc.order_id=1 AND cc.field_name='priority'
               ORDER BY c.seq, cc.id"""
        )
        chain = [r for r in chain if r["seq"] > 1]  # 排除种子 TX-000001
        check(len(chain) >= 2, "并发编辑产生多条 priority 镜像", f"n={len(chain)}")
        chained = all(
            chain[i]["new_value"] == chain[i + 1]["old_value"]
            for i in range(len(chain) - 1)
        )
        check(chained, "镜像链首尾相接：后一笔 old_value == 前一笔 new_value（按实际入库顺序）",
              str([(r["old_value"], r["new_value"]) for r in chain]))
        check(all(r["old_value"] != r["new_value"] for r in chain),
              "不存在 old==new 的脏镜像（无变化不记录）")
        cur = srv.db_query("SELECT priority FROM repair_orders WHERE id=1")[0]["priority"]
        check(cur == chain[-1]["new_value"],
              "维修单当前值等于最后一笔镜像的新值（无丢失更新）",
              f"current={cur} last_new={chain[-1]['new_value']}")

        # 1b. 不同字段并发：6 个线程分别改 2 号单的六个字段，全部应成功
        payloads = [
            {"priority": "低"}, {"handling_group": "一组"}, {"status": "已挂起"},
            {"assignee": "并发经办人甲"}, {"title": "并发改过的标题"},
            {"description": "并发改过的描述"},
        ]

        def edit_diff(p):
            return srv.call("POST", "/api/orders/2/edit", p)

        rs = list(ThreadPoolExecutor(max_workers=6).map(edit_diff, payloads))
        check(all(c == 201 for c, _ in rs), "不同字段并发编辑全部 201",
              str([c for c, _ in rs]))
        row = srv.db_query(
            "SELECT priority, handling_group, status, assignee, title, description "
            "FROM repair_orders WHERE id=2"
        )[0]
        expect = {"priority": "低", "handling_group": "一组", "status": "已挂起",
                  "assignee": "并发经办人甲", "title": "并发改过的标题",
                  "description": "并发改过的描述"}
        check(row == expect, "六个字段的并发修改全部落库（无覆盖丢失）", str(row))

        # 1c. 同事务原子性：commits 与 commit_changes 数量恒等、seq 无断档
        seqs = [r["seq"] for r in srv.db_query("SELECT seq FROM commits ORDER BY seq")]
        check(seqs == list(range(1, len(seqs) + 1)), "commits.seq 连续无断档（无半提交残留）",
              str(seqs))
        per_commit = srv.db_query(
            "SELECT commit_seq, COUNT(*) AS n FROM commit_changes GROUP BY commit_seq"
        )
        check(all(r["n"] >= 1 for r in per_commit),
              "每笔提交至少有一条字段镜像（提交与台账同生共死）")


# ---------------------------------------------------------------------------
# 场景 2：并发撤销同一提交 -> 只还原一次，两边都拿首次结果
# ---------------------------------------------------------------------------

def scenario_concurrent_undo(root: Path) -> None:
    print("\n=== 场景 2：并发撤销同一提交 -> 一次还原、一次回放，结果一致 ===")
    db = root / "c2.db"
    with ServerHandle(db) as srv:
        # 造一笔可撤销的新提交：改 5 号单优先级（与种子字段无涉，避免连带冲突）
        code, body = srv.call("POST", "/api/batch-edit",
                              {"order_ids": [5], "priority": "高", "note": "并发撤销目标"})
        check(code == 201, "准备撤销目标提交", f"{code}")
        target = body["commit_no"]

        def do_undo(_):
            return srv.call("POST", "/api/undo", {"commit_no": target})

        rs = list(ThreadPoolExecutor(max_workers=8).map(
            do_undo, range(8)))
        codes = [c for c, _ in rs]
        # 回放响应的 outcome 仍是 success，以 idempotent_replay 区分首次与回放
        n_first = sum(1 for _, b in rs if not b.get("idempotent_replay"))
        n_replay = sum(1 for _, b in rs if b.get("idempotent_replay"))
        check(set(codes) <= {200}, "并发撤销全部 HTTP 200", str(codes))
        check(n_first == 1 and n_replay == 7,
              "8 个并发撤销恰为 1 次首次成功 + 7 次幂等回放",
              f"first={n_first} replay={n_replay}")
        first = next(b for _, b in rs if not b.get("idempotent_replay"))
        check(all(b["restored"] == first["restored"] for _, b in rs),
              "所有并发调用拿到同一份首次还原结果")
        recs = srv.db_query("SELECT * FROM undo_records WHERE commit_no=?", (target,))
        check(len(recs) == 1, "undo_records 只有一行（只还原一次）", f"rows={len(recs)}")
        attempts = [r["outcome"] for r in srv.db_query(
            "SELECT outcome FROM undo_attempts WHERE commit_no=? ORDER BY id", (target,))]
        check(attempts == ["success"] + ["already_undone"] * 7,
              "审计顺序为 1 success + 7 already_undone", str(attempts))
        cur = srv.db_query("SELECT priority FROM repair_orders WHERE id=5")[0]["priority"]
        check(cur == first["restored"][0]["restored_value"],
              "当前值等于首次还原值，未被重复还原破坏", cur)


# ---------------------------------------------------------------------------
# 场景 3：撤销与编辑竞争待还原字段 -> 要么 409 要么自洽成功，绝不丢更新
# ---------------------------------------------------------------------------

def _one_race_round(root: Path, round_i: int) -> tuple[str, tuple, tuple]:
    """一轮“撤销 vs 编辑”竞争，返回 (胜负分支, undo响应, edit响应)。

    布局（独立新库，5 号单不被种子触及）：
      准备提交 T：5 号单优先级 低 -> 高；
      撤销 T 与编辑（优先级 -> 紧急）同时发出。
    """
    db = root / f"c3-r{round_i}.db"
    with ServerHandle(db) as srv:
        code, body = srv.call("POST", "/api/batch-edit",
                              {"order_ids": [5], "priority": "高",
                               "note": f"竞争轮{round_i}目标提交"})
        assert code == 201, body
        target = body["commit_no"]
        barrier = threading.Barrier(2)

        def undo_side():
            barrier.wait()
            return "undo", srv.call("POST", "/api/undo", {"commit_no": target})

        def edit_side():
            barrier.wait()
            return "edit", srv.call("POST", "/api/orders/5/edit",
                                    {"priority": "紧急", "note": f"竞争轮{round_i}编辑"})

        with ThreadPoolExecutor(max_workers=2) as ex:
            futs = [ex.submit(undo_side), ex.submit(edit_side)]
            labeled = dict(f.result() for f in as_completed(futs))
        u_resp = labeled["undo"]
        e_resp = labeled["edit"]
        branch = "edit-wins" if u_resp[0] == 409 else "undo-wins"
        return branch, u_resp, e_resp


def scenario_undo_vs_edit_race(root: Path) -> None:
    print("\n=== 场景 3：撤销与后续编辑竞争同一字段 -> 结局二分且都自洽 ===")
    branches = {"edit-wins": 0, "undo-wins": 0}
    for round_i in range(10):
        branch, (u_code, u_body), (e_code, e_body) = _one_race_round(root, round_i)
        branches[branch] += 1

        if branch == "edit-wins":
            # 编辑先入：撤销必须整笔 409，冲突明细指向那笔后续编辑
            check(u_body["outcome"] == "conflict" and len(u_body["conflicts"]) >= 1,
                  f"轮{round_i} 编辑先入：撤销 409 且列出冲突", str(u_code))
            c0 = u_body["conflicts"][0]
            check(c0["order_no"] == "WX-2026-1005" and c0["field"] == "priority",
                  f"轮{round_i} 冲突定位到 5 号单优先级")
            later_nos = [m["later_commit_no"] for m in c0["later_modifications"]]
            check(e_body["commit_no"] in later_nos
                  and c0["current_value"] == "紧急",
                  f"轮{round_i} 冲突明细含先入编辑 {e_body.get('commit_no')} 且当前值为紧急",
                  str(later_nos))
            check(e_code == 201 and e_body["changes"][0]["old"] == "高"
                  and e_body["changes"][0]["new"] == "紧急",
                  f"轮{round_i} 先入编辑镜像为 高->紧急（读到的是 T 提交后的真实值）",
                  str(e_body.get("changes")))
        else:
            # 撤销先入：200 还原为 低；并发编辑若成功，其旧值必须是还原后的 低
            check(u_code == 200 and u_body["restored"][0]["restored_value"] == "低",
                  f"轮{round_i} 撤销先入：成功还原为低", str(u_code))
            if e_code == 201:
                ch = e_body["changes"][0]
                check(ch["old"] == "低" and ch["new"] == "紧急",
                      f"轮{round_i} 后入编辑基于还原后的值记账（低->紧急），无丢失更新",
                      str(ch))
            else:
                # 撤销持锁期间编辑排队超时 -> 可重试 503，也是安全结局
                check(e_code == 503 and e_body.get("retryable") is True,
                      f"轮{round_i} 编辑排队未获锁 -> 503 可重试", str(e_code))

    check(branches["edit-wins"] >= 1 and branches["undo-wins"] >= 1,
          "10 轮竞争中两种胜负分支都实际出现（锁串行化的双向验证）", str(branches))
    print(f"    分支分布：{branches}")


# ---------------------------------------------------------------------------
# 场景 4：持续写入期间查询交错 -> 每次响应都是同一已提交快照的自洽数据
# ---------------------------------------------------------------------------

def scenario_read_write_interleave(root: Path) -> None:
    print("\n=== 场景 4：持续提交期间首页/台账 API 交错查询 -> 快照自洽、读不阻写 ===")
    db = root / "c4.db"
    with ServerHandle(db) as srv:
        stop = threading.Event()
        write_count = {"n": 0}
        read_count = {"n": 0}
        wlock = threading.Lock()

        def writer():
            i = 0
            vals = ["低", "中", "高", "紧急"]
            while not stop.is_set():
                code, _ = srv.call("POST", "/api/orders/3/edit",
                                   {"priority": vals[i % len(vals)],
                                    "note": f"持续写入-{i}"})
                if code == 201:
                    with wlock:
                        write_count["n"] += 1
                i += 1
                time.sleep(0.002)

        def reader():
            while not stop.is_set():
                # 台账 API：提交列表与字段明细必须来自同一快照
                code, body = srv.call("GET", "/api/commits")
                assert code == 200
                listed = {c["commit_no"]: c["change_count"] for c in body["commits"]}
                detailed = body["changes_by_commit"]
                for no, cnt in listed.items():
                    assert no in detailed, f"提交 {no} 在列表中但明细缺失（快照撕裂）"
                    assert len(detailed[no]) == cnt, (
                        f"提交 {no} 列表计数 {cnt} 与明细 {len(detailed[no])} 不一致")
                # 首页 HTML 与订单 API 都必须 200 且包含同号维修单
                code_h, html = raw_get(srv, "/")
                assert code_h == 200 and "WX-2026-1003" in html
                code_o, ob = srv.call("GET", "/api/orders")
                assert code_o == 200 and len(ob["orders"]) == 6
                # 同一轮内台账明细链自身自洽（不含撤销场景，镜像应首尾相接）
                chain3 = [ch for no in listed for ch in detailed.get(no, [])
                          if ch["order_id"] == 3 and ch["field_name"] == "priority"]
                chain3.sort(key=lambda ch: ch["id"])
                assert all(
                    chain3[i]["new_value"] == chain3[i + 1]["old_value"]
                    for i in range(len(chain3) - 1)
                ), "读取到撕裂快照：3 号单镜像链不自洽"
                read_count["n"] += 1

        tw = threading.Thread(target=writer)
        tr = threading.Thread(target=reader)
        tw.start(); tr.start()
        time.sleep(3)          # 读写并发达 3 秒
        stop.set()
        tw.join(timeout=10)
        tr.join(timeout=10)
        check(not tw.is_alive() and not tr.is_alive(),
              "读写线程均在停止信号后正常退出（无死锁）")
        check(write_count["n"] >= 20,
              f"读取期间写入未被阻塞（3s 内成功提交 {write_count['n']} 笔）",
              f"writes={write_count['n']}")
        check(read_count["n"] >= 20,
              f"读取方在写入期间完成 {read_count['n']} 轮一致性查询（读不阻写）",
              f"reads={read_count['n']}")

        # 最终链断言
        chain = srv.db_query(
            """SELECT c.seq, cc.old_value, cc.new_value
               FROM commit_changes cc JOIN commits c ON c.seq=cc.commit_seq
               WHERE cc.order_id=3 AND cc.field_name='priority' AND c.seq>1
               ORDER BY c.seq, cc.id"""
        )
        check(all(chain[i]["new_value"] == chain[i + 1]["old_value"]
                  for i in range(len(chain) - 1)),
              "高压交错后 3 号单 priority 镜像链仍首尾相接")
        cur = srv.db_query("SELECT priority FROM repair_orders WHERE id=3")[0]["priority"]
        check(cur == chain[-1]["new_value"], "高压交错后当前值与台账一致", cur)


def raw_get(srv: ServerHandle, path: str):
    url = f"http://127.0.0.1:{srv.port}{path}"
    with urllib.request.urlopen(url, timeout=30) as resp:
        return resp.status, resp.read().decode("utf-8")


# ---------------------------------------------------------------------------
# 场景 5：WAL 与事务模式落库核对
# ---------------------------------------------------------------------------

def scenario_pragma(root: Path) -> None:
    print("\n=== 场景 5：journal_mode / 事务语义落库核对 ===")
    db = root / "c5.db"
    with ServerHandle(db) as srv:
        conn = sqlite3.connect(str(db))
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            conn.close()
        check(str(mode).lower() == "wal", "数据库运行在 WAL 模式（读不阻塞写）", str(mode))
        # 模拟 BEGIN IMMEDIATE 排队：一个连接占写锁时，第二个 IMMEDIATE 应等待而非读到旧快照
        c1 = sqlite3.connect(str(db), timeout=2, isolation_level=None)
        c2 = sqlite3.connect(str(db), timeout=2, isolation_level=None)
        c1.execute("PRAGMA busy_timeout=2000")
        c2.execute("PRAGMA busy_timeout=2000")
        locked_seen = False
        try:
            c1.execute("BEGIN IMMEDIATE")
            t = threading.Thread(target=lambda: c2.execute("BEGIN IMMEDIATE"))
            t.start()
            time.sleep(0.3)
            c1.execute(
                "UPDATE repair_orders SET status='已取消' WHERE id=6")
            c1.commit()
            t.join(timeout=3)
            # c2 拿到锁后必须能读到 c1 的已提交值
            row = c2.execute(
                "SELECT status FROM repair_orders WHERE id=6").fetchone()[0]
            check(row == "已取消",
                  "后来的 IMMEDIATE 事务读到前一事务已提交的最新值（无陈旧快照）", row)
            c2.rollback()
        except sqlite3.OperationalError as exc:
            locked_seen = "locked" in str(exc).lower()
            check(locked_seen, "锁竞争走 busy_timeout/503 路径而非脏读", str(exc))
        finally:
            c1.close()
            c2.close()


def main() -> int:
    print(f"并发自测临时目录：{TMP}")
    scenario_pragma(TMP)
    scenario_concurrent_edits(TMP)
    scenario_concurrent_undo(TMP)
    scenario_undo_vs_edit_race(TMP)
    scenario_read_write_interleave(TMP)
    print("\n==================================================")
    print(f"并发检查项 {CHECKS} 个，失败 {len(FAILURES)} 个")
    if FAILURES:
        print("失败明细：")
        for f in FAILURES:
            print("  -", f)
        print("RESULT: CONCURRENCY FAIL")
        return 1
    print("RESULT: ALL CONCURRENCY CHECKS PASSED ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
