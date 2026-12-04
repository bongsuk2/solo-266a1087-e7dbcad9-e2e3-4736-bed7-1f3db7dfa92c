#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
撤销台端到端自测（仅依赖标准库 + Flask，使用 Flask test client，不占端口）。

运行：
    python3 scripts/selftest.py

它会在临时目录中新建两个独立 SQLite 库，分别验证：
  A. 干净交错：误提交之后只编辑“其他字段”和“无关单字段” -> 撤销成功且字段级精确还原；
     重复撤销幂等回放；HTML 表单批量批改/单张更正路径。
  B. 冲突交错：误提交之后同字段被后续提交修改（含“值已改回”）-> 整笔拒绝、列出全部
     冲突、数据不变；重复撤销结果一致；输入校验与 404。
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="repair-undo-selftest-"))
# 避免 import app 时模块级 create_app() 在仓库 data/ 下建库
os.environ["REPAIR_DB_PATH"] = str(TMP / "import-default.db")

import app as repair_app  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, label: str, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {label}" + (f"  -- {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(f"{label} {detail}")


def db_rows(path: Path, sql: str, args: tuple = ()) -> list[dict]:
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def order_map(path: Path) -> dict[str, dict]:
    return {r["order_no"]: r for r in db_rows(path, "SELECT * FROM repair_orders")}


def api_post(client, path: str, payload: dict):
    resp = client.post(path, json=payload)
    try:
        return resp.status_code, resp.get_json()
    except Exception:
        return resp.status_code, None


def flash_text(html: str, category: str = "success") -> str:
    m = re.search(rf'<div class="flash flash-{category}"[^>]*>(.*?)</div>', html, re.S)
    return re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else ""


def scenario_success(root: Path) -> None:
    print("\n=== 场景 A：其他字段交错 + 无关单编辑 -> 撤销成功 / 幂等 ===")
    db_path = root / "case_ok.db"
    application = repair_app.create_app(db_path)
    client = application.test_client()

    r = client.get("/api/health")
    check(r.status_code == 200 and r.get_json()["status"] == "ok", "健康检查 /api/health")

    commits = client.get("/api/commits").get_json()["commits"]
    bad = next(c for c in commits if c["kind"] == "seed-mistake")["commit_no"]
    check(bad == "TX-000001", "内置误提交号为 TX-000001", bad)

    # --- 交错编辑 1：单独更正 WO-1001 的“其他字段”（状态 + 经办人）---
    code, body = api_post(client, "/api/orders/1/edit", {
        "status": "已挂起", "assignee": "周婷", "note": "交错编辑A：只改其他字段",
    })
    check(code == 201 and body["commit_no"] == "TX-000002",
          "单张更正（状态/经办人）生成 TX-000002", f"{code} {body}")
    check(len(body["changes"]) == 2, "TX-000002 恰好记录 2 个实际字段变更", str(body.get("changes")))

    # --- 交错编辑 2：批量批改“不在误提交范围内”的 WO-1005 优先级 ---
    code, body = api_post(client, "/api/batch-edit", {
        "order_ids": [5], "priority": "中", "note": "交错编辑B：无关单",
    })
    check(code == 201 and body["commit_no"] == "TX-000003" and len(body["changes"]) == 1,
          "批量批改 WO-1005 优先级生成 TX-000003", f"{code} {body}")

    # --- 交错编辑 3：批量批改 WO-1006 处理组（同样不在误提交范围）---
    code, body = api_post(client, "/api/batch-edit", {
        "order_ids": [6], "handling_group": "四组",
    })
    check(code == 201 and body["commit_no"] == "TX-000004",
          "批量批改 WO-1006 处理组生成 TX-000004", f"{code} {body}")

    # --- 走真实 HTML 表单提交撤销（POST /undo 直接渲染结果页）---
    resp = client.post("/undo", data={"commit_no": bad})
    html = resp.get_data(as_text=True)
    check(resp.status_code == 200, "HTML 撤销请求返回 200")
    check("撤销成功" in html and "已还原 8 个字段" in html,
          "HTML 结果页显示撤销成功且还原 8 个字段")
    for no in ("WX-2026-1001", "WX-2026-1002", "WX-2026-1003", "WX-2026-1004"):
        check(no in html, f"成功结果包含受影响单 {no}")

    om = order_map(db_path)
    check((om["WX-2026-1001"]["priority"], om["WX-2026-1001"]["handling_group"]) == ("中", "一组"),
          "WO-1001 优先级/处理组还原为误提交前旧值",
          f"{om['WX-2026-1001']['priority']}/{om['WX-2026-1001']['handling_group']}")
    check(om["WX-2026-1001"]["status"] == "已挂起" and om["WX-2026-1001"]["assignee"] == "周婷",
          "WO-1001 后续对状态/经办人的编辑被保留")
    check((om["WX-2026-1002"]["priority"], om["WX-2026-1002"]["handling_group"]) == ("低", "二组"),
          "WO-1002 还原为 低/二组")
    check((om["WX-2026-1003"]["priority"], om["WX-2026-1003"]["handling_group"]) == ("中", "一组"),
          "WO-1003 还原为 中/一组")
    check((om["WX-2026-1004"]["priority"], om["WX-2026-1004"]["handling_group"]) == ("高", "四组"),
          "WO-1004 还原为 高/四组")
    check(om["WX-2026-1005"]["priority"] == "中", "WO-1005 后续批量改的优先级保留（不在撤销范围）")
    check(om["WX-2026-1006"]["handling_group"] == "四组", "WO-1006 后续批量改的处理组保留")

    # --- 重复撤销：API 回放首次结果 ---
    code, body = api_post(client, "/api/undo", {"commit_no": bad})
    check(code == 200 and body["outcome"] == "success" and body["idempotent_replay"] is True,
          "重复撤销返回首次结果并标记 idempotent_replay", f"{code} {body.get('idempotent_replay')}")
    check(body["restored_count"] == 8 and body.get("first_undone_at"),
          "回放结果仍含首次还原清单与首次时间")

    recs = db_rows(db_path, "SELECT * FROM undo_records WHERE commit_no=?", (bad,))
    check(len(recs) == 1, "undo_records 中同一提交只有一份撤销结果", f"rows={len(recs)}")
    attempts = db_rows(db_path,
                       "SELECT outcome FROM undo_attempts WHERE commit_no=? ORDER BY id", (bad,))
    check([a["outcome"] for a in attempts] == ["success", "already_undone"],
          "审计日志记录 1 次成功 + 1 次重复回放", str([a["outcome"] for a in attempts]))

    om2 = order_map(db_path)
    check(om2["WX-2026-1001"]["priority"] == "中" and om2["WX-2026-1001"]["status"] == "已挂起",
          "重复撤销后数据不变（未二次还原）")

    # HTML 第三次撤销同样展示回放提示
    html2 = client.post("/undo", data={"commit_no": bad}).get_data(as_text=True)
    check("重复撤销请求" in html2 and "没有再次执行还原" in html2,
          "HTML 重复撤销显示幂等回放说明")

    # --- 撤销后来的单张提交 TX-000002：应只回滚状态/经办人 ---
    code, body = api_post(client, "/api/undo", {"commit_no": "TX-000002"})
    check(code == 200 and body["restored_count"] == 2,
          "可继续撤销后续单张提交 TX-000002（还原 2 个字段）", f"{code}")
    om3 = order_map(db_path)
    check(om3["WX-2026-1001"]["status"] == "处理中" and om3["WX-2026-1001"]["assignee"] == "李伟",
          "TX-000002 撤销后状态/经办人回到其提交前值")
    check(om3["WX-2026-1001"]["priority"] == "中" and om3["WX-2026-1001"]["handling_group"] == "一组",
          "撤销 TX-000002 不影响 TX-000001 已还原的优先级/处理组")

    # --- HTML 单张更正表单（带完整下拉值）走通并拿到新提交号 ---
    resp = client.post("/orders/6/edit", data={
        "priority": "中", "handling_group": "四组", "status": "已取消",
        "assignee": "刘洋", "title": "大会议室投影仪无信号",
        "description": "HDMI 接口松动导致无信号，已更换线缆并复测正常。",
        "note": "HTML 表单：标记已取消",
    }, follow_redirects=True)
    html3 = resp.get_data(as_text=True)
    flash_msg = flash_text(html3, "success")
    check(resp.status_code == 200 and "TX-000005" in flash_msg,
          "HTML 单张更正保存后在 flash 中给出提交号 TX-000005", flash_msg)
    check(order_map(db_path)["WX-2026-1006"]["status"] == "已取消",
          "HTML 单张更正的状态变更落库")

    form_page = client.get("/orders/1/edit")
    check(form_page.status_code == 200 and "单独更正维修单" in form_page.get_data(as_text=True),
          "单张更正页 GET 正常渲染")


def scenario_conflict(root: Path) -> None:
    print("\n=== 场景 B：同字段交错修改（含改回）-> 整笔拒绝 + 冲突清单 ===")
    db_path = root / "case_conflict.db"
    application = repair_app.create_app(db_path)
    client = application.test_client()
    bad = next(c for c in client.get("/api/commits").get_json()["commits"]
               if c["kind"] == "seed-mistake")["commit_no"]

    # 1) 其他字段交错：WO-1001 状态 -> 已完成（不应成为冲突）
    code, body = api_post(client, "/api/orders/1/edit", {"status": "已完成"})
    check(code == 201 and body["commit_no"] == "TX-000002", "交错：WO-1001 状态改为已完成 TX-000002")

    # 2) 同字段再改：WO-1002 优先级 高 -> 紧急
    code, body = api_post(client, "/api/batch-edit", {"order_ids": [2], "priority": "紧急"})
    check(code == 201 and body["commit_no"] == "TX-000003", "交错：WO-1002 优先级后改 TX-000003")

    # 3) “值已改回”：WO-1003 优先级 当前紧急 -> 中（恰好等于误提交前旧值）
    code, body = api_post(client, "/api/orders/3/edit", {"priority": "中"})
    check(code == 201 and body["commit_no"] == "TX-000004",
          "交错：WO-1003 优先级被改回旧值 TX-000004（仍须判冲突）")

    # 4) WO-1004 处理组 三组 -> 一组
    code, body = api_post(client, "/api/batch-edit", {"order_ids": [4], "handling_group": "一组"})
    check(code == 201 and body["commit_no"] == "TX-000005", "交错：WO-1004 处理组后改 TX-000005")

    # 5) WO-1001 处理组 三组 -> 二组
    code, body = api_post(client, "/api/orders/1/edit", {"handling_group": "二组"})
    check(code == 201 and body["commit_no"] == "TX-000006", "交错：WO-1001 处理组后改 TX-000006")

    # --- 首次撤销：必须 409 + 4 处冲突 ---
    code, body = api_post(client, "/api/undo", {"commit_no": bad})
    check(code == 409 and body["outcome"] == "conflict", "撤销被拒绝，HTTP 409 / outcome=conflict",
          f"{code} {body.get('outcome')}")
    conflicts = body["conflicts"]
    keys = {(c["order_no"], c["field"]) for c in conflicts}
    expected = {
        ("WX-2026-1001", "handling_group"),
        ("WX-2026-1002", "priority"),
        ("WX-2026-1003", "priority"),
        ("WX-2026-1004", "handling_group"),
    }
    check(len(conflicts) == 4 and keys == expected,
          "一次性列出全部 4 处冲突，且不多不少", f"keys={sorted(keys)}")

    c1003 = next(c for c in conflicts if c["order_no"] == "WX-2026-1003" and c["field"] == "priority")
    check(c1003["restore_to"] == "中" and c1003["current_value"] == "中",
          "WO-1003 即使当前值已等于要还原的旧值，仍判冲突")
    check([m["later_commit_no"] for m in c1003["later_modifications"]] == ["TX-000004"],
          "冲突明细给出后续提交号 TX-000004")
    c1001g = next(c for c in conflicts if c["order_no"] == "WX-2026-1001" and c["field"] == "handling_group")
    check(c1001g["later_modifications"][0]["later_old"] == "三组"
          and c1001g["later_modifications"][0]["later_new"] == "二组",
          "冲突明细含后续字段旧->新镜像（三组→二组）")

    # --- 整笔拒绝：所有数据保持交错后的当前值，没有任何还原 ---
    om = order_map(db_path)
    check(om["WX-2026-1001"]["priority"] == "高", "拒绝后 WO-1001 优先级仍为误提交后值 高")
    check(om["WX-2026-1001"]["handling_group"] == "二组", "拒绝后 WO-1001 处理组保持后改值 二组")
    check(om["WX-2026-1001"]["status"] == "已完成", "拒绝后 WO-1001 状态编辑保留")
    check(om["WX-2026-1002"]["priority"] == "紧急", "拒绝后 WO-1002 优先级保持后改值 紧急")
    check(om["WX-2026-1003"]["priority"] == "中", "拒绝后 WO-1003 优先级保持改回值 中")
    check(om["WX-2026-1004"]["handling_group"] == "一组", "拒绝后 WO-1004 处理组保持后改值 一组")
    check(db_rows(db_path, "SELECT COUNT(*) AS n FROM undo_records WHERE commit_no=?", (bad,))[0]["n"] == 0,
          "冲突拒绝不写 undo_records")

    # --- 重复撤销冲突：结果一致，仍无撤销记录 ---
    code2, body2 = api_post(client, "/api/undo", {"commit_no": bad})
    keys2 = {(c["order_no"], c["field"]) for c in body2["conflicts"]} if body2 else set()
    check(code2 == 409 and keys2 == expected, "重复撤销冲突得到同样的冲突清单")
    n_attempts = db_rows(db_path,
                         "SELECT COUNT(*) AS n FROM undo_attempts WHERE commit_no=? AND outcome='conflict'",
                         (bad,))[0]["n"]
    check(n_attempts == 2, "两次冲突撤销各留一条审计日志（未产生撤销结果）", f"n={n_attempts}")

    # --- HTML 冲突页渲染 ---
    html = client.post("/undo", data={"commit_no": bad}).get_data(as_text=True)
    check("整笔撤销已拒绝" in html and "WX-2026-1003" in html and "TX-000004" in html,
          "HTML 冲突页列出冲突单与后续提交号")
    check("即使后来的值已经改回原值" in html, "HTML 说明“值改回也算冲突”的口径")

    # --- 输入校验 / 404 ---
    code, body = api_post(client, "/api/batch-edit", {"order_ids": [], "priority": "高"})
    check(code == 400 and "至少勾选" in body["error"], "批量批改未选单 -> 400")
    code, body = api_post(client, "/api/batch-edit", {"order_ids": [1]})
    check(code == 400 and "至少选择一个" in body["error"], "批量批改未选字段 -> 400")
    n_commits_before = db_rows(db_path, "SELECT COUNT(*) AS n FROM commits")[0]["n"]
    code, body = api_post(client, "/api/batch-edit", {"order_ids": [1], "priority": "高"})
    n_commits_after = db_rows(db_path, "SELECT COUNT(*) AS n FROM commits")[0]["n"]
    check(code == 400 and "没有实际变更" in body["error"] and n_commits_before == n_commits_after == 6,
          "全相同值的批量提交被拒绝且不生成提交号")
    code, body = api_post(client, "/api/batch-edit", {"order_ids": [1], "priority": "不存在的级别"})
    check(code == 400 and "不合法" in body["error"], "非法枚举值 -> 400")
    code, body = api_post(client, "/api/undo", {"commit_no": "TX-999999"})
    check(code == 404 and body["outcome"] == "not_found", "撤销不存在的提交号 -> 404 not_found")

    # --- HTML 单张更正的校验失败重渲染 / 不存在单据 ---
    bad_form = client.post("/orders/1/edit", data={
        "priority": "外星优先级", "handling_group": "三组", "status": "处理中",
        "assignee": "李伟", "title": "t", "description": "", "note": "",
    })
    check(bad_form.status_code == 400 and "不合法" in bad_form.get_data(as_text=True),
          "HTML 单张更正提交非法枚举 -> 400 并在表单页显示错误")
    missing = client.get("/orders/9999/edit")
    check(missing.status_code == 404, "不存在的维修单编辑页 -> 404")

    # --- HTML 批量表单：无变化提示 + 成功路径（TX-000007）---
    resp = client.post("/batch-edit", data={"order_ids": "1", "priority": "高"},
                      follow_redirects=True)
    msg = flash_text(resp.get_data(as_text=True), "error")
    check("没有实际变更" in msg, "HTML 批量表单无变化时给出错误提示", msg)

    resp = client.post("/batch-edit", data={"order_ids": "5", "priority": "中", "note": "HTML批量"},
                      follow_redirects=True)
    msg = flash_text(resp.get_data(as_text=True), "success")
    check("TX-000007" in msg, "HTML 批量批改成功并显示提交号 TX-000007", msg)
    check(order_map(db_path)["WX-2026-1005"]["priority"] == "中", "HTML 批量批改落库正确")

    # --- 首页整体渲染（种子横幅 + 台账芯片）---
    home = client.get("/").get_data(as_text=True)
    check("TX-000001" in home and "待撤销的误提交" in home and "WX-2026-1001" in home,
          "首页包含误提交横幅、提交号与内置维修单")


def main() -> int:
    print(f"自测临时目录：{TMP}")
    scenario_success(TMP)
    scenario_conflict(TMP)
    print(f"\n==================================================")
    print(f"检查项 {CHECKS} 个，失败 {len(FAILURES)} 个")
    if FAILURES:
        print("失败明细：")
        for f in FAILURES:
            print("  -", f)
        print("RESULT: FAIL")
        return 1
    print("RESULT: ALL CHECKS PASSED ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
