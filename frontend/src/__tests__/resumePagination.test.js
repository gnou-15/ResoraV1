import { describe, it, expect } from "vitest";
import { paginateBlocks } from "../utils/resumePagination";

describe("paginateBlocks", () => {
  it("keeps an entry on page 1 when it fits inside the full usable page height (no phantom gap)", () => {
    // Reproduces the exact President scenario: ~855px used on page 1, President entry is ~108px total
    // Total = 963px <= 967.6px usable Letter content height -> must fit on Page 1!
    const blocks = [
      { id: "header", type: "header", section: "header" },
      { id: "ach-prev", type: "entry", section: "achievements" },
      { id: "ach-pres-header", type: "entry-header", section: "achievements", entryId: "ach-pres" },
      { id: "ach-pres-b0", type: "entry-bullet", section: "achievements", entryId: "ach-pres" },
      { id: "ach-pres-b1", type: "entry-bullet", section: "achievements", entryId: "ach-pres" },
      { id: "exp-header", type: "section-header", section: "experience" },
      { id: "exp-1-header", type: "entry-header", section: "experience", entryId: "exp-1" },
      { id: "exp-1-b0", type: "entry-bullet", section: "experience", entryId: "exp-1" },
    ];

    const rects = {
      header: { top: 43.2, bottom: 130, height: 86.8 },
      "ach-prev": { top: 135.6, bottom: 898, height: 762.4 },
      "ach-pres-header": { top: 902, bottom: 938, height: 36 },
      "ach-pres-b0": { top: 940, bottom: 972, height: 32 },
      "ach-pres-b1": { top: 973, bottom: 1006, height: 33 }, // 1006 - 43.2 = 962.8 <= 967.6
      "exp-header": { top: 1012, bottom: 1030, height: 18 },
      "exp-1-header": { top: 1033, bottom: 1068, height: 35 },
      "exp-1-b0": { top: 1070, bottom: 1102, height: 32 },
    };

    const pages = paginateBlocks(blocks, rects, 967.6);
    expect(pages).toHaveLength(2);
    expect(pages[0].map((b) => b.id)).toEqual([
      "header",
      "ach-prev",
      "ach-pres-header",
      "ach-pres-b0",
      "ach-pres-b1",
    ]);
    expect(pages[1].map((b) => b.id)).toEqual([
      "exp-header",
      "exp-1-header",
      "exp-1-b0",
    ]);
  });

  it("splits a multi-bullet entry cleanly across pages when header + bullet 1 fit and bullet 2 overflows", () => {
    const blocks = [
      { id: "header", type: "header", section: "header" },
      { id: "ach-pres-header", type: "entry-header", section: "achievements", entryId: "ach-pres" },
      { id: "ach-pres-b0", type: "entry-bullet", section: "achievements", entryId: "ach-pres" },
      { id: "ach-pres-b1", type: "entry-bullet", section: "achievements", entryId: "ach-pres" },
    ];

    const rects = {
      header: { top: 0, bottom: 880, height: 880 },
      "ach-pres-header": { top: 885, bottom: 920, height: 35 },
      "ach-pres-b0": { top: 922, bottom: 958, height: 36 }, // fits (958 <= 967)
      "ach-pres-b1": { top: 960, bottom: 995, height: 35 }, // overflows (995 > 967)
    };

    const pages = paginateBlocks(blocks, rects, 967);
    expect(pages).toHaveLength(2);
    expect(pages[0].map((b) => b.id)).toEqual(["header", "ach-pres-header", "ach-pres-b0"]);
    expect(pages[1].map((b) => b.id)).toEqual(["ach-pres-b1"]);
  });

  it("never orphans an entry header without its first bullet", () => {
    const blocks = [
      { id: "header", type: "header", section: "header" },
      { id: "ach-pres-header", type: "entry-header", section: "achievements", entryId: "ach-pres" },
      { id: "ach-pres-b0", type: "entry-bullet", section: "achievements", entryId: "ach-pres" },
    ];

    const rects = {
      header: { top: 0, bottom: 910, height: 910 },
      "ach-pres-header": { top: 915, bottom: 950, height: 35 }, // header alone fits
      "ach-pres-b0": { top: 952, bottom: 985, height: 33 }, // header + b0 overflows
    };

    const pages = paginateBlocks(blocks, rects, 967);
    expect(pages).toHaveLength(2);
    expect(pages[0].map((b) => b.id)).toEqual(["header"]);
    expect(pages[1].map((b) => b.id)).toEqual(["ach-pres-header", "ach-pres-b0"]);
  });

  it("never orphans a section header without its first entry header and first bullet", () => {
    const blocks = [
      { id: "header", type: "header", section: "header" },
      { id: "exp-header", type: "section-header", section: "experience" },
      { id: "exp-1-header", type: "entry-header", section: "experience", entryId: "exp-1" },
      { id: "exp-1-b0", type: "entry-bullet", section: "experience", entryId: "exp-1" },
    ];

    const rects = {
      header: { top: 0, bottom: 890, height: 890 },
      "exp-header": { top: 896, bottom: 916, height: 20 },
      "exp-1-header": { top: 920, bottom: 955, height: 35 }, // section + entry-header fit
      "exp-1-b0": { top: 957, bottom: 992, height: 35 }, // + first bullet overflows
    };

    const pages = paginateBlocks(blocks, rects, 967);
    expect(pages).toHaveLength(2);
    expect(pages[0].map((b) => b.id)).toEqual(["header"]);
    expect(pages[1].map((b) => b.id)).toEqual(["exp-header", "exp-1-header", "exp-1-b0"]);
  });
});
