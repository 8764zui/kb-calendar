# -*- coding: utf-8 -*-
"""一键更新课表 -> calendar.ics

流程：确保 VPN 容器 -> 等隧道 -> 补内网路由 -> 登录教务系统 -> 抓 20 周
      -> 生成 ICS（内容无变化则不写文件）-> 可选 git 提交推送

用法：
    python kb_update.py            # 只更新本地 calendar.ics
    python kb_update.py --push     # 有变化时顺带 git commit & push

凭据放在脚本同目录的 secrets.json（已在 .gitignore 中）：
    {"vpn_user":"...","vpn_pass":"...","jw_user":"...","jw_pass":"..."}
也可用环境变量 JW_PASS / JW_USER 覆盖。
"""
import io, os, sys, json, time, re, hashlib, datetime, subprocess
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
ICS = os.path.join(HERE, "calendar.ics")
SECRETS = os.path.join(HERE, "secrets.json")
# 用域名而不是写死 IP：socks5h 会在 VPN 容器内解析，学校换服务器 IP 也不用改脚本。
# （2026-11-18：旧 IP 192.168.66.199 已失效，jwxt.zhcpt.edu.cn 才是教务系统）
BASE = "https://jwxt.zhcpt.edu.cn"
LOG_DIR = os.path.join(HERE, "logs")
RUN_STAMP = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
LOG_FILE = os.path.join(LOG_DIR, "run-%s.log" % RUN_STAMP)
SOCKS = "127.0.0.1:1080"
CONTAINER = "sangfor-vpn"
IMAGE = "hagb/docker-easyconnect:cli"
VPN_HOST = "sslvpn.zhcpt.edu.cn:44331"
CAMPUS_NET = "192.168.66.0/24"
CLS = "25光伏工程①"
KB_PATH = ("/studentportal.php/Jxxx/xskbxx/optype/2/xn/2026-2027/xq/1/dqz/%s"
           "/sybmdmstr/4655,4846,5121,5667,43030125301/bjmc/" + CLS)
WEEK1_MONDAY = datetime.date(2026, 9, 7)
TZID = "Asia/Shanghai"


def log(*a):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"),
                        " ".join(str(x) for x in a))
    print(line, flush=True)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def sh(cmd, **kw):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", **kw)


def load_secrets():
    s = {}
    if os.path.exists(SECRETS):
        s = json.load(open(SECRETS, encoding="utf-8-sig"))
    s.setdefault("vpn_user", "24430301050")
    s.setdefault("vpn_pass", os.environ.get("EC_PASS", ""))
    s.setdefault("jw_user", os.environ.get("JW_USER", "24430301050"))
    s.setdefault("jw_pass", os.environ.get("JW_PASS", ""))
    return s


# ---------------- 1. VPN 容器 ----------------
def docker_ok():
    try:
        r = sh("docker info --format {{.ServerVersion}}", timeout=20)
        return r.returncode == 0 and bool((r.stdout or "").strip())
    except Exception:
        return False


def ensure_docker():
    """Docker 引擎不在就尝试拉起 Docker Desktop（autoStart 只在登录时触发，崩溃不自愈）。"""
    if docker_ok():
        return True
    log("Docker 引擎不可用，尝试启动 Docker Desktop")
    exe = r"C:\Program Files\Docker\Docker\Docker Desktop.exe"
    if os.path.exists(exe):
        try:
            subprocess.Popen([exe], close_fds=True)
        except Exception as e:
            log("启动 Docker Desktop 失败: %r" % e)
    for _ in range(40):
        time.sleep(6)
        if docker_ok():
            log("Docker 引擎已恢复")
            return True
    log("!! Docker 引擎 240 秒内未恢复（若引擎死锁需人工重启 Docker Desktop）")
    return False


def tunnel_addr():
    r = sh('docker exec %s sh -c "ip -4 a show tun0 2>/dev/null"' % CONTAINER)
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", r.stdout or "")
    return m.group(1) if m else None


