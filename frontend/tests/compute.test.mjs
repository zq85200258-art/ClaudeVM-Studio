import test from 'node:test';
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import {
  canAllocate, computeChanges, driverStatus, dynamicLock, exitAddress, fixedMemoryBadge, formatVramTier, gpuPartition,
  gpuStatus, liveMemoryLabel, matchesMemory, shortGpuLabel, shortRamLabel, startupMb, trackerModel,
} from '../src/utils/compute.ts';

// Resolve the same extensionless relative imports as Vite without writing build output.
const hooks = registerHooks({
  load(url, context, next) {
    const loaded = next(url, context);
    if (!url.endsWith('/services/bridge.ts')) return loaded;
    return { ...loaded, source: 'import.meta.env = {};\n' + loaded.source };
  },
  resolve(specifier, context, next) {
    return next(specifier.startsWith('../') && !specifier.endsWith('.ts') ? specifier + '.ts' : specifier, context);
  },
});
const { bridgeClient, snapshotCursor } = await import('../src/services/bridge.ts');
hooks.deregister();

globalThis.window = { location: { hash: '', search: '' }, setTimeout, clearTimeout };
const client = () => new bridgeClient.constructor();
const preset = { id: 'test', min_mb: 4096, startup_mb: 8192, max_mb: 12288 };
const vm = {
  cpu_count: 4, dynamic_memory: true, memory_startup_mb: 8192, memory_assigned_mb: 6144,
  memory_min_mb: 4096, memory_max_mb: 12288, gpu_partition: { state: 'detached', adapter_count: 0 },
};

const attached = {
  state: 'attached', adapter_count: 1, gpu_name: 'NVIDIA GeForce RTX 5070 Ti',
  quota_mode: 'default_shared', host_vram_mb: 16384, vram_quota_mb: 16384, vram_quota_pct: 100,
};

test('VRAM tiers use physical capacity and fall back to percentages', () => {
  assert.deepEqual([25, 50, 75, 100].map((pct) => formatVramTier(pct, attached.host_vram_mb)),
    ['25% (4 GB)', '50% (8 GB)', '75% (12 GB)', '100% (16 GB)']);
  assert.equal(formatVramTier(25, 6144), '25% (1.5 GB)');
  assert.equal(formatVramTier(50, null), '50%');
});

test('GPU summaries distinguish shared limits, missing metadata, conflicts and driver drift', () => {
  assert.equal(shortGpuLabel(attached), 'RTX 5070 Ti · 16G');
  assert.equal(shortGpuLabel(attached, ' '), 'RTX 5070 Ti 16G');
  assert.equal(shortGpuLabel({ ...attached, gpu_name: null, vram_quota_mb: 8192 }), '独显 · 8G');
  assert.equal(shortGpuLabel({ ...attached, vram_quota_mb: null }), 'RTX 5070 Ti');
  assert.equal(shortGpuLabel({ state: 'conflict' }), '显卡异常');
  assert.equal(shortGpuLabel({ state: 'unknown' }), '显卡未知');
  for (const state of ['detached', 'unavailable']) assert.equal(shortGpuLabel({ state }), '仅 CPU');
  assert.equal(gpuStatus(attached), '已直通 · NVIDIA GeForce RTX 5070 Ti（16 GB / 100% 共享上限） · 默认满额共享');
  assert.doesNotMatch(gpuStatus({ ...attached, quota_mode: 'capped' }), /默认满额共享/);
  const sync = { synced: true, guest_driver_version: '1.2' };
  assert.equal(driverStatus({ driver_sync: sync }).label, '驱动已同步 1.2');
  assert.equal(driverStatus({ driver_sync: { ...sync, needs_resync: true } }).tone, 'warn');
  assert.equal(driverStatus(attached).label, '未同步客机驱动');
});

test('compact status views show only public exit addresses', () => {
  assert.equal(exitAddress(''), '--');
  assert.equal(exitAddress('203.0.113.10'), '203.0.113.10');
  assert.equal(exitAddress('2001:db8::1'), '2001:db8::1');
  for (const value of ['localhost', '::1', 'invalid']) assert.equal(exitAddress(value), '地址已隐藏');
});

