# -*- coding: utf-8 -*-
"""一键更新课表 -> calendar.ics（新版智慧教务 jw-api）

流程：确保 VPN 容器 -> 等隧道 -> 校验域名 -> 登录新版 API -> 抓整学期每周班级课表
      -> 生成 ICS（内容无变化则不写文件）-> 可选 git 提交推送

新版系统事实（2026-11-30 首次接入时验证）：
- 前端 https://jw.zhcpt.edu.cn/ ，后端 API 基址 https://jw-api.zhcpt.edu.cn/api
- 登录 POST /auth/login {"username","password"}，无验证码（captchaOpenFlag=false）
  返回 data.userInfo.token，之后所有请求带请求头 ba-token: <token>
- 课表 GET /teachingSchedule/classWeekTable?classCode=<班级编码>&dqz=<第几周>
  返回 data 为整张周课表 HTML：表头是星期+日期，单元格 div 依次是 课程名/教师/教室，
  rowspan 表示连堂节数；20 周需逐个 dqz 抓（脚本按学期总周数循环）
- 后端只在校园网 192.168.66.92 提供服务，公网不可达，必须走 VPN
- 旧版 jwxt.zhcpt.edu.cn 验证码校验已失效（2026-11-30 起无法登录），本脚本不再使用

用法：
    python kb_update.py            # 只更新本地 calendar.ics
    python kb_update.py --push     # 有变化时顺带 git commit & push

凭据放在脚本同目录的 secrets.json（已在 .gitignore 中）：
    {"vpn_user":"...","vpn_pass":"...","jw_user":"...","jw_pass":"..."}
新版与旧版账号密码相同（学号 + 教务密码）。也可用环境变量 JW_PASS / JW_USER 覆盖。
"""
import io, os, sys, json, time, re, hashlib, datetime, subprocess
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
ICS = os.path.join(HERE, "calendar.ics")
SECRETS = os.path.join(HERE, "secrets.json")
# 新版后端 API（2026-11-30 起）：域名交给 socks5h 在容器内解析，换服务器 IP 不用改脚本
BASE = "https://jw-api.zhcpt.edu.cn/api"
API_HOST = "jw-api.zhcpt.edu.cn"
LOG_DIR = os.path.join(HERE, "logs")
RUN_STAMP = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
LOG_FILE = os.path.join(LOG_DIR, "run-%s.log" % RUN_STAMP)
SOCKS = "127.0.0.1:1080"
CONTAINER = "sangfor-vpn"
IMAGE = "hagb/docker-easyconnect:cli"
VPN_HOST = "sslvpn.zhcpt.edu.cn:44331"
CAMPUS_NET = "192.168.66.0/24"
CLS = "25光伏工程①"
DEFAULT_CLASS_CODE = "43030125301"   # 25光伏工程①，getUserInfo 拿不到时的兜底
TZID = "Asia/Shanghai"

_FAIL = object()   # get() 的“目标不可达”哨兵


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


def container_dns_ok():
    """隧道就绪 ≠ 能访问：EasyConnect 的本地 DNS 客户端（容器内 127.0.0.1）
    会失效，表现为 tun0 地址正常但域名解析 Temporary failure。
    必须用容器内 getent 实测域名，不能只看隧道地址。"""
    r = sh('docker exec %s sh -c "getent hosts %s 2>/dev/null"' % (CONTAINER, API_HOST))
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


# ---------------- 2. 抓课表（新版 jw-api） ----------------
def clean(t):
    return re.sub(r"\s+", " ", (t or "").replace("\xa0", " ")).strip()


def parse_week_events(html_text, LH):
    """把一张周课表 HTML 解析成事件列表（日期/起止时间/课程/教师/教室）。

    表格结构：第 0 行是「星期一2026-09-07 …」；之后每行首列是节次+时间；
    课程单元格用 rowspan 表示连堂，内部 div 依次是 课程名 / 教师 / 教室。
    """
    try:
        doc = LH.fromstring(html_text)
    except Exception:
        return []
    tables = doc.xpath("//table")
    if not tables:
        return []
    rows = tables[0].xpath(".//tr")
    if len(rows) < 2:
        return []

    dates = {}
    for i, td in enumerate(rows[0].xpath("./td|./th")):
        m = re.search(r"(\d{4}-\d{2}-\d{2})", td.text_content())
        if m:
            dates[i] = m.group(1)

    times = {}
    for r, tr in enumerate(rows[1:], start=1):
        tds = tr.xpath("./td|./th")
        if not tds:
            times[r] = None
            continue
        m = re.search(r"(\d{2}:\d{2})-(\d{2}:\d{2})", tds[0].text_content().replace(" ", ""))
        times[r] = (m.group(1), m.group(2)) if m else None

    # 记录每个单元格首次出现的行与起始列（rowspan 会让同一 td 出现在多行）
    cells = {}
    for r, tr in enumerate(rows[1:], start=1):
        col = 0
        for td in tr.xpath("./td|./th"):
            occupied = False
            while True:
                occupied = any(v[1] == col and v[0] <= r <= v[0] + int(v[2].get("rowspan") or 1) - 1
                               for v in cells.values())
                if not occupied:
                    break
                col += 1
            if id(td) not in cells:
                cells[id(td)] = (r, col, td)
            col += int(td.get("colspan") or 1)

    evs = []
    for rmin, c, td in cells.values():
        date = dates.get(c)
        if not date:
            continue
        rs = int(td.get("rowspan") or 1)
        t_start = times.get(rmin)
        t_end = times.get(rmin + rs - 1)
        if not t_start or not t_end:
            continue
        for blk in td.xpath("./div"):
            divs = blk.xpath("./div")
            if divs:
                name = clean(divs[0].text_content())
                teacher = clean(divs[1].text_content()) if len(divs) > 1 else ""
                room = clean(divs[2].text_content()) if len(divs) > 2 else ""
            else:
                name = clean(blk.text_content())
                teacher = ""
                room = ""
            if not name:
                continue
            evs.append({"date": date, "start": t_start[0], "end": t_end[1],
                        "course": name, "teacher": teacher, "room": room})
    return evs


