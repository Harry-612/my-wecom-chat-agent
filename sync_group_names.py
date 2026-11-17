"""自动回填外部客户群群名（企微「客户群」接口）。

原理：企微会话存档不返回群名，但外部客户群的 chat_id 与存档里的 roomid 是同一个值，
所以可以用 externalcontact/groupchat/list + get(need_name=1) 拿到群名，按 chat_id 回填。

限制（必须知道）：
- 只能拿到「应用可见范围内成员作为群主」的客户群；可见范围小就只拿到少数几个；
- 内部群（资料整理群、运营部-后端、库存通知群等）不是客户群，本接口永远拿不到，
  那些只能靠内容特征人工确认。

用法：
    D:/ds/runtime/app-venv/bin/python sync_group_names.py          # 预览
    D:/ds/runtime/app-venv/bin/python sync_group_names.py --apply  # 写入
"""
from __future__ import annotations

from agent.local_paths import state_home

import json
import os
import sqlite3
import sys
import urllib.parse
import urllib.request

os.environ.setdefault("AGENT_HOME", str(state_home()))


from agent.config import load_settings  # noqa: E402

API = "https://qyapi.weixin.qq.com/cgi-bin"
DB = str(state_home() / "data" / "team.db")
APPLY = "--apply" in sys.argv


def _post(url: str, payload: dict, token: str) -> dict:
    req = urllib.request.Request(
        f"{url}?access_token={token}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def _get(url: str, params: dict) -> dict:
    with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(params)}", timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    corp = load_settings().credentials.get("wecom_outbound") or {}
    corpid, secret = str(corp.get("corpid") or ""), str(corp.get("secret") or "")
    if not (corpid and secret):
        print("没有 corpid/secret，退出")
        return 1
    tok = _get(f"{API}/gettoken", {"corpid": corpid, "corpsecret": secret})
    if tok.get("errcode") != 0:
        print("gettoken 失败:", tok.get("errcode"), tok.get("errmsg"))
        return 1
    access = tok["access_token"]

    # 全量拉客户群（游标分页）
    chats: list[str] = []
    cursor = ""
    while True:
        body = {"limit": 1000, "status_filter": 0}
        if cursor:
            body["cursor"] = cursor
        res = _post(f"{API}/externalcontact/groupchat/list", body, access)
        if res.get("errcode") != 0:
            print("groupchat/list 失败:", res.get("errcode"), res.get("errmsg"))
            break
        chats.extend(x.get("chat_id") for x in (res.get("group_chat_list") or []))
        cursor = res.get("next_cursor") or ""
        if not cursor:
            break
    print("接口返回客户群数:", len(chats))

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    known = {r["roomid"]: r for r in conn.execute(
        "SELECT roomid, group_name, source FROM supplier_groups")}

    updated, skipped, others = 0, 0, 0
    # 只对库里已有的群逐个查详情：接口能返回上千个客户群，全查要几分钟且没意义。
    targets = [cid for cid in chats if cid in known]
    print("接口返回客户群 %d 个，其中库里已有消息的 %d 个，逐个取群名" % (len(chats), len(targets)))
    for cid in targets:
        d = _post(f"{API}/externalcontact/groupchat/get",
                  {"chat_id": cid, "need_name": 1}, access)
        info = d.get("group_chat") or {}
        name = str(info.get("name") or "").strip()
        if not name:
            continue
        row = known.get(cid)
        if row is None:
            # 库里没有这个群的任何消息，不建档案：
            # 接口能返回 1800+ 个客户群，全灌进去会把群列表塞满空群。
            others += 1
            continue
        if row["group_name"] and row["group_name"] != name:
            # 人工确认过的名字不覆盖，只提示差异
            print("  跳过（已有名字）：%s  已有=%s  接口=%s"
                  % (cid, row["group_name"], name))
            skipped += 1
            continue
        print("  回填 %s => %s（群主 %s，成员 %d）"
              % (cid, name, info.get("owner"), len(info.get("member_list") or [])))
        if APPLY:
            conn.execute("UPDATE supplier_groups SET group_name=?, source='wecom-api',"
                         " updated_at=datetime('now','localtime') WHERE roomid=?", (name, cid))
        updated += 1

    if APPLY:
        conn.commit()
    conn.close()

    print("\n结果：库里已有的群可回填 %d 个，跳过 %d 个；"
          "接口里但库里没消息的群 %d 个（不建档）%s"
          % (updated, skipped, others, "（已写入）" if APPLY else "（预览，加 --apply 写入）"))

    # 给没拿到的 roomid 一个清单，方便人工确认
    try:
        arch = sqlite3.connect(str(state_home() / "data" / "archive.db"))
        rooms = [r[0] for r in arch.execute(
            "SELECT roomid FROM messages WHERE roomid<>'' GROUP BY roomid")]
        arch.close()
    except Exception:
        rooms = []
    lack = [r for r in rooms if r not in set(chats)]
    if lack:
        print("\n接口覆盖不到的群（%d 个，多为内部群或别人建的客户群）：" % len(lack))
        for r in lack:
            row = known.get(r)
            print("  %s  当前名=%s" % (r, (row["group_name"] if row else "") or "(空)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
