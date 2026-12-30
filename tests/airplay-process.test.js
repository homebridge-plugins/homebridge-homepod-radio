import assert from 'node:assert/strict';
import child from 'node:child_process';
import { EventEmitter } from 'node:events';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { syncBuiltinESMExports } from 'node:module';
import { tmpdir } from 'node:os';
import { delimiter, join } from 'node:path';
import { PassThrough } from 'node:stream';
import { finished } from 'node:stream/promises';
import { test } from 'node:test';
import { AirPlayDevice } from '../dist/lib/airplayDevice.js';
import { HomepodRadioPlatformWebActions } from '../dist/platformWebActions.js';
import { PlaybackController } from '../dist/lib/playbackController.js';

function setup(t) {
    const errors = [];
    const warnings = [];
    const logger = {
        error: (message) => errors.push(message), warn: (message) => warnings.push(message), debug() {}, info() {},
    };
    const device = new AirPlayDevice('Living Room', logger, false, 'News');
    const children = [];
    const spawn = t.mock.method(child, 'spawn', () => {
        const playback = new EventEmitter();
        playback.stdin = new PassThrough();
        playback.stdout = new PassThrough();
        playback.stderr = new PassThrough();
        children.push(playback);
        return playback;
    });
    syncBuiltinESMExports();
    t.after(() => {
        spawn.mock.restore();
        syncBuiltinESMExports();
    });
    return { device, children, errors, warnings, logger, spawn };
}

async function close(playback, code, signal = null) {
    playback.stdout.end();
    playback.stderr.end();
    await Promise.all([finished(playback.stdout), finished(playback.stderr)]);
    playback.emit('close', code, signal);
}

test('an asynchronous Python launch error clears playback and logs once', async (t) => {
    const { device, children, errors } = setup(t);
    await device.playStream('https://example.com/radio', 'Morning', 25);
    const playback = children[0];
    playback.emit('error', new Error('spawn python3 ENOENT'));
    assert.equal(device.isPlaying(), true);
    await close(playback, -2);
    assert.equal(device.isPlaying(), false);
    assert.equal(errors.length, 1);
    assert.match(errors[0], /Morning .*example\.com\/radio.*Living Room.*ENOENT/);
});

test('a failing file reports drained Python diagnostics from both pipes', async (t) => {
    const { device, children, errors, spawn } = setup(t);
    await device.playFile('/media/story.mp3', 25);
    const args = spawn.mock.calls[0].arguments[1];
    assert.equal(args[args.indexOf('--volume') + 1], '25');
    const playback = children[0];
    playback.stdout.write('2026-12-09 11:22:33 DEBUG [stream]: routine output\n');
    playback.stdout.write('2026-12-09 11:22:33 ERR');
    playback.emit('exit', 1, null);
    assert.equal(device.isPlaying(), true);
    assert.deepEqual(errors, []);
    playback.stdout.write('OR [stream]: Playback aborted: could not set requested volume');
    playback.stderr.write('stream.py: error: invalid option');
    await close(playback, 1);
    assert.equal(errors.length, 1);
    assert.match(errors[0], /story\.mp3.*Living Room.*exit code 1/);
    assert.match(errors[0], /Playback aborted: could not set requested volume/);
    assert.match(errors[0], /stream\.py: error: invalid option/);
    assert.doesNotMatch(errors[0], /routine output/);
});

test('cold stop waits for exit and closed pipes before allowing replacement', async (t) => {
    const { device, children, errors } = setup(t);
    await device.playFile('/media/story.mp3', 0);
    const playback = children[0];
    const stop = device.stop();
    await Promise.resolve();
    assert.equal(playback.stdin.writableEnded, true);
    assert.equal(device.isPlaying(), true);
    playback.emit('exit', 0, null);
    assert.equal(device.isPlaying(), true);
    assert.equal(await device.playFile('/media/new.mp3', 0), false);
    await close(playback, 0);
    assert.equal(await stop, true);
    assert.equal(device.isPlaying(), false);
    assert.deepEqual(errors, []);
});