def add_route():
    # replace 幂等；EasyConnect 真正建链时会 flush 手工路由，网络异常时需重新补
    sh('docker exec %s sh -c "ip route replace %s dev tun0 2>/dev/null; true"'
       % (CONTAINER, CAMPUS_NET))


def wait_tunnel(seconds):
    """等真实隧道地址。10.0.0.1/32 是 EasyConnect 占位地址（可持续 1~2 分钟），
    只有变成 10.20.24.x 才算建链完成，不能一见 inet 就判就绪。"""
    deadline = time.time() + seconds
    while time.time() < deadline:
        ip = tunnel_addr()
        if ip and ip != "10.0.0.1":
            log("隧道就绪: tun0 %s" % ip)
            add_route()
            return True
        time.sleep(3)
    return False


def target_host():
    return BASE.split("://")[-1].split("/")[0]


def container_dns_ok():
    """隧道就绪 ≠ 能访问：EasyConnect 的本地 DNS 客户端（容器内 127.0.0.1）
    会失效，表现为 tun0 地址正常但域名解析 Temporary failure。
    必须用容器内 getent 实测域名，不能只看隧道地址。"""
    r = sh('docker exec %s sh -c "getent hosts %s 2>/dev/null"' % (CONTAINER, target_host()))
    return bool((r.stdout or "").strip())


def ensure_network(sec):
    """隧道就绪后再验证域名解析：解析失败先重启容器（最快且不动镜像），
    仍失败再重建；全失败返回 False（判定为校园 VPN 会话/账号异常）。"""
    if container_dns_ok():
        log("域名解析正常")
        return True
    log("!! 隧道已就绪但容器内域名解析失败，重启容器以重建 VPN 会话与 DNS")
    sh("docker restart %s" % CONTAINER)
    if wait_tunnel(240) and container_dns_ok():
        log("重启后域名解析恢复正常")
        return True
    log("!! 重启后解析仍失败，重建容器再试一次")
    sh("docker rm -f %s" % CONTAINER)
    create_container(sec)
    if wait_tunnel(240) and container_dns_ok():
        log("重建后域名解析恢复正常")
        return True
    log("!! 域名解析持续失败：多半是校园 VPN 会话异常或账号问题，需人工检查")
    return False


def create_container(sec):
    sh(("docker run -d --name %s --device /dev/net/tun --cap-add NET_ADMIN "
        "-p 127.0.0.1:1080:1080 -p 127.0.0.1:8888:8888 "
        "-e EC_VER=7.6.8 -e CLI_OPTS=\"-d %s -t pwd -u %s -p %s\" "
        "--restart unless-stopped %s")
       % (CONTAINER, VPN_HOST, sec["vpn_user"], sec["vpn_pass"], IMAGE))


def ensure_container(sec):
    r = sh('docker ps -a --filter name=%s --format "{{.Status}}"' % CONTAINER)
    status = (r.stdout or "").strip()
    if status.startswith("Up"):
        log("容器已在运行")
    elif status:
        log("启动已有容器")
        sh("docker start %s" % CONTAINER)
    else:
        log("首次创建容器")
        create_container(sec)

    if wait_tunnel(240):
        return True

    # 同一次运行内重建一次（旧版删除后直接退出，需要人再跑一遍）
    log("!! 隧道 240 秒未就绪，重建容器再试一次")
    sh("docker rm -f %s" % CONTAINER)
    create_container(sec)
    if wait_tunnel(240):
        return True
    log("!! 重建后隧道仍未就绪，放弃（详见容器日志 docker logs %s）" % CONTAINER)
    sh("docker rm -f %s" % CONTAINER)
    return False


