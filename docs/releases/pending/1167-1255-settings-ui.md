# Settings UI reliability and setup fixes (#1167, #1255)

## What changed

- Settings edits now retain focused origin-list drafts, compare array values structurally, and preserve changes made while settings load. Validation errors reset on reload and point to the tab that needs attention.
- Leaving settings with unsaved changes prompts before in-app navigation, browser unload, and discard. Failed API-key clearing remains visible as a failure instead of clearing the form optimistically.
- Settings controls now have one home per field, accurate retrieval defaults, valid chunk-overlap bounds, and disabled hybrid-alpha controls when hybrid search is off.
- Service health badges and text status now appear together in the Overview health card.
- Model lanes, setup progress, topology choices, and settings-tab URLs now have clearer structure and navigation affordances. Setup payloads omit empty endpoint fields.
