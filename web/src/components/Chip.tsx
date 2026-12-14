import { STATUS_LABEL } from "../model/labels";
import type { Status } from "../model/types";

export function Chip({ status }: { status: Exclude<Status, "hidden"> }) {
  return <span className={`chip s-${status}`}>{STATUS_LABEL[status]}</span>;
}
