// Rules behind the Libraries page and its profile editor.
import {
  AUDIO_LANGUAGE_OPTIONS,
  CODEC_LABELS,
  QUALITY_PRESETS,
  getAvailableDownloadFallbackCodecs,
  validateLibraryDraft,
  validateLibraryForm,
} from './appUtils';

export const LIBRARY_EDITOR_ID = 'library-editor';

/** Editor sections, in the order a file is processed. */
export const PROFILE_EDITOR_SECTIONS = [
  { id: 'library', title: 'Library', fields: ['name', 'path'] },
  { id: 'source', title: 'What to process', fields: ['minimum_source_resolution', 'schedule_start_hour', 'schedule_end_hour'] },
  { id: 'encoding', title: 'Encoding', fields: ['target_resolution', 'crf', 'bitrate_mbps', 'max_workers', 'av1_fallback_codec'] },
  { id: 'audio', title: 'Audio & language', fields: [] },
  { id: 'downloads', title: 'Downloads', fields: ['download_fallback_codec', 'download_timeout_minutes'] },
  { id: 'output', title: 'Output', fields: [] },
  { id: 'integrations', title: 'Integrations', fields: [] },
];

export function profileSectionElementId(sectionId) {
  return `profile-section-${sectionId}`;
}

export function sectionsWithErrors(errors = {}) {
  return PROFILE_EDITOR_SECTIONS
    .filter((section) => section.fields.some((field) => errors[field]))
    .map((section) => section.id);
}

export function validateLibraryEditor(details, profile) {
  return { ...validateLibraryDraft(profile, details.enabled), ...validateLibraryForm(details) };
}

/** What a library does, in one line. */
export function describeLibraryProfile(profile) {
  if (!profile) return '';
  const codec = CODEC_LABELS[profile.codec] ?? String(profile.codec || 'auto').toUpperCase();
  const language = profile.audio_language
    ? AUDIO_LANGUAGE_OPTIONS.find((option) => option.value === profile.audio_language)?.label ?? profile.audio_language
    : null;
  return [
    `Encode to ${Number(profile.target_resolution) || 1080}p ${codec}${profile.tone_map_hdr ? ' SDR' : ''}`,
    profile.download_enabled ? 'downloads on' : 'downloads off',
    language && `${language} audio`,
  ].filter(Boolean).join(' · ');
}

/** The preset these values amount to, or 'custom' when none matches. */
export function matchQualityPreset(profile) {
  const match = Object.entries(QUALITY_PRESETS).find(([, preset]) => (
    Object.entries(preset.profile).every(([key, value]) => (
      // The AV1 fallback does nothing for any other codec.
      (key === 'av1_fallback_codec' && preset.profile.codec !== 'av1') || profile?.[key] === value
    ))
  ));
  return match?.[0] ?? 'custom';
}

/** Change the codec and drop choices that only fitted the previous one. */
export function withCodec(profile, codec, availableEncodersByCodec = {}) {
  const encoders = availableEncodersByCodec[codec] ?? [];
  const fallbacks = getAvailableDownloadFallbackCodecs(profile.download_codec, codec);
  return {
    ...profile,
    codec,
    preferred_video_encoder: encoders.includes(profile.preferred_video_encoder) ? profile.preferred_video_encoder : 'auto',
    download_fallback_codec: fallbacks.includes(profile.download_fallback_codec) ? profile.download_fallback_codec : null,
  };
}

export function applyQualityPreset(profile, presetKey, availableEncodersByCodec = {}) {
  const preset = QUALITY_PRESETS[presetKey];
  if (!preset) return profile;
  return { ...withCodec(profile, preset.profile.codec, availableEncodersByCodec), ...preset.profile };
}

/** Only the details that changed, so an untouched path is not checked again. */
export function detailsPayload(details, saved) {
  const next = { name: details.name.trim(), path: details.path.trim(), enabled: details.enabled };
  return Object.fromEntries(Object.entries(next).filter(([key, value]) => value !== saved[key]));
}

/**
 * The profile to send. A number box emptied while its bitrate mode is not in
 * use has no value to save, so it is left out and the stored one is kept.
 */
export function profilePayload(profile) {
  return Object.fromEntries(
    Object.entries(profile).filter(([key, value]) => value !== undefined && (value !== '' || key === 'audio_language')),
  );
}

/** Bring the editor into view; on small screens it sits below the list. */
export function scrollToLibraryEditor() {
  window.setTimeout(() => {
    document.getElementById(LIBRARY_EDITOR_ID)?.scrollIntoView({ block: 'start' });
  }, 0);
}
