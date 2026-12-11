import { Logger } from 'homebridge';

import * as child from 'child_process';
import * as path from 'path';
import * as readline from 'readline';
import { fileURLToPath } from 'url';
import { getAudioDuration } from "audio-duration-lite";
import * as fs from 'fs';
import { stopPlaybackProcess } from './playbackProcess.js';

const __filename = fileURLToPath(import.meta.url);

export type WarmPlayResult = 'played' | 'unavailable' | 'failed' | 'ambiguous' | 'unsafe';

interface PendingRequest {
    id: string;
    signal?: AbortSignal;
    resolve: (result: WarmPlayResult) => void;
    timer: ReturnType<typeof setTimeout>;
}

/**
 * Supervises a single resident `warm-worker.py` process that holds one warm
 * pyatv connection to the HomePod and replays audio files on it. Shared by all
 * audio-button accessories for a given homepodId.
 *
 * The worker is spawned once and kept alive; if it crashes it is restarted with
 * exponential backoff. Each play is a newline-delimited JSON request/response on
 * the worker's stdin/stdout (logs come back on stderr). When the worker is not
 * ready, an undispatched request can fall back to the per-press spawn path.
 */
export class WarmPlayer {
    private worker: child.ChildProcess | undefined;
    private rl: readline.Interface | undefined;
    private ready = false;
    private closed?: Promise<boolean>;
    private retiring?: Promise<boolean>;
    private unsafe = false;
    private restartTimer?: ReturnType<typeof setTimeout>;
    private stopped = false;
    private restartDisabled = false;

    private restartDelay = 1000;
    private readonly MAX_RESTART_DELAY = 30000;
    private startAttempts = 0;
    private readonly MAX_START_ATTEMPTS = 3;
    private readonly MIN_PLAY_TIMEOUT_MS = 60 * 1000; // 60 seconds

    private nextId = 1;
    private pending?: PendingRequest;

    private readonly scriptPath: string;
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    private readonly debug: (message: string, ...parameters: any[]) => void;

    constructor(
        private readonly homepodId: string,
        private readonly logger: Logger,
        private readonly verboseMode: boolean,
        private readonly homeViewCredentialsFile?: string,
    ) {
        this.debug = this.verboseMode ? this.logger.info.bind(this.logger) : this.logger.debug.bind(this.logger);
        // dist/lib/warmPlayer.js -> ../warm-worker.py == dist/warm-worker.py
        this.scriptPath = path.resolve(path.dirname(__filename), '..', 'warm-worker.py');
    }

    public start(): void {
        if (this.stopped || this.restartDisabled || this.worker || this.retiring || this.unsafe) {
            return;
        }

        this.startAttempts += 1;

        const args = ['-u', this.scriptPath, '--id', this.homepodId];
        if (this.homeViewCredentialsFile) {
            args.push('--storage-filename', this.homeViewCredentialsFile);
        }
        if (this.verboseMode) {
            args.push('--verbose');
        }

        if (this.startAttempts === 1) {
            this.logger.warn(`Attempting to start warm worker for HomePod '${this.homepodId}' (max start attempts: ${this.MAX_START_ATTEMPTS})`);
        }

        this.logger.debug(`Starting warm worker (attempt ${this.startAttempts}/${this.MAX_START_ATTEMPTS}): python3 ${args.join(' ')}`);

        this.restartTimer = undefined;
        this.worker = child.spawn('python3', args, { env: { ...process.env } });

        this.rl = readline.createInterface({ input: this.worker.stdout! });
        this.rl.on('line', (line) => this.handleLine(line));

        this.worker.stderr!.on('data', (data) => {
            this.logWorkerStderr(data.toString());
        });

        this.worker.on('error', (err) => {
            this.logger.error(`Warm worker spawn error: ${err}`);
        });

        // Writable errors can arrive after write() returns.
        this.worker.stdin!.on('error', (err) => {
            this.logger.warn(`Warm worker stdin error: ${err}`);
            this.ready = false;
            if (this.pending) {
                void this.retire();
            }
        });

        this.closed = new Promise((resolve) => {
            this.worker!.once('close', (code, signal) => {
                this.logger.debug(`Warm worker exited code=${code} signal=${signal}`);
                this.ready = false;
                this.rl?.close();
                this.rl = undefined;
                this.worker = undefined;
                const clean = code === 0 && !signal;
                if (!clean && this.pending) {
                    this.markUnsafe();
                }
                this.settlePending(this.unsafe ? 'unsafe' : 'ambiguous');
                resolve(clean);
                if (!this.retiring) {
                    this.scheduleRestart();
                }
            });
        });
    }

