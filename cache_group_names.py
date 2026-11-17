"""把企微全部客户群的「chat_id → 群名」缓存成本地对照表。

为什么要缓存：groupchat/list 只返回 chat_id，名字要逐个 get（每次一个请求）。
1869 个群逐个拉大约 5~6 分钟，缓存后前端/脚本都能直接查，不用反复拉。

输出：D:/ds/runtime/app/data/wecom_group_names.json
    {"fetched_at": "...", "groups": {"<chat_id>": {"name": "...", "owner": "...", "members": 10}}}
支持断点续跑：已缓存的 chat_id 跳过。
"""
from __future__ import annotations

from agent.local_paths import state_home

import json
import os
import sys
import time
import urllib.parse
import urllib.request

os.environ.setdefault("AGENT_HOME", str(state_home()))


from agent.config import load_settings  # noqa: E402

API = "https://qyapi.weixin.qq.com/cgi-bin"
OUT = str(state_home() / "data" / "wecom_group_names.json")


def _get(url: str, params: dict) -> dict:
    with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(params)}", timeout=25) as r:
        return json.loads(r.read().decode("utf-8"))


def _post(url: str, payload: dict, token: str) -> dict:
    req = urllib.request.Request(
        f"{url}?access_token={token}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    corp = load_settings().credentials.get("wecom_outbound") or {}
    corpid, secret = str(corp.get("corpid") or ""), str(corp.get("secret") or "")
    tok = _get(f"{API}/gettoken", {"corpid": corpid, "corpsecret": secret})
    if tok.get("errcode") != 0:
        print("gettoken 失败:", tok.get("errmsg"))
        return 1
    access = tok["access_token"]

    cache = {"fetched_at": "", "groups": {}}
    if os.path.exists(OUT):
        try:
            cache = json.load(open(OUT, encoding="utf-8"))
            cache.setdefault("groups", {})
        except Exception:
            pass
    done = cache["groups"]

    # 全量 chat_id
    ids: list[str] = []
    cursor = ""
    while True:
        body = {"limit": 1000, "status_filter": 0}
        if cursor:
            body["cursor"] = cursor
        res = _post(f"{API}/externalcontact/groupchat/list", body, access)
        if res.get("errcode") != 0:
            print("list 失败:", res.get("errcode"), res.get("errmsg"))
            break
        ids.extend(x.get("chat_id") for x in (res.get("group_chat_list") or []))
        cursor = res.get("next_cursor") or ""
        if not cursor:
            break
    print("客户群总数:", len(ids), " 已缓存:", len(done))

    todo = [c for c in ids if c not in done]
    print("待拉取:", len(todo))
    fail = 0
    for i, cid in enumerate(todo, 1):
        try:
            d = _post(f"{API}/externalcontact/groupchat/get",
                      {"chat_id": cid, "need_name": 1}, access)
            info = d.get("group_chat") or {}
            done[cid] = {
                "name": str(info.get("name") or "").strip(),
                "owner": str(info.get("owner") or "").strip(),
                "members": len(info.get("member_list") or []),
            }
        except Exception as exc:  # noqa: BLE001
            fail += 1
            print("  失败 %s: %s" % (cid, str(exc)[:60]))
        if i % 100 == 0:
            cache["groups"] = done
            cache["fetched_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            json.dump(cache, open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
            print("  进度 %d/%d" % (i, len(todo)))
        time.sleep(0.08)

    cache["groups"] = done
    cache["fetched_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    json.dump(cache, open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
    print("完成：缓存 %d 个群名，失败 %d 个 → %s" % (len(done), fail, OUT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
