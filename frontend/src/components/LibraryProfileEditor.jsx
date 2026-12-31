import { useEffect, useRef, useState } from 'react';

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
import {
  LIBRARY_EDITOR_ID,
  PROFILE_EDITOR_SECTIONS,
  applyQualityPreset,
  matchQualityPreset,
  profileSectionElementId,
  sectionsWithErrors,
  withCodec,
} from '../lib/libraryProfile';
import { BrowseButton, Btn, FormField, SelectInput, TextInput, Toggle } from './ui';

function scrollToSection(sectionId) {
  document.getElementById(profileSectionElementId(sectionId))?.scrollIntoView({ block: 'start' });
}

/** The section at the top of the window, below the sticky header. */
function useCurrentSection() {
  const [current, setCurrent] = useState(PROFILE_EDITOR_SECTIONS[0].id);
  useEffect(() => {
    function update() {
      const reached = PROFILE_EDITOR_SECTIONS.filter(({ id }) => {
        const element = document.getElementById(profileSectionElementId(id));
        return element && element.getBoundingClientRect().top < 220;
      });
      const atEnd = window.scrollY > 0
        && window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2;
      const next = atEnd ? PROFILE_EDITOR_SECTIONS.at(-1) : reached.at(-1) ?? PROFILE_EDITOR_SECTIONS[0];
      setCurrent(next.id);
    }
    update();
    window.addEventListener('scroll', update, { passive: true });
    window.addEventListener('resize', update);
    return () => {
      window.removeEventListener('scroll', update);
      window.removeEventListener('resize', update);
    };
  }, []);
  return current;
}

function SectionNav({ current, errorSections }) {
  const navRef = useRef(null);

  // On a phone the list is wider than the screen: keep the current one in view.
  useEffect(() => {
    const nav = navRef.current;
    const button = nav?.querySelector('[aria-current]');
    if (button) nav.scrollLeft = button.offsetLeft - (nav.clientWidth - button.offsetWidth) / 2;
  }, [current]);

  return (
    <nav ref={navRef} aria-label="Library settings sections" className="relative flex gap-1 overflow-x-auto px-2 pb-2">
      {PROFILE_EDITOR_SECTIONS.map(({ id, title }) => {
        const hasError = errorSections.includes(id);
        return (
          <button
            key={id}
            type="button"
            aria-current={current === id ? 'true' : undefined}
            onClick={() => scrollToSection(id)}
            className={`min-h-10 shrink-0 rounded-control px-2.5 py-1 text-meta font-medium -outline-offset-2 sm:min-h-8 ${
              current === id ? 'bg-accent-soft text-accent' : 'text-fg-secondary hover:bg-raised hover:text-fg'
            }`}
          >
            {title}
            {hasError && <span className="ml-1.5 text-danger">needs fixing</span>}
          </button>
        );
      })}
    </nav>
  );
}

function EditorSection({ id, hint, children }) {
  const { title } = PROFILE_EDITOR_SECTIONS.find((section) => section.id === id);
  const elementId = profileSectionElementId(id);
  return (
    <section id={elementId} aria-labelledby={`${elementId}-title`} className="scroll-mt-40 sm:scroll-mt-37 border-t border-line px-4 py-5">
      <h3 id={`${elementId}-title`} className="text-title font-semibold text-fg">{title}</h3>
      {hint && <p className="mt-0.5 text-meta text-fg-muted">{hint}</p>}
      <div className="mt-4 grid gap-x-4 gap-y-5 md:grid-cols-2">{children}</div>
    </section>
  );
}

function ToggleRow({ label, hint, checked, onChange }) {
  return (
    <div className="flex items-center justify-between gap-4 md:col-span-2">
      <div className="min-w-0">
        <p className="text-body font-medium text-fg">{label}</p>
        {hint && <p className="mt-0.5 text-meta text-fg-muted">{hint}</p>}
      </div>
      <Toggle ariaLabel={label} checked={checked} onChange={(event) => onChange(event.target.checked)} />
    </div>
  );
}

function LinkToSettings({ children }) {
  return <a href="#settings" className="font-medium text-accent hover:text-accent-hover">{children}</a>;
}

