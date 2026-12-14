import { describe, expect, it } from "vitest";
import { buildDummySnapshot } from "../model/dummy";
import { isSmooth, packetKinds } from "./packets";

const snap = buildDummySnapshot(0);
const get = (id: string) => {
  const s = snap.sessions.find((x) => x.id === id);
  if (!s) throw new Error(id);
  return s;
};

describe("packets", () => {
  it("sends questions from a selector and verdicts from checks", () => {
    expect(packetKinds(get("r01-select-B"), snap.records)).toEqual(["question"]);
    expect(packetKinds(get("r01-verify-A2"), snap.records)).toEqual(["good"]);
    expect(packetKinds(get("r02-verify-B3"), snap.records)).toEqual(["bad"]);
    expect(packetKinds(get("r01-replicate-A1"), snap.records)).toEqual(["caution"]);
  });

  it("sends an executor's own records, a patch among them", () => {
    expect(packetKinds(get("r01-execute-A2"), snap.records)).toEqual(["observation", "variant"]);
    expect(packetKinds(get("r01-execute-A3"), snap.records)).toEqual(["failure"]);
  });

  it("animates only steps that time moved through smoothly", () => {
    expect(isSmooth(10, 10.5, 1, 1)).toBe(true);
    expect(isSmooth(10, 300, 1, 1)).toBe(false);
    expect(isSmooth(10, 9, 1, 1)).toBe(false);
    expect(isSmooth(10, 10.5, 1, 2)).toBe(false);
  });
});
