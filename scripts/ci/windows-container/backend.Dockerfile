# escape=`
FROM python:3.11-windowsservercore-ltsc2022@sha256:41bf6a86f0d715874bf32fa4aa1bebac02f49c999d29f6d74741a90c041ebb4f
SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue';"]
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 `
    NODE_URL=https://nodejs.org/dist/v22.22.2/node-v22.22.2-win-x64.zip `
    NODE_SHA256=7c93e9d92bf68c07182b471aa187e35ee6cd08ef0f24ab060dfff605fcc1c57c `
    MINGIT_URL=https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.1/MinGit-2.56.1-busybox-64-bit.zip `
    MINGIT_SHA256=baa40c1b8d5897826f47c2b819156553b89833bc52cb42cdfca7d1f0faeed34a
RUN New-Item -ItemType Directory -Force C:\Tools,C:\src,C:\venv,C:\npm-cache | Out-Null; `
    Invoke-WebRequest -UseBasicParsing $env:NODE_URL -OutFile C:\Tools\node.zip; `
    if ((Get-FileHash C:\Tools\node.zip -Algorithm SHA256).Hash.ToLowerInvariant() -ne $env:NODE_SHA256) { throw 'Node digest mismatch' }; `
    Expand-Archive C:\Tools\node.zip C:\Tools\node-dist; Move-Item C:\Tools\node-dist\node-v22.22.2-win-x64 C:\Tools\node; `
    Invoke-WebRequest -UseBasicParsing $env:MINGIT_URL -OutFile C:\Tools\mingit.zip; `
    if ((Get-FileHash C:\Tools\mingit.zip -Algorithm SHA256).Hash.ToLowerInvariant() -ne $env:MINGIT_SHA256) { throw 'MinGit digest mismatch' }; `
    Expand-Archive C:\Tools\mingit.zip C:\Tools\MinGit; Remove-Item C:\Tools\mingit.zip,C:\Tools\node.zip; `
    python -m venv C:\venv; C:\venv\Scripts\python.exe -m pip install --no-cache-dir --upgrade pip
ENV npm_config_cache=C:\npm-cache NODE_PATH=C:\Tools\node-app\node_modules
RUN $containerPath = 'C:\venv\Scripts;C:\Tools\node;C:\Tools\MinGit\cmd;C:\Tools\MinGit\usr\bin;C:\Tools\MinGit\ucrt64\bin;' + $env:PATH; setx /M PATH $containerPath | Out-Null; `
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
WORKDIR C:\src
COPY backend/requirements-lock-ci.txt backend/requirements-dev.txt backend/
RUN python -m pip install --no-cache-dir --require-hashes -r backend/requirements-lock-ci.txt; `
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; `
    python -m pip install --no-cache-dir -r backend/requirements-dev.txt pytest-xdist==3.8.0 py-spy==0.4.3; `
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; `
    npm install --prefix C:\Tools\node-app --ignore-scripts typescript@6.0.3; `
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; `
    python -m pip check; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
COPY . .
RUN New-Item -ItemType Directory -Force C:\Tools\watchdog,C:\Tools\watchdog-dumps | Out-Null; `
    Copy-Item scripts/ci_watchdog_faulthandler_hook.py C:\Tools\watchdog\sitecustomize.py; `
    icacls C:\src /grant '*S-1-5-93-2-2:(OI)(CI)M' /T /C | Out-Null; `
    icacls C:\npm-cache /grant '*S-1-5-93-2-2:(OI)(CI)M' /T /C | Out-Null; `
    git config --system --add safe.directory C:/src; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
USER ContainerUser
ENV REDIS_URL="" PYTHONFAULTHANDLER=1 WATCHDOG_DUMP_DIR=C:\Tools\watchdog-dumps RAG_WINDOWS_CONTAINER=1
CMD ["python", "-m", "pytest", "--tb=short", "-v", "--timeout=300", "--timeout-method=thread", "-rs", "-n", "auto", "--cov", "--cov-report=term-missing", "tests/"]
