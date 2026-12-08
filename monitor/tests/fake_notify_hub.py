"""假的 notify-hub 命令：测 notify_hub 推送用，不联网，也不碰你真的 ~/.notify-hub。

只模仿用到的几种调用：notify-hub version、notify-hub send … --body - … [--json] -- 标题、notify-hub reactions --json -- id…
行为由环境变量控制：
- FAKE_NOTIFY_HUB_MODE：ok（默认）| down（重试完还是连不上 Lark，退出码 1）| bad（参数不对，退出码 2）| slow
- FAKE_NOTIFY_HUB_VERSION：notify-hub version 报的版本，默认 0.4.0；0.3.x 时不认 --json 和 reactions（像旧版那样退出码 2）
- FAKE_NOTIFY_HUB_LOG：每次 send 追加一行 JSON（参数、标准输入），给测试检查
- FAKE_NOTIFY_HUB_REACTIONS：reactions 返回的 JSON（{消息 id: {"reactions": [...]}}），没列的 id 返回空列表；
  写成 "denied" 就像没开权限那样每条都报错、退出码 1
发出去的消息 id 是 om_1、om_2……（按 FAKE_NOTIFY_HUB_LOG 里已有的行数编号）
"""
import json
import os
import sys
import time


def main() -> int:
    args = sys.argv[1:]
    version = os.environ.get("FAKE_NOTIFY_HUB_VERSION", "0.4.0")
    old = version.startswith(("0.1.", "0.2.", "0.3."))
    if args == ["version"]:
        print(f"notify-hub {version}")
        return 0
    if args and args[0] == "reactions":
        if old:
            print("Usage: notify-hub [OPTIONS] COMMAND [ARGS]...\nError: No such command 'reactions'.", file=sys.stderr)
            return 2
        ids = [a for a in args[1:] if a not in ("--json", "--")]
        spec = os.environ.get("FAKE_NOTIFY_HUB_REACTIONS", "{}")
        if spec == "denied":
            print(json.dumps({i: {"error": "读取表情回应失败：HTTP 400 code=99991672 没有权限"} for i in ids}, ensure_ascii=False))
            return 1
        table = json.loads(spec)
        print(json.dumps({i: table.get(i, {"reactions": []}) for i in ids}, ensure_ascii=False))
        return 0
    if old and "--json" in args:
        print("Usage: notify-hub send [OPTIONS] TITLE\nTry 'notify-hub send --help' for help.\n\nError: No such option: --json", file=sys.stderr)
        return 2
    body = sys.stdin.read()
    log = os.environ.get("FAKE_NOTIFY_HUB_LOG")
    count = 0
    if log:
        if os.path.exists(log):
            with open(log, encoding="utf-8") as fh:
                count = sum(1 for _ in fh)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"args": args, "body": body}, ensure_ascii=False) + "\n")
    mode = os.environ.get("FAKE_NOTIFY_HUB_MODE", "ok")
    if mode == "slow":
        time.sleep(10)
    if mode == "bad":
        print("❌ 级别只能是 urgent 或 normal，不是 'loud'", file=sys.stderr)
        return 2
    if mode == "down":
        print("❌ 没发出去：发送消息：连不上 Lark（ConnectError）", file=sys.stderr)
        return 1
    if "--json" in args:
        print(json.dumps({"ok": True, "message_id": f"om_{count + 1}", "attempts": 1}))
    else:
        print("✅ 已推送")
    return 0


if __name__ == "__main__":
    sys.exit(main())
