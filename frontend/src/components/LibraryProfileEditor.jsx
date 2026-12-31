import {
  AUDIO_LANGUAGE_OPTIONS,
  CODEC_LABELS,
  QUALITY_PRESETS,
  formatHour,
  getAvailableDownloadFallbackCodecs,
  parseHour,
  parseNumberInput,
  resolutionSuffix,
} from '../lib/appUtils';
import { Badge, BrowseButton, Btn, CollapsibleSection, FormField, SelectInput, TextInput, Toggle } from './ui';

/**
 * Edits one library: its details and its encoding profile. All state lives in
 * App, so drafts survive refreshes and unsaved-change prompts keep working.
 */
export default function LibraryProfileEditor({
  selectedLibrary,
  setLibraries,
  runtimeState,
  profileDraft,
  setProfileDraft,
  profileErrors,
  profileOverview,
  detailsDirty,
  profileDirty,
  savingLibrary,
  savingProfile,
  deletingLibraryId,
  selectedPreset,
  setSelectedPreset,
  targetResolutionCustom,
  setTargetResolutionCustom,
  minimumResolutionCustom,
  setMinimumResolutionCustom,
  sectionsOpen,
  setSectionsOpen,
  availableEncodersByCodec,
  plexSettings,
  plexLibraries,
  onToggleLibrary,
  onDeleteLibrary,
  onSaveDetails,
  onSaveProfile,
  onDiscardChanges,
  onBrowse,
}) {
  if (!selectedLibrary || !profileDraft) {
    return <p className="text-body text-fg-muted">Select a library to edit its encoding profile.</p>;
  }

  return (
    <div className="space-y-3">
      {(detailsDirty || profileDirty) && (
        <div role="status" className="sticky top-12 z-20 flex flex-col gap-3 rounded-control border border-warning-line bg-raised px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <p className="text-sm font-semibold text-warning">Unsaved library changes</p>
            <p className="text-xs text-fg-secondary">
              {detailsDirty && profileDirty
                ? 'Library details and profile settings have changed.'
                : detailsDirty
                  ? 'Library details have changed.'
                  : 'Profile settings have changed.'}
            </p>
          </div>
          <Btn variant="secondary" size="sm" onClick={onDiscardChanges}>Discard</Btn>
        </div>
      )}
      <div className="rounded-control border border-line bg-sunken p-3">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <p className="text-body font-semibold text-fg">Profile behavior</p>
            <p className="text-xs text-fg-muted">A preview of how Optimizarr will handle this library.</p>
          </div>
          <Badge tone={selectedLibrary.enabled ? 'success' : 'neutral'}>
            {selectedLibrary.enabled ? 'Active' : 'Library paused'}
          </Badge>
        </div>
        <dl className="grid gap-x-4 gap-y-2 sm:grid-cols-2">
          {profileOverview.items.map((item) => (
            <div key={item.label} className="min-w-0">
              <dt className="text-meta text-fg-muted">{item.label}</dt>
              <dd className="text-body text-fg">{item.value}</dd>
            </div>
          ))}
        </dl>
        {profileOverview.warnings.length > 0 && (
          <div className="mt-3 space-y-2" role="alert">
            {profileOverview.warnings.map((warning) => (
              <p key={warning} className="rounded-lg border border-warning-line bg-warning-soft px-3 py-2 text-xs text-warning">
                {warning} Configure the integration in Settings.
              </p>
            ))}
          </div>
        )}
      </div>
      <CollapsibleSection
        title="Library Details"
        open={sectionsOpen.details}
        onToggle={() => setSectionsOpen((prev) => ({ ...prev, details: !prev.details }))}
      >
        <div className="space-y-3">
          <FormField label="Name">
            <TextInput
              type="text"
              value={selectedLibrary.name}
              onChange={(e) => setLibraries((prev) => prev.map((lib) => lib.id === selectedLibrary.id ? { ...lib, name: e.target.value } : lib))}
            />
          </FormField>
          <FormField label="Path">
            <div className="flex gap-2">
              <TextInput
                type="text"
                value={selectedLibrary.path}
                onChange={(e) => setLibraries((prev) => prev.map((lib) => lib.id === selectedLibrary.id ? { ...lib, path: e.target.value } : lib))}
              />
              <BrowseButton label={`Browse for ${selectedLibrary.name} library path`} onClick={() => onBrowse(selectedLibrary.id, selectedLibrary.path)} />
            </div>
          </FormField>
          <p className="text-xs text-fg-muted">
            Status: <span className="text-fg">{runtimeState}</span>
          </p>
          <div className="flex flex-wrap gap-2">
            <Btn variant="primary" disabled={savingLibrary || !detailsDirty} onClick={onSaveDetails}>
              {savingLibrary ? 'Saving…' : 'Save Details'}
            </Btn>
            <Btn variant="danger" disabled={deletingLibraryId === selectedLibrary.id} onClick={() => onDeleteLibrary(selectedLibrary.id)}>
              {deletingLibraryId === selectedLibrary.id ? 'Deleting…' : 'Delete Library'}
            </Btn>
          </div>
        </div>
      </CollapsibleSection>

      <CollapsibleSection
        title="Encoding Profile"
        open={sectionsOpen.processing}
        onToggle={() => setSectionsOpen((prev) => ({ ...prev, processing: !prev.processing }))}
        divider
      >
        <FormField label="Quality Preset" hint="Start with a preset, then fine-tune below.">
          <SelectInput
            value={selectedPreset}
            onChange={(e) => {
              const presetKey = e.target.value;
              setSelectedPreset(presetKey);
              const preset = QUALITY_PRESETS[presetKey];
              if (preset) setProfileDraft((prev) => ({ ...prev, ...preset.profile }));
            }}
          >
            {Object.entries(QUALITY_PRESETS).map(([key, value]) => (
              <option key={key} value={key}>{value.label}</option>
            ))}
          </SelectInput>
        </FormField>
        <div className="mt-4 grid gap-4 md:grid-cols-2">
          {/* Library enabled */}
          <div className="rounded-lg border border-line bg-sunken p-3">
            <p className="mb-2 text-sm font-medium text-fg">Library Enabled</p>
            <p className="mb-3 text-xs text-fg-muted">Disable to pause optimization for this library.</p>
            <Toggle
              ariaLabel={`Enable ${selectedLibrary.name}`}
              checked={selectedLibrary.enabled}
              onChange={(e) => onToggleLibrary(selectedLibrary.id, e.target.checked)}
              label={selectedLibrary.enabled ? 'Enabled' : 'Disabled'}
            />
          </div>

          {/* HDR only */}
          <div className="rounded-lg border border-line bg-sunken p-3">
            <p className="mb-2 text-sm font-medium text-fg">HDR Only</p>
            <p className="mb-3 text-xs text-fg-muted">Only process HDR media in this library.</p>
            <Toggle
              ariaLabel="Only process HDR media"
              checked={profileDraft.hdr_only}
              onChange={(e) => setProfileDraft((prev) => ({ ...prev, hdr_only: e.target.checked }))}
              label={profileDraft.hdr_only ? 'Enabled' : 'Disabled'}
            />
          </div>

          {/* Tone map HDR */}
          <div className="rounded-lg border border-line bg-sunken p-3 md:col-span-2">
            <p className="mb-2 text-sm font-medium text-fg">Tone Map HDR to SDR</p>
            <p className="mb-3 text-xs text-fg-muted">Strip HDR metadata and convert to SDR during encoding. Reduces playback stutters on SDR devices.</p>
            <Toggle
              ariaLabel="Tone-map HDR to SDR"
              checked={profileDraft.tone_map_hdr}
              onChange={(e) => setProfileDraft((prev) => ({ ...prev, tone_map_hdr: e.target.checked }))}
              label={profileDraft.tone_map_hdr ? 'Enabled' : 'Disabled'}
            />
          </div>

          {/* Target resolution */}
          <FormField label="Target Resolution" hint="Output height. 1080p is recommended for mixed libraries." error={profileErrors.target_resolution} span2>
            <SelectInput
              value={targetResolutionCustom ? 'custom' : String(profileDraft.target_resolution)}
              onChange={(e) => {
                const v = e.target.value;
                if (v === 'custom') {
                  setTargetResolutionCustom(true);
                  return;
                }
                setTargetResolutionCustom(false);
                setProfileDraft((prev) => ({ ...prev, target_resolution: Number(v) }));
              }}
            >
              <option value="2160">2160p (4K)</option>
              <option value="1440">1440p</option>
              <option value="1080">1080p</option>
              <option value="720">720p</option>
              <option value="custom">Custom</option>
            </SelectInput>
            {targetResolutionCustom && (
              <TextInput type="number" min={1} value={profileDraft.target_resolution} onChange={(e) => setProfileDraft((prev) => ({ ...prev, target_resolution: parseNumberInput(e.target.value) }))} className="mt-2" />
            )}
          </FormField>

          {/* Minimum source resolution */}
          <FormField label="Minimum Source Resolution" hint="Only queue sources at or above this height." error={profileErrors.minimum_source_resolution} span2>
            <SelectInput
              value={minimumResolutionCustom ? 'custom' : String(profileDraft.minimum_source_resolution)}
              onChange={(e) => {
                const v = e.target.value;
                if (v === 'custom') {
                  setMinimumResolutionCustom(true);
                  return;
                }
                setMinimumResolutionCustom(false);
                setProfileDraft((prev) => ({ ...prev, minimum_source_resolution: Number(v) }));
              }}
            >
              <option value="2160">2160p (4K)</option>
              <option value="1440">1440p</option>
              <option value="1080">1080p</option>
              <option value="custom">Custom</option>
            </SelectInput>
            {minimumResolutionCustom && (
              <TextInput type="number" min={1} value={profileDraft.minimum_source_resolution} onChange={(e) => setProfileDraft((prev) => ({ ...prev, minimum_source_resolution: parseNumberInput(e.target.value) }))} className="mt-2" />
            )}
          </FormField>

          {/* Codec */}
          <FormField label="Codec">
            <SelectInput
              value={profileDraft.codec}
              onChange={(e) => setProfileDraft((prev) => {
                const nextCodec = e.target.value;
                const available = availableEncodersByCodec[nextCodec] ?? [];
                const preferred = available.includes(prev.preferred_video_encoder) ? prev.preferred_video_encoder : 'auto';
                const availableFallbacks = getAvailableDownloadFallbackCodecs(prev.download_codec, nextCodec);
                const nextDownloadFallback = availableFallbacks.includes(prev.download_fallback_codec) ? prev.download_fallback_codec : null;
                return {
                  ...prev,
                  codec: nextCodec,
                  preferred_video_encoder: preferred,
                  download_fallback_codec: nextDownloadFallback,
                };
              })}
            >
              <option value="h264">H.264</option>
              <option value="hevc">HEVC</option>
              <option value="av1">AV1</option>
            </SelectInput>
          </FormField>

          {/* Preferred encoder */}
          <FormField label="Preferred Encoder" hint="Pick a detected encoder, or Auto for best available.">
            <SelectInput
              value={profileDraft.preferred_video_encoder ?? 'auto'}
              onChange={(e) => setProfileDraft((prev) => ({ ...prev, preferred_video_encoder: e.target.value }))}
            >
              <option value="auto">Auto</option>
              {(availableEncodersByCodec[profileDraft.codec] ?? []).map((encoderName) => (
                <option key={encoderName} value={encoderName}>{encoderName}</option>
              ))}
            </SelectInput>
          </FormField>

          {/* AV1 fallback */}
          <FormField label="AV1 Fallback Codec" hint="Used when AV1 is not available on your hardware." error={profileErrors.av1_fallback_codec}>
            <SelectInput
              value={profileDraft.av1_fallback_codec}
              onChange={(e) => setProfileDraft((prev) => ({ ...prev, av1_fallback_codec: e.target.value }))}
            >
              <option value="hevc">HEVC</option>
              <option value="h264">H.264</option>
            </SelectInput>
          </FormField>

          {/* Bitrate mode */}
          <div className="rounded-lg border border-line bg-sunken p-3 md:col-span-2">
            <p className="mb-1 text-sm font-medium text-fg">Bitrate Mode</p>
            <p className="mb-3 text-xs text-fg-muted">CRF targets visual quality. CBR targets a fixed bitrate.</p>
            <div className="flex gap-5 text-sm">
              <label className="flex cursor-pointer items-center gap-2">
                <input
                  type="radio"
                  name="bitrate-mode"
                  checked={profileDraft.bitrate_mode === 'vbr_crf'}
                  onChange={() => setProfileDraft((prev) => ({
                    ...prev,
                    bitrate_mode: 'vbr_crf',
                    crf: Number.isInteger(prev.crf) ? prev.crf : 23,
                  }))}
                />
                <span className="text-fg">CRF (quality target)</span>
              </label>
              <label className="flex cursor-pointer items-center gap-2">
                <input type="radio" name="bitrate-mode" checked={profileDraft.bitrate_mode === 'cbr'} onChange={() => setProfileDraft((prev) => ({ ...prev, bitrate_mode: 'cbr' }))} />
                <span className="text-fg">CBR (size target)</span>
              </label>
            </div>
          </div>

          {/* CRF */}
          {profileDraft.bitrate_mode === 'vbr_crf' && (
            <FormField label={`CRF (${profileDraft.crf ?? 23})`} hint="Range 18–30. Lower = better quality / larger files." error={profileErrors.crf} span2>
              <input type="range" min={18} max={30} value={profileDraft.crf ?? 23} onChange={(e) => setProfileDraft((prev) => ({ ...prev, crf: parseNumberInput(e.target.value) }))} className="w-full" />
              <TextInput type="number" min={18} max={30} value={profileDraft.crf ?? 23} onChange={(e) => setProfileDraft((prev) => ({ ...prev, crf: parseNumberInput(e.target.value) }))} className="mt-2" />
            </FormField>
          )}

          {/* CBR bitrate */}
          {profileDraft.bitrate_mode === 'cbr' && (
            <FormField label={`Bitrate (${profileDraft.bitrate_mbps ?? 1} Mbps)`} error={profileErrors.bitrate_mbps} span2>
              <input type="range" min={1} max={40} value={profileDraft.bitrate_mbps ?? 1} onChange={(e) => setProfileDraft((prev) => ({ ...prev, bitrate_mbps: parseNumberInput(e.target.value) }))} className="w-full" />
              <TextInput type="number" min={1} value={profileDraft.bitrate_mbps ?? ''} onChange={(e) => setProfileDraft((prev) => ({ ...prev, bitrate_mbps: parseNumberInput(e.target.value) }))} className="mt-2" />
            </FormField>
          )}

          {/* Speed preset */}
          <FormField label="Speed Preset" hint="Slow = best compression. Fast = quickest encode.">
            <SelectInput value={profileDraft.speed_preset} onChange={(e) => setProfileDraft((prev) => ({ ...prev, speed_preset: e.target.value }))}>
              <option value="slow">Slow</option>
              <option value="medium">Medium</option>
              <option value="fast">Fast</option>
            </SelectInput>
          </FormField>

          {/* Container */}
          <FormField label="Container">
            <SelectInput value={profileDraft.container} onChange={(e) => setProfileDraft((prev) => ({ ...prev, container: e.target.value }))}>
              <option value="mkv">MKV</option>
              <option value="mp4">MP4</option>
            </SelectInput>
          </FormField>

          {/* Audio */}
          <FormField label="Audio Mode">
            <SelectInput value={profileDraft.audio_mode} onChange={(e) => setProfileDraft((prev) => ({ ...prev, audio_mode: e.target.value }))}>
              <option value="copy">Copy (passthrough)</option>
              <option value="aac">AAC</option>
              <option value="ac3">AC3</option>
              <option value="eac3">EAC3</option>
            </SelectInput>
          </FormField>

          <FormField
            label="Audio Language"
            hint={profileDraft.audio_language
              ? 'Encodes keep the track in this language, and a file without one is not encoded. Downloads skip releases in another language only; multi-language releases are fine.'
              : 'Encodes keep whichever track the file marks as default, whatever its language.'}
          >
            <SelectInput value={profileDraft.audio_language ?? ''} onChange={(e) => setProfileDraft((prev) => ({ ...prev, audio_language: e.target.value }))}>
              {AUDIO_LANGUAGE_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>{option.label}</option>
              ))}
            </SelectInput>
          </FormField>

          {/* Max workers */}
          <FormField label={`Max Workers (${profileDraft.max_workers})`} hint="Per-library concurrent encoding worker cap." error={profileErrors.max_workers}>
            <input type="range" min={1} max={10} value={profileDraft.max_workers} onChange={(e) => setProfileDraft((prev) => ({ ...prev, max_workers: parseNumberInput(e.target.value) }))} className="w-full" />
          </FormField>

          {/* Schedule */}
          <div className="rounded-lg border border-line bg-sunken p-3 md:col-span-2">
            <p className="mb-1 text-sm font-medium text-fg">Scheduled Run Window</p>
            <p className="mb-3 text-xs text-fg-muted">Restrict this library to run only within a set time window. End hour is exclusive (runs up to, but not including, end hour). Disable to run all day.</p>
            <Toggle
              checked={profileDraft.schedule_enabled !== false}
              onChange={(e) => setProfileDraft((prev) => ({ ...prev, schedule_enabled: e.target.checked }))}
              label="Enable Schedule Window"
            />
          </div>

          {profileDraft.schedule_enabled !== false && (
            <>
              <FormField label="Schedule Start" error={profileErrors.schedule_start_hour}>
                <TextInput type="time" step={3600} value={formatHour(profileDraft.schedule_start_hour)} onChange={(e) => setProfileDraft((prev) => ({ ...prev, schedule_start_hour: parseHour(e.target.value) }))} />
              </FormField>
              <FormField label="Schedule End" error={profileErrors.schedule_end_hour}>
                <TextInput type="time" step={3600} value={formatHour(profileDraft.schedule_end_hour)} onChange={(e) => setProfileDraft((prev) => ({ ...prev, schedule_end_hour: parseHour(e.target.value) }))} />
              </FormField>
              <FormField label="When Schedule Closes" span2>
                <SelectInput
                  value={profileDraft.schedule_policy ?? 'finish_current'}
                  onChange={(e) => setProfileDraft((prev) => ({ ...prev, schedule_policy: e.target.value }))}
                >
                  <option value="finish_current">Finish current job</option>
                  <option value="pause_current">Pause current job</option>
                </SelectInput>
              </FormField>
            </>
          )}
        </div>
      </CollapsibleSection>

      <CollapsibleSection
        title="Output"
        open={sectionsOpen.output}
        onToggle={() => setSectionsOpen((prev) => ({ ...prev, output: !prev.output }))}
        divider
      >
        <div className="grid gap-4 md:grid-cols-2">
          <FormField
            label="Output Naming"
            hint={(profileDraft.output_naming ?? 'source') === 'clean'
              ? `Drops the source's release tags. Example: Movie (2025) {tmdb-123}${resolutionSuffix(profileDraft.target_resolution)}.${profileDraft.container ?? 'mkv'}`
              : `Keeps the full source name. Example: Movie (2025) {tmdb-123} [WEBDL-2160p][DV HDR10]-GRP${resolutionSuffix(profileDraft.target_resolution)}.${profileDraft.container ?? 'mkv'}`}
            span2
          >
            <SelectInput
              aria-label="Output naming"
              value={profileDraft.output_naming ?? 'source'}
              onChange={(e) => setProfileDraft((prev) => ({ ...prev, output_naming: e.target.value }))}
            >
              <option value="clean">Clean: title + suffix</option>
              <option value="source">Keep source name + suffix</option>
            </SelectInput>
          </FormField>

          <FormField
            label="Output Suffix"
            hint="Set automatically from Target Resolution, so it always matches the output."
          >
            <p className="rounded-xl border border-line bg-sunken px-3 py-2 font-mono text-sm text-fg" aria-label="Output suffix">
              {resolutionSuffix(profileDraft.target_resolution)}
            </p>
          </FormField>

          <FormField label="If Output Already Exists" hint="Skip leaves the existing file alone. Rename adds -v2, -v3. Overwrite replaces it.">
            <SelectInput
              aria-label="If output already exists"
              value={profileDraft.output_conflict_policy ?? 'skip'}
              onChange={(e) => setProfileDraft((prev) => ({ ...prev, output_conflict_policy: e.target.value }))}
            >
              <option value="skip">Skip</option>
              <option value="rename">Rename</option>
              <option value="overwrite">Overwrite</option>
            </SelectInput>
          </FormField>
        </div>
      </CollapsibleSection>

      {plexSettings?.enabled && (
        <CollapsibleSection
          title="Plex Integration"
          open={sectionsOpen.plex}
          onToggle={() => setSectionsOpen((prev) => ({ ...prev, plex: !prev.plex }))}
          divider
        >
          <FormField
            label="Plex Library Section"
            hint={plexLibraries.length === 0 ? 'Go to Settings → Plex Integration and click Load Sections to populate this list.' : 'Optimizarr will scan this Plex section each time a file from this library finishes encoding.'}
          >
            <SelectInput
              value={profileDraft.plex_library_id ?? ''}
              onChange={(e) => setProfileDraft((prev) => ({ ...prev, plex_library_id: e.target.value || null }))}
            >
              <option value="">— No Plex scan —</option>
              {plexLibraries.map((section) => (
                <option key={section.id} value={section.id}>
                  {section.name} ({section.type})
                </option>
              ))}
            </SelectInput>
          </FormField>
        </CollapsibleSection>
      )}

      <CollapsibleSection
        title="Download Mode"
        open={sectionsOpen.download}
        onToggle={() => setSectionsOpen((prev) => ({ ...prev, download: !prev.download }))}
        divider
      >
        <div className="mb-4 flex items-center justify-between rounded-lg border border-line bg-sunken px-4 py-3">
          <div>
            <p className="text-sm font-medium text-fg">Enable Download Mode</p>
            <p className="text-xs text-fg-muted">Search Prowlarr for a pre-encoded version before falling back to transcoding. Requires Prowlarr and a download client to be configured in Settings.</p>
          </div>
          <Toggle
            ariaLabel="Enable download mode"
            checked={profileDraft.download_enabled ?? false}
            onChange={(e) => setProfileDraft((prev) => ({ ...prev, download_enabled: e.target.checked }))}
          />
        </div>
        {profileDraft.download_enabled && (
          <>
            <FormField label="Download Codec Preference" hint="Choose the codec Optimizarr should prefer when selecting download releases. Leave it on 'Use Encode Codec' to follow the main codec setting.">
              <SelectInput
                value={profileDraft.download_codec ?? ''}
                onChange={(e) => {
                  const nextDownloadCodec = e.target.value || null;
                  setProfileDraft((prev) => {
                    const availableFallbacks = getAvailableDownloadFallbackCodecs(nextDownloadCodec, prev.codec);
                    const nextFallback = availableFallbacks.includes(prev.download_fallback_codec) ? prev.download_fallback_codec : null;
                    return {
                      ...prev,
                      download_codec: nextDownloadCodec,
                      download_fallback_codec: nextFallback,
                    };
                  });
                }}
              >
                <option value="">{`Use Encode Codec (${CODEC_LABELS[profileDraft.codec] ?? profileDraft.codec?.toUpperCase() ?? 'Auto'})`}</option>
                <option value="hevc">HEVC</option>
                <option value="h264">H.264</option>
                <option value="av1">AV1</option>
              </SelectInput>
            </FormField>
            <FormField
              label="Download Fallback Codec"
              hint="Optional fallback when no release matches the preferred download codec. The first item is a disabled placeholder; choose 'Disabled' to turn fallback off."
              error={profileErrors.download_fallback_codec}
            >
              <SelectInput
                value={profileDraft.download_fallback_codec ?? 'none'}
                onChange={(e) => setProfileDraft((prev) => ({ ...prev, download_fallback_codec: e.target.value === 'none' ? null : e.target.value }))}
                disabled={getAvailableDownloadFallbackCodecs(profileDraft.download_codec, profileDraft.codec).length === 0}
              >
                <option value="" disabled>Select fallback codec</option>
                <option value="none">Disabled</option>
                {getAvailableDownloadFallbackCodecs(profileDraft.download_codec, profileDraft.codec).map((codecName) => (
                  <option key={codecName} value={codecName}>
                    {CODEC_LABELS[codecName] ?? codecName.toUpperCase()}
                  </option>
                ))}
              </SelectInput>
            </FormField>
            <FormField label="Quality Profile" hint="Only accept releases matching this source type. 'Any' skips the quality filter and accepts whatever Prowlarr returns.">
              <SelectInput
                value={profileDraft.download_quality_profile ?? 'any'}
                onChange={(e) => setProfileDraft((prev) => ({ ...prev, download_quality_profile: e.target.value }))}
              >
                <option value="any">Any</option>
                <option value="remux">REMUX</option>
                <option value="web_dl">WEB-DL</option>
                <option value="webrip">WEBRip</option>
                <option value="bluray">Blu-Ray</option>
                <option value="hdtv">HDTV</option>
              </SelectInput>
            </FormField>
            <FormField label="Download Timeout (minutes)" error={profileErrors.download_timeout_minutes} hint="If no completed download is found after this many minutes, the job falls back to encoding.">
              <TextInput
                type="number"
                min={1}
                value={profileDraft.download_timeout_minutes ?? 60}
                onChange={(e) => setProfileDraft((prev) => ({ ...prev, download_timeout_minutes: parseNumberInput(e.target.value) }))}
              />
            </FormField>
          </>
        )}
      </CollapsibleSection>

      <Btn variant="primary" size="lg" disabled={savingProfile || !profileDirty} onClick={onSaveProfile} className="w-full sm:w-auto">
        {savingProfile ? 'Saving…' : 'Save Profile'}
      </Btn>
    </div>
  );
}
