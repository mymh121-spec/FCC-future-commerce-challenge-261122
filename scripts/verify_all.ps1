# FCC Future Commerce Challenge 261122 - 원클릭 전체 품질·정합성·성능 검증 스크립트 (PowerShell 5.1+)
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot

function Invoke-Step {
    param(
        [Parameter(Mandatory = $true)][string]$Title,
        [Parameter(Mandatory = $true)][scriptblock]$Action
    )
    Write-Host ""
    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host "[STEP] $Title" -ForegroundColor Cyan
    Write-Host "========================================" -ForegroundColor Cyan
    & $Action
    if ($LASTEXITCODE -ne 0) {
        throw "Step failed ($LASTEXITCODE): $Title"
    }
}

try {
    Invoke-Step "1. Ruff static lint check (fcc_commerce, tests, api_data)" {
        ruff check fcc_commerce tests api_data
    }

    Invoke-Step "2. Pytest full suite (Rust .fast/ enabled)" {
        Remove-Item Env:FAST_ANYTHING_DISABLE -ErrorAction SilentlyContinue
        pytest -q
    }

    Invoke-Step "3. Pytest Rust vs Python fallback parity (FAST_ANYTHING_DISABLE=1)" {
        $env:FAST_ANYTHING_DISABLE = "1"
        try {
            pytest -q
        } finally {
            Remove-Item Env:FAST_ANYTHING_DISABLE -ErrorAction SilentlyContinue
        }
    }

    Invoke-Step "4. FCC 12 compliance scenarios (Phase 1-5)" {
        python -m fcc_commerce.cli verify-all
    }

    Invoke-Step "5. Reference catalog freshness audit" {
        python -m fcc_commerce.cli audit-catalogs
    }

    Invoke-Step "6. Multi-model framing bias benchmark" {
        python -m fcc_commerce.cli benchmark-models
    }

    Invoke-Step "7. Core engine & Rust hot-path perf benchmark" {
        python -m fcc_commerce.cli benchmark-perf
    }

    Invoke-Step "8. Full Phase 1-5 lifecycle & settlement demo" {
        python -m fcc_commerce.cli lifecycle-demo
    }

    Invoke-Step "9. KMS, scheduler, bundle, EvalOps hallucination, load-bench & Prometheus CLI checks" {
        python -m fcc_commerce.cli kms-rotate-demo
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        python -m fcc_commerce.cli scheduler-demo
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        python -m fcc_commerce.cli bundle-demo
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        python -m fcc_commerce.cli eval-hallucination
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        python -m fcc_commerce.cli load-bench --workers 4 --ops-per-worker 10
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        python -m fcc_commerce.cli metrics
    }

    Invoke-Step "10. Streamlit search_app module import check" {
        python -c "import sys; sys.path.insert(0, 'api_data'); import search_app; print('search_app_ok', len(search_app.MARKETS))"
    }

    Write-Host ""
    Write-Host "ALL VERIFICATION STEPS PASSED!" -ForegroundColor Green
} finally {
    Pop-Location
}
