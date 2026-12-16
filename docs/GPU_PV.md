# Hyper-V GPU-PV 实验指南

**Windows 11 与消费级 RTX 的组合属于实验范围。** GPU-PV 让来宾共享宿主显卡的部分资源。能创建分区适配器只说明 Hyper-V 接受了配置。验收时还要在目标来宾、驱动版本和实际远程桌面会话中运行应用测试。

## 1. 在宿主预演

使用管理员权限的 64 位 Windows PowerShell 5.1，在仓库根目录运行。选择一台本机第 2 代 VM，使用固定内存，先处理现有检查点。硬件配置和移除要求 VM 完全关机。脚本保留 VM 的电源状态。

```powershell
Get-VMHostPartitionableGpu | Select-Object Name
$target = @{ VmName = 'vm-test-01' }
.\tools\Sync-VmGpuPartition.ps1 @target -PrepareVm
```

也可将选择器换成 `$target = @{ VmId = '00000000-0000-0000-0000-000000000001' }`。名称必须精确且唯一。多卡宿主需把所选设备的完整 `Name` 赋给 `$target.GpuInstancePath`，后续配置、同步和探测沿用同一选择。

**省略 `-Apply` 只返回 JSON 计划。** 预演不创建目录或状态文件，不进入来宾，不修改 VM。检查 `dry_run`、`gpu`、`settings`、`add_adapter` 和 `remove_adapter`。同步预演依据已发布的 INF 文件名和驱动版本判断，执行时再通过 SetupAPI 核对实际包目录。

| 提示 | 处理 |
| --- | --- |
| `GPU_PV_UNAVAILABLE` / `GPU_NOT_PARTITIONABLE` | 核对本机 Hyper-V PowerShell 模块、显卡和宿主驱动，确认能列出可分区设备。 |
| `FIXED_MEMORY_REQUIRED` / `CHECKPOINTS_PRESENT` | 改用固定内存，按自己的备份策略处理检查点后重试。 |
| `PREPARE_VM_REQUIRED` | 核对自动检查点和保存状态策略，在关机阶段明确选择 `-PrepareVm`。 |
| `FOREIGN_ADAPTER` | 检查已有适配器的实例路径。脚本保留已有设备，拒绝隐式替换。 |
| `VM_BUSY` | 等待同一 VM 的其他操作释放锁，再重新预演。 |

## 2. 关机配置

```powershell
.\tools\Sync-VmGpuPartition.ps1 @target -PrepareVm -Apply
```

`-PrepareVm` 关闭自动检查点，将检查点类型设为 Disabled、自动停止动作设为 ShutDown。已有策略符合要求时可省略此开关。配置会开启来宾控制的缓存类型，并把低位和高位 MMIO（内存映射的设备地址空间）分别提高到至少 1 GiB 和 32 GiB。更大的原值保持不变。已存在的匹配适配器会被复用，所有权仍归原创建者。

状态文件默认在仓库外的 `%ProgramData%\ClaudeVM-Studio\gpupv\<VM-ID>.json`。自定义时将 `$target.StateRoot` 设置为受管理员保护的本机目录，所有阶段使用同一个目录。保留该文件用于恢复。它记录首次修改前的六项设置、工具创建的适配器 ID 和路径、驱动版本、包名、托管文件清单及最后成功阶段。同步判断依赖宿主记录，来宾重装或手工删除文件后需要重新核对该记录。

## 3. 启动来宾并同步 NVIDIA 驱动

启动 VM，等待 64 位 Windows 来宾可用。准备由当前宿主 Windows 账户在本机导出的来宾管理员 PSCredential XML，限制文件访问权限。使用本机固定磁盘上的普通文件，路径各级均需避开符号链接和目录联接。PowerShell Direct 通过 Hyper-V 与来宾通信。

```powershell
$credFile = Join-Path $env:LOCALAPPDATA 'vm-test-01.xml'
Get-Credential | Export-Clixml -LiteralPath $credFile
.\tools\Sync-VmGpuPartition.ps1 @target -SyncDrivers
.\tools\Sync-VmGpuPartition.ps1 @target -SyncDrivers -CredentialFile $credFile -Apply
```

