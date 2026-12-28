# escape=`
FROM mcr.microsoft.com/windows/servercore:ltsc2022@sha256:0b20e2a69f6596cccca3921b52c6d7c3590fe462885b33c9b2e65f5205357764
SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue';"]
ENV NODE_URL=https://nodejs.org/dist/v22.22.2/node-v22.22.2-win-x64.zip `
    NODE_SHA256=7c93e9d92bf68c07182b471aa187e35ee6cd08ef0f24ab060dfff605fcc1c57c `
    npm_config_cache=C:\npm-cache
RUN New-Item -ItemType Directory -Force C:\Tools,C:\src,C:\npm-cache | Out-Null; `
    Invoke-WebRequest -UseBasicParsing $env:NODE_URL -OutFile C:\Tools\node.zip; `
    if ((Get-FileHash C:\Tools\node.zip -Algorithm SHA256).Hash.ToLowerInvariant() -ne $env:NODE_SHA256) { throw 'Node digest mismatch' }; `
    Expand-Archive C:\Tools\node.zip C:\Tools\node-dist; Move-Item C:\Tools\node-dist\node-v22.22.2-win-x64 C:\Tools\node; Remove-Item C:\Tools\node.zip
RUN $containerPath = 'C:\Tools\node;' + $env:PATH; setx /M PATH $containerPath | Out-Null; `
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
WORKDIR C:\src
COPY backend/app/models/database.py backend/app/models/
COPY .github/workflows/ci.yml .github/workflows/
# The SSE contract test walks up to the repo root for the shared backend fixture.
COPY backend/tests/fixtures/evidence_candidates_sse_line.txt backend/tests/fixtures/
WORKDIR C:\src\frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --engine-strict --no-audit --no-fund; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
COPY frontend/ .
RUN icacls C:\src /grant '*S-1-5-93-2-2:(OI)(CI)M' /T /C | Out-Null; `
    icacls C:\npm-cache /grant '*S-1-5-93-2-2:(OI)(CI)M' /T /C | Out-Null; node --version; C:\Tools\node\npm.cmd --version
USER ContainerUser
CMD ["C:\\Tools\\node\\npm.cmd", "run", "test:coverage"]