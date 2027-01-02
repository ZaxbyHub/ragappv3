// The application and deployment checks use the same name without loading Vite in Node.
export function signOutChannelName(base: string): string {
  return "meridian-general-chat-signout:" + (base.replace(/\/+$/, "") || "/");
}
