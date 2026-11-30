# 豆包 → DeepSeek 工作同步说明

> ## 最新状态（2026-11-30，以此为准，下文 11-01 的内容仅作历史）
>
> - **抓取源已整体切到新版教务**：旧版 `jwxt.zhcpt.edu.cn` 的登录验证码从 2026-11-30 起彻底失效
>   （20 次 OCR 全错、人工识读也过不去），脚本当天改抓新版 API。
> - 新版前端 `https://jw.zhcpt.edu.cn/`，后端基址 `https://jw-api.zhcpt.edu.cn/api`，解析到校园内网 `192.168.66.92`，
>   只在 VPN 内可达（公网 113.106.111.4:443 仍超时）。
> - 登录：`POST /api/auth/login` JSON `{username,password}`，**无验证码**；拿 `data.userInfo.token`，
>   之后所有请求带请求头 **`ba-token: <token>`**（不是 Authorization: Bearer，错头会得到 code 303）。
> - 课表：`GET /api/teachingSchedule/classWeekTable?classCode=43030125301&dqz=<1..20>`，
>   `data` 是周课表 HTML（表头日期，单元格 div = 课程名/教师/教室，rowspan 表示连堂）。
>   20 周抓齐去重 = 138 个事件，与旧版一致（迁移无损）。
> - 当前脚本：`kb_update.py`（新版）；旧版实现留档 `kb_update_oldjwxt.py`（**已废弃，别改回 jwxt**）。
> - 首次迁移运行：检测到真实调课（11-30 16:00 电力电子 → 12-04 14:00），SEQUENCE=4，commit `3ac0052` 已推送。
> - 退出码口径不变（0/2/3/4/6/7），只是 4 现在是"新版 API 登录失败/抓取整体失败"，不再有验证码重试。
> - 环境细节（新版）：venv `C:\Users\Weeee\Documents\.kb-calendar-runtime`（requests/lxml/socks/PIL，已不再需要 ddddocr）；
>   VPN 容器仍是 `sangfor-vpn`（hagb/docker-easyconnect），隧道半死或认证冷却（`auth by password failed`，等 3~5 分钟再重启可恢复）。


## 一、总体状态
- 自动化链路已端到端跑通，定时任务「课表自动同步」运行中，**每天 07:30 同步一次**（cron `30 7 * * *`，时区 Asia/Shanghai，跑在本机 WEEEE-LAPTOP）。
- 逻辑不变：VPN 容器 → 登录教务系统（自动识别验证码）→ 抓 20 周课表 → 生成 calendar.ics → **仅当课表有变化才 commit & push**，无变化不提交。
- 今天（11-01）触发：首次执行 exit 3，重跑后成功，最终**课表无变化**。

## 二、豆包相对你交接时做的改动
1. **重写 run.bat（关键修复，现为纯 ASCII）**
   - 原因 A：豆包调度器执行时会话 PATH 被极度精简，`git`/`docker`/`cmd`/`where` 都不在 PATH。
   - 原因 B：曾给 run.bat 加中文注释，文件为 UTF-8 无 BOM，cmd 在中文系统按 GBK 解析导致命令损坏（一堆 "is not recognized"）。
   - 现状：开头显式 `set PATH` 预置 `C:\Windows\System32`、Docker bin、hermes git 完整路径；`chcp 65001` 放在 PATH 设置之后；优先用 DSH 自带 Python，最后执行 `kb_update.py --push %*`。
2. **新建 scheduled_run.ps1（备用，当前未启用）**：随机调度版（工作日 07:00–22:00、随机延迟 0–35 分钟、nextEligible 60–120 分钟阈值、写 logs/errors.log）。用户最后选择简单每日版，此脚本保留但定时任务不调用它。
3. **修改 .gitignore**：追加 `logs/` 和 `.scheduler_state.json`（原有 secrets.json、__pycache__、*.pyc）。
4. **定时任务**：最初随机轮询版（工作日 7–21 点）已停用，改为每天 07:30 一次。

## 三、关键路径与可执行文件（当前会话 PATH 不含，必须用完整路径或靠 run.bat 预置）
- 项目目录：`C:\Users\Weeee\Documents\AI_temp\kb-calendar`
- run.bat：`...\kb-calendar\run.bat`；主流程：`...\kb-calendar\kb_update.py`
- git：`C:\Users\Weeee\AppData\Local\hermes\git\cmd\git.exe`（2.54.0.windows.1）
- docker：`C:\Program Files\Docker\Docker\resources\bin\docker.exe`
- cmd：`C:\Windows\System32\cmd.exe`
- DSH Python（已装 ddddocr/requests/lxml/PIL）：`C:\Users\Weeee\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe`
- GitHub：`https://github.com/8764zui/kb-calendar`（origin 为 SSH `git@github.com:8764zui/kb-calendar.git`）
- 订阅地址：`https://raw.githubusercontent.com/8764zui/kb-calendar/main/calendar.ics`

## 四、退出码口径（沿用）
- 0 成功；2 缺 jw_pass；3 VPN 容器/隧道失败；4 登录失败（验证码 20 次没过或密码被改）。
- 注意：exit 3 时 ensure_container 会 `docker rm -f` 容器并返回 False，**本次不会自动重建**，需重新运行才走「首次创建容器」。
- 验证码常需 5–16 次重试、InsecureRequestWarning（自签证书 verify=False）都属正常过程，不是失败。

## 五、今天 11-01 事件细节
- 12:49 首次：容器虽 Up，但 tun0 90 秒内未就绪 → 脚本删除容器 → exit 3。
- 12:52 重跑：首次创建容器，隧道 `inet 10.0.0.1/32 tun0`；中途一次 SOCKS 到 192.168.66.199 的网络瞬断被重试消化；第 16 次验证码（oshq）登录成功；抓 20 周；139 个事件、课表无变化；`push: Everything up-to-date`；[OK]。
- 当前容器 `sangfor-vpn` 正常 Up，端口 `127.0.0.1:1080`、`127.0.0.1:8888` 映射正常。

## 六、约束与待办
- `secrets.json` 已被 gitignore，**禁止读取/回显/外发**；改密后自行编辑该文件，VPN 改密还需让脚本重建容器。
- 本地有未提交改动（`.gitignore`、`kb_update.py`、`run.bat` 为 M；`scheduled_run.ps1` 未跟踪），不影响自动同步——git_push 只 add calendar.ics 与 state 文件。日后要整理仓库需另行处理。
- 触发前提：本机开机且豆包客户端在线，否则当次跳过、次日补拉最新。
- raw URL 的 Content-Type 为 text/plain，Google 日历订阅可能失败，需开 GitHub Pages；iOS/macOS 日历可直接订阅。
- 不要手动 `docker rm` 或 git 操作（脚本已含自愈与推送）。
