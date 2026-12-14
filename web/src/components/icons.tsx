import type { EntryKind, RecordType, Role } from "../model/types";

const ROLE_PATHS: Record<Role, string> = {
  explore: "M3 8a5 5 0 1 0 10 0a5 5 0 1 0-10 0M12 12l3 3",
  select: "M2 4h12M4 8h8M6 12h4",
  execute: "M5 3l7 5-7 5z",
  host: "M2.5 3.5a1 1 0 0 1 1-1h9a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1h-9a1 1 0 0 1-1-1zM5.5 8.2l1.8 1.8 3.4-3.8",
  review: "M2 8s2.2-4.5 6-4.5S14 8 14 8s-2.2 4.5-6 4.5S2 8 2 8zM6.2 8a1.8 1.8 0 1 0 3.6 0a1.8 1.8 0 1 0-3.6 0",
  replicate: "M3.5 5h5a1.5 1.5 0 0 1 1.5 1.5v5a1.5 1.5 0 0 1-1.5 1.5h-5A1.5 1.5 0 0 1 2 11.5v-5A1.5 1.5 0 0 1 3.5 5M6 5V3.5A1.5 1.5 0 0 1 7.5 2H13a1.5 1.5 0 0 1 1.5 1.5V9A1.5 1.5 0 0 1 13 10.5h-3",
  synthesize: "M2 4a2 2 0 1 0 4 0a2 2 0 1 0-4 0M10 4a2 2 0 1 0 4 0a2 2 0 1 0-4 0M6 12a2 2 0 1 0 4 0a2 2 0 1 0-4 0M5.5 5.3l1.6 4.8M10.5 5.3l-1.6 4.8",
};

const RECORD_PATHS: Record<RecordType, string> = {
  observation: "M2.5 7a4.5 4.5 0 1 0 9 0a4.5 4.5 0 1 0-9 0",
  question: "M4.8 5.2a2.3 2.3 0 1 1 3.3 2.1c-.7.4-1.1.9-1.1 1.7M7 11.2v.1",
  hypothesis: "M7 2l5 5-5 5-5-5z",
  variant: "M3.5 2.5h7a1 1 0 0 1 1 1v7a1 1 0 0 1-1 1h-7a1 1 0 0 1-1-1v-7a1 1 0 0 1 1-1M5 7h4M7 5v4",
  failure: "M3.5 3.5l7 7M10.5 3.5l-7 7",
};

const ENTRY_PATHS: Record<EntryKind | "failure", string> = {
  text: "M3 4h10M3 8h7M3 12h9",
  shell: "M3 4l4 4-4 4M8.5 12H13",
  read: "M3 2.5h7l3 3v8H3zM10 2.5v3h3",
  grep: "M3 7a4 4 0 1 0 8 0a4 4 0 1 0-8 0M10 10l3.5 3.5",
  edit: "M10.5 2.5l3 3-8 8H2.5v-3z",
  write: "M3 2.5h7l3 3v8H3zM6 9h4M8 7v4",
  host: ROLE_PATHS.host,
  task: "M4 3h8v10H4zM6 6h4M6 9h3",
  final: "M3.5 8.5l3 3 6-7",
  failure: "M4 4l8 8M12 4l-8 8",
};

function Svg({ d, size, className }: { d: string; size: number; className?: string }) {
  return (
    <svg className={className} width={size} height={size} viewBox={`0 0 ${size === 14 ? 14 : 16} ${size === 14 ? 14 : 16}`} fill="none"
      stroke="currentColor" strokeWidth={1.5} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={d} />
    </svg>
  );
}

export const RoleIcon = ({ role }: { role: Role }) => <Svg d={ROLE_PATHS[role]} size={16} className="glyph" />;
export const RecordIcon = ({ type }: { type: RecordType }) => <Svg d={RECORD_PATHS[type]} size={14} />;
export const EntryIcon = ({ kind }: { kind: EntryKind | "failure" }) => <Svg d={ENTRY_PATHS[kind]} size={16} />;

export function Equalizer() {
  return <span className="eq" aria-hidden="true"><i /><i /><i /></span>;
}

/** Graph controls drawn as paths: the font glyphs they replace (⤢, ⌖) are missing from many system fonts. */
export function FitIcon() {
  return (
    <svg className="ctrlicon" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M2.5 6V2.5H6M10 2.5h3.5V6M13.5 10v3.5H10M6 13.5H2.5V10" />
    </svg>
  );
}

export function LocateIcon() {
  return (
    <svg className="ctrlicon" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
      <circle cx="8" cy="8" r="4.5" /><circle cx="8" cy="8" r="1.2" fill="currentColor" stroke="none" /><path d="M8 1.5v2M8 12.5v2M1.5 8h2M12.5 8h2" />
    </svg>
  );
}
