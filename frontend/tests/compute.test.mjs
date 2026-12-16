import test from 'node:test';
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import {
  computeChanges, dynamicLock, gpuPartition, liveMemoryLabel, matchesMemory, startupMb,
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
  await mock.vmPower('stop');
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
  await mock.vmPower('stop', epoch);
  const result = await mock.applyComputePreset({ cpu_count: 6, fixed_memory_mb: 10240, allow_restart: false },
    { expectedSnapshotEpoch: epoch });
  assert.equal(result.data.state, 'Off');
  assert.equal(result.data.memory_assigned_mb, 0);
  assert.equal(result.data.memory_startup_mb, 10240);
  assert.equal(result.data.cpu_count, 6);
});
