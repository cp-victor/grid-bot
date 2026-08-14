import { describe, expect, it } from "vitest";
import { takeUnseenFills } from "./fillNotifications";

const fill = (execution_id: string) => ({ execution_id });

describe("takeUnseenFills", () => {
  it("uses the first snapshot as a baseline without replaying old fills", () => {
    const seen = new Set<string>();

    expect(takeUnseenFills([fill("old-2"), fill("old-1")], seen, false)).toEqual([]);
    expect([...seen]).toEqual(["old-2", "old-1"]);
  });

  it("announces new fills once and puts simultaneous fills in chronological order", () => {
    const seen = new Set(["old"]);

    expect(
      takeUnseenFills([fill("new-2"), fill("new-1"), fill("old")], seen, true),
    ).toEqual([fill("new-1"), fill("new-2")]);
    expect(takeUnseenFills([fill("new-2"), fill("new-1")], seen, true)).toEqual([]);
  });

  it("announces separate partial fills because each execution has its own ID", () => {
    const seen = new Set<string>();

    expect(takeUnseenFills([fill("partial-1")], seen, true)).toHaveLength(1);
    expect(takeUnseenFills([fill("partial-2"), fill("partial-1")], seen, true)).toEqual([
      fill("partial-2"),
    ]);
  });
});