test('custom fixed RAM remains visible without staging a replacement or overcommitting host RAM', () => {
  const fixed = { ...vm, dynamic_memory: false, memory_startup_mb: 10240, state: 'Running', host_ram_free_mb: 2048 };
  assert.equal(shortRamLabel(vm), '动态 4-12G');
  assert.equal(shortRamLabel(fixed), '固定 10G');
  assert.equal(fixedMemoryBadge(fixed, [8192, 12288]), '当前：10 GB（自定义）');
  assert.equal(fixedMemoryBadge(fixed, [10240]), null);
  assert.equal(fixedMemoryBadge(vm, []), null);
  assert.deepEqual(computeChanges(fixed, 8, startupMb(fixed)).payload, { cpu_count: 8 });
  assert.ok(canAllocate(fixed, 8192));
  assert.ok(!canAllocate(fixed, 8193));
  assert.ok(!canAllocate({ ...fixed, state: 'Off' }, 8192));
});

test('VRAM shares one confirmation diff with CPU and fixed RAM and ignores unchanged or detached limits', () => {
  const current = { ...vm, dynamic_memory: false, gpu_partition: attached };
  const change = computeChanges(current, 8, 12288, 50);
  assert.deepEqual(change.payload, { cpu_count: 8, fixed_memory_mb: 12288, gpu_vram_percent: 50 });
  assert.deepEqual(change.diff, ['处理器 4 → 8 vCPU', '内存 固定 8 GB → 固定 12 GB', '显存上限配额 100% (16 GB) → 50% (8 GB)']);
  assert.deepEqual(computeChanges(current, 4, 8192, 100).diff, []);
  assert.deepEqual(computeChanges(vm, 4, undefined, 25).payload, {});
  const unknown = { ...current, gpu_partition: { ...attached, vram_quota_pct: null } };
  assert.deepEqual(computeChanges(unknown, 4, undefined, 75).diff, ['显存上限配额 未知 → 75% (12 GB)']);
});

test('mock probe and combined preset honor the epoch, restart and quota', async () => {
  const mock = client();
  const { data: { snapshot_epoch: epoch } } = await mock.getSnapshot();
  assert.equal((await mock.vmProbeGpu('stale')).error.code, 'PROFILE_CHANGED');
  assert.equal((await mock.vmProbeGpu(epoch)).data.summary_code, 'UNATTACHED');
  mock.mockState.vm.gpu_partition = { ...attached };
  assert.equal((await mock.vmProbeGpu(epoch)).data.checks.cuda, 'pass');
  const options = { expectedSnapshotEpoch: epoch };
  const change = computeChanges(mock.mockState.vm, 8, 12288, 75);
  assert.equal((await mock.vmApplyComputePreset(change.payload, options)).error.code, 'CONFIRM_RESTART_REQUIRED');
  const result = await mock.vmApplyComputePreset({ ...change.payload, allow_restart: true }, options);
  assert.equal(result.data.gpu_partition.vram_quota_mb, 12288);
  assert.equal(result.data.gpu_partition.probe, null);
  assert.ok((await mock.vmPower('stop', epoch, true)).ok);
  assert.equal((await mock.vmProbeGpu(epoch)).data.summary_code, 'VM_OFF');
});

test('model validation accepts alias and full ID forms and tracker avoids duplicates', () => {
  const mock = client();
  const save = (default_model) => mock.handleMockAction('save_config', { bridge: { default_model } });
  for (const model of ['opus', 'sonnet', 'opus-5-6', 'sonnet-4-6', 'claude-opus-5-6', 'claude-opus-4-5-20251101']) {
    assert.ok(save(model).ok, model);
    assert.ok(save(model + '[1m]').ok, model);
  }
  for (const model of ['claude-opus', 'opus-3-5', 'sonnet-4-6-20251301', 'opus[2m]', 'opus-5-6 ']) {
    assert.equal(save(model).error.code, 'CONFIG_INVALID');
  }
  assert.equal(trackerModel('opus', 'claude-opus-5-6'), 'opus · claude-opus-5-6');
  assert.equal(trackerModel('opus', null), 'opus');
  assert.equal(trackerModel('claude-opus-5-6', 'claude-opus-5-6'), 'claude-opus-5-6');
  assert.equal(trackerModel('', 'claude-opus-5-6'), 'claude-opus-5-6');
});

test('fixed preset matching ignores runtime allocation', () => {
  assert.equal(matchesMemory(vm, 8192), false);
  assert.equal(matchesMemory({ ...vm, dynamic_memory: false }, 8192), true);
  assert.equal(matchesMemory({ ...vm, dynamic_memory: false }, 12288), false);
});

test('dynamic preset matching checks all three bounds and mode', () => {
  assert.equal(matchesMemory(vm, preset), true);
  for (const key of ['min_mb', 'startup_mb', 'max_mb']) {
    assert.equal(matchesMemory(vm, { ...preset, [key]: 1024 }), false);
  }
  assert.equal(matchesMemory({ ...vm, dynamic_memory: false }, preset), false);
});

