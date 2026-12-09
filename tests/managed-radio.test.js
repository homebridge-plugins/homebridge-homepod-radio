import assert from 'node:assert/strict';
import child from 'node:child_process';
import { once } from 'node:events';
import { copyFile, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { syncBuiltinESMExports } from 'node:module';
import { tmpdir } from 'node:os';
import { delimiter, join } from 'node:path';
import { test } from 'node:test';
import { AirPlayDevice } from '../dist/lib/airplayDevice.js';
import { PlaybackController } from '../dist/lib/playbackController.js';

test('stalled radio artwork and metadata allow cleanup and replacement on the same controller', {
    timeout: 25_000,
}, async (t) => {
    const dir = await mkdtemp(join(tmpdir(), 'managed-radio-'));
    const children = [];
    const server = createServer();
    const spawn = child.spawn;
    t.after(async () => {
        for (const { process: playback } of children) {
            if (playback.exitCode === null && playback.signalCode === null && playback.pid) {
                process.kill(-playback.pid, 'SIGKILL');
            }
        }
        server.closeAllConnections();
        server.close();
        syncBuiltinESMExports();
        await rm(dir, { recursive: true, force: true });
    });
    await copyFile(new URL('./fixtures/managed_radio_receiver.py', import.meta.url), join(dir, 'sitecustomize.py'));
    await writeFile(join(dir, 'ffmpeg'), [
        '#!/usr/bin/env python3',
        'import os, signal, sys',
        'print(f"TEST_FFMPEG {os.getpid()}", file=sys.stderr, flush=True)',
        'signal.pause()',
    ].join('\n'), { mode: 0o755 });
    const spawnMock = t.mock.method(child, 'spawn', (command, args, options) => {
        const playback = spawn(command, args, {
            ...options,
            env: { ...options.env, PATH: dir + delimiter + process.env.PATH, PYTHONPATH: dir },
        });
        let ffmpegStarted;
        const ffmpegReady = new Promise((resolve) => { ffmpegStarted = resolve; });
        const record = { process: playback, closed: once(playback, 'close'), output: '', ffmpegReady };
        for (const pipe of [playback.stdout, playback.stderr]) {
            pipe.on('data', (data) => {
                record.output += data;
                if (/TEST_FFMPEG \d+\n/.test(record.output)) {
                    ffmpegStarted();
                }
            });
        }
        children.push(record);
        return playback;
    });
    t.after(() => {
        spawnMock.mock.restore();
        syncBuiltinESMExports();
    });
    syncBuiltinESMExports();

    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const url = `http://127.0.0.1:${server.address().port}`;
    const logger = { debug() {}, info() {}, error() {} };
    const controller = new PlaybackController();
    const register = (device) => {
        const source = {
            async stopRequested() {
                if (!await device.stop()) {
                    throw new Error('Receiver cleanup is unconfirmed');
                }
            },
            async volumeUpdated() {},
        };
        controller.addStreamer(source);
        return source;
    };
    const file = new AirPlayDevice('Living Room', logger, false, 'File');
    const fileSource = register(file);

    for (const stalled of ['artwork', 'metadata']) {
        const stall = once(server, 'request');
        const radio = new AirPlayDevice(
            'Living Room', logger, false, 'News', stalled === 'metadata' ? url : undefined,
            stalled === 'artwork' ? url : '-1',
        );
        const radioSource = register(radio);
        const first = children.length;
        assert.equal(await controller.replace(radioSource, 'Living Room', 0, () => {
            void radio.playStream(url, 'News', 0);
        }), true);
        const [, response] = await stall;
        response.writeHead(200);
        response.write('partial body');
        const disconnected = once(response, 'close');
        await children[first].ffmpegReady;

        assert.equal(await controller.replace(fileSource, 'Living Room', 0, () => {
            void file.playFile('/media/story.mp3', 0);
        }), true);
        const [previous, replacement] = children.slice(first);
        await disconnected;
        assert.deepEqual(await previous.closed, [0, null], previous.output);
        assert.match(previous.output, /TEST_RECEIVER_CLEAN/);
        const ffmpeg = previous.output.match(/TEST_FFMPEG (\d+)/);
        assert.ok(ffmpeg, previous.output);
        assert.throws(() => process.kill(Number(ffmpeg[1]), 0), { code: 'ESRCH' });
        assert.deepEqual(await replacement.closed, [0, null], replacement.output);
        assert.match(replacement.output, /TEST_FILE_PLAYED[\s\S]*TEST_RECEIVER_CLEAN/);
    }

    await t.test('forced termination closes the FFmpeg pipe and keeps the receiver protected', async () => {
        const stall = once(server, 'request');
        const radio = new AirPlayDevice('Living Room', logger, false, 'News', undefined, url);
        const radioSource = register(radio);
        assert.equal(await controller.replace(radioSource, 'Living Room', 0, () => {
            void radio.playStream(url, 'News', 0);
        }), true);
        const [, response] = await stall;
        const disconnected = once(response, 'close');
        const previous = children.at(-1);
        await previous.ffmpegReady;
        process.kill(previous.process.pid, 'SIGSTOP');
        const launch = t.mock.fn();
        await assert.rejects(controller.replace(fileSource, 'Living Room', 0, launch), /unconfirmed/);
        await disconnected;
        // FFmpeg holds an inherited stderr pipe. Closing it proves the
        // fallback signal reached the child as well as the frozen Python.
        assert.deepEqual(await previous.closed, [null, 'SIGKILL']);
        assert.equal(launch.mock.callCount(), 0);
    });
});
