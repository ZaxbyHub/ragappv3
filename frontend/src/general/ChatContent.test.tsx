import { render } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { ChatContent } from './ChatContent'
import type { GeneralSegmentIndex, GeneralSource } from './types'

const source: GeneralSource = {
  id: 1,
  stable_id: 'src_0123456789abcdef01234567',
  title: 'Board notice',
  url: 'https://source.test/notice',
}

function indexFor(content: string, start: number, end = start + 3): GeneralSegmentIndex {
  return {
    version: 1,
    message_id: 'a'.repeat(32),
    spans: [{ id: 'span-a', kind: 'mixed', start: 0, end: content.length }],
    claims: [{ id: 'claim-a', start: 0, end: start, source_ids: [source.stable_id as string] }],
    references: [{
      id: 'ref-a',
      claim_id: 'claim-a',
      source_id: source.stable_id as string,
      start,
      end,
    }],
  }
}

describe('ChatContent typed source references', () => {
  it('uses persisted UTF-16 ranges and never infers extra references for v1 content', () => {
    const content = '😀 The board approved the notice. [1] The index is [1].'
    const markerStart = content.indexOf('[1]')
    const { container } = render(
      <ChatContent content={content} sources={[source, { ...source, id: 2 }]} segments={indexFor(content, markerStart)} />,
    )

    const links = Array.from(container.querySelectorAll('a'))
    expect(links).toHaveLength(1)
    expect(links[0].textContent).toBe('1')
    expect(links[0].getAttribute('href')).toBe(source.url)
  })

  it('does not attach references to inline or fenced code bytes', () => {
    const content = 'The board approved the notice. [1]\n`snake[1]`\n```text\nsnake[0][1]\n```\n'
    const markerStart = content.indexOf('[1]')
    const { container } = render(
      <ChatContent content={content} sources={[source]} segments={indexFor(content, markerStart)} />,
    )

    expect(container.querySelectorAll('a')).toHaveLength(1)
    expect(container.textContent).toContain('snake[1]')
    expect(container.textContent).toContain('snake[0][1]')
  })
})
