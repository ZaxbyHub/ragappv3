"""Exercise the networkless General Chat document image through its real ASGI routes."""

import asyncio
import os

import httpx

from general_chat import media_decode, parser


async def check() -> None:
    if os.geteuid() == 0:
        raise RuntimeError("The parser must run as its unprivileged image user")
    for executable in (media_decode.OCR, media_decode.FFMPEG):
        if not os.access(executable, os.X_OK):
            raise RuntimeError(f"Missing parser executable {executable}")

    # Prove the packaged font can round-trip Unicode. An ASCII-only PDF
    # would also pass with the fallback renderer and a missing font.
    marker = "MeridianRoundTrip caf\u00e9 \u2603"
    paragraph = {"type": "paragraph", "text": marker}
    inputs = {
        "docx": {"blocks": [paragraph]},
        "xlsx": {"sheets": [{"name": "Items", "columns": ["Item"], "rows": [[marker]]}]},
        "pptx": {"slides": [{"title": "Slide", "blocks": [paragraph]}]},
        "pdf": {"blocks": [paragraph]},
    }
    transport = httpx.ASGITransport(app=parser.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://parser") as client:
        for suffix, fields in inputs.items():
            spec = {"title": "Offline smoke", "format": suffix, **fields}
            generated = await client.post("/deliver", json={"spec": spec})
            generated.raise_for_status()
            extracted = await client.post(
                "/extract", params={"name": f"document.{suffix}"}, content=generated.content,
            )
            extracted.raise_for_status()
            if marker not in extracted.json()["text"]:
                raise RuntimeError(f"Missing content in the {suffix} round trip")
            if suffix == "pdf":
                png = media_decode.render_page(generated.content, 0)
                if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise RuntimeError("PDF preview did not produce a PNG")
            print(f"Offline {suffix} generation and extraction passed", flush=True)


if __name__ == "__main__":
    asyncio.run(check())