test('a forced cold termination blocks future playback when cleanup was not confirmed', async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const { device, children, errors, spawn } = setup(t);
    await device.playFile('/media/story.mp3', 0);
    const playback = children[0];
    playback.pid = 12345;
    const kill = t.mock.method(process, 'kill', () => true);
    assert.equal(spawn.mock.calls[0].arguments[2].detached, true);
    const stop = device.stop();
    await Promise.resolve();
    t.mock.timers.tick(5_000);
    await new Promise(setImmediate);
    assert.deepEqual(kill.mock.calls[0].arguments, [-playback.pid, 'SIGKILL']);
    await close(playback, null, 'SIGKILL');
    assert.equal(await stop, false);
    assert.equal(await device.playStream('https://example.com/new', 'New', 20), false);
    assert.equal(children.length, 1);
    assert.match(errors.join('\n'), /Could not confirm playback stopped/);

    t.mock.timers.tick(30_000);
    assert.equal(device.isPlaying(), false);
    assert.equal(await device.playStream('https://example.com/new', 'New', 20), true);
    await close(children[1], 0);
});

test('a process that outlives a failed stop stays blocked until it has closed and cooled down', async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const { device, children } = setup(t);
    await device.playFile('/media/story.mp3', 0);
    children[0].pid = 12345;
    t.mock.method(process, 'kill', () => true);
    const stop = device.stop();
    await Promise.resolve();
    t.mock.timers.tick(5_000);
    await new Promise(setImmediate);
    t.mock.timers.tick(2_000);
    assert.equal(await stop, false);

    t.mock.timers.tick(300_000);
    assert.equal(device.isPlaying(), true);
    assert.equal(await device.playFile('/media/new.mp3', 0), false);

    await close(children[0], 0);
    t.mock.timers.tick(29_999);
    assert.equal(device.isPlaying(), true);
    t.mock.timers.tick(1);
    assert.equal(await device.playFile('/media/new.mp3', 0), true);
    assert.equal(children.length, 2);
});

test('cold receiver cleanup failure exit blocks playback only until the cooldown ends', async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const { device, children, warnings } = setup(t);
    await device.playFile('/media/story.mp3', 0);
    await close(children[0], 3);
    assert.equal(await device.stop(), false);
    assert.match(warnings[0], /Playback blocked.*Living Room/);
    t.mock.timers.tick(29_999);
    assert.equal(await device.playStream('https://example.com/new', 'New', 20), false);
    assert.equal(children.length, 1);

    t.mock.timers.tick(1);
    assert.equal(device.isPlaying(), false);
    assert.equal(await device.stop(), true);
    assert.equal(await device.playStream('https://example.com/new', 'New', 20), true);
    assert.equal(children.length, 2);
    await close(children[1], 0);
});

test('a station that lost its receiver stops blocking the other stations after the cooldown', async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const { device: magic, children, logger } = setup(t);
    const radio4 = new AirPlayDevice('Living Room', logger, false, 'Radio 4');
    const controller = new PlaybackController();
    const [magicStreamer, radio4Streamer] = [magic, radio4].map((device) => ({
        stopRequested: async () => { if (!await device.stop()) { throw new Error('not stopped'); } },
        volumeUpdated: async () => {},
    }));
    controller.addStreamer(magicStreamer);
    controller.addStreamer(radio4Streamer);
    const pressRadio4 = () => controller.replace(radio4Streamer, 'Living Room', 20, () => {
        void radio4.playStream('https://example.com/radio4', 'Radio 4', 20);
    });

    await magic.playStream('https://example.com/magic', 'Magic', 20);
    await close(children[0], 3);
    await assert.rejects(pressRadio4(), /not stopped/);
    assert.equal(children.length, 1);

    t.mock.timers.tick(30_000);
    assert.equal(await pressRadio4(), true);
    assert.equal(children.length, 2);
    assert.equal(radio4.isPlaying(), true);
    await close(children[1], 0);
});

test('stale child events leave the new radio heartbeat running', async (t) => {
    const { device, children, errors } = setup(t);
    await device.playStream('https://example.com/old', 'Old', 0);
    const old = children[0];
    const replacement = device.playStream('https://example.com/new', 'New', 20);
    assert.equal(children.length, 1);
    await close(old, 0);
    assert.equal(await replacement, true);
    const heartbeat = device.heartbeat;
    old.emit('exit', 0, null);
    old.emit('close', 0, null);
    assert.deepEqual(errors, []);
    assert.equal(device.isPlaying(), true);
    assert.ok(heartbeat);
    assert.equal(device.heartbeat, heartbeat);

    await close(children[1], 0);
    assert.equal(device.isPlaying(), false);
    assert.equal(device.heartbeat, undefined);
});