    private logWorkerStderr(output: string): void {
        const lines = output
            .split(/\r?\n/)
            .map((line) => line.trim())
            .filter((line) => line.length > 0);

        // The worker logs to stderr as "<date> <time> <LEVEL> [warm-worker]: <message>".
        // Strip that prefix so Homebridge doesn't double-stamp it, and route by the
        // worker's own level instead of guessing from keywords.
        const prefix =
            /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+\[[^\]]*\]:\s*(.*)$/;

        for (const line of lines) {
            const match = prefix.exec(line);
            if (match) {
                const [, level, message] = match;
                if (level === 'ERROR' || level === 'CRITICAL') {
                    // We don't want a lot of noise during startup, so
                    // suppress any error output until final attempt
                    if (this.startAttempts > 0 && this.startAttempts < this.MAX_START_ATTEMPTS) {
                        this.logger.debug(`Warm worker: ${message}`);
                    } else {
                        this.logger.error(`Warm worker: ${message}`);
                    }
                } else if (level === 'WARNING') {
                    this.logger.warn(`Warm worker: ${message}`);
                } else {
                    this.debug(`Warm worker: ${message}`);
                }
                continue;
            }

            // Lines without the worker's standard prefix (e.g. raw traceback
            // continuation lines): fall back to a keyword heuristic.
            if (/traceback|error|exception|module not found/i.test(line)) {
                this.logger.error(`Warm worker: ${line}`);
            } else {
                this.logger.warn(`Warm worker: ${line}`);
            }
        }
    }

    private handleLine(line: string): void {
        const trimmed = line.trim();
        if (!trimmed) {
            return;
        }
        // eslint-disable-next-line @typescript-eslint/no-explicit-any
        let msg: any;
        try {
            msg = JSON.parse(trimmed);
        } catch {
            this.debug(`Warm worker non-JSON output: ${trimmed}`);
            return;
        }

        if (!msg || typeof msg !== 'object' || this.stopped || this.retiring) {
            return;
        }

        if (msg.event === 'ready') {
            this.ready = true;
            this.restartDelay = 1000; // healthy start resets backoff
            this.startAttempts = 0;
            this.logger.info('Warm worker ready (connection held warm)');
            return;
        }

        const pending = this.pending;
        if (pending && String(msg.id) === pending.id && typeof msg.ok === 'boolean') {
            if (!msg.ok && msg.error) {
                this.logger.warn(`Warm play failed: ${msg.error}`);
            }
            if (msg.unsafe === true) {
                this.markUnsafe();
                this.settlePending('unsafe');
            } else {
                this.settlePending(msg.ok ? 'played' : msg.unavailable === true ? 'unavailable' : 'failed');
            }
        }
    }

    private scheduleRestart(): void {
        if (this.stopped || this.unsafe || this.restartTimer) {
            return;
        }
        const nextAttempt = this.startAttempts + 1;
        if (nextAttempt > this.MAX_START_ATTEMPTS) {
            this.restartDisabled = true;
            this.startAttempts = 0;
            this.logger.error(`Warm worker failed to start after ${this.MAX_START_ATTEMPTS} attempts. Disabling warm connection until Homebridge restarts`);
            return;
        }
        const delay = this.restartDelay;
        this.restartDelay = Math.min(this.restartDelay * 2, this.MAX_RESTART_DELAY);
        this.logger.debug(`Restarting warm worker in ${delay}ms (attempt ${nextAttempt}/${this.MAX_START_ATTEMPTS})`);
        this.restartTimer = setTimeout(() => this.start(), delay);
    }

    private settlePending(result: WarmPlayResult): void {
        const pending = this.pending;
        if (pending) {
            clearTimeout(pending.timer);
            this.pending = undefined;
            pending.resolve(result);
        }
    }

    public isReady(): boolean {
        return this.ready && !this.retiring && !this.unsafe && !!this.worker?.stdin?.writable;
    }

    private async getPlayDuration(filePath: string): Promise<number> {
        var duration = 0;

        var fileExtension = filePath.split('.').pop();
        if (fileExtension === 'm3u' || fileExtension === 'm3u8') {
            // Calculate the duration of the playlist by adding individual file durations

            const audio_folder = path.dirname(filePath);

            const fileStream = fs.createReadStream(filePath);
            const rl = readline.createInterface({input: fileStream, crlfDelay: Infinity});
            for await (const line of rl) {
                const playlistFile = line.trim();
                if (
                    playlistFile.match(/^[A-Za-z0-9]/) &&    // file path starts with letter or number
                    !playlistFile.match(/^[A-Za-z]:\\/) &&   // file does not start with "x:\"
                    !playlistFile.match(/^http[s]?:\//)      // file does not start with "http(s)"
                ) {                    
                    duration += Math.ceil(await getAudioDuration(audio_folder + '/' + playlistFile));
                }
            }
        } else {
            duration += Math.ceil(await getAudioDuration(filePath));
        }

        // Round up to the next integer value
        return duration;
    }

    public async playFile(filePath: string, volume: number, title: string, signal?: AbortSignal): Promise<WarmPlayResult> {
        const worker = this.worker;
        if (this.stopped || signal?.aborted) {
            return 'ambiguous';
        }
        if (this.unsafe) {
            return 'unsafe';
        }
        if (this.retiring || this.pending) {
            return 'ambiguous';
        }
        if (!this.isReady()) {
            return 'unavailable';
        }

        let playDuration = 0;
        try {
            const duration = await this.getPlayDuration(filePath);
            if (Number.isFinite(duration)) {
                playDuration = duration;
            }
        } catch (err) {
            // A missing or unreadable entry must still reach Python's per-file retry loop.
            this.debug(`Could not estimate warm playback duration for ${filePath}: ${err}`);
        }

        if (this.stopped || signal?.aborted) {
            return 'ambiguous';
        }
        if (this.unsafe) {
            return 'unsafe';
        }
        if (this.retiring || this.pending) {
            return 'ambiguous';
        }
        if (worker !== this.worker || !this.isReady()) {
            return 'unavailable';
        }

        const id = String(this.nextId++);
        const payload = JSON.stringify({ id, cmd: 'play', file: filePath, volume, title }) + '\n';

        return new Promise<WarmPlayResult>((resolve) => {
            const dynamicTimeout = Math.max(this.MIN_PLAY_TIMEOUT_MS, playDuration * 1000) * 1.1;
            this.logger.info(`Play duration: ${playDuration} seconds. Dynamic timeout: ${dynamicTimeout} milliseconds`);

            const timer = setTimeout(() => {
                this.logger.warn(`Warm play timed out for ${filePath}`);
                void this.retire();
            }, dynamicTimeout);

            this.pending = { id, resolve, timer, signal };

            try {
                worker!.stdin!.write(payload);
            } catch (err) {
                this.ready = false;
                this.logger.warn(`Failed to write to warm worker: ${err}`);
                void this.retire();
            }
        });
    }

    public async cancel(signal: AbortSignal): Promise<boolean> {
        if (this.unsafe) {
            return false;
        }
        if (this.pending?.signal === signal) {
            return this.retire();
        }
        return true;
    }

    private markUnsafe(): void {
        if (!this.unsafe) {
            this.unsafe = true;
            this.logger.error(`Warm playback cleanup could not be confirmed for ${this.homepodId}`);
        }
    }

    private retire(): Promise<boolean> {
        if (this.retiring) {
            return this.retiring;
        }
        if (!this.worker || !this.closed) {
            return Promise.resolve(!this.unsafe);
        }

        const worker = this.worker;
        const closed = this.closed;
        this.ready = false;
        const hadPlayback = !!this.pending;
        clearTimeout(this.pending?.timer);
        // Set retiring before ending stdin so no subsequent response can
        // authorize fallback while shutdown is in progress.
        this.retiring = Promise.resolve().then(async () => {
            const clean = await stopPlaybackProcess(worker, closed, this.logger, this.homepodId);
            if (!clean && hadPlayback) {
                this.markUnsafe();
                this.settlePending('unsafe');
            }
            this.retiring = undefined;
            if (!this.worker) {
                this.scheduleRestart();
            }
            return clean && !this.unsafe;
        });
        return this.retiring;
    }

    public async stop(): Promise<boolean> {
        this.stopped = true;
        clearTimeout(this.restartTimer);
        return this.retire();
    }
}
