# Settings UI reliability and setup fixes (#1167, #1255)

## What changed

- Settings edits now retain focused origin-list drafts, compare array values structurally, and preserve changes made while settings load. Validation errors reset on reload and point to the tab that needs attention.
- Leaving settings with unsaved changes prompts before in-app link and menu navigation, browser unload, and discard. Several exits do not prompt: browser back/forward keeps unsaved edits in the store (they resurface when settings is reopened); confirming the leave prompt also keeps them — they reappear marked unsaved when settings is reopened and are included in the next save unless discarded; unsaved API-key drafts stay in memory until save, discard, or logout; programmatic router navigation (for example pressing Enter in the rail search) does not prompt either and is covered by follow-up #1339; logout does not prompt and discards them (the settings store resets on logout). Failed API-key clearing remains visible as a failure instead of clearing the form optimistically.
- Settings controls now have one home per field, accurate retrieval defaults, valid chunk-overlap bounds, and disabled hybrid-alpha controls when hybrid search is off.
- Service health badges and text status now appear together in the Overview health card.
- Model lanes, setup progress, topology choices, and settings-tab URLs now have clearer structure and navigation affordances. Setup payloads omit empty endpoint fields.
