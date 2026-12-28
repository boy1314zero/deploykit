# DeployKit

[![CI](https://github.com/boy1314zero/deploykit/actions/workflows/ci.yml/badge.svg)](https://github.com/boy1314zero/deploykit/actions/workflows/ci.yml)

服务器快速部署 + 部署后基础端口防护复查工具。提供**命令行**（`deploy.py`）和**图形界面**（`deploy_gui.py`，本地 Web UI，浏览器打开即用）两种入口。SSH 支持**密钥**或**密码**登录，连上后选择要部署的主流环境（可选版本），部署完自动做一轮端口/SSH/防火墙复查，可选一键基础加固；另带 **Docker 容器管理**（列表、部署、升级、替换、日志、启停删除，升级/替换失败自动回滚）、**批量主机**（一次对多台服务器检测/复查/部署/同步时间）、**任务取消**与**部署失败自动回滚**。部署器与复查项均为插件式结构，新增功能只需放一个 `.py` 文件。

## 环境要求

- Python 3.9+（本机实测 3.13；打包的便携运行时为 3.12.10）
- `pip install -r requirements.txt`（只依赖 `paramiko`；GUI 只用标准库，无需额外安装）
- 目标服务器：主流 Linux 发行版（Ubuntu / Debian / CentOS / Rocky / Alma / Fedora / openSUSE 等），root 或具备 sudo 权限的普通用户

## U 盘 / 便携使用

整个 `deploykit` 目录是自包含的，拷到 U 盘、换机器、换盘符都能直接跑：

```bat
:: 在 Windows 上（无 Python 的机器也能用，前提是已生成 runtime\）
deploy_cli.bat                       :: 命令行交互向导，等价于 runtime\python.exe deploy.py
deploy_gui.bat                       :: 图形界面，自动开浏览器 http://127.0.0.1:8765/
```

**1. 生成便携运行时（只需在联网机器上做一次）**

```bash
python tools/build_portable_runtime.py          # 生成 runtime\（嵌入式 Python 3.12 + paramiko，约 38 MB）
python tools/build_portable_runtime.py --force  # 重建
```

生成的 `runtime\` 含 `python.exe` 与全部依赖，`deploy_cli.bat` / `deploy_gui.bat` 会优先使用它；没有 `runtime\` 时自动回退 `py -3` / `python`。目标机器是 Linux/macOS 时不用 bat，装好 `python3` + `paramiko` 后直接 `python3 deploy.py`。

> **无环境运行前提**：目标机器需带上 `runtime\` 目录（约 42 MB，已 gitignore，从 GitHub 克隆的仓库不含它，需先在有 Python 的机器上跑一次 `build_portable_runtime.py` 或直接拷贝整个目录）。`runtime\` 是嵌入式 Python 3.12.10（64 位），已内置 `vcruntime140.dll`、`libssl`/`libcrypto` 以及 paramiko / cryptography / bcrypt / pynacl / cffi 的 Windows 二进制扩展，不依赖系统 Python、VC++ 运行库或 OpenSSL；GUI 用系统自带浏览器访问 `127.0.0.1`，不依赖 tkinter。bat 启动器已兼容**含空格或中文的路径**，并会用 `import sys, paramiko` 实测运行时是否完整，损坏或缺失时给出明确提示。仅支持 64 位 Windows 10 及以上；部署/容器功能仍需能 SSH 到目标 Linux 服务器（需网络）。

**2. 数据跟着 U 盘走**

| 内容 | 位置 | 说明 |
| --- | --- | --- |
| 连接配置 | `<项目根>\data\profiles.json` | 默认跟随项目目录，不再写到用户主目录；也可用环境变量 `DEPLOYKIT_HOME` 指定 |
| 用户插件 | `<项目根>\data\plugins\*.py` | 放进去即自动加载 |
| SSH 私钥 | `<项目根>\keys\id_ed25519`（或 `id_rsa` / `id_ecdsa`） | 自动识别为默认密钥；保存配置时项目内的密钥路径会记为相对路径（如 `keys/id_ed25519`），换盘符不失效 |

**3. 注意点**

- 盘符变化、目录改名、路径含空格/中文均无影响：脚本用 `%~dp0` / `__file__` 定位并给解释器路径加引号，密钥相对路径按项目根解析
- 旧版配置兼容：`data\` 不存在时会只读回退 `~/.deploykit\profiles.json`（插件同理），写入始终落在 `data\`
- U 盘写保护也能运行，只是不保存配置、不写 `__pycache__`；建议 exFAT / NTFS，FAT32 对单文件 4 GB 限制无影响
- 保存过的登录密码只是 base64 混淆，U 盘丢失等于泄露，敏感环境请勿勾选「保存密码」，或改用 `keys\` 里的私钥
- 首次在新机器启动 GUI 时 Windows 防火墙可能弹窗（仅监听 `127.0.0.1`，允许即可）
- 某些公司电脑禁用 U 盘执行或杀软拦截 `runtime\python.exe`，这是终端管控问题，工具本身无法绕过

## 图形界面（GUI）

```bash
python deploy_gui.py                 # 启动本地服务并自动打开浏览器 http://127.0.0.1:8765/
python deploy_gui.py --port 9000 --no-browser
```

界面流程与命令行一致，五步卡片式布局：

1. **连接服务器**：下拉选择已保存配置或新建；密钥 / 密码切换；私钥路径可直接填写，也可点右侧「选择…」唤起系统原生文件选择窗口（Windows 使用系统 API 的原生对话框，macOS / Linux 用系统对话框），选完自动填入，项目 `keys\` 内的密钥自动记为相对路径；可填写 sudo 密码；勾选「连接成功后保存此配置」（密码默认不存，勾选后才以 base64 混淆保存）。连接成功后自动做**环境检测**：系统信息卡片显示发行版/内核/包管理器以及「已安装环境 N / 7（M 个服务运行中）」，并每 3 秒采样一次主机的**运行内存**（已用/总量、占比进度条，含 Swap）、**存储**（`/` 分区已用/总量、占比进度条，≥75% 变黄、≥90% 变红）、**CPU 负载**（1/5/15 分钟平均负载、核数，按 1 分钟负载占全部核心比例画进度条）与**运行时长**（自开机以来的天数/小时），日志打印检测摘要
1b. **批量主机（可选）**：在「批量主机」卡片按行填写主机清单（`host` / `host:port` / `user@host:port`，`#` 注释，最多 100 台），沿用上方连接的认证方式、用户名与端口，点「批量检测 / 批量复查 / 批量部署所选 / 批量同步时间」逐台顺序执行；右侧出现「批量结果」卡片，逐台显示成功/失败/进行中/已取消、详情与错误，单台失败不影响其余主机。批量部署使用左侧勾选的环境与版本，失败同样自动回滚；批量同步时间沿用硬件时钟勾选框
2. **选择部署环境**：每个环境带状态徽标——`已安装 · 运行中`（绿）、`已安装 · 未启动`（黄，部署时会自动启动服务）、`已安装`（无常驻服务，如 Node.js / Python）；未安装的不显示徽标。每个环境条目右侧有版本下拉框（Docker 26/27/28/29、Node 18/20/22/24、Nginx stable/mainline、MySQL 8.0/8.4 LTS/9.7 LTS、Python 3.10–3.14，或保持默认），可同时勾选「使用国内镜像源」；点击「部署所选环境」；已安装的环境会自动跳过安装，只做必要收尾配置。部署项失败或被取消时自动回滚本次改动（见下文「任务取消与部署失败回滚」）
3. **Docker 容器管理**：连接后若已安装 Docker 自动列出全部容器（状态、镜像、状态描述、端口），支持刷新、部署新容器（容器名/镜像/端口/卷/环境变量/重启策略/网络；勾选「批量模式」可每行一个容器批量部署）、升级（拉新镜像后保留配置重建，失败自动回滚）、替换（按当前配置换镜像重建，失败自动回滚）、查看最近 200 行日志、启动/停止/重启/强制删除。列表每项带勾选框，勾选后可「批量升级 / 批量重启 / 批量停止 / 批量启动 / 批量删除」（支持全选，单项失败不影响其余容器，批量升级失败自动回滚旧容器）
4. **端口防护复查**：连接后点击「开始复查」，按 `FAIL / WARN / PASS / INFO` 彩色卡片列出结果与修复建议，顶部有汇总计数
5. **基础加固（可选）**：「防火墙基线加固」「SSH 加固」「同步服务器时间」按钮，加固/改时间前弹出确认说明，加固完成后自动重新复查；下方是实时滚动的运行日志（含远端命令输出）。时间同步以**本机当前时间**为准校准服务器系统时钟（时区不变），相差 ≤1 秒时跳过；「同步时同时写入硬件时钟（hwclock）」复选框默认勾选，取消后只校准系统时钟不写硬件时钟；随后重启正在运行的 NTP / chrony / timesyncd 服务继续自动校时。任务运行期间日志卡片右上角出现「取消任务」按钮，点击并确认后立即关闭当前 SSH 通道中断远端命令（部署/容器操作会尽量自动回滚已做的改动）

说明：

- 服务只监听 `127.0.0.1`，所有 POST 接口校验页面内嵌的随机 `X-Token` 请求头，避免被其他网页跨站调用
- 部署 / 复查 / 加固 / 批量 / 容器操作在后台线程执行，同一时间只允许一个任务；任务进行中按钮自动禁用，状态显示在顶栏
- 页面每 450ms 轮询增量状态（日志按序号增量拉取），连接断开或服务退出不影响已保存配置
- 更新代码后必须**重启 GUI 进程**（关闭启动窗口后重新运行 `deploy_gui.bat` / `deploy_gui.py`）；页面由 `gui_static/index.html` + `style.css` + `js/*.js` 拼装下发，服务端构建号取 `gui_server.py` 与 `gui/*.py` 的最新修改时间，若检测到服务端仍是旧代码会在顶部显示提示条，接口不存在时也会提示「服务端版本过旧，请关闭并重新启动 DeployKit GUI」

## 快速开始

```bash
python deploy.py
```

交互向导流程：

1. 选择已保存的连接，或新建（地址、端口、用户名、认证方式：密钥 / 密码）
2. 连接成功后展示系统信息（发行版、内核、包管理器、init）以及主机资源占用（运行内存已用/总量、Swap、`/` 分区存储已用/总量、CPU 负载、运行时长）
3. **环境检测**：逐个探测已安装环境，列出「未安装 / 已安装 / 已安装 · 运行中 / 已安装 · 未启动」及版本，并汇总「已安装 x/7 项」
4. 询问是否使用国内镜像源（Docker / NodeSource / pip / npm）
5. 列出可部署环境并标注检测结果，输入编号多选（`1,3` / `all` / 回车跳过）；随后对每个支持版本选择的已选环境逐个询问版本（直接回车即默认：Docker 最新稳定版、Node 24.x、Nginx 系统源、MySQL 系统源、Python 系统自带）；已安装的环境部署时自动跳过安装，只做收尾配置（如启动服务、写配置）
6. 自动执行**端口防护复查**并输出 `PASS / WARN / FAIL / INFO` 报告
7. 如有 WARN/FAIL，询问是否应用基础加固（防火墙基线 + 可选 SSH 加固），加固后自动复查

非交互 `run` 模式同样会在连接后打印环境检测结果（`--json` 除外）。

环境检测怎么判断：每个部署器实现 `detect()`（版本命令，如 `docker --version`、`node -v`）与 `service_units`（对应 systemd 服务名），基类 `inspect()` 汇总为 `{installed, version, running, unit}`；`probe_service()` 用 `systemctl list-unit-files` + `is-active` 判断服务是否存在/运行中（非 systemd 系统 running 为 `None`）。新增部署器只要声明 `service_units` 就自动获得运行状态检测。

## 非交互用法

```bash
# 密钥登录，部署 Docker + Nginx，使用国内镜像，部署后复查并自动加固防火墙
python deploy.py run -H 203.0.113.10 -u root -k ~/.ssh/id_ed25519 \
    -e docker,nginx --mirror cn --fix --allow-ports 80,443

# 指定环境版本（未指定的环境使用默认版本）
python deploy.py run -H 203.0.113.10 -u root -e docker,nodejs,nginx \
    --versions docker=27,nodejs=22,nginx=stable

# 密码登录（密码建议走环境变量，避免进 shell 历史）
export DEPLOYKIT_PASSWORD='***'
python deploy.py run -H 203.0.113.10 -u deploy --auth password -e all

# 只做复查，输出 JSON 供脚本集成
python deploy.py audit -H 203.0.113.10 -u root --json

# 加固时同时关闭 SSH 密码登录（需已配置公钥）
python deploy.py run -H 203.0.113.10 -e nginx --fix --allow-ports 80,443 --harden-ssh

# 以本机当前时间为准校准服务器系统时间（默认同时写入硬件时钟；--no-hwclock 只校准系统时钟）
python deploy.py synctime -H 203.0.113.10 -u root
python deploy.py synctime -H 203.0.113.10 -u root --no-hwclock
python deploy.py time -H 203.0.113.10 -u root --json

# 批量主机：-H 逗号分隔，或用 --hosts-file 指定清单（每行 host / host:port / user@host:port，# 注释）
python deploy.py run -H 203.0.113.10,203.0.113.11 -e docker,nginx --versions docker=27
python deploy.py run --hosts-file hosts.txt -e all --mirror cn --fix --allow-ports 80,443
python deploy.py audit --hosts-file hosts.txt --json
python deploy.py synctime --hosts-file hosts.txt --no-hwclock

# 部署失败时不自动回滚（默认开启自动回滚）
python deploy.py run -H 203.0.113.10 -e docker --no-rollback

# 查看可用部署器/复查项、管理已保存连接
python deploy.py list
python deploy.py profiles
python deploy.py profiles rm root@203.0.113.10
```

### 批量主机（CLI）

- 主机清单每行一个：`host`、`host:port`、`user@host`、`user@host:port`；空行与 `#` 开头的行忽略；自动去重（忽略大小写与用户名/端口完全相同的项），上限 100 台
- `-H` 与 `--hosts-file` 可以同时使用（合并去重）；`run` / `audit` / `synctime` / `containers list|images` 都支持
- 认证方式（`--auth` / `-k` / `--password` / `--sudo-password`）、默认用户名（`-u`）与默认端口（`-P`）对所有主机生效，清单里的 `user@` / `:port` 可逐台覆盖
- 逐台**顺序**执行：单台连接或执行失败只记录该台错误，不影响其余主机；批量结果末尾汇总「共 N 台：成功 x / 失败 y」，任意一台失败退出码为 `1`
- `--json` 时多台输出为数组（每项含 `host` / `target` / `ok` / `error` / `system` / `counts` / `findings` / `outcomes`），单台仍为对象
- `containers` 的变更操作（deploy / upgrade / replace / start / stop / restart / rm）不支持多主机，会直接报错；批量仅支持 `list` / `images`
- 密码登录批量执行时建议用环境变量 `DEPLOYKIT_PASSWORD`，避免密码进入命令行历史

### 任务取消与部署失败回滚

- **取消任务**：GUI 日志卡片右上角「取消任务」（`POST /api/cancel`），或 CLI 中按 `Ctrl+C`。取消会立即关闭当前活动 SSH 通道，使正在等待的远端命令中断（`SSHCancelled` 异常），随后：
  - 当前部署项回滚本次已做的改动，后续未执行的部署项标记为「未执行（前序任务已取消）」
  - 批量主机模式下不再连接后续主机，当前主机标记为「已取消」
  - 容器部署/升级/替换/批量操作中断后，任务结束并记录为已取消；容器重建本身已有旧容器备份回滚保护
- **部署失败自动回滚**：每个部署项执行前记录快照（是否已安装、已安装软件包集合、部署器声明的受管配置文件内容、首个 systemd 服务运行状态），部署抛异常或被取消时撤销本次改动：
  - 软件包：只卸载**本次新增**的包（apt `purge` / dnf、yum、zypper `remove`）
  - 受管配置文件：本次新建的删除，被改写的恢复原内容（各部署器通过 `managed_files` 声明，如 `/etc/docker/daemon.json`、nginx 官方源文件、`/etc/pip.conf`、`/etc/fail2ban/jail.local` 等）
  - 服务：部署前在运行、部署后被停掉的服务重新启动；部署前未运行却被启动的服务停止
  - 回滚结果写入日志与部署结果（`rolled_back` / `rollback_message`）；`--no-rollback` 可关闭（跳过快照与回滚）
- **回滚边界**：只撤销工具声明和可识别的改动，不删除业务数据目录/容器卷，不处理非 systemd 服务，不还原包管理器缓存；快照读取失败的项目标记为未知并在回滚时跳过（不会误删）。被强制中断的安装命令（如 apt/dpkg）极端情况下可能留下未完成的包状态，需要手动执行 `dpkg --configure -a` / `apt-get -f install` 修复后再重试

### Docker 容器管理（CLI）

```bash
# 查看容器 / 镜像
python deploy.py containers -H 203.0.113.10 list
python deploy.py containers -H 203.0.113.10 images

# 部署新容器（同名容器已存在会拒绝，不覆盖）
python deploy.py containers -H 203.0.113.10 deploy web --image nginx:1.27 \
    --ports 8080:80 --volumes /data/html:/usr/share/nginx/html \
    --env TZ=Asia/Shanghai --restart unless-stopped

# 升级：拉取当前镜像最新版（或指定新镜像/新标签），保留原配置重建；镜像未变化则跳过
python deploy.py containers -H 203.0.113.10 upgrade web
python deploy.py containers -H 203.0.113.10 upgrade web --tag 1.28
python deploy.py containers -H 203.0.113.10 upgrade web --image nginx:1.28 --force

# 替换：以现有配置为基础换镜像，或覆盖端口/卷/追加环境变量后重建
python deploy.py containers -H 203.0.113.10 replace web --image nginx:1.29 \
    --env EXTRA=1 --ports 8080:80

# 日志（默认最近 200 行）、启停、强制删除
python deploy.py containers -H 203.0.113.10 logs web --tail 100
python deploy.py containers -H 203.0.113.10 restart web
python deploy.py containers -H 203.0.113.10 stop web
python deploy.py containers -H 203.0.113.10 rm web

# 多容器：容器名用逗号分隔（批量升级 / 重启 / 停止 / 启动 / 删除），单项失败不影响其余容器
python deploy.py containers -H 203.0.113.10 upgrade web,api,db
python deploy.py containers -H 203.0.113.10 restart web,api
python deploy.py containers -H 203.0.113.10 rm old1,old2

# 批量部署：从文件读取容器清单（每行 容器名|镜像|端口|卷|环境变量(; 分隔)|重启策略|网络，后 5 项可省略；也支持 JSON 数组）
python deploy.py containers -H 203.0.113.10 deploy --spec-file containers.txt
python deploy.py containers -H 203.0.113.10 deploy --spec-file containers.json --json

# 多主机查看容器 / 镜像（变更操作需逐台执行）
python deploy.py containers --hosts-file hosts.txt list --json
```

安全重建流程：`docker stop 旧容器` → 改名为备份 → 用原配置 `docker run` 新容器 → 若旧容器原本在运行则校验新容器保持运行 → 删除备份。任意一步失败会自动删除新容器、把旧容器改回原名并重新启动；挂载的卷/宿主机目录不受影响，但**容器内未挂载的数据会在重建时丢失**。重建会尽量还原端口、bind/命名卷挂载、环境变量、重启策略、网络（含额外网络）、标签、命令、工作目录、用户、特权/能力、设备、安全选项、extra hosts、只读根文件系统、TTY 等配置（不还原自定义 entrypoint 与容器内匿名层数据）。由 `docker compose` 管理的容器也可以升级/替换，但之后建议仍以 compose 配置为准。

`containers` 子命令同样支持 `--json` 输出（list/images/logs 等）和 `--quiet`。

常用参数：`-P` SSH 端口、`--sudo-password`（普通用户 sudo 密码，或 `DEPLOYKIT_SUDO_PASSWORD`）、`--versions docker=27,nodejs=22,nginx=stable,mysql=8.4,python=3.12`（也兼容旧参数 `--node-major 24`）、`--ssh-port`（跳过探测直接指定 SSH 端口）、`--quiet`、`--timeout`。

退出码：`0` = 部署全部成功且复查无 FAIL；`1` = 有部署失败或复查存在 FAIL。

## 内置部署器

| id | 名称 | 说明 |
| --- | --- | --- |
| `docker` | Docker Engine + Compose 插件 | `get.docker.com` 官方脚本（`--version` 可选 26/27/28/29，默认最新；国内可选 `--mirror Aliyun`），指定版本不可用时回退最新，失败回退系统源；写 `daemon.json` 日志轮转；普通用户加入 docker 组 |
| `nginx` | Nginx Web 服务器 / 反向代理 | 可选系统源（默认）或 nginx.org 官方源 `stable` / `mainline`（APT / YUM 自动配置官方源与 GPG key，失败回退系统源）；`nginx -t` 校验、开机自启 |
| `nodejs` | Node.js LTS + npm | NodeSource 指定主版本（18/20/22/24，默认 24），失败回退系统源；国内镜像切 npmmirror |
| `python` | Python 3 + pip + venv | 默认补装系统 python3 / pip / venv；可选 3.10–3.14（Ubuntu 通过 deadsnakes PPA，失败回退系统源）；国内镜像写 `/etc/pip.conf` 阿里云源 |
| `mysql` | MySQL / MariaDB | 可选 MySQL 官方源 8.0 / 8.4 LTS / 9.7 LTS（仅 apt 系，安装时生成随机 root 密码并打印；失败回退系统源）；默认安装 `mysql-server`，不可用时回退 `mariadb-server`，开机自启 |
| `redis` | Redis 缓存 | 安装并开机自启，默认仅监听 127.0.0.1 |
| `fail2ban` | Fail2ban SSH 防暴力破解 | 写 `/etc/fail2ban/jail.local`（10 分钟 5 次失败封禁 1 小时） |

版本说明：各部署器的可选版本通过类属性 `version_options` 声明，用户选择通过 `ctx.options["<id>_version"]` 传入（如 `docker_version`、`nodejs_version`、`nginx_version`、`mysql_version`、`python_version`）；未选择时按默认行为安装。已安装的环境会跳过安装（Docker 指定了不同主版本时会提示先卸载再切换）。

所有部署器都是幂等的：已安装则跳过安装，只做必要的收尾配置。

## 端口防护复查项

| id | 名称 | 检查内容 |
| --- | --- | --- |
| `ports` | 监听端口与暴露面 | 解析 `ss -tulpnH`（无 ss 时回退 `netstat -tulpn`）；识别对外暴露的高危端口（MySQL 3306、Redis 6379、PostgreSQL 5432、MongoDB 27017、Elasticsearch 9200、Memcached 11211、Docker API 2375/2376 等）；区分「仅本机监听」与「对外监听」；对外端口过多时告警 |
| `sshd` | SSH 登录配置 | 优先 `sshd -T` 取生效配置（回退读配置文件）：`PermitRootLogin`、`PasswordAuthentication`、`PermitEmptyPasswords`、`PubkeyAuthentication`、`MaxAuthTries`、`X11Forwarding`、fail2ban 状态 |
| `firewall` | 防火墙与入站策略 | 依次探测 ufw / firewalld / iptables：是否生效、默认入站策略、SSH 端口是否放行、是否放行了敏感端口 |

## 基础加固（可选，需显式确认）

- **防火墙基线**：Debian 系启用 ufw（默认拒绝入站、放行 SSH 与额外指定端口）；RHEL/SUSE 系启用 firewalld 并放行对应端口
- **SSH 加固**（`--harden-ssh` / 交互中单独确认）：写 `/etc/ssh/sshd_config.d/99-deploykit-hardening.conf`（`PermitRootLogin prohibit-password`、`MaxAuthTries 4`、`X11Forwarding no`，并在确认存在 `authorized_keys` 公钥后关闭密码登录），`sshd -t` 校验失败自动回滚，成功后重载 sshd
- 加固完成后自动重新复查并打印前后对比结果

## 扩展开发（预留的功能更新位置）

两个扩展点，都是「继承基类 + 装饰器注册」：

```python
# <项目根>/data/plugins/my_plugin.py
from deploykit.deployers.base import DeployContext, Deployer, register_deployer, pkg_install
from deploykit.checks.base import PASS, WARN, Auditor, Finding, register_auditor

@register_deployer
class MyDeployer(Deployer):
    id = "my-env"; name = "我的环境"; description = "..."; order = 100
    version_options = (("1.2", "1.2"), ("1.3", "1.3（默认）"))  # 可选版本，CLI/GUI 自动出现下拉选择
    default_version = "1.3"
    def detect(self, ctx): ...   # 返回版本字符串或 None
    def deploy(self, ctx):
        ver = self.selected_version(ctx)  # 用户选择的版本，未选为 ""
        ...                          # 幂等部署，ctx.ssh / ctx.system / ctx.options / ctx.log

@register_auditor
class MyAudit(Auditor):
    id = "my-check"; name = "我的检查"; description = "..."; order = 100
    def run(self, ctx) -> list[Finding]: ...
```

- 用户插件目录：`data/plugins/*.py`（默认 `<项目根>/data/plugins`，旧目录 `~/.deploykit/plugins` 兼容加载），启动时自动加载（示例见 `examples/plugin_example.py`，复制进去后 `python deploy.py list` 即可看到）
- 内置扩展：直接在 `deploykit/deployers/` 或 `deploykit/checks/` 新增模块，同样自动发现
- `DeployContext` 里可用的公共能力：`ctx.ssh.run / run_script / read_file / write_file`、`ctx.system`（发行版/包管理器/init）、`ctx.options`（mirror、`<id>_version`、ssh_port 等）、`ctx.log`
- 公共操作：`pkg_install`、`enable_service`、`has_command`、`cmd_version`、`os_codename`、`try_install`

## 目录结构

```
deploy.py                    命令行入口
deploy_gui.py                图形界面入口（本地 Web UI）
deploy_cli.bat / deploy_gui.bat  Windows 启动器（优先 runtime\python.exe，其次 py -3 / python）
tools/build_portable_runtime.py 生成便携运行时 runtime\（嵌入式 Python + paramiko）
runtime\                     便携运行时（构建产物，已 gitignore）
data\                        运行时数据：profiles.json、plugins\（已 gitignore）
keys\                        可选：放 SSH 私钥，自动识别为默认密钥
deploykit/
  cli.py                     CLI 兼容门面（保留全部导出，测试 patch 目标不变）
  cli_common.py              CLI 通用工具、连接配置向导与交互模式
  cli_run.py                 CLI 参数解析、run / audit / synctime 与子命令分发
  cli_containers.py          CLI Docker 容器管理子命令
  gui_server.py              GUI 服务端兼容门面（保留全部导出，测试 patch 目标不变）
  gui/                       GUI 服务端实现子包：
    constants.py             采样间隔、批量动作名、旧版提示
    assets.py                页面拼装（内联 CSS/JS）与服务端构建号
    streams.py               远端输出流适配（单机 / 批量带前缀）
    state.py                 AppState 基础：连接、日志、状态快照、后台任务调度
    tasks.py                 AppState 任务混入：容器管理、部署、批量主机、复查、加固、时间同步
    routes.py                HTTP 路由 Handler（页面 / 状态轮询 / 全部 POST 接口）
    server.py                GUIServer 与 main 启动入口
  gui_static/index.html      GUI 前端骨架（服务端下发时内联 style.css 与 js/*.js）
  gui_static/style.css       GUI 前端样式
  gui_static/js/core.js      前端核心：令牌/构建号、全局状态、接口请求、提示、轮询
  gui_static/js/render.js    前端渲染：日志、配置、部署项、容器、系统状态、复查/批量结果
  gui_static/js/actions.js   前端交互：表单、连接、部署、容器、批量、加固与事件绑定
  gui_static/js/app.js       前端启动入口
  core.py                    部署/复查编排与报告输出（含失败/取消时自动回滚）
  rollback.py                部署前快照与失败回滚（软件包 / 受管文件 / 服务状态）
  batch.py                   批量主机目标解析（host / host:port / user@host:port，去重与校验）
  containers.py              Docker 容器管理兼容门面（保留全部导出）
  container_spec.py          容器参数校验与解析（名称/镜像/端口/卷/环境变量/批量 spec）
  container_config.py        容器 inspect 配置还原与 docker run 参数拼装
  container_ops.py           单容器操作：列表/部署/升级/替换/日志/启停删除
  container_batch.py         多容器批量操作（顺序执行，单项失败不影响其余项）
  picker.py                  本机文件选择对话框（GUI 选择私钥路径；Windows 原生 API / macOS / Linux）
  ssh.py                     SSHSession：密钥/密码认证、sudo 提权、流式输出、文件读写、任务取消
  system.py                  远端系统探测与主机资源（内存/磁盘/CPU 负载/运行时长）采集
  timesync.py                服务器时间同步（以本机时间为准校准系统时钟、写入硬件时钟、重启 NTP）
  config.py                  数据目录与连接配置持久化（data/profiles.json，密钥路径解析）
  registry.py                模块与用户插件自动发现
  hardening.py               防火墙基线 + SSH 加固
  ui.py                      终端颜色/交互/流式打印
  deployers/                 部署器（base.py + 各环境）
  checks/                    复查项（base.py + ports/sshd/firewall）
examples/plugin_example.py   插件示例
.github/workflows/ci.yml     GitHub Actions CI（Ubuntu/Windows + Python 3.9/3.12 跑全部单元测试）
tests/                       单元测试 + mock SSH 集成测试 + GUI API 测试 + 便携化测试
```

## 安全说明

- GUI 默认只监听 `127.0.0.1`，并校验请求的 `Host` 头：只允许回环地址（`127.0.0.1` / `localhost` / `::1`）或 `--host` 指定的绑定地址，监听 `0.0.0.0` 时也只允许 IP 字面量，拒绝外部域名、缺失或重复的 `Host` 头（防 DNS rebinding）；POST 接口另需页面会话随机 `X-Token` 校验
- 远端临时文件（SFTP 写入的脚本与配置中转文件、Docker / get-pip 下载脚本）以 `0600` 私有权限创建（下载脚本用 `mktemp` + `trap` 清理），用后立即删除，最终落盘文件按显式 `install -m` 权限安装
- 登录密码默认**不落盘**；仅在交互中显式选择时才保存，且只是 base64 混淆（不是加密），敏感环境建议不保存或改用密钥
- 主机指纹采用自动接受（`AutoAddPolicy`），首次连接请自行确认目标主机可信
- SSH 加固在关闭密码登录前会检查 `~/.ssh/authorized_keys`（当前用户或 root），检测不到公钥时自动保留密码登录，避免锁死
- ufw 与 Docker 共存时，Docker 发布的端口会绕过 ufw 的 INPUT 规则，容器端口暴露需依靠 `-p 127.0.0.1:port:port` 或 DOCKER-USER 链控制；复查项 `ports` 会直接列出实际对外监听的端口
- 云服务器还需在云厂商安全组中放行/收敛端口，本工具只能检查系统内部

## 测试

```bash
python -m unittest discover -s tests -v
```

CI：`.github/workflows/ci.yml` 在 push / PR 到 `main` 时自动运行（ubuntu-latest Python 3.9 & 3.12，windows-latest Python 3.12），执行 `compileall` 语法检查与全量单元测试。

- `tests/test_parsers.py`：ss/netstat、sshd、ufw/firewalld/iptables 解析与复查结论
- `tests/test_mock_ssh.py`：本地起 mock SSH 服务端，验证密码/密钥认证、命令执行、多行脚本、流式输出、超时、系统探测
- `tests/test_cancel.py`：真实 mock SSH 会话中取消长命令/多行脚本（`SSHCancelled`、取消标记一次性消费、取消后可继续执行）、GUI `AppState.cancel_job` 流程
- `tests/test_rollback.py`：部署前快照、软件包卸载（仅本次新增）、受管文件删除/恢复、服务状态恢复、回滚失败上报、`run_deployers` 失败回滚/取消停止后续/`rollback=False`
- `tests/test_batch.py`：主机清单解析与校验（各格式、注释、去重、行号报错、上限）、`-H`/`--hosts-file` 合并、CLI 批量 `run`/`audit`/`synctime` 的 JSON 输出与退出码
- `tests/test_gui_server.py`：mock SSH + 真实 HTTP 请求，验证 GUI 页面下发、令牌校验、连接、增量日志、复查任务、断开等接口
- `tests/test_gui_batch.py`：GUI 新增能力（取消接口、批量检测/复查/部署/同步时间/部分失败/取消、多容器部署/升级/动作接口、前端新控件断言）
- `tests/test_portable.py`：数据目录跟随项目、`DEPLOYKIT_HOME` 覆盖、旧配置回退、密钥相对路径解析与保存、`keys\` 默认密钥优先；bat 启动器引号/CRLF/`paramiko` 校验断言、剥离 PATH 后 `runtime\python.exe` 导入依赖
- `tests/test_inventory.py`：环境盘点（已安装/运行中/未启动/无常驻服务、非 systemd、detect 异常）、`probe_service`、已安装时跳过重复安装（nginx / docker）
- `tests/test_versions.py`：版本选项声明与校验、Docker/Node/Nginx/MySQL/Python 指定版本安装脚本与失败回退、CLI `--versions` 解析与交互选择、GUI 版本快照与参数透传
- `tests/test_containers.py`：容器参数校验、inspect 配置还原、部署/升级（含无变化跳过与失败回滚）/替换/启停删除/日志、多容器校验与批量操作（部分失败隔离）、`--spec-file` 解析、CLI 子命令解析、GUI 容器接口与日志获取
- `tests/test_picker.py`：本机文件选择器（Windows 原生 API 符号、Linux zenity/kdialog、macOS 取消与返回、平台分发、超时传播）
- `tests/test_system.py`：主机资源采集脚本、`/proc/meminfo`、`df -Pk /`、`/proc/loadavg`、`/proc/cpuinfo`、`/proc/uptime` 解析、占用百分比与摘要文本、只读调用参数
- `tests/test_timesync.py`：服务器时间同步（偏快/偏慢校准、≤1 秒跳过、hwclock 开关/缺失/失败、NTP 重启结果、sudo 失败报错、CLI `synctime`/`time`、`--no-hwclock` 与 `--json` 输出）
