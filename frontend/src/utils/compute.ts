import type { ComputePresetRequest, GpuPartitionSnapshot, MemoryPreset, VmSnapshot } from '../types/api';

export const DEFAULT_CPUS = [4, 8, 12];
export const DEFAULT_FIXED_MB = [8192, 12288, 16384, 24576];
export const DEFAULT_GPU_PCT = [25, 50, 75, 100];

export function gb(mb: number) {
  return Number((mb / 1024).toFixed(2));
}

export function formatVramTier(pct: number, hostVramMb?: number | null) {
  return hostVramMb ? `${pct}% (${gb(Math.round(hostVramMb * pct / 100))} GB)` : `${pct}%`;
}

export function shortGpuLabel(gpu: GpuPartitionSnapshot, separator = ' · ') {
  if (gpu.state === 'conflict') return '显卡异常';
  if (gpu.state === 'unknown') return '显卡未知';
  if (gpu.state !== 'attached') return '仅 CPU';
  const name = gpu.gpu_name?.replace(/^(?:NVIDIA(?: GeForce)?|GeForce|AMD|Intel) /i, '') || '独显';
  return gpu.vram_quota_mb ? `${name}${separator}${gb(gpu.vram_quota_mb)}G` : name;
}

export function gpuStatus(gpu: GpuPartitionSnapshot) {
  if (gpu.state === 'conflict') return '显卡直通异常 · 检测到多张分区或配置冲突';
  if (gpu.state === 'unknown') return '显卡直通状态未知';
  if (gpu.state !== 'attached') return '未开启显卡直通 · 仅 CPU 渲染';
  const limit = [
    gpu.vram_quota_mb && `${gb(gpu.vram_quota_mb)} GB`,
    gpu.vram_quota_pct && `${gpu.vram_quota_pct}%`,
  ].filter(Boolean).join(' / ');
  const shared = gpu.quota_mode === 'default_shared' ? ' · 默认满额共享' : '';
  return `已直通 · ${gpu.gpu_name || '独显'}（${limit ? limit + ' 共享上限' : '共享上限未知'}）${shared}`;
}

export function driverStatus(gpu: GpuPartitionSnapshot) {
  const sync = gpu.driver_sync;
  if (sync?.needs_resync) return { tone: 'warn', label: '宿主驱动已更新，建议重新同步' };
  if (sync?.synced) return { tone: 'ok', label: `驱动已同步 ${sync.guest_driver_version ?? ''}`.trim() };
  return { tone: 'warn', label: '未同步客机驱动' };
}

// Show only public exit addresses in compact status views.
export function exitAddress(value: string) {
  if (!value) return '--';
  if (/^\d{1,3}(?:\.\d{1,3}){3}$/.test(value)
    && !/^(?:0|10|127|169\.254|172\.(?:1[6-9]|2\d|3[01])|192\.168|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\./.test(value)) return value;
  if (/^[23][a-f\d]{3}:[a-f\d:]+$/i.test(value)) return value;
  return '地址已隐藏';
}

export function shortRamLabel(vm: VmSnapshot) {
  return vm.dynamic_memory ? `动态 ${gb(vm.memory_min_mb)}-${gb(vm.memory_max_mb)}G` : `固定 ${gb(startupMb(vm))}G`;
}

export function fixedMemoryBadge(vm: VmSnapshot, presets: number[]) {
  if (vm.dynamic_memory || presets.includes(startupMb(vm))) return null;
  return `当前：${gb(startupMb(vm))} GB（自定义）`;
}

export function canAllocate(vm: VmSnapshot, mb: number) {
  const available = vm.host_ram_free_mb + (vm.state === 'Running' ? vm.memory_assigned_mb : 0);
  return mb <= available;
}

export function trackerModel(model: string, resolved?: string | null) {
  return [model, resolved !== model && resolved].filter(Boolean).join(' · ');
}

export function startupMb(vm: VmSnapshot): number {
  return vm.memory_startup_mb ?? (vm.dynamic_memory ? vm.memory_min_mb : vm.memory_max_mb);
}

export function gpuPartition(vm: VmSnapshot): GpuPartitionSnapshot {
  return vm.gpu_partition ?? { state: 'unknown', adapter_count: null } as GpuPartitionSnapshot;
}

export function dynamicLock(vm: VmSnapshot) {
  const { state } = gpuPartition(vm);
  if (state === 'unknown') return { code: 'GPU_STATE_UNKNOWN', message: 'GPU 状态未知，暂时锁定动态内存' };
  if (state === 'attached' || state === 'conflict') {
    return { code: 'GPU_REQUIRES_FIXED_MEMORY', message: 'GPU 分区需要固定内存，动态内存已锁定' };
  }
  return null;
}

export function matchesMemory(vm: VmSnapshot, preset: number | MemoryPreset) {
  if (typeof preset === 'number') return !vm.dynamic_memory && startupMb(vm) === preset;
  return vm.dynamic_memory && vm.memory_min_mb === preset.min_mb
    && startupMb(vm) === preset.startup_mb && vm.memory_max_mb === preset.max_mb;
}

export function memoryLabel(memory: number | Pick<MemoryPreset, 'min_mb' | 'startup_mb' | 'max_mb'>) {
  return typeof memory === 'number' ? `固定 ${memory / 1024} GB`
    : `动态 ${memory.min_mb / 1024}–${memory.max_mb / 1024} GB（启动 ${memory.startup_mb / 1024} GB）`;
}

export function liveMemoryLabel(vm: VmSnapshot) {
  return vm.dynamic_memory
    ? memoryLabel({ min_mb: vm.memory_min_mb, startup_mb: startupMb(vm), max_mb: vm.memory_max_mb })
    : memoryLabel(startupMb(vm));
}

export function computeChanges(vm: VmSnapshot, cpu: number, memory?: number | MemoryPreset, gpuPercent?: number) {
  const payload: Pick<ComputePresetRequest, 'cpu_count' | 'fixed_memory_mb' | 'gpu_vram_percent'> = {};
  const diff: string[] = [];
  let dynamicId: string | undefined;
  if (cpu !== vm.cpu_count) {
    payload.cpu_count = cpu;
    diff.push(`处理器 ${vm.cpu_count} → ${cpu} vCPU`);
  }
  if (memory !== undefined && !matchesMemory(vm, memory)) {
    if (typeof memory === 'number') payload.fixed_memory_mb = memory;
    else dynamicId = memory.id;
    diff.push(`内存 ${liveMemoryLabel(vm)} → ${memoryLabel(memory)}`);
  }
  const gpu = gpuPartition(vm);
  if (gpu.state === 'attached' && gpuPercent !== undefined && gpuPercent !== gpu.vram_quota_pct) {
    payload.gpu_vram_percent = gpuPercent;
    const before = gpu.vram_quota_pct == null ? '未知' : formatVramTier(gpu.vram_quota_pct, gpu.host_vram_mb);
    diff.push('显存上限配额 ' + before + ' → ' + formatVramTier(gpuPercent, gpu.host_vram_mb));
  }
  return { payload, dynamicId, diff };
}
