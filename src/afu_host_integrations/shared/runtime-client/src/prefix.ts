/** Keep the host prefix unchanged; coverage instructions are appended at its end. */
export function summaryPrefix<T>(entries: readonly {id: string; messages: readonly T[]}[], ids: readonly string[] | undefined, prompt: string): {messages:T[]; prompt:string} {
  if (!ids?.length) return {messages:[],prompt}; // artifact-only consolidation
  const start = entries.findIndex(entry => entry.id === ids[0]);
  if (start < 0 || ids.some((id,i) => entries[start+i]?.id !== id)) throw new Error("Summary source no longer matches host history");
  const before = entries.slice(0,start).flatMap(e=>[...e.messages]).length;
  const messages = entries.slice(0,start+ids.length).flatMap(e=>[...e.messages]);
  return {messages, prompt: before === 0 ? prompt : `${prompt}\nSource scope: use only messages ${before+1} through ${messages.length} (one-based) as new source, together with any previous summary supplied in this request. Earlier messages are context only; do not import additional facts from them. Return one replacement summary.`};
}