# ---------------- 2. 抓课表 ----------------
def ocr_solve(requests_mod, engines, sess, url):
    r = sess.get(url, timeout=30)
    im = __import__("PIL.Image", fromlist=["Image"]).open(io.BytesIO(r.content)).convert("RGB")
    import numpy as np
    from PIL import Image, ImageFilter, ImageEnhance
    arr = np.array(im).astype(int)
    b = Image.fromarray(np.where(arr.mean(axis=2) < 120, 0, 255).astype("uint8"))
    cands = []
    for v in (im, b):
        for sc in (2, 3):
            big = v.resize((v.width * sc, v.height * sc), Image.LANCZOS)
            big = ImageEnhance.Contrast(big).enhance(1.5)
            buf = io.BytesIO(); big.save(buf, format="PNG")
            for eng in engines:
                try:
                    t = "".join(c for c in str(eng.classification(buf.getvalue())) if 32 <= ord(c) < 127)
                except Exception:
                    t = ""
                if len(t) == 4 and t not in cands:
                    cands.append(t)
    return cands


def fetch_all(sec):
    import requests, ddddocr
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)  # 私有证书属预期，不刷屏
    from lxml import html as LH
    ocr = ddddocr.DdddOcr(show_ad=False)
    try:
        ocr_beta = ddddocr.DdddOcr(show_ad=False, beta=True)
    except Exception:
        ocr_beta = None
    engines = [e for e in (ocr, ocr_beta) if e]
    s = requests.Session()
    s.proxies = {"http": "socks5h://" + SOCKS, "https": "socks5h://" + SOCKS}
    s.verify = False

    md5 = hashlib.md5(sec["jw_pass"].encode()).hexdigest()
    logged = False
    net_fail = 0
    for i in range(1, 21):
        try:
            s.get(BASE + "/studentportal.php", timeout=30)
            net_fail = 0
            ts = int(time.time() * 1000)
            cands = ocr_solve(requests, engines, s, BASE + "/studentportal.php/Public/verify/%d" % ts)
            log("第 %d 次 候选=%s" % (i, cands))
            if not cands:
                continue
            rd = s.post(BASE + "/studentportal.php/Index/checkLogin",
                        data={"logintype": "xsxh", "xsxh": sec["jw_user"],
                              "dlmm": md5, "yzm": cands[0]}, timeout=40)
            txt = rd.text
            log("   -> %s" % txt[:100])
            if '"status":1' in txt:
                log("登录成功（验证码 %s）" % cands[0])
                logged = True
                break
            if '"code":3' not in txt:
                log("登录失败：%s" % txt[:120])
                return None
        except Exception as e:
            net_fail += 1
            detail = str(e)[:150]
            log("网络异常(%d/5): %s" % (net_fail, detail))
            if "resolve" in detail.lower() or "getaddrinfo" in detail.lower():
                log("   -> 属域名解析失败，容器 DNS 未生效（脚本会在下次运行开头自愈）")
            add_route()  # EasyConnect 建链/重连可能 flush 掉手工路由，补一次
            if net_fail >= 5:
                log("!! 连续 5 次网络异常，目标不可达（隧道/DNS/对端问题），提前终止")
                return "unreachable"
            time.sleep(2)
    if not logged:
        log("验证码重试上限，登录失败")
        return None

    def clean(t):
        return re.sub(r"\s+", " ", (t or "").replace("\xa0", " ")).strip()

    def parse(html_text):
        doc = LH.fromstring(html_text)
        tabs = doc.xpath("//table")
        if not tabs:
            return None
        grid = {}
        for ri, tr in enumerate(tabs[0].xpath(".//tr")):
            ci = 0
            for td in tr.xpath("./td|./th"):
                while (ri, ci) in grid:
                    ci += 1
                rs = int(td.get("rowspan") or 1)
                cs = int(td.get("colspan") or 1)
                if ri == 0 or ci == 0:
                    lab = " ".join(x.strip() for x in td.text_content().replace("\xa0", " ").split("\n") if x.strip())
                    val = ("L", lab)
                else:
                    out = []
                    for d in td.xpath(".//div[@title]"):
                        parts = [clean(x) for x in (d.get("title") or "").split("\n") if clean(x)]
                        if parts:
                            out.append(parts)
                    val = ("C", out)
                for dr in range(rs):
                    for dc in range(cs):
                        grid[(ri + dr, ci + dc)] = val
                ci += cs
        mr = max(k[0] for k in grid) + 1
        mc = max(k[1] for k in grid) + 1
        return [[grid.get((r, c), ("C", [])) for c in range(mc)] for r in range(mr)]

    weeks = {}
    for w in range(1, 21):
        url = BASE + quote(KB_PATH % w, safe="/,()")
        r = s.get(url, timeout=30)
        r.encoding = "utf-8"
        weeks[w] = parse(r.text)
    log("已抓取 20 周课表")
    return weeks


