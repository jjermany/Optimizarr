import { describe, expect, it } from 'vitest';

import { QUALITY_PRESETS, libraryDetailsHaveChanges } from './appUtils';
import {
  applyQualityPreset,
  describeLibraryProfile,
  detailsPayload,
  matchQualityPreset,
  profilePayload,
  sectionsWithErrors,
  validateLibraryEditor,
  withCodec,
} from './libraryProfile';
import { carryDismissal, pinnedOperationTtl } from './pinnedOperation';

describe('quality presets', () => {
  it('recognises every preset from the values it sets', () => {
    for (const [key, preset] of Object.entries(QUALITY_PRESETS)) {
      expect(matchQualityPreset({ ...preset.profile, hdr_only: true })).toBe(key);
    }
  });

  it('calls anything else custom, and ignores an unused AV1 fallback', () => {
    const balanced = QUALITY_PRESETS.balanced.profile;
    expect(matchQualityPreset({ ...balanced, crf: 21 })).toBe('custom');
    expect(matchQualityPreset({ ...balanced, av1_fallback_codec: 'h264' })).toBe('balanced');
    expect(matchQualityPreset(null)).toBe('custom');
  });

  it('drops an encoder and fallback the new codec cannot use', () => {
    const draft = { codec: 'hevc', preferred_video_encoder: 'hevc_qsv', download_codec: null, download_fallback_codec: 'h264' };
    const encoders = { hevc: ['hevc_qsv'], h264: ['h264_qsv'] };
    expect(applyQualityPreset(draft, 'speed', encoders)).toMatchObject({ codec: 'h264', preferred_video_encoder: 'auto', download_fallback_codec: null, bitrate_mbps: 12 });
    expect(withCodec(draft, 'hevc', encoders)).toEqual(draft);
  });
});

describe('library editor rules', () => {
  const profile = { target_resolution: 1080, minimum_source_resolution: 2160, bitrate_mode: 'vbr_crf', crf: 23, max_workers: 1 };

  it('describes a library in one line', () => {
    expect(describeLibraryProfile({ ...profile, codec: 'hevc', download_enabled: true, audio_language: 'eng' })).toBe('Encode to 1080p HEVC · downloads on · English audio');
    expect(describeLibraryProfile({ ...profile, codec: 'av1', tone_map_hdr: true })).toBe('Encode to 1080p AV1 SDR · downloads off');
    expect(describeLibraryProfile(undefined)).toBe('');
  });

  it('checks details and profile together and points at the sections', () => {
    const errors = validateLibraryEditor({ name: ' ', path: 'movies', enabled: true }, { ...profile, crf: 40 });
    expect(Object.keys(errors).sort()).toEqual(['crf', 'name', 'path']);
    expect(sectionsWithErrors(errors)).toEqual(['library', 'encoding']);
    expect(sectionsWithErrors({})).toEqual([]);
  });

  it('counts the enabled switch as an unsaved change', () => {
    const saved = { name: 'Movies', path: '/m', enabled: true };
    expect(libraryDetailsHaveChanges({ ...saved, enabled: false }, saved)).toBe(true);
    expect(libraryDetailsHaveChanges({ ...saved, scanning: true }, saved)).toBe(false);
  });

  it('sends only the details that changed', () => {
    const saved = { id: 1, name: 'Movies', path: '/m', enabled: true };
    expect(detailsPayload({ ...saved, enabled: false }, saved)).toEqual({ enabled: false });
    expect(detailsPayload({ ...saved, name: ' Films ' }, saved)).toEqual({ name: 'Films' });
  });

  it('sends cleared fields as null but leaves emptied number boxes out', () => {
    expect(profilePayload({ plex_library_id: null, bitrate_mbps: '', audio_language: '', crf: 23 }))
      .toEqual({ plex_library_id: null, audio_language: '', crf: 23 });
  });
});

describe('pinned operation card', () => {
  const running = { operation: 'library_scan', libraryId: 1, tone: 'running', dismissed: true };

  it('only times out once the operation ended', () => {
    expect(pinnedOperationTtl(running)).toBeNull();
    expect(pinnedOperationTtl(null)).toBeNull();
    expect(pinnedOperationTtl({ tone: 'success' })).toBeGreaterThan(0);
    expect(pinnedOperationTtl({ tone: 'error' })).toBeGreaterThan(pinnedOperationTtl({ tone: 'success' }));
  });

  it('stays dismissed for the same run and shows a different one', () => {
    expect(carryDismissal(running, { operation: 'library_scan', libraryId: '1', tone: 'running' }).dismissed).toBe(true);
    expect(carryDismissal(running, { operation: 'library_scan', libraryId: 2, tone: 'running' }).dismissed).toBeUndefined();
    expect(carryDismissal(null, { operation: 'library_scan' }).dismissed).toBeUndefined();
  });
});