test('CPU-only change leaves memory untouched', () => {
  const change = computeChanges(vm, 8, preset);
  assert.deepEqual(change.payload, { cpu_count: 8 });
  assert.equal(change.dynamicId, undefined);
  assert.deepEqual(change.diff, ['处理器 4 → 8 vCPU']);
});

test('combined compute change sends both settings in one request', () => {
  const change = computeChanges(vm, 12, 16384);
  assert.deepEqual(change.payload, { cpu_count: 12, fixed_memory_mb: 16384 });
  assert.equal(change.diff.length, 2);
  assert.equal(computeChanges({ ...vm, dynamic_memory: false }, 4, preset).dynamicId, preset.id);
});

test('GPU memory mode lock also covers direct legacy mock actions', () => {
  const mock = client();
  for (const state of ['attached', 'conflict', 'unknown', 'unavailable', 'detached']) {
    mock.mockState.vm.gpu_partition.state = state;
    const expected = { attached: 'GPU_REQUIRES_FIXED_MEMORY', conflict: 'GPU_REQUIRES_FIXED_MEMORY',
      unknown: 'GPU_STATE_UNKNOWN' }[state];
    assert.equal(dynamicLock(mock.mockState.vm)?.code, expected);
    const res = mock.handleMockAction('vm_apply_memory_preset', { preset_id: 'heavy', allow_restart: true });
    assert.equal(res.error?.code, expected);
  }
});

test('offline memory display and legacy snapshot fallback', () => {
  const off = { ...vm, state: 'Off', dynamic_memory: false, memory_assigned_mb: 0 };
  assert.equal(liveMemoryLabel(off), '固定 8 GB');
  assert.equal(startupMb({ ...off, memory_startup_mb: undefined }), off.memory_max_mb);
  assert.equal(startupMb({ ...vm, memory_startup_mb: undefined }), vm.memory_min_mb);
  assert.deepEqual(gpuPartition({}), { state: 'unknown', adapter_count: null });
});

test('stale profile result rejection and hardware reset on switch', async () => {
  const mock = client();
  const { data, generation } = await mock.getSnapshot();
  mock.mockState.vm.cpu_count = 12;
  mock.mockState.vm.gpu_partition = { state: 'attached', adapter_count: 1 };
  const pending = mock.applyComputePreset({ cpu_count: 8, allow_restart: true }, { expectedSnapshotEpoch: data.snapshot_epoch });
  mock.selectMockProfile(mock.projectedMockProfile());
  assert.equal((await pending).error.code, 'PROFILE_CHANGED');
  const delta = (await mock.getSnapshotDelta(snapshotCursor(data), generation)).data;
  assert.equal(delta.full, true);
  assert.equal(delta.snapshot.vm.cpu_count, 4);
  assert.equal(delta.snapshot.vm.gpu_partition.state, 'detached');
  assert.equal(delta.snapshot.vm.memory_assigned_mb, 0);
});

test('mock restart confirmation and preset validation precede mutation', async () => {
  const mock = client();
  const before = (await mock.getSnapshot()).data.vm;
  assert.equal((await mock.applyComputePreset({ cpu_count: 8, allow_restart: false })).error.code, 'CONFIRM_RESTART_REQUIRED');
  assert.equal((await mock.applyMemoryPreset('heavy', false)).error.code, 'CONFIRM_RESTART_REQUIRED');
  for (const invalid of [{}, { cpu_count: true }]) {
    assert.equal(mock.handleMockAction('vm_apply_compute_preset', { ...invalid, allow_restart: true }).error.code, 'INVALID_PAYLOAD');
  }
  for (const invalid of [
    { cpu_count: 7 }, { fixed_memory_mb: 1 }, { cpu_count: 8, extra: true },
    { cpu_count: 8, preset_id: undefined }, { cpu_count: 8, expected_snapshot_epoch: '' },
  ]) {
    assert.equal(mock.handleMockAction('vm_apply_compute_preset', { ...invalid, allow_restart: true }).error.code, 'INVALID_PAYLOAD');
  }
  assert.equal(mock.mockState.vm.cpu_count, before.cpu_count);
  assert.equal(mock.mockState.vm.memory_startup_mb, before.memory_startup_mb);
});

