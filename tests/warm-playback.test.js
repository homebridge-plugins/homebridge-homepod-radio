import assert from 'node:assert/strict';
import child from 'node:child_process';
import { EventEmitter } from 'node:events';
import { syncBuiltinESMExports } from 'node:module';
import { PassThrough } from 'node:stream';
import { test } from 'node:test';
import { AirPlayDevice } from '../dist/lib/airplayDevice.js';
import { WarmPlayer } from '../dist/lib/warmPlayer.js';

function setup(t, ready = true) {
    const logger = { debug() {}, info() {}, warn() {}, error() {} };
    const children = [];
    const spawn = t.mock.method(child, 'spawn', () => {
        const process = new EventEmitter();
        process.stdin = new PassThrough();
        process.stdout = new PassThrough();
        process.stderr = new PassThrough();
        process.kill = t.mock.fn();
        children.push(process);
        return process;
    });
    syncBuiltinESMExports();
    const warm = new WarmPlayer('Living Room', logger, false);
    t.mock.method(warm, 'getPlayDuration', async () => 1);
    warm.start();
    const worker = children[0];
    const device = new AirPlayDevice('Living Room', logger, false, 'News', undefined, undefined, warm);
    const reply = (message) => worker.stdout.write(JSON.stringify(message) + '\n');
    if (ready) {
        reply({ event: 'ready' });
    }
    t.after(() => {
        warm.stop();
        spawn.mock.restore();
        syncBuiltinESMExports();
    });
    return { warm, device, worker, spawn, reply };
}

async function play({ device, worker }, file = 'test.m3u', volume = 25) {
    const sent = new Promise((resolve) => worker.stdin.once('data', (data) => resolve(JSON.parse(data))));
    const result = device.playFile(file, volume);
    return { request: await sent, result };
}

test('an undispatched request falls back to the cold script with the requested volume', async (t) => {
    const { device, spawn, worker } = setup(t, false);
    assert.equal(await device.playFile('test.m3u', 25), true);
    assert.equal(worker.stdin.readableLength, 0);
    assert.equal(spawn.mock.callCount(), 2);
    assert.match(spawn.mock.calls[1].arguments[1][0], /stream\.py$/);
    assert.deepEqual(spawn.mock.calls[1].arguments[1].slice(-2), ['--volume', '25']);
});

test('only explicit pre-playback unavailability permits fallback after dispatch', async (t) => {
    const state = setup(t);
    const { request, result } = await play(state);
    state.reply({ id: request.id, ok: false, unavailable: true, error: 'could not connect' });
    assert.equal(await result, true);
    assert.equal(state.spawn.mock.callCount(), 2);
});

test('warm volume and partial playlist failures never spawn cold playback', async (t) => {
    const state = setup(t);
    for (const error of ['requested volume failed', '1/3 files failed', 'unexpected TypeError']) {
        const { request, result } = await play(state);
        assert.equal(request.volume, 25);
        state.reply({ id: request.id, ok: false, error });
        assert.equal(await result, false);
        assert.equal(state.device.isPlaying(), false);
    }
    assert.equal(state.spawn.mock.callCount(), 1);
});

test('timeout and late response cannot trigger fallback or resolve another request', async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const state = setup(t);
    const first = await play(state);
    t.mock.timers.tick(67_000);
    assert.equal(await first.result, false);

    const next = await play(state, 'next.mp3');
    state.reply({ id: first.request.id, ok: false, unavailable: true });
    await Promise.resolve();
    assert.equal(state.device.isPlaying(), true);
    state.reply({ id: next.request.id, ok: true });
    assert.equal(await next.result, true);
    assert.equal(state.spawn.mock.callCount(), 1);
});

test('a stopped accessory cannot fall back on a late unavailable response', async (t) => {
    const state = setup(t);
    const { request, result } = await play(state);
    await state.device.stop();
    assert.equal(state.device.isPlaying(), false);
    state.reply({ id: request.id, ok: false, unavailable: true });
    assert.equal(await result, false);
    assert.equal(state.spawn.mock.callCount(), 1);
});

test('worker shutdown settles an in-flight request without fallback', async (t) => {
    const state = setup(t);
    const { request, result } = await play(state);
    state.warm.stop();
    assert.deepEqual(state.worker.kill.mock.calls[0].arguments, ['SIGINT']);
    state.reply({ id: request.id, ok: false, unavailable: true });
    assert.equal(await result, false);
    assert.equal(state.spawn.mock.callCount(), 1);
});

test('a failed duration probe hands the playlist to the warm worker', async (t) => {
    const state = setup(t);
    state.warm.getPlayDuration.mock.mockImplementation(async () => { throw new Error('missing entry'); });
    const { request, result } = await play(state);
    assert.equal(request.file, 'test.m3u');
    state.reply({ id: request.id, ok: true });
    assert.equal(await result, true);
    assert.equal(state.spawn.mock.callCount(), 1);
});

test('a stop during the duration probe prevents dispatch and fallback', async (t) => {
    const { warm, device, worker, spawn } = setup(t);
    let finishProbe;
    warm.getPlayDuration.mock.mockImplementation(() => new Promise((resolve) => { finishProbe = resolve; }));
    const result = device.playFile('test.m3u', 25);
    await device.stop();
    finishProbe(1);
    assert.equal(await result, false);
    assert.equal(worker.stdin.readableLength, 0);
    assert.equal(spawn.mock.callCount(), 1);
});

test('a write failure leaves the outcome ambiguous and blocks fallback while the worker may still run', async (t) => {
    const state = setup(t);
    const { result } = await play(state);
    state.worker.stdin.emit('error', new Error('broken pipe'));
    assert.equal(await result, false);
    assert.equal(await state.device.playFile('next.mp3', 25), false);
    assert.equal(state.spawn.mock.callCount(), 1);
});

test('worker exit without a reply never replays a dispatched file', async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const state = setup(t);
    const { result } = await play(state);
    state.worker.emit('close', 1, null);
    assert.equal(await result, false);
    assert.equal(state.spawn.mock.callCount(), 1);
});
