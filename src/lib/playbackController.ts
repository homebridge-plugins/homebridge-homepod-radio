export interface PlaybackStreamer {
    stopRequested(source: PlaybackStreamer): Promise<void>;
    shutdownRequested(): Promise<void>;
    platformLaunched(): Promise<void>;

    volumeUpdated(homepodId: string, volume: number): Promise<void>;

    streamerName(): string;
    isPlaying(): boolean;
    startPlaying(): Promise<void>;
    stopPlaying(): Promise<void>;
  }

export class PlaybackController {
    private readonly streamers: PlaybackStreamer[];
    private transition = Promise.resolve();
    private requested?: { source: PlaybackStreamer };
    private shuttingDown = false;
    public constructor() {
        this.streamers = [];
    }

    public addStreamer(streamer: PlaybackStreamer) {
        this.streamers.push(streamer);
    }

    public async requestStop(source: PlaybackStreamer): Promise<void> {
        await Promise.all(this.streamers.map(async (streamer) => {
            if (streamer !== source) {
                await streamer.stopRequested(source);
            }
        }));
    }

    public replace(
        source: PlaybackStreamer, homepodId: string, volume: number, launch: () => void,
    ): Promise<boolean> {
        if (this.shuttingDown) {
            return Promise.resolve(false);
        }

        const request = { source };
        this.requested = request;
        const transition = this.transition.then(async () => {
            if (this.requested !== request) {
                return false;
            }
            // Stop this source too, so repeated presses use the same handoff.
            await Promise.all([source.stopRequested(source), this.requestStop(source)]);
            if (this.requested !== request) {
                return false;
            }
            await this.updateVolume(homepodId, volume);
            if (this.requested !== request) {
                return false;
            }
            this.requested = undefined;
            launch();
            return true;
        });
        this.transition = transition.then(() => {}, () => {});
        return transition;
    }

    public cancelStart(source: PlaybackStreamer): void {
        if (this.requested?.source === source) {
            this.requested = undefined;
        }
    }

    public async shutdown(): Promise<void> {
        this.shuttingDown = true;
        this.requested = undefined;
        const results = await Promise.allSettled(this.streamers.map((streamer) => streamer.shutdownRequested()));
        const failures = results.flatMap((result) => result.status === 'rejected' ? [result.reason] : []);
        if (failures.length) {
            throw new AggregateError(failures, failures.map(String).join('; '));
        }
    }

    public async platformReady(): Promise<void> {
        await Promise.all(this.streamers.map(async (streamer) => {
            await streamer.platformLaunched
            ();
        }));
    }

    public async updateVolume(homepodId: string, value: number): Promise<void> {
        await Promise.all(this.streamers.map(async (streamer) => {
            await streamer.volumeUpdated(homepodId, value);
        }));
    }
}
