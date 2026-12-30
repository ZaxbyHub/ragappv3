# Local media for General Chat

Text chat, coding and research use Meridian’s existing local model settings. Optional media models run next to the isolated parser. The chat controller, research worker and browser never receive their addresses or credentials. Keep the parser on `network_mode: none`. Do not attach a vault, an authenticated browser profile or an inference service that forwards requests to a cloud provider.

## Start with file processing

Build the `general-parser` Docker target through the embedded or standalone General Chat Compose overlay. It includes the Office libraries, DejaVu fonts, Tesseract and FFmpeg. The chat and research services use the smaller `general-chat` target. The parser accepts one bounded job at a time. A busy response means the user can retry after the current job.

- A thread accepts up to eight attachments, each up to 5 MiB. The parser retains up to 120,000 extracted characters per file. The chat service retains the original in that conversation. Deleting the conversation removes its attachments. An explicit copy in a project has its own lifetime.
- For a PDF, select up to 40 pages. Text extraction preserves page markers. The parser tries OCR for up to six scanned pages without readable text. Image OCR reports boxes in preview pixels. A failed or unavailable visual read stays visible in the result.
- A recording can contain up to two minutes of speech. Video sampling covers the first 30 seconds at roughly five-second intervals. Read the sampling and transcription notices before relying on a summary.
- For editable documents and calculation limits, see [Office files](general-chat-office.md).

## Connect optional local models

Use a dedicated directory containing only the sockets the parser should see. Grant the parser’s numeric user permission to connect. Protect the directory against writes by application users. Install only the capabilities you intend to offer. For example, merge this fragment after the General Chat overlay on a host that supplies the directory.

```yaml
services:
  general-parser:
    volumes:
      - type: bind
        source: /run/meridian/general-media
        target: /app/general-media
        read_only: true
        bind:
          create_host_path: false
```

Each Unix socket serves HTTP and must answer `GET /v1/models` with exactly one entry, such as `{"data":[{"id":"local-model"}]}`. The controller never selects among several models by guesswork. The local service must already hold the requested weights and must reject external networking, remote URLs and model downloads. Use synthetic samples during setup. Disable prompt, audio, image and response logging at the service.

| Socket filename | Required operation | Input and output |
| --- | --- | --- |
| `vision.sock` | `POST /v1/chat/completions` | A non-streamed message carries a PNG data URI. Return text in the first assistant message. |
| `transcription.sock` | `POST /v1/audio/transcriptions` | Multipart mono WAV at 16 kHz. Return verbose JSON with timed segments or a plain text field. |
| `speech.sock` | `POST /v1/audio/speech` | Text with the default voice. Return a bounded WAV response. |
| `image.sock` | `POST /v1/images/generations` and `POST /v1/images/edits` | For edits, accept PNG image and mask parts. Return the first image in `data[0].b64_json`. URLs are never followed. |

Use uncompressed responses with HTTP 200. The parser applies size and time limits and does not follow redirects. The model list check controls availability. Test a real operation before enabling a role for users.

## Qualify and roll back

1. Using a disposable account, open General Chat and check that the tools shown match the installed roles. Remove the optional socket mount in a separate staging run and verify that text chat and basic file work remain usable.
2. Upload a synthetic scan with a known label, a short recording with a known phrase and a short video containing a visible time code. Verify recognized text, location, timing and stated gaps. Check synthesized audio and try an image edit with a marked region. Compare pixels outside the edit against the decoded input.
3. Repeat while Web is off and verify zero public worker calls. With Web on, verify that no original file, media bytes, private label or transcript appears in a worker request. Test cancellation, sign-out, another owner and a missing provider. Inspect only synthetic receipts.
4. To withdraw a role, remove its socket from the dedicated directory and reopen General Chat. To withdraw all roles, remove the additional bind mount and recreate only the parser. Keep the chat and deletion volumes intact.