function setupHeartbeat(t) {
    const fixture = setup(t);
    const ticks = [];
    let now = 0;
    t.mock.method(Date, 'now', () => now);
    t.mock.method(globalThis, 'setInterval', (callback) => {
        ticks.push(callback);
        return ticks.length;
    });
    t.mock.method(globalThis, 'clearInterval', () => {});
    return { ...fixture, ticks, expireHeartbeat: () => { now += 15_000; } };
}

test('heartbeat ticks cannot overlap for a playback process', async (t) => {
    const { device, children, ticks, expireHeartbeat } = setupHeartbeat(t);
    const pending = Promise.withResolvers();
    const title = t.mock.method(device, 'getPlaybackTitle', () => pending.promise);
    await device.playStream('https://example.com/radio', 'Morning', 0);
    expireHeartbeat();
    const firstCheck = ticks[0]();
    await ticks[0]();
    assert.equal(title.mock.callCount(), 1);

    pending.resolve('Another song');
    await Promise.resolve();
    assert.equal(device.isPlaying(), true);
    await close(children[0], 0);
    await firstCheck;
    assert.equal(device.isPlaying(), false);
});

test('a delayed heartbeat cannot stop replacement playback or block its own check', async (t) => {
    const { device, children, ticks, expireHeartbeat, errors } = setupHeartbeat(t);
    const oldTitle = Promise.withResolvers();
    const newTitle = Promise.withResolvers();
    const title = t.mock.method(device, 'getPlaybackTitle', () => newTitle.promise);
    title.mock.mockImplementationOnce(() => oldTitle.promise);
    await device.playStream('https://example.com/old', 'Old', 0);
    expireHeartbeat();
    const oldCheck = ticks[0]();

    const replace = device.playStream('https://example.com/new', 'New', 0);
    await close(children[0], 0);
    await replace;
    const heartbeat = device.heartbeat;
    expireHeartbeat();
    const newCheck = ticks[1]();
    assert.equal(title.mock.callCount(), 2);

    oldTitle.resolve('Old title');
    await oldCheck;
    assert.equal(device.isPlaying(), true);
    assert.equal(device.heartbeat, heartbeat);
    assert.deepEqual(errors, []);

    newTitle.resolve('New title');
    await Promise.resolve();
    assert.equal(device.isPlaying(), true);
    await close(children[1], 0);
    await newCheck;
    assert.equal(device.isPlaying(), false);
});

test('a rejected heartbeat check releases the guard for the next tick', async (t) => {
    const { device, children, ticks, expireHeartbeat, errors } = setupHeartbeat(t);
    const title = t.mock.method(device, 'getPlaybackTitle', async () => 'Another song');
    title.mock.mockImplementationOnce(async () => { throw new Error('title lookup failed'); });
    await device.playStream('https://example.com/radio', 'Morning', 0);
    expireHeartbeat();
    await ticks[0]();
    assert.equal(device.isPlaying(), true);
    assert.equal(errors.length, 1);
    assert.match(errors[0], /Heartbeat check failed.*title lookup failed/);

    const stopped = ticks[0]();
    await Promise.resolve();
    assert.equal(title.mock.callCount(), 2);
    assert.equal(device.isPlaying(), true);
    await close(children[0], 0);
    await stopped;
    assert.equal(device.isPlaying(), false);
});

test('title lookup passes the configured name or identifier to atvremote', async (t) => {
    const { logger } = setup(t);
    const dir = await mkdtemp(join(tmpdir(), 'radio-title-selector-'));
    const originalPath = process.env.PATH;
    t.after(async () => {
        process.env.PATH = originalPath;
        await rm(dir, { recursive: true, force: true });
    });
    await writeFile(join(dir, 'atvremote'), '#!/usr/bin/env node\nconsole.log(JSON.stringify(process.argv.slice(2)));\n', {
        mode: 0o755,
    });
    process.env.PATH = dir + delimiter + originalPath;

    for (const [target, selector] of [
        ['Living Room', '--name'],
        ['AABBCCDDEEFG', '--name'],
        ['4a:A8:53:82:93:7c', '--id'],
        ['4aA85382937c', '--id'],
    ]) {
        const device = new AirPlayDevice(target, logger, false, 'News');
        assert.deepEqual(JSON.parse(await device.getPlaybackTitle()), [selector, target, 'title']);
    }
});

