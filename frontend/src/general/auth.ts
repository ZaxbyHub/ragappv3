const TOKEN_KEY = 'meridian-general-chat-token'

export function captureGeneralChatToken(
  location: Pick<Location, 'hash' | 'pathname' | 'search'> = window.location,
  storage: Pick<Storage, 'getItem' | 'setItem'> = window.sessionStorage,
  replaceUrl: (url: string) => void = (url) => window.history.replaceState(null, '', url),
): string | null {
  const hashParams = new URLSearchParams(location.hash.replace(/^#/, ''))
  const hasLaunchToken = hashParams.has('token')
  const launchToken = hashParams.get('token')

  if (hasLaunchToken) {
    if (launchToken) storage.setItem(TOKEN_KEY, launchToken)
    replaceUrl(`${location.pathname}${location.search}`)
  }

  return storage.getItem(TOKEN_KEY)
}

export function clearGeneralChatToken(storage: Pick<Storage, 'removeItem'> = window.sessionStorage): void {
  storage.removeItem(TOKEN_KEY)
}
