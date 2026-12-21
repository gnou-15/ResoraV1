/**
 * Exact DOM-rect pagination for US Letter (8.5in x 11in) ATS resume sheets.
 *
 * Measures contiguous block ranges using `rect[end].bottom - rect[start].top`
 * from the unscaled hidden measurer so real CSS margin collapsing, `ul` offsets,
 * and subpixel line heights are accounted for without phantom height drift.
 *
 * Supports granular bullet-level pagination while preventing orphaned section
 * headers and orphaned entry headers.
 */

export const LETTER_PAGE_HEIGHT_PX = 11 * 96; // 1056px at 96dpi
export const PAGE_SAFETY_BUFFER_PX = 2;

/**
 * Compute unscaled block bounding rects relative to the measurer container.
 * Normalizes away any ancestor CSS `transform: scale(...)` (e.g. responsive preview scaling).
 */
export function measureUnscaledBlockRects(measurerNode) {
  if (!measurerNode) return { rects: {}, maxContentHeight: 967 };

  const measurerRect = measurerNode.getBoundingClientRect();
  const scale =
    measurerNode.offsetWidth > 0 && measurerRect.width > 0
      ? measurerRect.width / measurerNode.offsetWidth
      : 1;

  const style = window.getComputedStyle(measurerNode);
  const padTop = parseFloat(style.paddingTop) || 43.2;
  const padBottom = parseFloat(style.paddingBottom) || 43.2;
  const maxContentHeight = Math.max(
    100,
    LETTER_PAGE_HEIGHT_PX - padTop - padBottom - PAGE_SAFETY_BUFFER_PX,
  );

  const rects = {};
  const elements = measurerNode.querySelectorAll("[data-block-id]");
  elements.forEach((el) => {
    const id = el.getAttribute("data-block-id");
    if (!id) return;
    const r = el.getBoundingClientRect();
    rects[id] = {
      top: (r.top - measurerRect.top) / scale,
      bottom: (r.bottom - measurerRect.top) / scale,
      height: r.height / scale,
    };
  });

  return { rects, maxContentHeight };
}

/**
 * Split flat resume blocks into pages that fit cleanly inside `maxContentHeight`.
 *
 * Orphan protection rules:
 * - A `section-header` only stays on the current page if its first entry/item
 *   (and, when that item is an `entry-header`, its first bullet) also fits.
 * - An `entry-header` only stays on the current page if its first bullet also fits.
 * - Individual `entry-bullet` blocks flow across pages cleanly so long entries
 *   never leave huge blank gaps at the bottom of a page.
 */
export function paginateBlocks(blocks, rects, maxContentHeight) {
  if (!blocks || blocks.length === 0) return [];

  const getCheckIndex = (idx) => {
    const block = blocks[idx];
    if (block.type === "section-header") {
      const next = blocks[idx + 1];
      if (next && next.section === block.section) {
        if (next.type === "entry-header") {
          const firstBullet = blocks[idx + 2];
          if (firstBullet && firstBullet.entryId === next.entryId) {
            return idx + 2;
          }
        }
        return idx + 1;
      }
    } else if (block.type === "entry-header") {
      const firstBullet = blocks[idx + 1];
      if (firstBullet && firstBullet.entryId === block.entryId) {
        return idx + 1;
      }
    }
    return idx;
  };

  const pages = [];
  let currentPage = [];
  let pageStartIdx = 0;

  for (let i = 0; i < blocks.length; i++) {
    const block = blocks[i];

    if (currentPage.length === 0) {
      currentPage.push(block);
      pageStartIdx = i;
      continue;
    }

    const startRect = rects[blocks[pageStartIdx].id];
    const checkIdx = getCheckIndex(i);
    const checkRect = rects[blocks[checkIdx].id] || rects[block.id];

    if (!startRect || !checkRect) {
      currentPage.push(block);
      continue;
    }

    const projectedHeight = checkRect.bottom - startRect.top;

    if (projectedHeight <= maxContentHeight) {
      currentPage.push(block);
    } else {
      pages.push(currentPage);
      currentPage = [block];
      pageStartIdx = i;
    }
  }

  if (currentPage.length > 0) {
    pages.push(currentPage);
  }

  return pages;
}
