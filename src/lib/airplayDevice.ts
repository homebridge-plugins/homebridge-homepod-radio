import { Logger } from 'homebridge';

import { WarmPlayer } from './warmPlayer.js';
import { stopPlaybackProcess } from './playbackProcess.js';

import * as child from 'child_process';
import * as path from 'path';
import { createInterface } from 'readline';
import { promisify } from 'util';
import { fileURLToPath } from 'url';

const execFileAsync = promisify(child.execFile);

const pythonLogLevel = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} ([A-Z]+) \[/;

class PythonDiagnostics {
    private readonly lines: string[] = [];
    private readonly includeContinuation = { stdout: false, stderr: true };

    public add(line: string, pipe: 'stdout' | 'stderr'): void {
        const level = pythonLogLevel.exec(line)?.[1];
        if (level) {
            this.includeContinuation[pipe] = ['WARNING', 'ERROR', 'CRITICAL'].includes(level);
        }
        if (line.trim() && this.includeContinuation[pipe]) {
            this.lines.push(line.slice(0, 1000));
            if (this.lines.length > 30) {
                this.lines.shift();
            }
        }
    }

    public suffix(): string {
        return this.lines.length ? `\n${this.lines.join('\n')}` : '';
    }
}

const __filename = fileURLToPath(import.meta.url);

/**
 * AirPlay device
 */

export class AirPlayDevice {
    private readonly HEARTBEAT_TIMEOUT = 5000;
    private readonly LAST_SEEN_THRESHOLD_MS = 10000;
    private static readonly PLAYBACK_TITLE_TIMEOUT_MS = 5000;
    // How long to leave the receiver alone after an unconfirmed cleanup.
    private static readonly UNSAFE_COOLDOWN_MS = 30_000;

    private readonly DEFAULT_ARTWORK_URL =
        'https://www.apple.com/v/apple-music/q/images/shared/og__ckjrh2mu8b2a_image.png';

    private streaming: child.ChildProcess | undefined;
    private warmPlayback?: AbortController;
    private lastSeen!: number;
    private heartbeat: ReturnType<typeof setInterval> | undefined;
    private playbackClosed?: Promise<boolean>;
    private stopping?: Promise<boolean>;
    private unsafe = false;
    private unsafeTimer: ReturnType<typeof setTimeout> | undefined;

    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    private readonly debug: (message: string, ...parameters: any[]) => void;
    private readonly pluginPath: string;

    constructor(
        private readonly homepodId: string,
        private readonly logger: Logger,
        private readonly verboseMode: boolean,
        private readonly streamerName: string,
        private readonly streamMetadataUrl?: string,
        private readonly streamArtworkUrl?: string,
        private readonly warmPlayer?: WarmPlayer,
    ) {
        this.debug = this.verboseMode ? this.logger.info.bind(this.logger) : this.logger.debug.bind(this.logger);
        this.pluginPath = path.resolve(path.dirname(__filename), '..', '..');
    }

    public async getPlaybackTitle(): Promise<string> {
        // Match the MAC and 12-hex formats recognized by the Python players.
        const isIdentifier = /^[0-9a-f]{12}$/i.test(this.homepodId)
            || /^[0-9a-f]{2}(?::[0-9a-f]{2}){5}(?=\n?$)/i.test(this.homepodId);
        const selector = isIdentifier ? '--id' : '--name';
        const result = await execFileAsync('atvremote', [selector, this.homepodId, 'title'], {
            timeout: AirPlayDevice.PLAYBACK_TITLE_TIMEOUT_MS,
            killSignal: 'SIGKILL',
        });
        return result.stdout.replace(/\r?\n|\r/g, ' ');
    }

    public async setVolume(volume: number): Promise<void> {
        const scriptPath = path.resolve(path.dirname(__filename), '..', 'stream.py');
        try {
            await execFileAsync('python3', [scriptPath, '--id', this.homepodId, '--volume', String(volume)]);
        } catch (err) {
            const failure = err as NodeJS.ErrnoException & {
                stdout?: string;
                stderr?: string;
                signal?: NodeJS.Signals;
            };
            const diagnostics = new PythonDiagnostics();
            for (const line of (failure.stdout ?? '').split(/\r?\n/)) {
                diagnostics.add(line, 'stdout');
            }
            for (const line of (failure.stderr ?? '').split(/\r?\n/)) {
                diagnostics.add(line, 'stderr');
            }
            const reason = failure.signal ? `signal ${failure.signal}` :
                typeof failure.code === 'number' ? `exit code ${failure.code}` :
                    failure.code ?? failure.message;
            this.logger.error(
                `[${this.streamerName}] Python volume ${volume} failed for ${this.homepodId} (${reason})` +
                diagnostics.suffix(),
            );
            throw err;
        }
    }

    public async playFile(filePath: string, volume: number): Promise<boolean> {
        const context = `file playback ${filePath} on ${this.homepodId}`;
        if (!this.validPlaybackVolume(volume, context)) {
            return false;
        }
        if (this.isPlaying()) {
            return false;
        }
        if (this.warmPlayer) {
            const playback = new AbortController();
            this.warmPlayback = playback;
            try {
                const result = await this.warmPlayer.playFile(filePath, volume, this.streamerName, playback.signal);
                if (result === 'unsafe') {
                    this.unsafe = true;
                }
                if (playback.signal.aborted) {
                    return false;
                }
                if (result === 'played') {
                    this.debug(`[${this.streamerName}] Finished file streaming ${filePath} (warm)`);
                    return true;
                }
                if (result !== 'unavailable') {
                    return false;
                }
                this.debug(`[${this.streamerName}] Warm worker unavailable; using cold playback`);
            } catch (err) {
                this.logger.warn(`[${this.streamerName}] Warm play error: ${err}`);
                return false;
            } finally {
                if (this.warmPlayback === playback) {
                    this.warmPlayback = undefined;
                }
            }
        }

        // create pipe for the command:
        const scriptPath = path.resolve(path.dirname(__filename), '..', 'stream.py');

        const streamParams: string[] = [
            scriptPath,
            '--id',
            this.homepodId,
            '--title',
            this.streamerName,
            '--album',
            this.streamerName,
            '--file',
            filePath,
            '--verbose',
            '--volume',
            '' + volume,
        ];

        this.debug(`[${this.streamerName}] Child: python3 ${streamParams.join(' ')}`);

        return !!this.launchPlayback(streamParams, context);
    }

    public async playStream(streamUrl: string, streamName: string, volume: number): Promise<boolean> {
        const context = `radio playback ${streamName} (${streamUrl}) on ${this.homepodId}`;
        if (!this.validPlaybackVolume(volume, context)) {
            return false;
        }
        if (this.isPlaying() && !await this.stop()) {
            return false;
        }
        if (this.isPlaying()) {
            return false;
        }

        // create pipe for the command:
        const scriptPath = path.resolve(path.dirname(__filename), '..', 'stream.py');

        const streamParams: string[] = [
            scriptPath,
            '--id',
            this.homepodId,
            '--title',
            streamName,
            '--album',
            this.streamerName,
            '--stream_url',
            streamUrl,
            '--stream_timeout',
            '30',
            '--stream_metadata',
            this.streamMetadataUrl ? this.streamMetadataUrl : '-1',
            '--stream_artwork',
            this.streamArtworkUrl ? this.streamArtworkUrl : this.DEFAULT_ARTWORK_URL,
            '--volume',
            '' + volume,
            '--verbose',
        ];

        this.logger.debug(`[${this.streamerName}] Child: python3 ${streamParams.join(' ')}`);

        let lastSeen = Date.now();
        const playback = this.launchPlayback(streamParams, context, () => {
            lastSeen = Date.now();
        });
        if (!playback) {
            return false;
        }

        let heartbeatInFlight = false;
        this.heartbeat = setInterval(async () => {
            if (heartbeatInFlight || this.streaming !== playback || Date.now() - lastSeen <= this.LAST_SEEN_THRESHOLD_MS) {
                return;
            }
            heartbeatInFlight = true;
            try {
                await this.checkHeartbeat(playback, context);
            } finally {
                heartbeatInFlight = false;
            }
        }, this.HEARTBEAT_TIMEOUT);
        return true;
    }

    private validPlaybackVolume(volume: number, context: string): boolean {
        if (Number.isFinite(volume) && volume >= 0) {
            return true;
        }
        this.logger.error(`[${this.streamerName}] Invalid requested volume ${volume} for ${context}`);
        return false;
    }

    private launchPlayback(
        args: string[],
        context: string,
        onOutput?: () => void,
    ): child.ChildProcess | undefined {
        let playback: child.ChildProcessWithoutNullStreams;
        try {
            playback = child.spawn('python3', args, {
                cwd: this.pluginPath,
                detached: true,
                env: { ...process.env, HOMEPOD_RADIO_MANAGED_PLAYBACK: '1' },
            });
        } catch (err) {
            this.logger.error(`[${this.streamerName}] Could not launch Python for ${context}: ${err}`);
            return undefined;
        }

        clearInterval(this.heartbeat);
        this.heartbeat = undefined;
        this.streaming = playback;

        const diagnostics = new PythonDiagnostics();
        for (const pipe of ['stdout', 'stderr'] as const) {
            playback[pipe].on('data', (data) => {
                this.debug(`[${this.streamerName}] Streaming data: ${data}`);
                if (this.streaming === playback) {
                    onOutput?.();
                }
            });
            createInterface({ input: playback[pipe], crlfDelay: Infinity }).on('line', (line) => {
                diagnostics.add(line, pipe);
            });
        }

        let processError: Error | undefined;
        playback.once('spawn', () => {
            if (this.streaming === playback) {
                this.logger.info(`[${this.streamerName}] Started ${context}`);
            }
        });
        playback.stdin?.on('error', (err) => {
            this.debug(`[${this.streamerName}] Playback input closed: ${err}`);
        });
        playback.on('error', (err) => {
            processError ??= err;
        });
        // Close follows exit/error and includes any diagnostics still in the pipes.
        this.playbackClosed = new Promise((resolve) => {
            playback.once('close', (code, signal) => {
                const neverStarted = !!processError && playback.pid === undefined;
                // Python reserves exit code 3 for incomplete receiver cleanup.
                const clean = neverStarted || (!signal && (code === 0 || code === 1 || code === 2));
                // Also covers a process that outlived a failed stop and closed late.
                if (!clean || this.unsafe) {
                    this.blockUntilCooldown();
                }
                this.clearPlayback(playback);
                if (processError || signal || code !== 0) {
                    const reason = processError ? processError.message : signal ? `signal ${signal}` : `exit code ${code}`;
                    this.logger.error(`[${this.streamerName}] Python failed for ${context} (${reason})` + diagnostics.suffix());
                }
                resolve(clean);
            });
        });
        return playback;
    }

    private async checkHeartbeat(playback: child.ChildProcess, context: string): Promise<void> {
        try {
            const title = await this.getPlaybackTitle();
            this.debug(`[${this.streamerName}] Received from device: ${this.homepodId}; Title: ${title}`);
            if (this.streaming === playback) {
                if (await this.stop()) {
                    this.logger.info(`[${this.streamerName}] Streaming finished - restart canceled`);
                }
            }
        } catch (err) {
            if (this.streaming === playback) {
                this.logger.error(`[${this.streamerName}] Heartbeat check failed for ${context}: ${err}`);
            }
        }
    }

    /**
     * Python and FFmpeg have closed, so the connection to the receiver is gone
     * even though it never confirmed cleanup. Block playback only for a while.
     */
    private blockUntilCooldown(): void {
        this.unsafe = true;
        clearTimeout(this.unsafeTimer);
        this.unsafeTimer = setTimeout(() => {
            this.unsafe = false;
            this.logger.info(`[${this.streamerName}] Playback on ${this.homepodId} is available again`);
        }, AirPlayDevice.UNSAFE_COOLDOWN_MS);
        this.unsafeTimer.unref();
    }

    private clearPlayback(playback: child.ChildProcess): void {
        if (this.streaming === playback) {
            this.streaming = undefined;
            clearInterval(this.heartbeat);
            this.heartbeat = undefined;
        }
    }

    public async stop(): Promise<boolean> {
        if (this.stopping) {
            return this.stopping;
        }
        if (this.unsafe) {
            this.logger.warn(`[${this.streamerName}] Playback blocked: cleanup was not confirmed on ${this.homepodId}`);
            return false;
        }

        const warm = this.warmPlayback;
        const playback = this.streaming;
        const closed = this.playbackClosed;
        if (!warm && !playback) {
            return true;
        }

        warm?.abort();
        clearInterval(this.heartbeat);
        this.heartbeat = undefined;
        this.stopping = Promise.resolve().then(async () => {
            const clean = warm
                ? await this.warmPlayer!.cancel(warm.signal)
                : await stopPlaybackProcess(playback!, closed!, this.logger, this.homepodId, true);
            if (clean) {
                this.warmPlayback = undefined;
                this.logger.info(`[${this.streamerName}] Streaming finished - stop requested`);
            } else {
                this.unsafe = true;
                this.logger.error(`[${this.streamerName}] Could not confirm playback stopped on ${this.homepodId}`);
            }
            this.stopping = undefined;
            return clean;
        });
        return this.stopping;
    }

    public isPlaying(): boolean {
        return this.unsafe || !!this.stopping || !!this.streaming || !!this.warmPlayback;
    }
}
