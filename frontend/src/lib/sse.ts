/** Subscribe to a server-sent-events stream; returns an unsubscribe function.
 * EventSource reconnects on its own; `onStatus` reports it so the UI can show "reconnecting". */
export function subscribe<T>(
  url: string,
  onMessage: (data: T) => void,
  onStatus?: (status: "open" | "reconnecting") => void,
  event = "message",
): () => void {
  const source = new EventSource(url, { withCredentials: true });
  const handler = (e: MessageEvent<string>) => {
    try {
      onMessage(JSON.parse(e.data) as T);
    } catch {
      /* ignore keep-alive or malformed frames */
    }
  };
  source.addEventListener(event, handler as EventListener);
  source.onopen = () => onStatus?.("open");
  source.onerror = () => onStatus?.("reconnecting");
  return () => {
    source.removeEventListener(event, handler as EventListener);
    source.close();
  };
}