凭据只需首次创建。同步将所选设备匹配到 `Win32_PnPSignedDriver`，再从活动 INF 定位 Driver Store 中的原包。文件先暂存到来宾 System32 下独立的 `GpuPv-*` 目录，核对数量后安装。完整驱动包及子目录保存在 `System32\HostDriverStore\FileRepository\<包名>`。其中 `nvoptix.dll` 与 `nvoptix.bin` 保持相邻，`nvoglv64.dll` 和 `nv-vk*.json` 清单也保留在包内。

来宾 System32 根目录另装以下可用文件。优先取宿主 System32 的同名文件，其次取驱动包内的原始文件并按安装名暂存（如 `vulkan-1-x64.dll` 改为 `vulkan-1.dll`），最后查找包内同名文件。

- `nvapi64.dll`、`nvcuda.dll`、`nvEncodeAPI64.dll`、`nvcuvid.dll`、`nvofapi64.dll`
- `nvml.dll`、`nvidia-smi.exe`、`nvinfo.pb`
- `OpenCL.dll`、`vulkan-1.dll`、`vulkaninfo.exe`

宿主驱动升级或从旧版脚本切换后重新执行同步。`-Apply` 会核对驱动版本、发布的 INF、包名和文件清单，全部一致时跳过传输。传输限时 1800 秒，安装限时 300 秒。遇到 `REBOOT_REQUIRED` 时重启来宾再同步。遇到 `GUEST_TIMEOUT` 时先确认来宾状态和剩余磁盘空间，核对本次暂存目录后重试。逐文件安装中断时，部分文件已更新，整次同步仍需重跑。保留其他包和整个 HostDriverStore。

每次执行 `-SyncDrivers -Apply`，脚本都会在来宾的 64 位会话中检查 Vulkan 驱动清单（ICD）。若 `System32\HostDriverStore\FileRepository\<package>\nv-vk64.json` 存在，脚本会在 `HKLM:\SOFTWARE\Khronos\Vulkan\Drivers` 下以清单的绝对路径为值名，写入 `DWORD = 0` 启用驱动。升级时会清理系统目录下以 `HostDriverStore\FileRepository\nv` 开头、指向当前清单以外路径的 DWORD 值。文件清单与驱动信息一致时仍会修复注册，跳过文件传输。加上 `-Probe` 可在同一会话中继续探测。

脚本还会为每个匹配 `PCI\VEN_1414&DEV_008E*` 的 Display 设备绑定驱动。它读取 `HKLM:\SYSTEM\CurrentControlSet\Enum\<PNPDeviceID>` 下的 `Driver`，定位 `HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\XXXX`。四位编号由设备决定，例如 `0001`。这样 Vulkan 加载器可以按 `AdapterLuid`（本机适配器标识）查找清单。脚本逐级检查 `CurrentControlSet` 下的路径，遇到注册表链接、缺失的键或无效的设备路径与类编号时停止。

下表中的文件都位于 `System32\HostDriverStore\FileRepository\<package>`。两个文件独立检查，各自存在时才写入对应值。

| 文件 | 显示类键中的值名 | 类型 | 数据 |
| --- | --- | --- | --- |
| `nv-vk64.json` | `VulkanDriverName`、`VulkanImplicitLayers` | REG_SZ | 清单绝对路径 |
| `nvoglv64.dll` | `OpenGLDriverName` | REG_MULTI_SZ | 仅含 DLL 绝对路径的一项 |
| `nvoglv64.dll` | `OpenGLFlags`、`OpenGLVersion` | REG_DWORD | 分别为 3、4096 |

来宾驱动文件损坏或内容全为零时，用 `-SyncDrivers -Force` 强制重新传输，即使版本和文件清单一致也会执行。省略 `-Apply` 可预览计划。

```powershell
.\tools\Sync-VmGpuPartition.ps1 @target -SyncDrivers -Force -CredentialFile $credFile -Apply
```

**同步后务必正常关机或重启。** 安装完成后，脚本会在来宾支持 `Write-VolumeCache` 时尝试刷新系统卷缓存。请在来宾内执行 `Restart-Computer`，或在宿主执行 `Stop-VM`，等来宾完全关机后再执行 `Start-VM`。禁止使用 `Restart-VM -Force` 硬重置，以免尚未写入磁盘的数据丢失或驱动文件损坏。

