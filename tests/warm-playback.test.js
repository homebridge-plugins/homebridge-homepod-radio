import assert from 'node:assert/strict';
import child from 'node:child_process';
import { EventEmitter, once } from 'node:events';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { syncBuiltinESMExports } from 'node:module';
import { PassThrough } from 'node:stream';
import { test } from 'node:test';
import { AirPlayDevice } from '../dist/lib/airplayDevice.js';
import { WarmPlayer } from '../dist/lib/warmPlayer.js';
import { PlaybackController } from '../dist/lib/playbackController.js';
import { HomepodRadioPlatformWebActions } from '../dist/platformWebActions.js';

function setup(t, ready = true, storageFile) {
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
    const warm = new WarmPlayer('Living Room', logger, false, storageFile);
    t.mock.method(warm, 'getPlayDuration', async () => 1);
    warm.start();
    const worker = children[0];
    const device = new AirPlayDevice('Living Room', logger, false, 'News', undefined, undefined, warm, storageFile);
    const reply = (message) => worker.stdout.write(JSON.stringify(message) + '\n');
    if (ready) {
        reply({ event: 'ready' });
    }
    t.after(async () => {
        const stopped = warm.stop();
        worker.emit('close', 0, null);
        await stopped;
        spawn.mock.restore();
        syncBuiltinESMExports();
    });
    return { warm, device, worker, spawn, reply, logger, children };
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

test('HomeView warm worker and its cold fallback use the same storage file', async (t) => {
    const file = '/homebridge/paired devices.json';
    const { device, spawn } = setup(t, false, file);
    assert.equal(await device.playFile('test.m3u', 25), true);
    assert.equal(spawn.mock.callCount(), 2);
    for (const { arguments: [, args] } of spawn.mock.calls) {
        const storageArg = args.indexOf('--storage-filename');
        assert.ok(storageArg >= 0);
        assert.equal(args[storageArg + 1], file);
    }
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

test('an unsafe warm reply blocks replacement even after a clean process exit', async (t) => {
    const state = setup(t);
    const controller = new PlaybackController();
    const next = register(controller, state.device);
    const { request, result } = await play(state);
    state.reply({ id: request.id, ok: false, unsafe: true, error: 'TEARDOWN failed' });
    assert.equal(await result, false);
    state.worker.emit('close', 0, null);
    const launch = t.mock.fn();
    await assert.rejects(controller.replace(next, 'Living Room', 25, launch), /Unconfirmed stop/);
    assert.equal(launch.mock.callCount(), 0);
    assert.equal(state.spawn.mock.callCount(), 1);
});

test('timeout keeps ownership until the old worker has closed and ignores late replies', async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const state = setup(t);
    const first = await play(state);
    t.mock.timers.tick(67_000);
    await Promise.resolve();
    assert.equal(state.worker.stdin.writableEnded, true);
    assert.equal(state.device.isPlaying(), true);
    state.reply({ id: first.request.id, ok: false, unavailable: true });
    await Promise.resolve();
    assert.equal(state.device.isPlaying(), true);
    assert.equal(await state.device.playFile('next.mp3', 25), false);
    assert.equal(state.spawn.mock.callCount(), 1);
    state.worker.emit('close', 0, null);
    assert.equal(await first.result, false);
    assert.equal(state.device.isPlaying(), false);
});

test('an active accessory stop waits for confirmed worker close and suppresses late fallback', async (t) => {
    const state = setup(t);
    const { request, result } = await play(state);
    const stopped = state.device.stop();
    await Promise.resolve();
    await Promise.resolve();
    assert.equal(state.worker.stdin.writableEnded, true);
    assert.equal(state.device.isPlaying(), true);
    state.reply({ id: request.id, ok: false, unavailable: true });
    await Promise.resolve();
    assert.equal(state.device.isPlaying(), true);
    state.worker.emit('close', 0, null);
    assert.equal(await stopped, true);
    assert.equal(await result, false);
    assert.equal(state.device.isPlaying(), false);
    assert.equal(state.spawn.mock.callCount(), 1);
});

test('worker shutdown waits for EOF cleanup and suppresses restart and fallback', async (t) => {
    const state = setup(t);
    const { request, result } = await play(state);
    const stopped = state.warm.stop();
    await Promise.resolve();
    assert.equal(state.worker.stdin.writableEnded, true);
    state.reply({ id: request.id, ok: false, unavailable: true });
    assert.equal(state.device.isPlaying(), true);
    state.worker.emit('close', 0, null);
    assert.equal(await stopped, true);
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
    assert.equal(await state.device.playFile('next.mp3', 25), false);
    assert.equal(state.spawn.mock.callCount(), 1);
    state.worker.emit('close', 0, null);
    assert.equal(await result, false);
});

test('worker exit without a reply never replays a dispatched file', async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const state = setup(t);
    const { result } = await play(state);
    state.worker.emit('close', 1, null);
    assert.equal(await result, false);
    assert.equal(state.spawn.mock.callCount(), 1);
});


function register(controller, device) {
    const source = {
        streamerName: () => 'Fixture',
        async stopRequested() {
            if (!await device.stop()) {
                throw new Error('Unconfirmed stop');
            }
        },
        async volumeUpdated() {},
    };
    controller.addStreamer(source);
    return source;
}

test('a canceled queued press never dispatches and repeated presses replace only after close', async (t) => {
    const state = setup(t);
    const controller = new PlaybackController();
    const source = register(controller, state.device);
    const start = (file) => controller.replace(source, 'Living Room', 25, () => {
        void state.device.playFile(file, 25);
    });

    const sent = once(state.worker.stdin, 'data');
    assert.equal(await start('first.mp3'), true);
    assert.equal(JSON.parse((await sent)[0]).file, 'first.mp3');
    const queued = start('queued.mp3');
    controller.cancelStart(source);
    assert.equal(await queued, false);
    assert.equal(state.worker.stdin.readableLength, 0);

    const replacement = start('replacement.mp3');
    await once(state.worker.stdin, 'finish');
    assert.equal(state.spawn.mock.callCount(), 1);
    assert.equal(state.worker.stdin.readableLength, 0);
    state.worker.emit('close', 0, null);
    assert.equal(await replacement, true);
    assert.equal(state.spawn.mock.callCount(), 2);
    assert.ok(state.spawn.mock.calls[1].arguments[1].includes('replacement.mp3'));
    state.children[1].emit('close', 0, null);
});

for (const replacement of ['radio', 'HTTP']) {
    test(`${replacement} waits for active warm cleanup before spawning`, async (t) => {
        const state = setup(t);
        const controller = new PlaybackController();
        register(controller, state.device);
        const { result } = await play(state);

        let next;
        if (replacement === 'HTTP') {
            const dir = await mkdtemp(join(tmpdir(), 'warm-http-'));
            t.after(() => rm(dir, { recursive: true, force: true }));
            await writeFile(join(dir, 'next.mp3'), '');
            const actions = new HomepodRadioPlatformWebActions(
                { mediaPath: dir, homepodId: 'Living Room' }, controller, state.logger,
            );
            next = actions.handleAction('/play/next.mp3/25').then((response) => !response.error);
        } else {
            const radio = new AirPlayDevice('Living Room', state.logger, false, 'Radio');
            next = controller.replace(register(controller, radio), 'Living Room', 25, () => {
                void radio.playStream('https://example.com/radio', 'Radio', 25);
            });
        }
        await once(state.worker.stdin, 'finish');
        assert.equal(state.spawn.mock.callCount(), 1);
        state.worker.emit('close', 0, null);
        assert.equal(await next, true);
        assert.equal(await result, false);
        assert.equal(state.spawn.mock.callCount(), 2);
        state.children[1].emit('close', 0, null);
    });
}

test('failure to terminate a hung worker blocks replacement and cold fallback', async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const state = setup(t);
    await play(state);
    state.worker.kill.mock.mockImplementation(() => { throw new Error('EPERM'); });
    const controller = new PlaybackController();
    register(controller, state.device);
    const launch = t.mock.fn();
    const next = controller.replace({ stopRequested() {} }, 'Living Room', 25, launch);
    const rejection = assert.rejects(next, /Unconfirmed stop/);
    await once(state.worker.stdin, 'finish');
    t.mock.timers.tick(5_000);
    await new Promise(setImmediate);
    assert.deepEqual(state.worker.kill.mock.calls[0].arguments, ['SIGKILL']);
    t.mock.timers.tick(2_000);
    await rejection;
    assert.equal(state.device.isPlaying(), true);
    assert.equal(launch.mock.callCount(), 0);
    assert.equal(state.spawn.mock.callCount(), 1);
});

test('warm playback waits for an active HTTP file to close', async (t) => {
    const state = setup(t);
    const controller = new PlaybackController();
    const source = register(controller, state.device);
    const dir = await mkdtemp(join(tmpdir(), 'warm-replaces-http-'));
    t.after(() => rm(dir, { recursive: true, force: true }));
    await writeFile(join(dir, 'first.mp3'), '');
    const actions = new HomepodRadioPlatformWebActions(
        { mediaPath: dir, homepodId: 'Living Room' }, controller, state.logger,
    );
    assert.equal((await actions.handleAction('/play/first.mp3/25')).error, false);
    const cold = state.children[1];
    const next = controller.replace(source, 'Living Room', 25, () => {
        void state.device.playFile('next.mp3', 25);
    });
    await once(cold.stdin, 'finish');
    assert.equal(actions.isPlaying(), true);
    assert.equal(state.worker.stdin.readableLength, 0);
    const sent = once(state.worker.stdin, 'data');
    cold.emit('close', 0, null);
    assert.equal(await next, true);
    assert.equal(actions.isPlaying(), false);
    const request = JSON.parse((await sent)[0]);
    assert.equal(request.file, 'next.mp3');
    state.reply({ id: request.id, ok: true });
});
