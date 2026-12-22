import { describe, expect, it, vi } from 'vitest'
import { captureGeneralChatToken, clearGeneralChatToken } from './auth'

describe('General Chat launch token', () => {
  it('stores the fragment token for this tab and removes it from the URL', () => {
    const values = new Map<string, string>()
    const storage = {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => values.set(key, value),
      removeItem: (key: string) => values.delete(key),
    }
    const replaceUrl = vi.fn()

    const token = captureGeneralChatToken(
      { hash: '#token=short-lived%2Ecredential', pathname: '/general.html', search: '?source=workspace' },
      storage,
      replaceUrl,
    )

    expect(token).toBe('short-lived.credential')
    expect(replaceUrl).toHaveBeenCalledWith('/general.html?source=workspace')
    expect(captureGeneralChatToken({ hash: '', pathname: '/general.html', search: '' }, storage, replaceUrl)).toBe(token)
    clearGeneralChatToken(storage)
    expect(captureGeneralChatToken({ hash: '', pathname: '/general.html', search: '' }, storage, replaceUrl)).toBeNull()
  })

  it('removes an empty token fragment without replacing a valid tab token', () => {
    const values = new Map([['meridian-general-chat-token', 'existing-token']])
    const storage = {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => values.set(key, value),
    }
    const replaceUrl = vi.fn()

    expect(captureGeneralChatToken({ hash: '#token=', pathname: '/', search: '' }, storage, replaceUrl)).toBe('existing-token')
    expect(replaceUrl).toHaveBeenCalledWith('/')
  })
})
