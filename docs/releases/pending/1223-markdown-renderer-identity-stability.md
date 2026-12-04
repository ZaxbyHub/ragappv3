# MarkdownMessage renderer identities are structurally stable (#1223)

Issue: #1223 (follow-up from PR #1214's review: "MarkdownMessage inline
react-markdown components remount MermaidDiagram/CodeBlock on every render").

## What changed

`MarkdownMessage` (`frontend/src/components/chat/MarkdownMessage.tsx`) no
longer passes an inline `components={{ ... }}` object literal to
`ReactMarkdown`. The six overrides (`span`, `code`, `pre`, `table`, `th`,
`td`) are now module-scope constants collected in `MARKDOWN_COMPONENTS`, and
the per-message data they need — citation lookup arrays and callbacks,
`citedSources`, `citationConfidence`, `messageId`, the canvas entry
point, and `isStreaming` (for the #1254 pending citation chip) — is
delivered through a new module-scope
`MarkdownRendererContext` that `MarkdownMessage` provides once per render.

react-markdown uses each `components` entry as the React ELEMENT TYPE for
the corresponding hast tag, so element-type identity is a remount boundary:
when an override's function identity changes between renders, React
unmounts and remounts that tag's whole subtree. With the overrides hoisted,
their identities are constants for the lifetime of the app; a context value
change re-renders the override consumers in place. Concretely, across every
`MarkdownMessage` re-render (including every streamed token):

- a ```mermaid block's `MermaidDiagram` instance is never remounted, so the
  dynamic `import("mermaid")` + `mermaid.render` chain runs once per chart
  and the "Rendering diagram…" loading state does not re-flash;
- `CodeBlock`'s local state (the `CopyButton` copied feedback) survives;
- citation chips (`SourceSpanPopover` wrappers) are not remounted when the
  `citedSources` prop arrives with a fresh array identity — which is every
  streamed frame on the `AssistantMessage` path, since that consumer
  re-derives `citedSources` from `parseCitationSegments` on each content
  update (`frontend/src/components/chat/AssistantMessage.tsx`).

The chip-rendering logic itself is unchanged: the previous in-component
`renderCitationSpan` closure was moved verbatim to a module-scope
`renderCitationChip(inputs, type, label)` that reads the same lookup,
callback, confidence, `messageId`, and `isStreaming` data from the context
value. That includes the #1254 streaming branch merged from master: an
unresolved document citation renders the non-interactive pending chip
(`data-citation-pending`, `aria-label="Citation S1 (loading)"`) while
streaming and the `[S1]` bracket fallback once complete; the rendered
markdown is still master's `renderedContent` (the streaming
dangling-marker strip). DOM shape, test ids (`mermaid-diagram`,
`mermaid-loading`, `mermaid-error`, `codeblock-open-in-canvas`,
`data-citation-chip-message`, `data-citation-pending`), roles, and class
names are byte-identical.

Why the context instead of `useMemo` keyed on the citation inputs (the
issue's sketched direction): a memoized map keeps renderer identity
hostage to the identity of every captured input. The production streaming
path changes `citedSources`' identity on every frame, and `canvas`'s
identity legitimately changes when the capability appears mid-stream —
either would still remount the corresponding subtrees. Hoisting the types
and reading inputs through context removes that dependency entirely, and
also makes the fix hold in any build configuration, with or without the
React Compiler (see Why).

Tests: new regression suite
`frontend/src/tests/markdown_component_identity_stability.test.tsx`
(mermaid module-mocked, `@/lib/highlighter` plain-text-mocked). "Pre-fix
tree" below means both the PR's merge base (`2a14b2b7`) and master's
pre-fix `MarkdownMessage.tsx` with #1254 (`33c10ea4`); each case was run
against both.

Identity stability (cases 1-5 all fail on both pre-fix trees and pass on
this change):

1. mermaid block keeps one mount across a streamed content re-render (same
   DOM node, exactly one `mermaid.render`/`mermaid.initialize` call pair);
2. mermaid block keeps one mount when `citedSources` arrives with a fresh
   array identity (the `AssistantMessage` streaming shape);
3. citation chip keeps one mount when `citedSources` identity changes
   mid-stream (the live per-frame `span` remount);
4. code block keeps local state (copy feedback) across a streamed content
   re-render (the issue's stated CodeBlock symptom);
5. mermaid block keeps one mount when the `canvas` prop identity changes.

Cases 1, 2 and 4 re-render with a fresh `canvas` object as well as the
streamed content change. Under the React Compiler the pre-fix `pre`
override was memoized on `canvas` alone, so a content-only or
`citedSources`-only re-render with a stable `canvas` did NOT remount a
code block or diagram on the pre-fix tree; without the `canvas` change
those three cases passed there and guarded nothing. With it, each fails on
the pre-fix tree on its remount assertion (different diagram DOM node /
copy feedback reset), not on a timeout.

Changed inputs reach the stable renderers (a stale-context guard — the
renderers never remount, so a stale context value would leave them showing
or calling old inputs):

6. sources `[]` then `[S1]` with a new `onCitationClick`: the chip appears
   and clicking it calls the new callback, never the old one;
7. `canvas` undefined then defined, then replaced: the "Open in canvas"
   button appears and calls the current `onOpen` with the raw fenced text
   and language;
8. `isStreaming` true then false on an unresolved `[S1]`: the pending chip
   becomes the plain `[S1]` fallback.

Cases 6-8 pass on master's pre-fix tree (its closures were rebuilt each
render, so they could not go stale) and case 8 fails on `2a14b2b7` only
because the #1254 pending chip did not exist there. Their discriminating
evidence is a mutant: freezing the provider value at first render
(`useRef(rendererInputs)`) fails exactly cases 6-8 and leaves 1-5 green.

## Why

Issue #1223 observed that the inline `components` object gives the
`pre`/`code`/`span` renderer functions fresh identities on every render,
and react-markdown (v10, `hast-util-to-jsx-runtime`) uses each function as
the element type, so the subtrees remount — re-running
`MermaidDiagram`'s dynamic import + `mermaid.render` (flashing the loading
state) while a message streams, and resetting local state such as
CodeBlock's copy feedback. The report also said the #836 chart-tagged
redraw logic was unreachable through this consumer because the instance
never survived a `chart` change; under the React Compiler that was only
true when `canvas` changed identity (see below).

On the pre-fix tree the situation was subtler than the report's mechanism
(bare identity churn) because the React Compiler is enabled for this
frontend (`vite.config.ts`, `react({ compiler: true })`, landed via issue
#572 / R10-S4): the compiler memoizes each inline override arrow on its
captured inputs. That kept `pre`/`code`/`table`/`th`/`td` stable only
while their inputs kept identity — so `pre` was stable while `canvas` was
memoized to a stable value, but any `canvas` identity change (for example
the canvas capability appearing mid-stream once session/message ids
resolve) remounted every code block and diagram. The `span` override was
keyed on the citation inputs, and `AssistantMessage` re-derives
`citedSources` per streamed frame, so every span subtree — citation chips,
span popovers, plain prose spans — unmounted and remounted on every token.
Case 3 of the regression suite reproduces the `span` failure, and cases 1,
2, 4 and 5 the `canvas`-driven `pre` failure, on the pre-fix tree.

On #836 specifically: because the pre-fix `pre` override stayed stable
while `canvas` was stable, a mermaid `chart` change already reached the
existing `MermaidDiagram` instance in place and re-ran its `[chart]`
effect — the #836 redraw logic was reachable through this consumer on the
pre-fix compiled tree (checked with a throwaway probe against both pre-fix
trees: same diagram DOM node, second `mermaid.render` call with the new
chart). Only a `canvas` identity change remounted the diagram, which
bypassed that logic with a fresh mount. This change removes that remaining
remount path; it does not newly enable #836 reachability in the
stable-`canvas` case.

The fix makes identity stability a structural property (module constants)
rather than an inference outcome of the compiler's captured-input memo.

## Migration steps

None. No props, context API, public exports, test ids, DOM roles, or
persistence surfaces changed; `MarkdownMessage`'s external contract is
identical. The new context is internal to the module.

## Known caveats

- Every hast `span` (including KaTeX output spans and plain prose spans)
  is now a context consumer, so a renderer-inputs change re-renders all of
  them in place rather than remounting — strictly cheaper, but a context
  value change is a re-render of every span in the message, not only the
  chips.
- The regression suite's mount-stability assertions rely on
  DOM-node identity and mocked mermaid render counts; they do not measure
  real mermaid render cost (mermaid is module-mocked, as in the existing
  FR-016 suite `frontend/src/tests/MarkdownMessage.katex-mermaid.test.tsx`).
- Renderer-identity stability is pinned by cases 1-5, each of which fails
  on the pre-fix tree. Cases 1, 2, 4 and 5 catch a regression only when
  the reintroduced override depends on `canvas` (as the compiler-memoized
  pre-fix `pre` did); case 3 catches a `span` override keyed on the
  citation inputs. A regression whose identity depends on some other input
  the suite does not vary would not be caught.
