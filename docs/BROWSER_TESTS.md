# Browser tests

Browser tests use the pinned `playwright` Python CLI to install Chromium and
the matching `playwright-core` Node package from `tests/package-lock.json`.
On Windows, PowerShell can configure the local test environment with:

```powershell
python -m pip install -e ".[test]"
npm ci --prefix tests
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $env:TEMP 'playwright-browsers'
python -m playwright install chromium
$browserRoot = (python -m playwright install --dry-run chromium |
  Select-String -Pattern '^\s+Install location:' |
  Select-Object -First 1).Line -replace '^\s+Install location:\s*', ''
$env:STUDIO_TEST_CHROMIUM = Join-Path $browserRoot 'chrome-win\chrome.exe'
$env:NODE_PATH = (Resolve-Path tests/node_modules).Path
$env:LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE = '1'
$env:HF_HUB_OFFLINE = '1'
python -m unittest tests.test_studio_attribute_manager_ui
```

Run the other `tests/test_*_ui.py` browser suites with the same environment.