test('a hung title subprocess is killed and the next heartbeat can run', async (t) => {
    const { device, children, ticks, expireHeartbeat, errors } = setupHeartbeat(t);
    const dir = await mkdtemp(join(tmpdir(), 'radio-title-'));
    const pidFile = join(dir, 'hung-title.pid');
    const originalPath = process.env.PATH;
    t.after(async () => {
        process.env.PATH = originalPath;
        await rm(dir, { recursive: true, force: true });
    });
    await writeFile(join(dir, 'atvremote'), [
        '#!/usr/bin/env node',
        "const { existsSync, writeFileSync } = require('node:fs');",
        `const pidFile = ${JSON.stringify(pidFile)};`,
        'if (existsSync(pidFile)) {',
        "    console.log('Another song');",
        '} else {',
        "    process.on('SIGTERM', () => {});",
        '    writeFileSync(pidFile, String(process.pid));',
        '    setTimeout(() => process.exit(0), 12_000);',
        '}',
    ].join('\n'), { mode: 0o755 });
    process.env.PATH = dir + delimiter + originalPath;

    await device.playStream('https://example.com/radio', 'Morning', 0);
    expireHeartbeat();
    await ticks[0]();
    assert.equal(device.isPlaying(), true);
    assert.equal(errors.length, 1);
    assert.match(errors[0], /Heartbeat check failed/);
    const hungPid = Number(await readFile(pidFile, 'utf8'));
    assert.throws(() => process.kill(hungPid, 0), { code: 'ESRCH' });

    const stopped = ticks[0]();
    const playback = children[0];
    await finished(playback.stdin, { readable: false });
    await close(playback, 0);
    await stopped;
    assert.equal(device.isPlaying(), false);
    assert.equal(errors.length, 1);
});

test('invalid configured volume does not start playback', async (t) => {
    const { device, children, errors } = setup(t);
    assert.equal(await device.playFile('/media/story.mp3', -1), false);
    assert.equal(await device.playStream('https://example.com/radio', 'Morning', -1), false);
    assert.equal(children.length, 0);
    assert.equal(errors.length, 2);
    assert.match(errors[0], /Invalid requested volume -1.*story\.mp3.*Living Room/);
});

test('HTTP keeps accepting playback asynchronously when the Python volume precondition later fails', async (t) => {
    const { logger, children, errors, spawn } = setup(t);
    const dir = await mkdtemp(join(tmpdir(), 'radio-http-'));
    t.after(() => rm(dir, { recursive: true, force: true }));
    await writeFile(join(dir, 'story.mp3'), '');
    const actions = new HomepodRadioPlatformWebActions(
        { mediaPath: dir, homepodId: 'Living Room' }, new PlaybackController(), logger,
    );
    const result = await actions.handleAction('/play/story.mp3/25');
    assert.equal(result.error, false);
    assert.equal(children.length, 1);
    const args = spawn.mock.calls[0].arguments[1];
    assert.equal(args[args.indexOf('--volume') + 1], '25');
    assert.deepEqual(errors, []);
    children[0].stdout.write('2026-12-09 11:22:33 ERROR [stream]: Playback aborted');
    await close(children[0], 1);
    assert.match(errors[0], /Playback aborted/);
});

test('standalone volume uses literal arguments and reports a rejected Python command', async (t) => {
    const dir = await mkdtemp(join(tmpdir(), 'radio-volume-'));
    const originalPath = process.env.PATH;
    t.after(async () => {
        process.env.PATH = originalPath;
        await rm(dir, { recursive: true, force: true });
    });
    await writeFile(join(dir, 'python3'), [
        '#!/bin/sh',
        '[ "$2" = "--id" ] && [ "$3" = "Living Room" ] && [ "$4" = "--volume" ] || exit 99',
        '[ "$5" = "20" ] && exit 0',
        "printf '%s\\n' '2026-12-09 11:22:33 INFO [stream]: routine output'",
        "printf '%s\\n' '2026-12-09 11:22:33 ERROR [stream]: speaker rejected volume'",
        'exit 1',
    ].join('\n'), { mode: 0o755 });
    process.env.PATH = dir + delimiter + originalPath;
    const errors = [];
    const device = new AirPlayDevice('Living Room', { error: (msg) => errors.push(msg), debug() {} }, false, 'Volume');
    await device.setVolume(20);
    await assert.rejects(device.setVolume(25), { code: 1 });
    assert.equal(errors.length, 1);
    assert.match(errors[0], /volume 25 failed for Living Room \(exit code 1\)/);
    assert.match(errors[0], /speaker rejected volume/);
    assert.doesNotMatch(errors[0], /routine output/);
});
