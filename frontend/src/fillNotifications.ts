export type IdentifiedFill = {
  execution_id: string;
};

/** Return each newly observed fill once, in chronological order. */
export function takeUnseenFills<T extends IdentifiedFill>(
  fillsNewestFirst: readonly T[],
  seenExecutionIds: Set<string>,
  announce: boolean,
): T[] {
  const unseen: T[] = [];
  for (const fill of fillsNewestFirst) {
    if (!seenExecutionIds.has(fill.execution_id)) unseen.push(fill);
    seenExecutionIds.add(fill.execution_id);
  }
  return announce ? unseen.reverse() : [];
}
