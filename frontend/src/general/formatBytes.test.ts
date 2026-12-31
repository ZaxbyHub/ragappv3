import { describe, expect, it } from 'vitest'
import { formatBytes } from './formatBytes'

describe('formatBytes', () => {
  it('uses localized binary units with one fractional digit', () => {
    expect(formatBytes(5, 'en-US')).toBe('5 B')
    expect(formatBytes(2048, 'en-US')).toBe('2.0 KiB')
    expect(formatBytes(2048, 'de-DE')).toBe('2,0 KiB')
    expect(formatBytes(2 * 1024 * 1024, 'en-US')).toBe('2.0 MiB')
  })
})
