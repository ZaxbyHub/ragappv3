# MarkdownMessage renderer identities are structurally stable (#1223)

Issue: #1223 (follow-up from PR #1214's review: "MarkdownMessage inline
react-markdown components remount MermaidDiagram/CodeBlock on every render").

## What changed

`MarkdownMessage` (`frontend/src/components/chat/MarkdownMessage.tsx`) no
longer passes an inline `components={{ ... }}` object literal to
`ReactMarkdown`. The six overrides (`span`, `code`, `pre`, `table`, `th`,
`td`) are now module-scope constants collected in `MARKDOWN_COMPONENTS`, and
the per-message data they need — citation lookup arrays and callbacks,
`citedSources`, `citationConfidence`, `messageId`, and the canvas entry
point — is delivered through a new module-scope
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
callback, confidence, and `messageId` data from the context value; DOM
shape, test ids (`mermaid-diagram`, `mermaid-loading`, `mermaid-error`,
`codeblock-open-in-canvas`, `data-citation-chip-message`), roles, and
class names are byte-identical.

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
(mermaid module-mocked, `@/lib/highlighter` plain-text-mocked):

1. mermaid block keeps one mount across a streamed content re-render (same
   DOM node, exactly one `mermaid.render`/`mermaid.initialize` call pair);
2. mermaid block keeps one mount when `citedSources` arrives with a fresh
   array identity (the `AssistantMessage` streaming shape);
3. citation chip keeps one mount when `citedSources` identity changes
   mid-stream (RED on the pre-fix tree — the live remount);
4. code block keeps local state (copy feedback) across a streamed content
   re-render (RED on the pre-fix tree when `canvas` changes; the issue's
   stated CodeBlock symptom);
5. mermaid block keeps one mount when the `canvas` prop identity changes
   (RED on the pre-fix tree).

## Why

Issue #1223 observed that the inline `components` object gives the
`pre`/`code`/`span` renderer functions fresh identities on every render,
and react-markdown (v10, `hast-util-to-jsx-runtime`) uses each function as
the element type, so the subtrees remount — re-running
`MermaidDiagram`'s dynamic import + `mermaid.render` (flashing the loading
state) while a message streams, and resetting local state such as
CodeBlock's copy feedback. The report also noted the #836 chart-tagged
redraw logic was unreachable through this consumer because the instance
never survived a `chart` change.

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
Cases 3 and 5 of the regression suite reproduce those two live failures on
the pre-fix tree.

The fix makes identity stability a structural property (module constants)
rather than an inference outcome of the compiler's captured-input memo,
and lets the #836 redraw logic be reached through this consumer whenever
a chart does change.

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
- Renderer-identity stability is now pinned by tests 1–5; if a future
  change reintroduces inline override closures, the failure mode returns
  to per-frame remounts and the suite catches it.
