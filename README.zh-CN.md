# ClaudeVM Studio

[English](README.md)

轻量级 Windows 桌面控制台，采用 iOS 27 Liquid Glass 风格。在隔离的 Hyper-V 虚拟机里运行 Claude Code 和 Claude Desktop，集成远程桌面、出口验证、MCP 桥接额度监测和隐私配置。

## 长任务与中断恢复

先确认桥接服务已提供全部[六个 MCP 工具](skills/claude-vm/SKILL.md#6-mcp-tool-reference)，再用 `claude_vm_status()` 检查额度和守护进程状态。

1. `claude_ask` 或 `claude_code` 只提交一次。默认 `timeout_sec=0`，总运行时间不限。轮次仍有上限，审阅默认 25 轮，编辑默认 80 轮，最高 500 轮。对于持续数小时的任务，让 `claude_code` 每完成一节就写入磁盘。
2. 设置 `async_job=True` 可立即返回。同步调用默认等待 `wait_sec=600` 秒。窗口结束时若任务仍在运行，返回 `state="running"`、`detached=True` 和 `job_id`，虚拟机内的进程继续执行。用 `claude_job_status(job_id)` 查询进度，`claude_job_wait(job_id, wait_sec=600)` 再等一个窗口，或用 `claude_job_cancel(job_id)` 有序停止并取回已完成的内容。
3. 运行器通过 `--include-partial-messages` 增量保存文本。API 连续两次出现 `ECONNRESET` 时，任务以 `network_interrupted` 状态结束，防止反复重试。发生网络中断、超时或取消后，先检查 `partial_response_text`、`outputs_dir`、`changed_files`、`resumable_session_id` 和五小时额度，再决定从哪里继续。禁止盲目重试。

### 静默思考期间的 TCP 保活

以管理员身份运行 Windows PowerShell 5.1。工具读取 `config.local.json` 中当前启用的 Studio 配置，使用 `vm.vm_id` 或 `vm.vm_name` 选择虚拟机，通过 `vm.credential_ref` 定位本地凭据 XML。

```powershell
.\tools\Enable-LongStreamKeepAlive.ps1
# 可选操作包括同步宿主机、更新网关 YAML 和显式重启网关任务
.\tools\Enable-LongStreamKeepAlive.ps1 -IncludeHost -MihomoConfigPath $yamlPath -GatewayScheduledTaskName $taskName -RestartGateway
```

[保活脚本](tools/Enable-LongStreamKeepAlive.ps1) 通过 VMBus 配置虚拟机。应用启用 TCP 保活并使用 [Windows 系统默认参数](https://learn.microsoft.com/en-us/windows/win32/winsock/sio-keepalive-vals) 时，连接空闲 45 秒后发送探测包，未收到应答则每 10 秒重试。这有助于在 10–30 分钟的静默期内维持虚拟机到网关的 HTTP CONNECT 连接。可选的 mihomo 更新会在单文档 UTF-8 块状 YAML 顶层设置 `keep-alive-interval: 30` 和 `keep-alive-idle: 60`。请在维护窗口内重启网关。

## v2.2.0 工作站升级

- 在设置中选择 4、8 或 12 个虚拟处理器以及 8、12 或 16 GB 固定内存。运行中的虚拟机会在重启前显示变更供确认。已关机的虚拟机保持关机，动态内存预设单独应用。
- 使用实验性的 GPU 分区加速（GPU-PV）时，先设置固定内存，再用 `tools/Sync-VmGpuPartition.ps1` 同步分区，通过 `tools/Test-GuestGpu.ps1` 检查虚拟机内的设备。11 项隔离审计涵盖 GPU 和内存就绪状态。
- 使用 `tools/Export-VmArtifact.ps1` 将虚拟机产物逐个导出到隔离区，检查后再使用。

## 功能

- **内嵌远程桌面（RDP）** 支持自动调整尺寸和无边框全屏。原生组件从 `native/NativeRdpHost.cs` 在本地编译，仓库只保留可审查的源码。
- **AF_HYPERV 工作台（Workspace）** 在 Studio 内直接绑定宿主机项目目录，自动创建 `git worktree` / 影子副本隔离（不直接改写主工作区），默认过滤 `.git`、`.env`、`node_modules`、`.vscode` 与大体积二进制文件；内置可视化 `gate.py` 同步前安检（密钥、AUP 与宿主机标识强制拦截，`strict_ascii` 支持按项目切换）；通过零 TCP/IP 端口的 `AF_HYPERV` 原生 Socket 将增量文件同步到客机本地 NTFS 目录并驱动官方原版 `claude.exe`，支持 `--include-partial-messages`（`text_delta`）逐字流式输出、`timeout_sec=0` 不限时与最高 500 轮长任务、随时中止（Job Object 清理进程树）以及带冲突检测的红绿 Unified Diff 审核与原子合入/丢弃。
- **系统托盘与单实例唤醒** 关闭窗口后程序留在托盘。左键单击或再次启动快捷方式即可唤醒窗口。右键弹出原生逐像素透明的 iOS 27 液态玻璃圆角动画菜单（`native/NativeTrayMenu.cs`，实时跟随软件深浅主题、配色预设与玻璃滑块），查看虚拟机、网络、桥接服务、额度和桌面状态或快捷操作。
- **网络与出口检查** 提供端口探测、出口 IP 和国家验证、网关重启及配套服务卡片。命令数组 `*_command` 只能在 `config.local.json` 中手动编辑，界面和 HTTP API 均禁止注入命令。
- **Claude MCP 桥接面板** 显示守护进程心跳、虚拟机登录状态、当前模型（`opus`）、五小时和每周额度，以及可选的 Opus 周额度。数据来自本地被动采集。支持按需刷新缓存（`bridge_refresh_quota`）、重置熔断器和查看会话。
- **资源与隐私控制** 提供动态内存监测和快捷预设。RDP 禁用驱动器、打印机、端口、智能卡、USB/PnP 和录音重定向。配合虚拟机组策略 `fEnableTimeZoneRedirection=0` 隔离时区，剪贴板可单独切换。
- **MCP 桥接套件** 包含基于 VMBus 的 `mcp_server.py`、检查失败即阻断的 `gate.py`、本地额度采集脚本和管理员安装脚本。详见[桥接指南](bridge/README.md)。
- **配套智能体技能** [claude-vm/SKILL.md](skills/claude-vm/SKILL.md) 规定了英文 ASCII 预检、Anthropic 使用政策与消费者条款检查、模型选择、会话管理、额度和熔断规则。
- **配置与开源发布** 公开文件使用配置引用，真实地址、凭据和供应商信息留在本机。内置 `--mock` 模式可在无 Hyper-V 的环境预览界面。

## v2 与 v2.1（v2.1.2）

[RFC-0002](rfcs/0002-v2-hardening-and-multi-profile.md) 已通过 PR-1 至 PR-6 实现。桥接安装程序创建受保护的 SYSTEM 守护进程，各实例独立管理凭据、队列和留存策略。Studio 按区块推送状态变化。操作员配置可写时，可在界面调整思考强度。可选的 2.0 配置目录按 ID 绑定虚拟机，检查绑定冲突，切换前断开当前 RDP 会话。只读隔离审计按需运行。1.1 文件在显式升级前保持原格式。

v2.1.0 在修改虚拟机、网络和桥接状态前核对 `expected_snapshot_epoch`，防止旧快照覆盖新状态。清理超时进程时按 Win32 句柄和 `start_ticks` 锁定目标，保留其他交互会话。守护进程每 10 秒写入心跳，超过 90 秒视为过期。`ACTION_BUSY` 保护运行中的任务，结果恢复限于 4 MiB 以下。安装程序支持在原生 Windows 11 环境通过 `PlannedBytes` 无状态回滚，兼容 TrustedInstaller 管理的 `csc.exe`。预编译 `BridgeFileBoundary.dll` 后守护进程冷启动约需 3 秒，`gate.py` 预检速度提升约 11 倍。

## 架构

- **前端** 位于 `frontend/`，使用 React 19、TypeScript、Vite 和 Motion。
- **原生控件** 位于 `native/`，包含基于 C# 5 WinForms 的 RDP 宿主（`ImportRdp.cs`、`NativeRdpHost.cs`）、逐像素透明液态玻璃动画托盘菜单（`NativeTrayMenu.cs`，由 `Build-NativeRdp.ps1` 一同本地编译），以及零外部依赖的 `AF_HYPERV` 宿主通信库与客机常驻代理（`HvSocketBridge.cs`、`Build-HvSocket.ps1`，支持 `--loopback-test` 离线联调测试）。
- **后端** 位于 `backend/`，核心用 Python 3.12 标准库实现 [API 契约](docs/API_CONTRACT.md) 与影子同步/安检/Diff 合入引擎（`workspace_engine.py`）。Windows 桌面外壳可选装 `pywebview` 和 `pythonnet`。`--dev-http` 默认仅允许模拟模式，访问真实环境需显式使用 `--allow-live-http` 和临时 Bearer 令牌。
- **MCP 桥接** 位于 `bridge/`，由 Python 3.12 标准库服务（`mcp_server.py`、`gate.py`、`config_loader.py`）和 Windows PowerShell 5.1 脚本（`bridge/admin/*.ps1`）组成。通过 `Install-Bridge.ps1` 一键部署，详见[安装指南](bridge/README.md)。
- **智能体技能** 位于 `skills/claude-vm/`。[SKILL.md](skills/claude-vm/SKILL.md) 说明如何查询状态、启动任务、查看进度、等待和取消。

## 快速开始

### 1. 前端模拟预览（无需 Hyper-V）

```bash
cd frontend
npm install
npm run dev
```

### 2. Windows 桌面应用（真实 Hyper-V 环境和内嵌 RDP）

```powershell
# 创建本机私有配置。真实 IP 和路径仅保留在本机。
Copy-Item config.example.json config.local.json
# 填写虚拟机名称、受 DPAPI 保护的本地 XML 凭据路径和端口。

# 构建前端
cd frontend
npm install
npm run build
cd ..

# 通过本机 Windows mstscax.dll 编译 RDP 控件
powershell -ExecutionPolicy Bypass -File .\native\Build-NativeRdp.ps1

# 安装桌面依赖并启动。操作 Hyper-V 需管理员权限。
python -m venv .venv
.\.venv\Scripts\pip install -r backend\requirements.txt
.\.venv\Scripts\python -B -m backend
```

### 3. 模拟桌面与后端单元测试

```powershell
python -B -m backend --mock
python -B -m unittest discover -s tests -v
```

`--dev-http` 和其他参数见[后端指南](backend/README.md)。

### 4. 部署 MCP 桥接与配套技能（可选）

参照[桥接指南](bridge/README.md)完成以下步骤。

1. 执行 `Get-Credential | Export-Clixml C:\ProgramData\ClaudeVM-Bridge\guest-cred.xml` 导出一次虚拟机凭据，供 Studio RDP 和桥接复用。
2. 将 `bridge/bridge.config.example.json` 复制为 `bridge/bridge.config.local.json`，填写 Hyper-V 虚拟机名称和虚拟机内的用户名。`gateway.enabled` 默认为 `false`，可独立运行。
3. 以管理员身份运行 `powershell -NoProfile -ExecutionPolicy Bypass -File .\bridge\admin\Install-Bridge.ps1`，安装 SYSTEM VMBus 任务并配置 Claude Code 原生 `statusLine`。安装完成后可直接复制生成的 `mcpServers` 配置。
4. 只将 `skills/claude-vm/SKILL.md` 复制到智能体的 `claude-vm/` 技能目录，例如 `.agents/skills/claude-vm/`。

```powershell
# 离线运行桥接预检与 MCP 测试
python -B -m unittest discover -s bridge -p "test_*.py" -v
```

### 5. 部署 `AF_HYPERV` 工作台客机代理（可选）

如需在 Studio 的「工作台」页签中直接同步本地项目并流式操控客机内的官方 `claude.exe`（不启用 SMB、WebDAV 或 RDP 盘符映射，客机无需安装 Python/Node）：

```powershell
# 1）本地编译 native/ClaudeVMHvSock.dll 与 native/ClaudeVMGuestAgent.exe
powershell -ExecutionPolicy Bypass -File .\native\Build-HvSocket.ps1

# 2）先预演，再以管理员身份注册 AF_HYPERV 服务 GUID 并经 PowerShell Direct 自动部署客机代理
powershell -NoProfile -ExecutionPolicy Bypass -File .\bridge\admin\Install-WorkspaceAgent.ps1 -DryRun
powershell -NoProfile -ExecutionPolicy Bypass -File .\bridge\admin\Install-WorkspaceAgent.ps1

# 3）无 Hyper-V 环境下离线运行原生回环协议与工作台引擎测试
python -B -m unittest tests/test_hvsock_build_and_protocol.py tests/test_workspace_engine.py -v
```

协议帧格式、防侦测隔离边界及 `-SkipGuestDeploy` / `-Uninstall` 参数详见 [AF_HYPERV 工作台通信协议](docs/WORKSPACE_PROTOCOL.md)。

## 技术提案

[RFC-0001](rfcs/0001-host-direct-edit.md) 和 [RFC-0003](rfcs/0003-l3-wireguard-snat-tcp-alignment.md) 仍作为架构设计文档保留。默认 MCP 桥接继续使用 VMBus 暂存校验并禁用 RDP 驱动器重定向（`fDisableCdm=1`）；新增的可选「工作台」（`backend/workspace_engine.py` + `native/HvSocketBridge.cs`）在零共享挂载前提下实现了 `AF_HYPERV` 影子同步与人工 Diff 审核合入工作流。

### [RFC-0001 虚拟机直接编辑宿主机文件](rfcs/0001-host-direct-edit.md)

该提案比较 Claude Code 和 Claude Desktop 直接编辑宿主项目文件的方式及隔离风险。

| 方案 | 传输方式 | `gate.py` 检查 | 结论 |
| --- | --- | --- | --- |
| 当前 v2 基线 | VMBus / PowerShell Direct | 暂存任务双重预检 | 保留为默认方案 |
| 方案 3，受限文件系统 MCP/RPC 代理 | `AF_HYPERV`，无需 TCP/IP | 逐次过滤读写 | 优先验证。虚拟机无挂载，宿主使用 `git worktree` 并审批差异，禁用 shell |
| 方案 1，NTFS 影子副本与原子补丁代理 | `AF_HYPERV` | 同步与应用时检查 | 仅在必须使用虚拟机原生 IDE 或测试工具时考虑 |
| 方案 2，清理后的虚拟挂载（WinFsp / 9P） | `AF_HYPERV` | 逐操作过滤并清理元数据 | 驱动、缓存一致性及文件锁复杂，仅适合 IDE 场景 |
| 方案 4，内部虚拟交换机 SMB3 / SFTP 共享 | 内部虚拟交换机 TCP | 绕过 | 拒绝，存在横向访问和宿主信息泄露风险 |
| 方案 5，RDP 驱动器重定向（`\\tsclient\`）或原始 VHDX | RDP 通道或磁盘块 | 绕过 | 拒绝，暴露范围过大，存在入侵和磁盘损坏风险 |

RFC-0001 重点分析三类风险。

- **间接执行宿主代码** 修改 Git 钩子、编辑器配置、构建或测试脚本后，宿主下次运行相关工具就会执行这些内容。需要用文件句柄限定访问范围，防范符号链接、目录联接、硬链接、备用数据流以及检查与使用之间的竞态。
- **绕过预检与身份泄露** 直接共享会暴露非 ASCII 注释和文件名、宿主路径和用户名、`.env` 凭据、Git 时区、文件所有者标识和 `Zone.Identifier` 元数据。
- **数据丢失与并发冲突** 应使用独立、可丢弃的 `git worktree`，在宿主审核差异，处理共享冲突。文件代理以普通用户运行，与 SYSTEM 任务守护进程分离。

详见[直接编辑的威胁模型与原型约束](rfcs/0001-host-direct-edit.md)、[多配置与安全加固计划](rfcs/0002-v2-hardening-and-multi-profile.md)、[暂缓的三层网络与 TCP 对齐方案](rfcs/0003-l3-wireguard-snat-tcp-alignment.md)和[提案索引](rfcs/README.md)。

## 文档

- [AF_HYPERV 工作台通信协议](docs/WORKSPACE_PROTOCOL.md)
- [实验性 Hyper-V GPU 分区指南](docs/GPU_PV.md)
- [虚拟机产物隔离导出](docs/ARTIFACT_EXPORT.md)
- [系统架构](docs/ARCHITECTURE.md)
- [后端指南](backend/README.md)
- [iOS 27 Liquid Glass 设计规范](docs/DESIGN_SYSTEM_IOS27.md)
- [前后端 API 契约](docs/API_CONTRACT.md)
- [MCP 桥接安装指南](bridge/README.md)
- [配套智能体技能](skills/claude-vm/SKILL.md)
- [技术提案索引](rfcs/README.md)

## 许可证

MIT