## 4. 分会话验收

宿主可用下列任一入口。同步和探测也可合并使用 `-SyncDrivers -Probe -Apply`。

```powershell
.\tools\Sync-VmGpuPartition.ps1 @target -Probe -CredentialFile $credFile -Apply
.\tools\Test-GuestGpu.ps1 -VmId '00000000-0000-0000-0000-000000000001' -CredentialFile $credFile
```

在交互式 RDP 来宾桌面中单独运行 `powershell.exe -NoProfile -File .\Test-GuestGpu.ps1` 即可对照。独立检测脚本会立即运行。**Embedded RDP 保持 `EnableHardwareMode=false`**，本工具保留现有客户端配置。

- `session` 区分 PSDirect、RDP 和 Local。`checks` 中每项包含 `status` 和 `detail`，状态为 pass、warn、fail 或 skip。
- 查看显示设备和 ConfigManagerErrorCode（设备管理器错误码），再检查 DX12、CUDA、OpenGL 和 Vulkan。DX12 枚举 DXGI 适配器，跳过微软、软件和虚拟显示设备，用 [D3D12CreateDevice](https://learn.microsoft.com/en-us/windows/win32/api/d3d12/nf-d3d12-d3d12createdevice) 逐一测试硬件，报告首个通过的设备名称。多卡来宾还需在应用内核对所用设备。
- PSDirect 会话中，OpenGL 上下文创建失败或返回 `GDI Generic` 时标为 warn，请在 RDP 或本地桌面复测。后两种会话返回 `GDI Generic` 时标为 fail。
- Vulkan 返回硬件名称时，各会话均为 pass。仅在 PSDirect 的非交互式会话（Session 0）中，空结果、物理设备枚举失败或初始化失败标为 warn。此时进入交互式 RDP 桌面复测，并运行 `vulkaninfo.exe --summary` 核对显卡名称。RDP 和 Local 中上述异常均为 fail。软件渲染器名称和 DLL 加载异常在各会话中均为 fail。
- FFmpeg 以 h264_nvenc 实际编码 30 帧 720p 测试图并丢弃输出。Blender 分别以 Cycles CUDA、OptiX 和 EEVEE 渲染 32×32 场景。优先搜索当前会话的 PATH。找不到 Blender 时，再从 Program Files 和 Program Files (x86) 下的 `Blender Foundation\Blender*\blender.exe` 选择版本最高的普通文件。找不到可用程序时标为 skip。

## 5. 关机恢复

```powershell
.\tools\Sync-VmGpuPartition.ps1 @target -Remove
.\tools\Sync-VmGpuPartition.ps1 @target -Remove -Apply
```

移除按记录的 ID 和实例路径核对工具创建的适配器，恢复原 MMIO、缓存类型、自动检查点、检查点类型和停止动作。即使宿主已无法列出原显卡，也可从状态恢复。已有或后来添加的其他适配器、来宾驱动文件均保留。若状态缺失或绑定发生变化，请先核对备份与 `Get-VMGpuPartitionAdapter` 的输出，避免按名称批量删除。

`-Remove` 会保留全局 Vulkan 注册值和显示类键中的绑定。删除驱动文件前，按上面的设备路径核对每个类键，仅清理仍指向待删包的值。清理 `OpenGLFlags` 和 `OpenGLVersion` 前，先确认 `OpenGLDriverName` 仍指向该包且两个数值与表中一致。以下命令仅移除全局清单注册，请将 `<package>` 替换为实际包目录名，在来宾内以管理员身份运行 64 位 PowerShell。

```powershell
$icd = Join-Path ([Environment]::SystemDirectory) 'HostDriverStore\FileRepository\<package>\nv-vk64.json'
Remove-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Khronos\Vulkan\Drivers' -Name $icd
```

## 开发验证

在仓库根目录运行 `python -B tests/test_gpu_partition.py -v`。测试模拟 Hyper-V 和来宾传输，在内存中保存状态，使用 Windows PowerShell 5.1 解析脚本并编译内嵌 C#。实机验收另按前述步骤执行。
