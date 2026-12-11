import * as path from 'path';
import { PlatformConfig } from 'homebridge';

import { PLUGIN_MODEL, DEFAULT_KEEP_CONNECTION_WARM } from './platformConstants.js';

export interface RadioConfig {
    name: string;
    homepodIds: string[];
    model: string;
    radioUrl: string;
    trackName: string;
    autoResume: boolean;
    metadataUrl: string;
    artworkUrl: string;
    onSwitch: boolean;
    volume: number;
}

export interface AudioConfig {
    name: string;
    homepodIds: string[];
    fileName: string;
    volume: number;
}

export class HomepodRadioPlatformConfig {
    public readonly name: string;
    public readonly homepodId: string;
    public readonly isHomeView: boolean;
    public readonly homeViewCredentialsFile?: string;
    public readonly serialNumber: string;
    public readonly verboseMode: boolean;
    public readonly radios: RadioConfig[];
    public readonly audioFiles: AudioConfig[];
    public readonly mediaPath: string;
    public readonly httpPort: number;

    public readonly enableVolumeControl: boolean;
    public readonly volume: number;
    public readonly keepConnectionWarm: boolean;

    constructor(private config: PlatformConfig) {
        this.name = config.name || 'HomePod Mini Radio';

        this.radios = [];
        this.audioFiles = [];
        const value = config.homepodId;
        if (value !== undefined && (typeof value !== 'string' || (value !== '' && !value.trim()))) {
            throw new Error('"homepodId" must be a non-blank string or omitted.');
        }
        this.homepodId = config.homepodId || '';
        this.isHomeView = config.isHomeView === true;
        if (this.isHomeView) {
            const credentialsFile = config.homeViewCredentialsFile;
            if (typeof credentialsFile !== 'string' || !credentialsFile.trim()) {
                throw new Error('"homeViewCredentialsFile" must be a non-blank path when "isHomeView" is enabled.');
            }
            this.homeViewCredentialsFile = path.resolve(credentialsFile);
        }
        this.serialNumber = config.serialNumber || `HPD-${this.homepodId}`;
        this.enableVolumeControl = (config.enableVolumeControl ??= false);
        this.verboseMode = (config.verboseMode ??= false);

        this.httpPort = this.config.httpPort ?? 4567;
        this.mediaPath = this.config.mediaPath || '';

        this.enableVolumeControl = (this.config.enableVolumeControl ??= false);
        this.volume = this.config.volume || 25;
        // On by default; an explicit config value (true/false) still wins.
        this.keepConnectionWarm = this.config.keepConnectionWarm ?? DEFAULT_KEEP_CONNECTION_WARM;

        this.loadRadioConfigs();
        this.loadAudioConfigs();
    }

    private loadAudioConfigs() {
        if (this.config.audioFiles) {
            this.config.audioFiles.forEach((audioConfig) => {
                const audioFile = {
                    name: audioConfig.name,
                    homepodIds: this.resolveHomepodIds(audioConfig.homepodIds, audioConfig.name),
                    fileName: audioConfig.fileName,
                    volume: audioConfig.volume || 0,
                } as AudioConfig;

                this.audioFiles.push(audioFile);
            });
        }
    }

    private loadRadioConfigs() {
        if (this.config.radios) {
            this.config.radios.forEach((radioConfig) => {
                const radio = {
                    name: radioConfig.name,
                    homepodIds: this.resolveHomepodIds(radioConfig.homepodIds, radioConfig.name),
                    model: radioConfig.model || PLUGIN_MODEL,
                    radioUrl: radioConfig.radioUrl,
                    trackName: radioConfig.trackName || radioConfig.name,
                    serialNumber: this.serialNumber,
                    autoResume: radioConfig.autoResume || false,
                    metadataUrl: radioConfig.metadataUrl || '',
                    artworkUrl: radioConfig.artworkUrl || '',
                    onSwitch: radioConfig.onSwitch || false,
                    volume: radioConfig.volume || 0,
                } as RadioConfig;

                this.radios.push(radio);
            });
        }
    }

    private resolveHomepodIds(ids: unknown, name: string): string[] {
        if (ids === undefined && this.homepodId) {
            return [this.homepodId];
        }
        if (!Array.isArray(ids) || ids.length === 0 || ids.some((id) => typeof id !== 'string' || !id.trim())) {
            throw new Error(`"${name}" requires non-empty homepodIds or a homepodId fallback.`);
        }
        return [...new Set(ids)];
    }

    public getRadioNames(): string[] {
        return this.radios.map((r) => r.name);
    }
}
