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
    process: ChildProcess, closed: Promise<boolean>, logger: Logger, context: string,
): Promise<boolean> {
    try {
        process.stdin?.end();
    } catch (err) {
        logger.error(`Could not close playback input for ${context}: ${err}`);
    }
    const graceful = await waitForClose(closed, 5_000);
    if (graceful !== undefined) {
        return graceful;
    }

    logger.error(`Playback cleanup timed out for ${context}; terminating Python`);
    try {
        process.kill('SIGKILL');
    } catch (err) {
        logger.error(`Could not terminate playback for ${context}: ${err}`);
    }
    const forced = await waitForClose(closed, 2_000);
    // A force-killed process cannot confirm receiver cleanup.
    return forced === true;
}