/**
 * Edits one library: its details and its profile, saved together. All state
 * lives in App, so drafts survive refreshes and unsaved-change prompts work.
 */
export default function LibraryProfileEditor({
  details,
  onDetailsChange,
  runtimeState,
  profileDraft,
  setProfileDraft,
  errors = {},
  saveError,
  profileOverview,
  dirty,
  saving,
  deletingLibraryId,
  targetResolutionCustom,
  setTargetResolutionCustom,
  minimumResolutionCustom,
  setMinimumResolutionCustom,
  availableEncodersByCodec,
  plexSettings,
  plexLibraries,
  onDeleteLibrary,
  onSave,
  onDiscardChanges,
  onBrowse,
}) {
  const currentSection = useCurrentSection();
  const errorSections = sectionsWithErrors(errors);

  // A refused save takes the owner to the first field that needs fixing.
  useEffect(() => {
    const [first] = sectionsWithErrors(errors);
    if (first) scrollToSection(first);
  }, [errors]);

  if (!details || !profileDraft) {
    return <p className="p-4 text-body text-fg-muted">Select a library to edit its settings.</p>;
  }

  const change = (values) => setProfileDraft((prev) => ({ ...prev, ...values }));
  const number = (key) => (event) => change({ [key]: parseNumberInput(event.target.value) });
  const preset = matchQualityPreset(profileDraft);
  const fallbackCodecs = getAvailableDownloadFallbackCodecs(profileDraft.download_codec, profileDraft.codec);
  const encodeCodecLabel = CODEC_LABELS[profileDraft.codec] ?? profileDraft.codec?.toUpperCase() ?? 'Auto';
  const suffix = resolutionSuffix(profileDraft.target_resolution);
  const extension = profileDraft.container ?? 'mkv';
  const failedToSave = errorSections.length > 0 || saveError;

  return (
    <div id={LIBRARY_EDITOR_ID} className="scroll-mt-14">
      <div className="sticky top-12 z-20 rounded-t-panel border-b border-line bg-panel">
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 px-4 pt-3 pb-2">
          <div className="min-w-0 flex-1">
            <h2 className="truncate text-title font-semibold text-fg">{details.name || 'Unnamed library'}</h2>
            <p role="status" className={`text-meta ${dirty ? 'font-medium text-warning' : 'text-fg-muted'}`}>
              {saving ? 'Saving…' : dirty ? 'Unsaved changes' : 'All changes saved'}
            </p>
          </div>
          <div className="flex shrink-0 gap-2">
            {dirty && <Btn variant="ghost" size="sm" className="min-h-10 sm:min-h-0" disabled={saving} onClick={onDiscardChanges}>Discard</Btn>}
            <Btn size="sm" className="min-h-10 sm:min-h-0" disabled={saving || !dirty} onClick={onSave}>
              {saving ? 'Saving…' : 'Save'}
            </Btn>
          </div>
          {failedToSave && (
            <p role="alert" className="w-full wrap-break-word text-meta text-danger">
              {errorSections.length > 0 ? 'Not saved. Fix the marked fields and save again.' : `Not saved: ${saveError}`}
            </p>
          )}
        </div>
        <SectionNav current={currentSection} errorSections={errorSections} />
      </div>

      <div className="px-4 py-4">
        <h3 className="text-body font-semibold text-fg">How this library is handled</h3>
        <dl className="mt-2 grid gap-x-4 gap-y-2 sm:grid-cols-2">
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
              <p key={warning} className="rounded-control border border-warning-line bg-warning-soft px-3 py-2 text-meta text-warning">
                {warning} <LinkToSettings>Open Settings</LinkToSettings>
              </p>
            ))}
          </div>
        )}
      </div>

      <EditorSection id="library" hint={runtimeState && `Right now: ${runtimeState}`}>
        <ToggleRow
          label="Library Enabled"
          hint="Turn off to pause optimization for this library. Applied when you save."
          checked={details.enabled}
          onChange={(enabled) => onDetailsChange({ enabled })}
        />
        <FormField label="Name" error={errors.name}>
          <TextInput type="text" value={details.name} onChange={(e) => onDetailsChange({ name: e.target.value })} />
        </FormField>
        <FormField label="Path" error={errors.path}>
          <div className="flex gap-2">
            <TextInput type="text" value={details.path} onChange={(e) => onDetailsChange({ path: e.target.value })} />
            <BrowseButton label={`Browse for ${details.name} library path`} onClick={() => onBrowse(details.id, details.path)} />
          </div>
        </FormField>
        <div className="flex flex-wrap items-center justify-between gap-3 md:col-span-2">
          <p className="text-meta text-fg-muted">Deleting removes the library from Optimizarr. Jobs and media files are kept.</p>
          <Btn variant="danger" size="sm" className="min-h-10 sm:min-h-0" disabled={deletingLibraryId === details.id} onClick={() => onDeleteLibrary(details.id)}>
            {deletingLibraryId === details.id ? 'Deleting…' : 'Delete Library'}
          </Btn>
        </div>
      </EditorSection>

      <EditorSection id="source" hint="Which files are picked up, and when.">
        <ToggleRow
          label="HDR Only"
          hint="Only process HDR media in this library."
          checked={profileDraft.hdr_only}
          onChange={(hdr_only) => change({ hdr_only })}
        />
        <FormField label="Minimum Source Resolution" hint="Only queue sources at or above this height." error={errors.minimum_source_resolution} span2>
          <SelectInput
            value={minimumResolutionCustom ? 'custom' : String(profileDraft.minimum_source_resolution)}
            onChange={(e) => {
              const custom = e.target.value === 'custom';
              setMinimumResolutionCustom(custom);
              if (!custom) change({ minimum_source_resolution: Number(e.target.value) });
            }}
          >
            <option value="2160">2160p (4K)</option>
            <option value="1440">1440p</option>
            <option value="1080">1080p</option>
            <option value="custom">Custom</option>
          </SelectInput>
          {minimumResolutionCustom && (
            <TextInput type="number" min={1} aria-label="Custom minimum source height" value={profileDraft.minimum_source_resolution} onChange={number('minimum_source_resolution')} />
          )}
        </FormField>
        <ToggleRow
          label="Schedule"
          hint="Only run this library within set hours. Off means it can run all day."
          checked={profileDraft.schedule_enabled !== false}
          onChange={(schedule_enabled) => change({ schedule_enabled })}
        />
        {profileDraft.schedule_enabled !== false && (
          <>
            <FormField label="Schedule Start" error={errors.schedule_start_hour}>
              <TextInput type="time" step={3600} value={formatHour(profileDraft.schedule_start_hour)} onChange={(e) => change({ schedule_start_hour: parseHour(e.target.value) })} />
            </FormField>
            <FormField label="Schedule End" error={errors.schedule_end_hour}>
              <TextInput type="time" step={3600} value={formatHour(profileDraft.schedule_end_hour)} onChange={(e) => change({ schedule_end_hour: parseHour(e.target.value) })} />
            </FormField>
            <FormField label="When Schedule Closes" hint="Work runs up to the end hour, not through it." span2>
              <SelectInput value={profileDraft.schedule_policy ?? 'finish_current'} onChange={(e) => change({ schedule_policy: e.target.value })}>
                <option value="finish_current">Finish current job</option>
                <option value="pause_current">Pause current job</option>
              </SelectInput>
            </FormField>
          </>
        )}
      </EditorSection>

      <EditorSection id="encoding" hint="How a file is re-encoded on this machine.">
        <FormField
          label="Quality Preset"
          hint={preset === 'custom' ? 'Your settings do not match a preset. Picking one replaces them.' : 'Start with a preset, then fine-tune below.'}
          span2
        >
          <SelectInput
            value={preset}
            onChange={(e) => {
              const presetKey = e.target.value;
              if (!QUALITY_PRESETS[presetKey]) return;
              setTargetResolutionCustom(false);
              setProfileDraft((prev) => applyQualityPreset(prev, presetKey, availableEncodersByCodec));
            }}
          >
            {preset === 'custom' && <option value="custom">Custom</option>}
            {Object.entries(QUALITY_PRESETS).map(([key, value]) => (
              <option key={key} value={key}>{value.label}</option>
            ))}
          </SelectInput>
        </FormField>

        <FormField label="Target Resolution" hint="Output height. 1080p is recommended for mixed libraries." error={errors.target_resolution} span2>
          <SelectInput
            value={targetResolutionCustom ? 'custom' : String(profileDraft.target_resolution)}
            onChange={(e) => {
              const custom = e.target.value === 'custom';
              setTargetResolutionCustom(custom);
              if (!custom) change({ target_resolution: Number(e.target.value) });
            }}
          >
            <option value="2160">2160p (4K)</option>
            <option value="1440">1440p</option>
            <option value="1080">1080p</option>
            <option value="720">720p</option>
            <option value="custom">Custom</option>
          </SelectInput>
          {targetResolutionCustom && (
            <TextInput type="number" min={1} aria-label="Custom target height" value={profileDraft.target_resolution} onChange={number('target_resolution')} />
          )}
        </FormField>

        <FormField label="Codec" hint="Newer codecs make smaller files but play on fewer devices.">
          <SelectInput value={profileDraft.codec} onChange={(e) => setProfileDraft((prev) => withCodec(prev, e.target.value, availableEncodersByCodec))}>
            <option value="h264">H.264</option>
            <option value="hevc">HEVC</option>
            <option value="av1">AV1</option>
          </SelectInput>
        </FormField>
        <FormField label="Preferred Encoder" hint="Pick a detected encoder, or Auto for best available.">
          <SelectInput value={profileDraft.preferred_video_encoder ?? 'auto'} onChange={(e) => change({ preferred_video_encoder: e.target.value })}>
            <option value="auto">Auto</option>
            {(availableEncodersByCodec?.[profileDraft.codec] ?? []).map((encoderName) => (
              <option key={encoderName} value={encoderName}>{encoderName}</option>
            ))}
          </SelectInput>
        </FormField>
        {profileDraft.codec === 'av1' && (
          <FormField label="AV1 Fallback Codec" hint="Used when AV1 is not available on your hardware." error={errors.av1_fallback_codec} span2>
            <SelectInput value={profileDraft.av1_fallback_codec} onChange={(e) => change({ av1_fallback_codec: e.target.value })}>
              <option value="hevc">HEVC</option>
              <option value="h264">H.264</option>
            </SelectInput>
          </FormField>
        )}

        <fieldset className="md:col-span-2">
          <legend className="text-body font-medium text-fg">Bitrate Mode</legend>
          <p className="mt-0.5 mb-2 text-meta text-fg-muted">CRF targets visual quality. CBR targets a fixed bitrate.</p>
          <div className="flex flex-wrap gap-x-5 text-body text-fg">
            <label className="flex min-h-10 cursor-pointer items-center gap-2 sm:min-h-6">
              <input
                type="radio"
                name="bitrate-mode"
                checked={profileDraft.bitrate_mode === 'vbr_crf'}
                onChange={() => change({ bitrate_mode: 'vbr_crf', crf: Number.isInteger(profileDraft.crf) ? profileDraft.crf : 23 })}
              />
              CRF (quality target)
            </label>
            <label className="flex min-h-10 cursor-pointer items-center gap-2 sm:min-h-6">
              <input type="radio" name="bitrate-mode" checked={profileDraft.bitrate_mode === 'cbr'} onChange={() => change({ bitrate_mode: 'cbr' })} />
              CBR (size target)
            </label>
          </div>
        </fieldset>
        {profileDraft.bitrate_mode === 'vbr_crf' && (
          <FormField label="CRF" hint="Range 18–30. Lower = better quality / larger files." error={errors.crf} span2>
            <div className="flex items-center gap-4">
              <input type="range" aria-label="CRF slider" min={18} max={30} value={profileDraft.crf ?? 23} onChange={number('crf')} />
              <TextInput type="number" aria-label="CRF" min={18} max={30} value={profileDraft.crf ?? 23} onChange={number('crf')} className="w-20 shrink-0" />
            </div>
          </FormField>
        )}
        {profileDraft.bitrate_mode === 'cbr' && (
          <FormField label="Bitrate (Mbps)" error={errors.bitrate_mbps} span2>
            <div className="flex items-center gap-4">
              <input type="range" aria-label="Bitrate slider" min={1} max={40} value={profileDraft.bitrate_mbps ?? 1} onChange={number('bitrate_mbps')} />
              <TextInput type="number" aria-label="Bitrate in Mbps" min={1} value={profileDraft.bitrate_mbps ?? ''} onChange={number('bitrate_mbps')} className="w-20 shrink-0" />
            </div>
          </FormField>
        )}

        <FormField label="Speed Preset" hint="Slow = best compression. Fast = quickest encode.">
          <SelectInput value={profileDraft.speed_preset} onChange={(e) => change({ speed_preset: e.target.value })}>
            <option value="slow">Slow</option>
            <option value="medium">Medium</option>
            <option value="fast">Fast</option>
          </SelectInput>
        </FormField>
        <FormField label={`Max Workers (${profileDraft.max_workers})`} hint="How many files of this library may encode at once." error={errors.max_workers}>
          <input type="range" min={1} max={10} value={profileDraft.max_workers} onChange={number('max_workers')} className="my-auto" />
        </FormField>
        <ToggleRow
          label="Tone Map HDR to SDR"
          hint="Strip HDR metadata and convert to SDR during encoding. Reduces playback stutters on SDR devices."
          checked={profileDraft.tone_map_hdr}
          onChange={(tone_map_hdr) => change({ tone_map_hdr })}
        />
      </EditorSection>

      <EditorSection id="audio" hint="The language applies to both encodes and downloads.">
        <FormField
          label="Audio Language"
          hint={profileDraft.audio_language
            ? 'Encodes keep the track in this language, and a file without one is not encoded. Downloads skip releases in another language only; multi-language releases are fine.'
            : 'Encodes keep whichever track the file marks as default, whatever its language. Downloads are not filtered by language.'}
          span2
        >
          <SelectInput value={profileDraft.audio_language ?? ''} onChange={(e) => change({ audio_language: e.target.value })}>
            {AUDIO_LANGUAGE_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>{option.label}</option>
            ))}
          </SelectInput>
        </FormField>
        <FormField label="Audio Mode" hint="Encodes only. Copy keeps the original track untouched." span2>
          <SelectInput value={profileDraft.audio_mode} onChange={(e) => change({ audio_mode: e.target.value })}>
            <option value="copy">Copy (passthrough)</option>
            <option value="aac">AAC</option>
            <option value="ac3">AC3</option>
            <option value="eac3">EAC3</option>
          </SelectInput>
        </FormField>
      </EditorSection>

      <EditorSection id="downloads" hint="Look for a ready-made copy before encoding.">
        <ToggleRow
          label="Search for a download first"
          hint="Searches Prowlarr for a better copy and encodes only if none is found. Needs Prowlarr and a download client in Settings."
          checked={profileDraft.download_enabled ?? false}
          onChange={(download_enabled) => change({ download_enabled })}
        />
        {profileDraft.download_enabled && (
          <>
            <FormField label="Download Codec Preference" hint="The codec to prefer when choosing a release.">
              <SelectInput
                value={profileDraft.download_codec ?? ''}
                onChange={(e) => setProfileDraft((prev) => withCodec({ ...prev, download_codec: e.target.value || null }, prev.codec, availableEncodersByCodec))}
              >
                <option value="">{`Same as encodes (${encodeCodecLabel})`}</option>
                <option value="hevc">HEVC</option>
                <option value="h264">H.264</option>
                <option value="av1">AV1</option>
              </SelectInput>
            </FormField>
            <FormField
              label="Download Fallback Codec"
              hint={fallbackCodecs.length > 0 ? 'Accepted when no release has the preferred codec.' : 'H.264 has no older codec to fall back to.'}
              error={errors.download_fallback_codec}
            >
              <SelectInput
                value={profileDraft.download_fallback_codec ?? 'none'}
                onChange={(e) => change({ download_fallback_codec: e.target.value === 'none' ? null : e.target.value })}
                disabled={fallbackCodecs.length === 0}
              >
                <option value="none">None</option>
                {fallbackCodecs.map((codecName) => (
                  <option key={codecName} value={codecName}>{CODEC_LABELS[codecName] ?? codecName.toUpperCase()}</option>
                ))}
              </SelectInput>
            </FormField>
            <FormField label="Quality Profile" hint="Only accept releases of this source type. Any accepts them all.">
              <SelectInput value={profileDraft.download_quality_profile ?? 'any'} onChange={(e) => change({ download_quality_profile: e.target.value })}>
                <option value="any">Any</option>
                <option value="remux">REMUX</option>
                <option value="web_dl">WEB-DL</option>
                <option value="webrip">WEBRip</option>
                <option value="bluray">Blu-Ray</option>
                <option value="hdtv">HDTV</option>
              </SelectInput>
            </FormField>
            <FormField label="Download Timeout (minutes)" hint="Without a finished download by then, the file is encoded instead." error={errors.download_timeout_minutes}>
              <TextInput type="number" min={1} value={profileDraft.download_timeout_minutes ?? 60} onChange={number('download_timeout_minutes')} />
            </FormField>
          </>
        )}
      </EditorSection>

      <EditorSection id="output" hint="What the finished file is called and what happens if it already exists.">
        <FormField
          label="Output Naming"
          hint={(profileDraft.output_naming ?? 'source') === 'clean'
            ? `Drops the source's release tags. Example: Movie (2025) {tmdb-123}${suffix}.${extension}`
            : `Keeps the full source name. Example: Movie (2025) {tmdb-123} [WEBDL-2160p][DV HDR10]-GRP${suffix}.${extension}`}
          span2
        >
          <SelectInput aria-label="Output naming" value={profileDraft.output_naming ?? 'source'} onChange={(e) => change({ output_naming: e.target.value })}>
            <option value="clean">Clean: title + suffix</option>
            <option value="source">Keep source name + suffix</option>
          </SelectInput>
        </FormField>
        <FormField label="Container">
          <SelectInput value={profileDraft.container} onChange={(e) => change({ container: e.target.value })}>
            <option value="mkv">MKV</option>
            <option value="mp4">MP4</option>
          </SelectInput>
        </FormField>
        <div className="flex flex-col gap-1.5">
          <p className="text-body font-medium text-fg">Output Suffix</p>
          <p className="py-2 text-body text-fg">
            <span className="font-mono">{suffix}</span>
            <span className="ml-2 text-meta text-fg-muted">follows Target Resolution</span>
          </p>
        </div>
        <FormField label="If Output Already Exists" hint="Skip leaves the existing file alone. Rename adds -v2, -v3. Overwrite replaces it." span2>
          <SelectInput aria-label="If output already exists" value={profileDraft.output_conflict_policy ?? 'skip'} onChange={(e) => change({ output_conflict_policy: e.target.value })}>
            <option value="skip">Skip</option>
            <option value="rename">Rename</option>
            <option value="overwrite">Overwrite</option>
          </SelectInput>
        </FormField>
      </EditorSection>

      <EditorSection id="integrations">
        {plexSettings?.enabled ? (
          <FormField
            label="Plex Library Section"
            hint={plexLibraries.length === 0 ? 'Go to Settings → Plex Integration and click Load Sections to populate this list.' : 'Optimizarr will scan this Plex section each time a file from this library finishes encoding.'}
            span2
          >
            <SelectInput value={profileDraft.plex_library_id ?? ''} onChange={(e) => change({ plex_library_id: e.target.value || null })}>
              <option value="">None (no Plex scan)</option>
              {plexLibraries.map((section) => (
                <option key={section.id} value={section.id}>{section.name} ({section.type})</option>
              ))}
              {profileDraft.plex_library_id && !plexLibraries.some((section) => String(section.id) === String(profileDraft.plex_library_id)) && (
                <option value={profileDraft.plex_library_id}>Section {profileDraft.plex_library_id} (not loaded)</option>
              )}
            </SelectInput>
          </FormField>
        ) : (
          <p className="text-body text-fg-secondary md:col-span-2">
            Plex is turned off. <LinkToSettings>Turn it on in Settings</LinkToSettings> to have Plex scan this library after each encode.
          </p>
        )}
      </EditorSection>
    </div>
  );
}
