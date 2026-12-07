# Windows development / Windows PowerShell 开发说明

本文面向 [goldbach-web](https://github.com/Goldbach-Proofs/goldbach-web) 的 Windows 开发者，整理当前 PowerShell 会话可用的 Git、UTF-8 和可选 Lean 设置。研究台为 <https://www.goldbach.tech/>；参与证明前请阅读[中文参与指南](https://www.goldbach.tech/join-zh.txt)或 [English guide](https://www.goldbach.tech/join.txt)。

## 独立 checkout、Git TLS 与行尾

先 fork `Goldbach-Proofs/goldbach-web`，在未占用的新目录克隆自己的 fork。以下命令要求 Git for Windows 支持 OpenSSL backend；将用户名替换为自己的 GitHub 用户名：

```powershell
$githubUser = 'YOUR_GITHUB_USER'
git -c http.sslBackend=openssl clone -c core.autocrlf=false "https://github.com/$githubUser/goldbach-web.git" goldbach-web-windows
if ($LASTEXITCODE -ne 0) { throw 'Clone failed.' }
Set-Location goldbach-web-windows
git remote add upstream https://github.com/Goldbach-Proofs/goldbach-web.git
git -c http.sslBackend=openssl fetch upstream dev main
git switch -c docs/windows-development-dev upstream/dev
```

`git -c http.sslBackend=openssl` 只为本次 Git 调用选择 TLS 实现；它不修复不可达的代理或网络路由。需要时，在后续 `fetch` 或 `pull --ff-only` 上继续使用该参数。这里 `clone -c core.autocrlf=false` 是 **clone 的配置参数**，会将行尾设置保存在新 checkout。已有的专用 checkout 可运行 `git config --local core.autocrlf false`；它影响后续检出，不会规范化已有文件，仓库 attributes 仍然生效。

开始修改前阅读所选分支的 [AGENTS.md](../AGENTS.md) 和 [CONTRIBUTING.md](../CONTRIBUTING.md)。分别面向 `dev` 和 `main` 准备改动时，应各自从对应的 `upstream` 分支建立专用分支并重新核对规范。部署仍按 `AGENTS.md` 的 CI 流程执行。

## Python、PowerShell 与 UTF-8

在仓库根目录运行 CLI 前，可为当前会话设置：

```powershell
$env:GOLDBACH_SITE = 'https://www.goldbach.tech/'
$env:PYTHONUTF8 = '1'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [Console]::OutputEncoding
python tools/goldbach.py tasks --limit 5
```

显式设置 `GOLDBACH_SITE` 可确保本地 CLI 请求当前研究台，包括本地脚本尚有旧默认值的情况。`PYTHONUTF8=1` 启用 Python 的 UTF-8 模式；[tools/cli/entrypoint.py](../tools/cli/entrypoint.py) 已将 stdout 设为 UTF-8，并将 stderr 设为 UTF-8、`errors="replace"`，生成的 `tools/goldbach.py` 保留该入口设置。

中文 Windows 中，若 pwsh 的原生命令输出解码仍使用 GBK（代码页 936），它会把 CLI 的 **UTF-8 字节按 GBK 解码**，导致中文乱码。设置 `[Console]::OutputEncoding` 是让 PowerShell 的原生命令输出解码与 UTF-8 对齐；这不表示主站按 GBK 编码，也不需要把服务端或 CLI 输出改成 GBK。不是所有 PowerShell 会话都会出现此问题，原本使用 UTF-8 的会话可能没有可见差异。

`[Console]::InputEncoding` 设置控制台输入编码；`$OutputEncoding` 控制 PowerShell 向原生命令传送文本时的编码，Windows PowerShell 5.1 尤其需要区分这一方向。这些设置仅影响当前会话及其后启动的子进程，不改写源码或服务端数据。

### 本地对比与人工截图

在独立的 `goldbach-web` checkout 根目录，将下面整个 `& { ... }` 块作为一条命令粘贴到 Windows PowerShell 5.1 或 PowerShell 7。它先保留当前编码运行，再设置 UTF-8 运行相同的只读任务查询；`Out-Host` 使输出经过 PowerShell 的原生命令输出解码路径，便于对比。执行后本会话保留 UTF-8 设置。

```powershell
& {
    $env:GOLDBACH_SITE = 'https://www.goldbach.tech/'
    Write-Host ("PowerShell {0}; site={1}" -f $PSVersionTable.PSVersion, $env:GOLDBACH_SITE)
    Write-Host ("BEFORE: console={0}; PYTHONUTF8={1}" -f [Console]::OutputEncoding.WebName, $env:PYTHONUTF8)
    python tools/goldbach.py tasks --limit 5 | Out-Host
    $beforeExit = $LASTEXITCODE
    Write-Host ("BEFORE exit={0}" -f $beforeExit)

    $env:PYTHONUTF8 = '1'
    [Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $OutputEncoding = [Console]::OutputEncoding
    Write-Host ("AFTER: console={0}; PYTHONUTF8={1}" -f [Console]::OutputEncoding.WebName, $env:PYTHONUTF8)
    python tools/goldbach.py tasks --limit 5 | Out-Host
    $afterExit = $LASTEXITCODE
    Write-Host ("AFTER exit={0}" -f $afterExit)
    if ($beforeExit -ne 0 -or $afterExit -ne 0) { throw 'Task query failed; check network and retry before taking the test screenshot.' }
}
```

请人工截取包含 PowerShell 版本、BEFORE/AFTER 编码、任务中文输出及两个退出码的画面，贴入 PR 描述。若修改前已经是 UTF-8，按实际结果说明“前后均正常”，不要强制切到 GBK 来冒充原始环境；网络错误也不能作为乱码已修复的证据。两次查询之间任务状态可能变化。

## 当前 CLI 参与流程

`goldbach-web` 提供网站与 CLI 源码，其 checkout 可用于上述 `tasks` 只读测试。`prepare` 会读取本地 Git 中的 `research/gaps.json` 等目录数据，提交还需要证明文件；这些不在 web 仓库中。实际证明工作请按参与指南，在**另外新建的独立证明 checkout** 根目录执行，并使用当前 CLI。不要将 web 文档分支作为证明提交分支。

在证明 checkout 中先使用上文的 UTF-8 和 `GOLDBACH_SITE` 设置，再按以下流程操作；将 `ID`、`LEASE_ID` 和归因字段替换为实际值：

```powershell
python tools/goldbach.py tasks --limit 5
python tools/goldbach.py prepare ID
python tools/goldbach.py report ID
# 仅在实际研究进程存活时每 60 秒续约；使用 report 返回的 LEASE_ID：
python tools/goldbach.py renew-report LEASE_ID --problem goldbach
# 在从证明仓库 origin/main 建立的专用分支提交单个 Lean 文件后，保密直传：
python tools/goldbach.py submit --gap ID --model MODEL_ID --harness HARNESS --harness-version VERSION
python tools/goldbach.py status --gap ID --wait
```

无本地 Lean 或依赖缓存时，可按参与指南在 `submit` 上加 `--no-kproof`，由标准队列编译和核验。核验通过前，不要将证明分支推送到公开 fork 或开证明 PR。其他猜想使用对应指南要求的 `--problem` 参数；模型、Harness 和版本填写实际值，未知时填 `unknown`。

## elan 工具链目录（仅独立 Lean 项目）

以下设置用于实际 Lean/证明项目，web 文档检查不需要安装 elan。若 elan 位于标准用户目录，可在当前会话运行：

```powershell
$env:ELAN_HOME = Join-Path $env:USERPROFILE '.elan'
$env:PATH = (Join-Path $env:ELAN_HOME 'bin') + [IO.Path]::PathSeparator + $env:PATH
elan show
```

若安装在其他位置，将 `ELAN_HOME` 指向实际安装目录；运行 Lean 或 Lake 前设置这些变量。不要修改其他 checkout 或已有验证环境的工具链、依赖与缓存。

## 严格单 Lean/Lake 进程（仅独立 Lean 项目）

`lake env lean ...` 会在 Lean 运行时保留 Lake。严格只允许一个 Lean/Lake 进程时，应预先备妥锁定依赖和项目 `LEAN_PATH`，再直接调用真实工具链的 `lean.exe -j1`。在独立证明 checkout 的 `lean` 目录执行以下块，并将示例文件替换为实际目标模块：

```powershell
if ([string]::IsNullOrWhiteSpace($env:LEAN_PATH) -or $env:LEAN_PATH -match "[\r\n]") {
    throw "Set the project's prepared, single-line LEAN_PATH first."
}
$leanExeLines = @(& elan which lean)
if ($LASTEXITCODE -ne 0 -or $leanExeLines.Count -ne 1 -or
    [string]::IsNullOrWhiteSpace([string]$leanExeLines[0])) {
    throw 'Could not locate a single toolchain executable.'
}
$leanExe = ([string]$leanExeLines[0]).Trim()
if (-not (Test-Path -LiteralPath $leanExe -PathType Leaf)) { throw 'Lean executable missing.' }
$active = Get-Process -Name lean,lake -ErrorAction SilentlyContinue
if ($active) { throw 'A Lean or Lake process is already running.' }
& $leanExe -j1 .\Conjectures\Example.lean
if ($LASTEXITCODE -ne 0) { throw 'Lean verification failed.' }
```

`elan which lean` 用来定位真实工具链，避免调用 elan 的 `lean.exe` 代理。先停止可能自行启动 Lean 的编辑器和其他任务；进程列表检查不是全局锁，`-j1` 也不能阻止其他程序另起进程。

普通已准备项目可用 `lake env powershell.exe -NoProfile -Command '$env:LEAN_PATH'` 读取路径，但缓存需重建时 Lake 可能编译依赖配置；此准备步骤不保证严格单进程。若限制覆盖整轮会话，必须复用预先准备好的单行 `LEAN_PATH`，不要为读取它启动 Lake，也不要使用 `lake build` 或 `lake env lean`。本文不安装依赖，也不认证新 checkout 的缓存。

## web 仓库本地检查

按当前分支的 `AGENTS.md` 执行 `ops/check.sh`。Windows 可显式使用 Git for Windows 的 Bash，避免误用同名 WSL 启动器；确保该 Bash 的 `PATH` 可找到 Python 3（`python3`）和 Node.js：

完整服务器测试还依赖 Unix 的 `fcntl`、符号链接权限及 POSIX 脚本行为，原生 Windows Python 即使通过 Git Bash 启动也可能无法通过全套测试。请保留实际失败项并交由独立的 Linux CI 环境核对；不要把环境阻塞写成通过，也不要借用其他任务的 WSL/验证环境。若测试本身启动 `bash` 子进程，还须确认它没有重新解析到系统 WSL 启动器。

```powershell
& 'C:\Program Files\Git\bin\bash.exe' ops/check.sh
if ($LASTEXITCODE -ne 0) { throw 'Local web checks failed.' }
git diff --check
if ($LASTEXITCODE -ne 0) { throw 'Whitespace check failed.' }
```

若使用原生 PowerShell 运行对应检查，应逐项执行脚本中的 Python 编译检查、`tools/build_assets.py --check`、所有 JavaScript 语法检查、Node 测试及两组 Python 单元测试，并保留退出码；不能只以截图代替这些检查。修改 CLI 源码时还须按 `AGENTS.md` 重新生成资产，文档改动本身不需要改写生成产物。
