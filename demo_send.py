"""往本地接收端发几条模拟群消息。用 Python 发而不是 curl：Windows 下 curl 传中文会变成 GBK 乱码。"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

PORT = os.environ.get("NOTICEHUB_PORT", "9765")
TOKEN = os.environ.get("NOTICEHUB_TOKEN", "")
GROUP = int(os.environ.get("DEMO_GROUP", "10001"))


def send(message_id: int, text: str, name: str, group: int = GROUP, token: str = TOKEN) -> None:
    payload = {
        "post_type": "message", "message_type": "group", "self_id": 1, "user_id": 20000 + message_id % 100,
        "group_id": group, "message_id": message_id, "time": int(time.time()),
        "sender": {"card": name}, "message": [{"type": "text", "data": {"text": text}}],
    }
    request = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/onebot/event?access_token={token}",
        data=json.dumps(payload).encode("utf-8"),  # 默认 ensure_ascii=True，纯 ASCII 字节
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            print(response.status, response.read().decode("utf-8"), "<-", text[:20])
    except urllib.error.HTTPError as error:
        print(error.code, error.read().decode("utf-8"), "<-", text[:20])


if __name__ == "__main__":
    if not TOKEN:
        sys.exit("先设置 NOTICEHUB_TOKEN")
    send(1, "【紧急通知】请全体同学务必于明天18:00前提交奖学金申请表到学院办公室,逾期不候。", "辅导员王老师")
    send(2, "哈哈中午吃啥", "小明")
    send(3, "各位同学请于本周五前在学习通完成《高等数学》第三章作业提交。", "课代表")
    send(4, "收到", "小红")
    send(7, "周三下午老师在302开班会，别迟到", "班长")  # 规则认不出来，大模型能认出
    send(1, "【紧急通知】请全体同学务必于明天18:00前提交奖学金申请表到学院办公室,逾期不候。", "辅导员王老师")  # 重复
    send(5, "请今天提交材料", "路人", group=99999)  # 白名单外
    send(6, "请今天提交材料", "辅导员", token="wrong")  # 错 token
