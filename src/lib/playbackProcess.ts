import type { ChildProcess } from 'node:child_process';
import type { Logger } from 'homebridge';

async function waitForClose(closed: Promise<boolean>, milliseconds: number): Promise<boolean | undefined> {
    let timer: ReturnType<typeof setTimeout> | number | undefined;
    try {
        return await Promise.race([
            closed,
            new Promise<undefined>((resolve) => {
                timer = setTimeout(resolve, milliseconds);
            }),
        ]);
    } finally {
        clearTimeout(timer);
    }
}

/** EOF asks Python to cancel playback, run receiver cleanup, and exit. */
export async function stopPlaybackProcess(
    playback: ChildProcess, closed: Promise<boolean>, logger: Logger, context: string, processGroup = false,
): Promise<boolean> {
    try {
        playback.stdin?.end();
    } catch (err) {
        logger.error(`Could not close playback input for ${context}: ${err}`);
    }
    const graceful = await waitForClose(closed, 5_000);
    if (graceful !== undefined) {
        return graceful;
    }

    logger.error(`Playback cleanup timed out for ${context}; terminating Python`);
    try {
        if (processGroup && playback.pid !== undefined) {
            // Python and its FFmpeg / fetch subprocesses share this group.
            process.kill(-playback.pid, 'SIGKILL');
        } else {
            playback.kill('SIGKILL');
        }
    } catch (err) {
        logger.error(`Could not terminate playback for ${context}: ${err}`);
    }
    const forced = await waitForClose(closed, 2_000);
    // A force-killed process cannot confirm receiver cleanup.
    return forced === true;
}