test('snapshot delta preservation across combined change and offline dynamic start', async () => {
  const mock = client();
  const { data, generation } = await mock.getSnapshot();
  const res = await mock.applyComputePreset({ cpu_count: 8, fixed_memory_mb: 16384, allow_restart: true });
  assert.equal(res.ok, true);
  const delta = (await mock.getSnapshotDelta(snapshotCursor(data), generation)).data;
  assert.equal(delta.full, false);
  assert.deepEqual(Object.keys(delta.changed), ['vm']);
  assert.equal(delta.changed.vm.cpu_count, 8);
  assert.equal(delta.changed.vm.dynamic_memory, false);
  for (const field of ['min', 'max', 'startup', 'assigned']) assert.equal(delta.changed.vm['memory_' + field + '_mb'], 16384);
  assert.equal(data.vm.cpu_count, 4);
  assert.ok((await mock.vmPower('stop', undefined, true)).ok);
  mock.mockState.config_summary.memory_presets_mb.push(preset);
  const off = (await mock.applyMemoryPreset(preset.id, false)).data;
  assert.equal(off.memory_assigned_mb, 0);
  assert.equal(off.memory_startup_mb, 8192);
  assert.equal((await mock.vmPower('start')).data.memory_assigned_mb, 8192);
});

test('DEMO audit includes both workstation checks', async () => {
  const { data } = await client().runIsolationAudit('default', 0);
  assert.equal(data.checks.length, 11);
  assert.ok(data.checks.every(({ code }) => code === 'DEMO'));
  assert.deepEqual(data.checks.slice(-2).map(({ check }) => check), ['gpu_acceleration', 'memory_footprint']);
});

test('custom presets survive config edits and offline compute does not boot the VM', async () => {
  const mock = client();
  const { data } = await mock.getSnapshot();
  const epoch = data.snapshot_epoch;
  const saved = await mock.saveConfig({ vm: { cpu_presets: [6], fixed_memory_presets_mb: [10240] } }, epoch);
  assert.equal(saved.ok, true);
  const updated = (await mock.getSnapshot()).data;
  assert.equal(updated.snapshot_epoch, epoch);
  assert.deepEqual(updated.config_summary.cpu_presets, [6]);
  assert.ok((await mock.vmPower('stop', epoch, true)).ok);
  const result = await mock.applyComputePreset({ cpu_count: 6, fixed_memory_mb: 10240, allow_restart: false },
    { expectedSnapshotEpoch: epoch });
  assert.equal(result.data.state, 'Off');
  assert.equal(result.data.memory_assigned_mb, 0);
  assert.equal(result.data.memory_startup_mb, 10240);
  assert.equal(result.data.cpu_count, 6);
});

test('power requests preserve epoch position and omit default force', async () => {
  const mock = client();
  mock.callAction = (name, payload) => ({ name, payload });
  assert.deepEqual(await mock.vmPower('stop'), { name: 'vm_power', payload: { action: 'stop' } });
  assert.deepEqual((await mock.vmPower('restart', 'first', false)).payload,
    { action: 'restart', expected_snapshot_epoch: 'first' });
  assert.deepEqual((await mock.vmPower('stop', 'first', true)).payload,
    { action: 'stop', expected_snapshot_epoch: 'first', force: true });
});

test('busy mock power leaves the desktop, GPU and uptime untouched and honors force only for the active profile', async () => {
  const mock = client();
  const { data: { snapshot_epoch: epoch } } = await mock.getSnapshot();
  const { bridge, vm } = mock.mockState;
  vm.rdp_state = 'connected';
  vm.gpu_partition.probe = { summary_code: 'fixture' };
  const before = structuredClone(vm);
  for (const force of [0, 1, null, 'true']) {
    assert.equal((await mock.vmPower('stop', epoch, force)).error.code, 'INVALID_PAYLOAD');
  }
  assert.equal((await mock.vmPower('start', epoch, true)).error.code, 'INVALID_PAYLOAD');
  assert.equal((await mock.vmPower('restart', 'stale', true)).error.code, 'PROFILE_CHANGED');
  for (const signal of [{ live_job: { active: true } }, { active_job_id: 'fixture' },
    { queues: { queued: 1, running: 0 } }, { queues: { running: 1, queued: 0 } }]) {
    Object.assign(bridge, { enabled: true, live_job: null, active_job_id: null, queues: { queued: 0, running: 0 } }, signal);
    for (const action of ['stop', 'restart']) {
      assert.equal((await mock.vmPower(action, epoch)).error.code, 'ACTION_BUSY');
      assert.ok(vm.uptime_sec >= before.uptime_sec);
      assert.deepEqual(vm, { ...before, uptime_sec: vm.uptime_sec });
    }
  }
  assert.equal((await mock.vmPower('restart', epoch, true)).data.rdp_state, 'disconnected');
  assert.equal(bridge.queues.running, 0);
  bridge.enabled = false;
  bridge.queues.queued = 1;
  assert.equal((await mock.vmPower('stop', epoch)).data.state, 'Off');
});
