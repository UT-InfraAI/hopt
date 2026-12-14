/** Dev-only switch between the served folder and the stress datasets; the choice lives in the URL. */
const STATES = [["live", "Live folder"], ["demo", "Demo data"], ["worst", "Worst case"], ["empty", "Empty"], ["one", "One"], ["huge", "Huge"]] as const;

export function DataToggle() {
  const params = new URLSearchParams(location.search);
  const current = params.get("data") ?? (params.has("demo") ? "demo" : "live");
  const go = (value: string): void => {
    const next = new URLSearchParams(location.search);
    next.delete("demo");
    if (value === "live") next.delete("data"); else next.set("data", value);
    location.search = next.toString();
  };
  return (
    <div className="datatoggle" role="group" aria-label="Dataset (development only)">
      {STATES.map(([value, label]) => (
        <button key={value} aria-pressed={current === value} onClick={() => go(value)}>{label}</button>
      ))}
    </div>
  );
}
