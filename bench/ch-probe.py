#!/usr/bin/env python3
"""ClickHouse 26.9 全文检索实测（修正版）。"""
import json
import subprocess
import time

CS = "/home/radxa/bench/ch.bin"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]


def ch(q, timeout=3600):
    r = subprocess.run([CS, "client", "--query", q],
                       capture_output=True, text=True, timeout=timeout)
    return r.stdout.strip(), r.stderr.strip()


out, err = ch("SELECT name FROM system.tokenizers")
print("可用 tokenizer:", out.replace("\n", ", ") if out else err[:200])
