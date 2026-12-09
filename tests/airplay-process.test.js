import assert from 'node:assert/strict';
import child from 'node:child_process';
import { EventEmitter } from 'node:events';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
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
    const logger = { error: (message) => errors.push(message), debug() {}, info() {} };
    const device = new AirPlayDevice('Living Room', logger, false, 'News');
    const children = [];
    const spawn = t.mock.method(child, 'spawn', () => {
        const playback = new EventEmitter();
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
    return { device, children, errors, logger, spawn };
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
    assert.equal(device.isPlaying(), false);
    await close(playback, -2);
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
    assert.equal(device.isPlaying(), false);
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

test('intentional stop is quiet and stale child events leave the new radio heartbeat running', async (t) => {
    const { device, children, errors } = setup(t);
    const kill = t.mock.method(process, 'kill', () => true);
    await device.playStream('https://example.com/old', 'Old', 0);
    const old = children[0];
    old.pid = 12345;
    await device.stop();
    assert.deepEqual(kill.mock.calls[0].arguments, [12345, 'SIGKILL']);
    await device.playStream('https://example.com/new', 'New', 20);
    const heartbeat = device.heartbeat;
    old.stdout.write('late output\n');
    old.emit('exit', null, 'SIGKILL');
    await close(old, null, 'SIGKILL');
    assert.deepEqual(errors, []);
    assert.equal(device.isPlaying(), true);
    assert.ok(heartbeat);
    assert.equal(device.heartbeat, heartbeat);

    const replacement = children[1];
    replacement.emit('exit', null, 'SIGTERM');
    await close(replacement, null, 'SIGTERM');
    assert.equal(device.isPlaying(), false);
    assert.equal(device.heartbeat, undefined);
    assert.equal(errors.length, 1);
    assert.match(errors[0], /New .*Living Room.*SIGTERM/);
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
