import { describe, expect, it } from 'vitest';

import { findInvalidNumberField, parseNumberInput } from './appUtils';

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
