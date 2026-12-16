import type { ComputePresetRequest, GpuPartitionSnapshot, MemoryPreset, VmSnapshot } from '../types/api';

export const DEFAULT_CPUS = [4, 8, 12];
export const DEFAULT_FIXED_MB = [8192, 12288, 16384];

export function startupMb(vm: VmSnapshot): number {
  return vm.memory_startup_mb ?? (vm.dynamic_memory ? vm.memory_min_mb : vm.memory_max_mb);
}

export function gpuPartition(vm: VmSnapshot): GpuPartitionSnapshot {
  return vm.gpu_partition ?? { state: 'unknown', adapter_count: null };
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

export function computeChanges(vm: VmSnapshot, cpu: number, memory?: number | MemoryPreset) {
  const payload: Pick<ComputePresetRequest, 'cpu_count' | 'fixed_memory_mb'> = {};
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
  return { payload, dynamicId, diff };
}