# ---------------- 3. ICS ----------------
def parse_period(label):
    m = re.search(r"(\d{2}:\d{2})-(\d{2}:\d{2})", label or "")
    t1, t2 = (m.group(1), m.group(2)) if m else (None, None)
    n = re.search(r"第(\d+)节", label or "")
    idx = int(n.group(1)) if n else None
    return idx, t1, t2


def build_events(weeks):
    ev = []
    for w in range(1, 21):
        g = weeks.get(w) or weeks.get(str(w))
        if not g:
            continue
        for c in range(1, len(g[0])):
            r = 1
            while r < len(g):
                cell = g[r][c][1]
                if not cell:
                    r += 1
                    continue
                parts = cell[0]
                r0 = r
                while r + 1 < len(g) and g[r + 1][c][1] and g[r + 1][c][1][0] == parts:
                    r += 1
                r1 = r
                r += 1
                _, t1, _ = parse_period(g[r0][0][1])
                _, _, t2 = parse_period(g[r1][0][1])
                if not t1 or not t2:
                    continue
                day = WEEK1_MONDAY + datetime.timedelta(days=(w - 1) * 7 + (c - 1))
                ev.append({
                    "uid": hashlib.md5(("%s|%s|%s" % (day, t1, parts[0])).encode()).hexdigest(),
                    "date": day.isoformat(), "start": t1, "end": t2,
                    "course": parts[0] if parts else "",
                    "teacher": parts[1] if len(parts) > 1 else "",
                    "room": parts[2] if len(parts) > 2 else "",
                })
    ev.sort(key=lambda e: (e["date"], e["start"], e["course"]))
    return ev


def esc(t):
    return (t or "").replace("\\", "\\\\").replace(";", r"\;").replace(",", r"\,").replace("\n", r"\n")


def fold(line):
    b = line.encode("utf-8")
    if len(b) <= 75:
        return line
    out, cur = [], b""
    for ch in line:
        cb = ch.encode("utf-8")
        if len(cur) + len(cb) > 74:
            out.append(cur.decode("utf-8")); cur = b""
        cur += cb
    out.append(cur.decode("utf-8"))
    return "\r\n ".join(out)


def render(events, seq):
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    L = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//zhcpt-kb//course calendar//CN",
         "CALSCALE:GREGORIAN", "METHOD:PUBLISH", "X-WR-CALNAME:我的课表",
         "X-WR-TIMEZONE:" + TZID, "BEGIN:VTIMEZONE", "TZID:" + TZID, "BEGIN:STANDARD",
         "DTSTART:19700101T000000", "TZOFFSETFROM:+0800", "TZOFFSETTO:+0800",
         "TZNAME:CST", "END:STANDARD", "END:VTIMEZONE"]
    for e in events:
        d = e["date"].replace("-", "")
        L += ["BEGIN:VEVENT", "UID:%s@zhcpt-kb" % e["uid"], "DTSTAMP:" + now,
              "DTSTART;TZID=%s:%sT%s00" % (TZID, d, e["start"].replace(":", "")),
              "DTEND;TZID=%s:%sT%s00" % (TZID, d, e["end"].replace(":", "")),
              "SUMMARY:" + esc(e["course"]), "LOCATION:" + esc(e["room"]),
              "DESCRIPTION:" + esc("教师：" + e["teacher"]),
              "SEQUENCE:%d" % seq, "STATUS:CONFIRMED", "TRANSP:OPAQUE", "END:VEVENT"]
    L.append("END:VCALENDAR")
    return "\r\n".join(fold(x) for x in L) + "\r\n"


