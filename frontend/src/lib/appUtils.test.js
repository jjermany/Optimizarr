import { describe, expect, it } from 'vitest';

import { findInvalidNumberField, parseNumberInput, validateLibraryDraft, validateOutputSuffix } from './appUtils';

describe('numeric input helpers', () => {
  it('parses empty and invalid input to an empty string', () => {
    expect(parseNumberInput('')).toBe('');
    expect(parseNumberInput('abc')).toBe('');
    expect(parseNumberInput('42')).toBe(42);
    expect(parseNumberInput('0')).toBe(0);
  });

  it('finds the first invalid numeric field', () => {
    const fields = [['port', 'Port'], ['days', 'Days']];
    expect(findInvalidNumberField({ port: 80, days: '' }, fields)).toBe('Days');
    expect(findInvalidNumberField({ port: 80, days: 3 }, fields)).toBeNull();
    expect(findInvalidNumberField({ port: 80 }, fields)).toBeNull();
  });
});

import { formatJobError } from './appUtils';

describe('formatJobError', () => {
  it('maps known reason codes to readable text', () => {
    expect(formatJobError('output_duration_mismatch')).toMatch(/protect the original/);
  });
  it('passes free-form messages through', () => {
    expect(formatJobError('Input missing')).toBe('Input missing');
    expect(formatJobError(null)).toBe('');
  });
});

describe('validateOutputSuffix', () => {
  it('accepts normal suffixes', () => {
    expect(validateOutputSuffix('-1080p')).toBeNull();
    expect(validateOutputSuffix(' - Optimized')).toBeNull();
  });
  it('rejects blank, reserved characters and a trailing dot', () => {
    expect(validateOutputSuffix('')).toMatch(/Enter a suffix/);
    expect(validateOutputSuffix('   ')).toMatch(/Enter a suffix/);
    expect(validateOutputSuffix('-a/b')).toMatch(/can't contain/);
    expect(validateOutputSuffix('-1080p.')).toMatch(/dot/);
    expect(validateOutputSuffix('x'.repeat(65))).toMatch(/64/);
  });
  it('flags the suffix in validateLibraryDraft', () => {
    expect(validateLibraryDraft({ output_suffix: '' }, false).output_suffix).toBeTruthy();
  });
});
