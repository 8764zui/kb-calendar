# -*- coding: utf-8 -*-
r"""只读诊断：旧版教务系统(jwxt) vs 新版(jw/m) 是否可达。

用法（在 Medium 权限的 venv 里跑，需 Docker 容器 sangfor-vpn 已在运行）：
  & "C:\Users\Weeee\Documents\.kb-calendar-runtime\Scripts\python.exe" "C:\Users\Weeee\Documents\AI_temp\kb-calendar\diag_new_system.py"

不会修改任何文件，不会登录，不会碰 calendar.ics。
输出只有三行 [OK]/[FAIL] + 一句结论，便于弱模型直接照抄汇报。
"""
import sys
import warnings

import requests
from urllib3.exceptions import InsecureRequestWarning

warnings.simplefilter("ignore", InsecureRequestWarning)

PX = {"http": "socks5h://127.0.0.1:1080", "https": "socks5h://127.0.0.1:1080"}
OLD = "https://jwxt.zhcpt.edu.cn/"
NEW_PC = "https://jw.zhcpt.edu.cn/"
NEW_M = "https://m.zhcpt.edu.cn/"


def probe(url, timeout=10):
    try:
        r = requests.get(url, proxies=PX, verify=False, timeout=timeout, allow_redirects=True)
        return True, "HTTP %s %s" % (r.status_code, r.url)
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, str(e)[:90])


def main():
    ok_old, msg_old = probe(OLD, 15)
    print("[%s] 旧版 jwxt（当前抓取目标）%s -> %s" % ("OK" if ok_old else "FAIL", OLD, msg_old))

    ok_pc, msg_pc = probe(NEW_PC, 12)
    print("[%s] 新版 jw 电脑版 %s -> %s" % ("OK" if ok_pc else "FAIL", NEW_PC, msg_pc))

    ok_m, msg_m = probe(NEW_M, 12)
    print("[%s] 新版 m 手机版 %s -> %s" % ("OK" if ok_m else "FAIL", NEW_M, msg_m))

    if not ok_old and not ok_pc:
        verdict = "结论：新旧两套都不可达 —— 先按退出码 3/6 排查 VPN 隧道，别谈迁移。"
    elif ok_old and not ok_pc:
        verdict = "结论：旧版可用、新版不可达 —— 继续用旧版抓课表，暂不迁移。"
    elif ok_old and ok_pc:
        verdict = "结论：新旧都可达 —— 旧版照旧跑；是否迁移另开任务评估，不要直接改 BASE。"
    else:
        verdict = "结论：旧版不可达但新版可达 —— 先别改脚本，把诊断结果发给用户再决定迁移。"
    print(verdict)

    # 诊断脚本永远正常退出，避免被当成同步失败
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
