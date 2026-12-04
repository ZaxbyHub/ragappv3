import { Fragment } from "react";

import type { SearchSnippetSegment } from "@/lib/api/search";

/** Render explicit search match segments; document text is always inert. */
export function SearchSnippet({
  text,
  segments,
}: {
  text: string;
  segments?: SearchSnippetSegment[] | null;
}) {
  if (!segments?.length) return <>{text}</>;

  return (
    <>
      {segments.map((segment, index) =>
        segment.highlighted ? (
          <mark key={index} className="bg-accent text-accent-foreground">
            {segment.text}
          </mark>
        ) : (
          <Fragment key={index}>{segment.text}</Fragment>
        ),
      )}
    </>
  );
}