def write_ics(events):
    state = ICS + ".state.json"
    sig = hashlib.sha256(json.dumps(
        [(e["uid"], e["date"], e["start"], e["end"], e["course"], e["teacher"], e["room"]) for e in events],
        ensure_ascii=False).encode()).hexdigest()
    old = None
    if os.path.exists(state):
        try:
            old = json.load(open(state, encoding="utf-8"))
        except Exception:
            old = None
    if old and old.get("sig") == sig and os.path.exists(ICS):
        log("课表无变化（%d 个事件），不写文件" % len(events))
        return False
    seq = (old.get("seq", 0) + 1) if old else 0
    open(ICS, "w", encoding="utf-8", newline="").write(render(events, seq))
    json.dump({"sig": sig, "seq": seq, "count": len(events),
               "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
              open(state, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    log("已写入 calendar.ics：%d 个事件，SEQUENCE=%d" % (len(events), seq))
    return True


def git_push():
    """提交（若有改动）并推送（若有未推送的提交）。

    每次都调用：即使本次课表没变，也会把上次「提交成功但推送失败」的提交补推上去。
    """
    r = sh("git rev-parse --is-inside-work-tree", cwd=HERE)
    if "true" not in (r.stdout or ""):
        log("不在 git 仓库，跳过推送")
        return
    sh("git add calendar.ics calendar.ics.state.json", cwd=HERE)
    diff = sh("git diff --cached --quiet", cwd=HERE)
    if diff.returncode != 0:
        r = sh('git commit -m "chore: 更新课表 %s"' % datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
               cwd=HERE)
        log("commit:", (r.stdout or r.stderr or "").strip()[:120])
    else:
        log("本次无待提交改动")
    r = sh("git push", cwd=HERE)
    out = ((r.stdout or "") + (r.stderr or "")).strip()
    log("push:", out[:200] or "(无输出)")
    if r.returncode != 0:
        log("!! push 失败，本地提交已保留，下次运行会自动重试")


def prune_logs(keep=30):
    try:
        files = sorted(f for f in os.listdir(LOG_DIR)
                       if f.startswith("run-") and f.endswith(".log"))
        for f in files[:-keep] if len(files) > keep else []:
            os.remove(os.path.join(LOG_DIR, f))
    except Exception:
        pass


def run():
    sec = load_secrets()
    if not sec["jw_pass"]:
        log("缺少 jw_pass，请在 secrets.json 中配置"); return 2
    if not ensure_docker():
        return 7
    if not ensure_container(sec):
        return 3
    if not ensure_network(sec):
        return 6
    weeks = fetch_all(sec)
    if weeks == "unreachable":
        return 6
    if not weeks:
        return 4
    events = build_events(weeks)
    write_ics(events)
    if "--push" in sys.argv:
        git_push()
    return 0


def main():
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        prune_logs()
    except Exception:
        pass
    log("=== 课表同步开始（日志: %s）===" % LOG_FILE)
    code = 1
    try:
        code = run()
    except Exception as e:
        log("!! 未捕获异常: %r" % e)
        code = 1
    finally:
        # 标准化结果落盘：弱模型/定时任务只需读 last_run.json 即知成败
        try:
            json.dump({"time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                       "exit_code": code, "log": LOG_FILE},
                      open(os.path.join(HERE, "last_run.json"), "w", encoding="utf-8"),
                      ensure_ascii=False, indent=2)
        except Exception:
            pass
    return code


if __name__ == "__main__":
    sys.exit(main())