def fetch_all(sec):
    import requests
    import urllib3
    from lxml import html as LH
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)  # 私有证书属预期，不刷屏

    s = requests.Session()
    s.proxies = {"http": "socks5h://" + SOCKS, "https": "socks5h://" + SOCKS}
    s.verify = False

    H = {}
    ctx = {"net_fail": 0}

    def login():
        try:
            r = s.post(BASE + "/auth/login",
                       json={"username": sec["jw_user"], "password": sec["jw_pass"]}, timeout=40)
            ctx["net_fail"] = 0
        except Exception as e:
            log("登录请求异常: %s" % str(e)[:120])
            return False
        try:
            j = r.json()
        except Exception:
            log("登录响应不是 JSON: %s" % r.text[:120])
            return False
        if j.get("code") != 1:
            log("登录失败：%s" % str(j.get("msg"))[:100])
            return False
        d = j.get("data") or {}
        tok = (d.get("userInfo") or {}).get("token")
        if not tok:
            log("登录响应缺少 token")
            return False
        H["ba-token"] = tok
        log("登录成功（%s）" % ((d.get("userInfo") or {}).get("username") or sec["jw_user"]))
        return True

    def get(path, params=None):
        """GET API，返回 data 字段；网络连续失败返回 _FAIL，业务失败返回 None。"""
        for _ in range(2):
            try:
                r = s.get(BASE + path, headers=H, params=params, timeout=40)
                ctx["net_fail"] = 0
            except Exception as e:
                ctx["net_fail"] += 1
                detail = str(e)[:150]
                log("网络异常(%d/5): %s" % (ctx["net_fail"], detail))
                if "resolve" in detail.lower() or "getaddrinfo" in detail.lower():
                    log("   -> 属域名解析失败（容器 DNS 未生效，脚本下次运行会自愈）")
                add_route()
                if ctx["net_fail"] >= 5:
                    log("!! 连续 5 次网络异常，目标不可达（隧道/DNS/对端问题），提前终止")
                    return _FAIL
                time.sleep(2)
                continue
            try:
                j = r.json()
            except Exception:
                log("响应不是 JSON: %s" % r.text[:120])
                return None
            if j.get("code") == 303:
                log("登录态失效，重新登录")
                if not login():
                    return None
                continue
            return j.get("data")
        return None

    if not login():
        return None

    info = get("/auth/getUserInfo") or {}
    ui = (info or {}).get("userInfo") or {}
    class_code = ui.get("classCode") or DEFAULT_CLASS_CODE
    log("班级：%s（%s）" % (ui.get("className") or CLS, class_code))

    sem = get("/system/get_semester_select") or {}
    weeks_n = 20
    try:
        weeks_n = int(sem.get("dqxqzs") or 20)
    except Exception:
        pass
    log("学期：%s（%s ~ %s），周数 %d"
        % (sem.get("default") or "?", sem.get("kxsj") or "?", sem.get("jssj") or "?", weeks_n))

    raw = {}
    ok_weeks = 0
    for w in range(1, weeks_n + 1):
        data = None
        for _ in range(2):
            data = get("/teachingSchedule/classWeekTable", {"classCode": class_code, "dqz": w})
            if data is _FAIL:
                return "unreachable"
            if isinstance(data, str) and data.strip():
                break
            time.sleep(1)
        if not isinstance(data, str) or not data.strip():
            log("第 %d 周课表抓取失败（跳过）" % w)
            continue
        ok_weeks += 1
        for e in parse_week_events(data, LH):
            raw[(e["date"], e["start"], e["end"], e["course"], e["teacher"], e["room"])] = True

    log("已抓取 %d/%d 周课表，去重后 %d 个事件" % (ok_weeks, weeks_n, len(raw)))
    if ok_weeks < weeks_n:
        log("!! 有 %d 周没抓到，本次结果可能不完整" % (weeks_n - ok_weeks))
    if ok_weeks == 0:
        return None
    if ok_weeks < 2:
        log("!! 抓到的事件过少，怀疑接口异常")
    events = []
    for (date, t1, t2, course, teacher, room) in sorted(raw):
        events.append({
            "uid": hashlib.md5(("%s|%s|%s" % (date, t1, course)).encode()).hexdigest(),
            "date": date, "start": t1, "end": t2,
            "course": course, "teacher": teacher, "room": room,
        })
    return events


# ---------------- 3. ICS ----------------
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
    events = fetch_all(sec)
    if events == "unreachable":
        return 6
    if not events:
        return 4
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
