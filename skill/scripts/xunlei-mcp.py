#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
迅雷 MCP 客户端（SSE 传输，纯标准库）。

背景：迅雷的 MCP 是 `type: sse` 的云端服务。WorkBuddy 内置的 MCP 客户端
缓存 sessionId，会话一过期就报 `sse_session_not_found`，只能重启才恢复。
这个脚本每次调用自己 GET 一次 /sse 拿新 session，用完就断，不会卡住。

协议流程（MCP over SSE）：
    GET  <sse_url>                      → event: endpoint
                                          data: /models/message?sessionId=xxx&key=yyy
    POST <origin><endpoint>             → JSON-RPC 请求
    读 SSE 流                           → event: message + data:{jsonrpc...}

用法：
    xunlei-mcp.py device                      列出设备，输出 target
    xunlei-mcp.py check <url> [url...]        校验链接
    xunlei-mcp.py list <target>               列出任务
    xunlei-mcp.py create <target> <url> ...   创建任务
    xunlei-mcp.py pause  <target> <task_id>
    xunlei-mcp.py resume <target> <task_id>
    xunlei-mcp.py delete <target> <task_id>
    xunlei-mcp.py tools                       列出服务端工具

端点可用环境变量覆盖：XUNLEI_MCP_URL
退出码：0 成功；1 失败；2 参数错误
"""

import json
import os
import queue
import sys
import threading
import time
import urllib.parse
import urllib.request

DEFAULT_SSE = ("https://api-xmodels.xunlei.com/models/sse/"
               "18DzV87qmyKurc9UZQfoWGL824q2i3aP")

SSE_URL = os.environ.get("XUNLEI_MCP_URL") or DEFAULT_SSE


class XunleiMcp:
    """一条 SSE 会话；构造时建立流，拿到 endpoint 后才能发请求"""

    def __init__(self, sse_url=SSE_URL, timeout=25):
        self.sse_url = sse_url
        parts = urllib.parse.urlsplit(sse_url)
        self.origin = "%s://%s" % (parts.scheme, parts.netloc)
        self.timeout = timeout
        self.endpoint = None
        self._q = queue.Queue()
        self._ready = threading.Event()
        self._error = None
        self._id = 0

        t = threading.Thread(target=self._listen, daemon=True)
        t.start()
        if not self._ready.wait(timeout):
            raise TimeoutError("建立 SSE 流超时：%s" % (self._error or "无 endpoint 事件"))
        self._initialize()

    def _listen(self):
        try:
            req = urllib.request.Request(self.sse_url, headers={
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
            })
            with urllib.request.urlopen(req, timeout=600) as r:
                event = None
                for raw in r:
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data = line[5:].strip()
                        if event == "endpoint":
                            self.endpoint = data
                            self._ready.set()
                        elif event == "message":
                            try:
                                self._q.put(json.loads(data))
                            except ValueError:
                                pass
                        event = None
        except Exception as e:      # 连接断开时唤醒等待者
            self._error = str(e)
            self._ready.set()

    def _post(self, msg):
        if not self.endpoint:
            raise RuntimeError("SSE 未就绪")
        url = self.origin + self.endpoint
        body = json.dumps(msg).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json",
        })
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()

    def request(self, method, params=None, timeout=None):
        self._id += 1
        mid = self._id
        msg = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        self._post(msg)

        deadline = time.time() + (timeout or self.timeout)
        while time.time() < deadline:
            try:
                resp = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            if resp.get("id") != mid:
                continue          # 服务端主动推送的 ping 之类，丢掉
            if "error" in resp:
                raise RuntimeError("MCP 错误：%s" % json.dumps(resp["error"], ensure_ascii=False))
            return resp.get("result", {})
        raise TimeoutError("%s 无响应（%ss）" % (method, timeout or self.timeout))

    def _initialize(self):
        self.request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "xunlei-mcp-cli", "version": "1.0"},
        })
        # 通知服务端初始化完成（无 id，不等待响应）
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except Exception:
            pass

    # ---- 业务封装 ----

    def call_tool(self, name, args):
        res = self.request("tools/call", {"name": name, "arguments": args})
        # 迅雷的返回体是 content[0].text 里的 JSON 字符串
        content = res.get("content") or []
        if content and content[0].get("type") == "text":
            txt = content[0]["text"]
            try:
                return json.loads(txt)
            except ValueError:
                return txt
        return res


def out(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    argv = sys.argv[1:]
    if not argv:
        print(__doc__)
        sys.exit(2)

    cmd, rest = argv[0], argv[1:]

    try:
        if cmd == "tools":
            c = XunleiMcp()
            res = c.request("tools/list", {})
            for t in res.get("tools", []):
                print("- %s" % t.get("name"))
                desc = (t.get("description") or "").split("\n")[0]
                if desc:
                    print("    %s" % desc[:100])
            return

        if cmd == "device":
            c = XunleiMcp()
            data = c.call_tool("xunlei_download_list_device", {})
            out(data)
            devs = data.get("device") or []
            if devs:
                print("\n可用 target：")
                for d in devs:
                    print("  %-12s %s" % (d.get("name"), d.get("target")))
            return

        if cmd == "check":
            if not rest:
                print("用法：check <url> [url...]", file=sys.stderr); sys.exit(2)
            c = XunleiMcp()
            out(c.call_tool("xunlei_download_check_urls", {"urls": rest}))
            return

        if cmd == "list":
            if not rest:
                print("用法：list <target>", file=sys.stderr); sys.exit(2)
            c = XunleiMcp()
            out(c.call_tool("xunlei_download_list", {"target": rest[0]}))
            return

        if cmd == "create":
            if len(rest) < 2:
                print("用法：create <target> <url> [url...]", file=sys.stderr); sys.exit(2)
            c = XunleiMcp()
            out(c.call_tool("xunlei_download_create",
                            {"target": rest[0], "urls": rest[1:]}))
            return

        if cmd in ("pause", "resume", "delete"):
            if len(rest) < 2:
                print("用法：%s <target> <task_id>" % cmd, file=sys.stderr); sys.exit(2)
            action = {"pause": "pause", "resume": "running", "delete": "delete"}[cmd]
            c = XunleiMcp()
            out(c.call_tool("xunlei_download_operate",
                            {"target": rest[0], "task_id": rest[1], "action": action}))
            return

        print("未知命令：%s\n" % cmd, file=sys.stderr)
        print(__doc__)
        sys.exit(2)

    except Exception as e:
        print("失败：%s" % e, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
