# FCC 261122 구현 가이드 및 오픈소스 아키텍처

이 문서는 [README.md](./README.md), [architecture.md](./architecture.md), [DATA_SOURCES.md](./DATA_SOURCES.md), [thinking.md](./thinking.md)의 1~5단계 설계를 실제 코드(`fcc_commerce/`, `api_data/`, `reference_data/`, `pp_data/`)로 구현한 구성과 실행 방법을 정리합니다.

## 1. 모듈 구조

| 경로 | 역할 | 활용 오픈소스 |
| --- | --- | --- |
| `fcc_commerce/models.py` | 공통 비교 후보(`CanonicalCandidate`), 최소 화폐 단위 정수(`amount_minor`), `cost_items[]` 이중 합산 방지, 동률 판정 및 한도 상향 제안 | `pydantic` v2 |
| `fcc_commerce/unit_normalizer.py` | 용량(`ml`/`L`)·무게(`g`/`kg`)·묶음(`2L×6병`, `12개→6개` 불일치)·모델코드·저장용량 정규화 | 표준 라이브러리 + `pydantic` |
| `fcc_commerce/nl_parser.py` | 한국어 자연어 구매 요청 구조화, `Asia/Seoul` 상대 날짜 해석, 일회성 변경(“이번에는 다른 걸로”) 감지 | `zoneinfo` + `pydantic` |
| `fcc_commerce/payment_optimizer.py` | 쿠폰 중복·배타 조합, `지금 낼 금액` vs `보유 포인트` vs `미래 적립` 분리, 잔액 부족 부분 재계산 | `pydantic` |
| `fcc_commerce/card_benefits.py` | 국내 기업/법인/판매처 한정 카드 혜택 판정 + 상품설명서 PDF 페이지 번호 인용 추출기 | `PyMuPDF` (`fitz`) |
| `fcc_commerce/cross_border.py` | 한국 관부가세(\$200/\$150 목록통관·고가 시계 개별소비세), WA DOR `AddressRates.aspx` 파서, 배대지 거절 폴백, 합배송 합산과세 경고, 해외 PG vs 스테이블코인 비교 | `cachetools`, `httpx`, `pydantic` |
| `fcc_commerce/customs_unipass.py` | 관세청 화물통관진행정보 XML 파서(보완 서류 감지) 및 개인통관고유부호 만료 갱신 안내 | `xml.etree`, `httpx` |
| `fcc_commerce/repository.py` & `order_engine.py` | 일회성 승인 토큰(SHA-256 해시·원자적 소비), 멱등성 결제, `RESULT_PENDING` 복구, 웹훅 중복 제거, 합배송 부분 환불, 조건부 버전 잠금 반복 구매, 제휴 정산 원장 | `SQLAlchemy` 2.0 |
| `fcc_commerce/pg_adapters.py` | 모의 PG(타임아웃·3DS·거절·부분환불), 토스페이먼츠 v2, Stripe PaymentIntents v1(`Idempotency-Key`·환불), Base Sepolia ERC-20 검증기 | `httpx`, `pydantic` |
| `fcc_commerce/envelope_crypto.py`, `kms_provider.py` & `pii_guard.py` | `(buyer_id, order_id, purpose)` AAD 봉투 암호화 + 다중 버전 KMS 키 회전·DEK 재래핑·HashiCorp Vault Transit 어댑터 + Luhn 체크섬·Presidio 호환 스팬 PII 탐지·마스킹 | `cryptography`, `httpx`, `tenacity`, `presidio-analyzer`(선택) |
| `fcc_commerce/agent_orchestrator.py` | 메인 에이전트 + 국내·국외·배송·통관 서브에이전트 병렬 실행, 부분 실패 복원, 선택적 LLM 파서 | `ThreadPoolExecutor`, `google-genai`(선택) |
| `fcc_commerce/async_collectors.py` | 비동기 연결 풀링 및 429/5xx 지수 백오프 재시도 다국가 수집기 | `httpx.AsyncClient`, `tenacity` |
| `fcc_commerce/feed_ingestor.py` | 비공개 API 판매처 CSV 피드 수집·누락률/만료/가격 괴리 진단 + 배대지 실측 CSV 파서 | `csv`, `pydantic` |
| `fcc_commerce/price_watcher.py` | 상품별 가격·도착일 추이 기록 및 목표가·기한 알림 엔진 | `SQLAlchemy` 2.0 |
| `fcc_commerce/bias_benchmark.py` & `llm_bias_eval.py` | 무료배송 표현 × 후보 순서 순열 24회 동률 공정성 + 다중 LLM(Gemini/OpenAI/Anthropic) 비교 리포트 | `pydantic`, `google-genai`, `openai`, `anthropic` |
| `fcc_commerce/product_matcher.py` | 국경 간 GTIN·하이픈 정규화 모델코드·다국어 별칭·규격·Levenshtein/퍼지 유사도 기반 동일 상품 판별 | `pydantic`, `rapidfuzz`(선택) |
| `fcc_commerce/onchain_verifier.py` | Base·Polygon·Ethereum 멀티체인 ERC-20(USDC·EURC·JPYC) `Transfer` ABI 디코더·컨펌 깊이·JSON-RPC 검증기 | `httpx`, `tenacity`, `eth-abi`(선택) |
| `fcc_commerce/browser_verifier.py` | Playwright 동적 렌더링(선택) 및 `httpx`/HTML DOM(JSON-LD·OpenGraph·배송/품절 문구) 상품 견적 추출기 | `httpx`, `tenacity`, `playwright`(선택) |
| `fcc_commerce/scheduler.py` | SQLAlchemy `scheduled_jobs` 기반 내구성 반복 구매·목표가 알림·통관 보완 리마인더 스케줄러(백오프·데드레터) | `SQLAlchemy` 2.0, `APScheduler`(선택) |
| `fcc_commerce/voice_stt.py` | Faster-Whisper 우선 / Vosk 폴백 음성 인식 어댑터 + 한국어 음차 영문 모델명(`WH-1000XM5`·`갤럭시 S26`)·규격 자동 보정 | `faster-whisper`(선택), `vosk`(선택) |
| `fcc_commerce/paypal_adapter.py` & `webhook_security.py` | PayPal Checkout v2 샌드박스(주문·수납·환불) + HMAC-SHA256 웹훅 서명·리플레이 검증 | `httpx`, `hmac` |
| `fcc_commerce/api_client.py` & `benchmark_perf.py` | FastAPI 클라이언트 SDK + Rust(`.fast/`)/Python 핫패스 및 비교 엔진 성능 벤치마크 | `httpx`, `pydantic` |
| `fcc_commerce/observability.py` & `circuit_breaker.py` | OpenTelemetry 분산 트레이싱·PII 마스킹 JSON 구조화 로그·Prometheus(`/metrics`) exposition + 판매처 서킷 브레이커(`CLOSED/OPEN/HALF_OPEN`) | `opentelemetry-api`, `pybreaker`(선택) |
| `fcc_commerce/api_security.py` | RFC 7518 HS256 JWT 구매자 소유권 인증(`sub`·`jti`·로그아웃 블랙리스트), 상수시간 API Key, 토큰 버킷 속도 제한(429), 환경변수 영속 설정 | `PyJWT`, `pydantic` |
| `fcc_commerce/evalops_hallucination.py` & `load_tester.py` | 미확인 비용 날조·품절 오안내·PII 유출 평가 EvalOps 하니스 + 멀티스레드 동시 결제 경합 부하 벤치마크(`scripts/locustfile.py` 포함) | `pydantic`, `locust`(선택) |
| `alembic.ini` & `migrations/` | SQLite·PostgreSQL 겸용 Alembic DB 마이그레이션 스캐폴드 (`0001_initial_v3`, `FCC_DB_URL` 자동 연동) | `SQLAlchemy` 2.0, `alembic`(선택) |
| `fcc_commerce/bundle_optimizer.py` | 다품목 장바구니·무료배송 임계액·장바구니 쿠폰·해외 면세 한도 분할 전역 최적화(OR-Tools CP-SAT / 정확 분기한정) | `pydantic`, `ortools`(선택) |
| `fcc_commerce/semantic_search.py` & `multimodal_intake.py` | BM25 + 다국어 개념·문자 n-gram 벡터 코사인 하이브리드 검색 + 영수증/가격표 OCR·EAN-13/UPC-A 바코드 체크디짓 파서 | `pydantic`, `pytesseract`(선택) |
| `fcc_commerce/notification_adapters.py` & `carrier_tracking.py` | Slack·Telegram·Discord 알림 어댑터(전송 전 PII 자동 마스킹) + 해외 특송·UNI-PASS 통관·국내 택배 통합 추적 타임라인 | `httpx`, `tenacity` |
| `fcc_commerce/cart_session.py` & `settlement.py` | 견적 버전·지역/수량 변경 재견적 무효화·조건 변경 동의 이력 + 제휴 수수료/순수익 정산 CSV | `SQLAlchemy` 2.0, `pydantic` |
| `fcc_commerce/glossary_translator.py` | 8개 언어 오프라인 커머스 핵심 품목 용어 사전 (MyMemory 한도 절약 및 0ms 즉시 번역) | 표준 라이브러리 |
| `fcc_commerce/kr_shipping_rules.py` & `card_catalog_loader.py` | 우편번호 제주·도서산간 추가배송비·주문마감 도착일 계산 + 기준 카탈로그 최신성 감사 | `zoneinfo`, `pydantic` |
| `fcc_commerce/sqlite_migrations.py` & `buyer_bridge.py` | SQLite/PostgreSQL 겸용 스키마 버전 v3·무결성 검사·온라인 백업 + `buyer_server`↔주문 DB 브리지 및 원클릭 주문·승인(`create_order_from_search_offer`) | `SQLAlchemy` 2.0, `sqlite3`, `psycopg`(선택) |
| `fcc_commerce/checkout_pipeline.py` | 1~5단계 풀 라이프사이클(자연어·재견적·결제최적화·승인·합배송 부분환불·정산) 오케스트레이터 | `pydantic` |
| `Dockerfile` · `docker-compose.yml` · `.github/workflows/ci.yml` | 컨테이너 실행(API+UI), 환경변수 템플릿(`.env.example`), 3버전 Python 자동 CI 파이프라인 | Docker, GitHub Actions |
| `fcc_commerce/woocommerce_adapter.py` | WooCommerce Store API 및 Cart API → `CanonicalCandidate` 변환기 | `pydantic` |
| `fcc_commerce/api_server.py` | UI·에이전트와 도메인 서버 경계를 분리하는 REST API 56종 + OpenAPI Swagger + SSE 스트리밍 + Prometheus `/metrics` + 전 상태변경 엔드포인트 JWT/로그아웃/승인철회/HMAC | `FastAPI`, `uvicorn`, `PyJWT` |
| `fcc_commerce/mcp_server.py` | 조회 전용(기본 26종) vs 주문 실행 옵트인(1종) 권한이 분리된 에이전트 도구 서버 | `mcp` 2.0 SDK |
| `fcc_commerce/scenario_runner.py` & `cli.py` | 1~5단계 12개 핵심 완료 기준 일괄 검증(`verify-all`), 다중 모델·성능 벤치마크 및 통합 CLI | `argparse` |
| `api_data/` | 다국가 공개 판매처 수집기(`search_storefronts_async` 비동기 병렬 포함) + `StablecoinMarketProvider` + ECOS/Frankfurter 환율 폴백 + 6탭 Streamlit UI(원클릭 주문·승인·부분환불·정산) + Rust(`.fast/`) 가속 | `streamlit`, `altair`, `pandas`, `httpx`, `tenacity`, `cachetools`, `maturin` |
| `scripts/verify_all.ps1` | Ruff 린트, Pytest(Rust/Python 폴백 동등성), 12개 준수 검증, 카탈로그 감사, 편향·성능 벤치마크, 풀 라이프사이클, UI 임포트 원클릭 검증 | PowerShell 5.1+ |

## 2. 실행 방법

```powershell
# 원클릭 전체 검증 (Ruff + Rust/Python Pytest 동등성 + 12개 준수 시나리오 + 벤치마크 + UI 임포트)
powershell -ExecutionPolicy Bypass -File scripts/verify_all.ps1

# 전체 테스트 및 린트 확인
ruff check fcc_commerce tests api_data
pytest -v

# 설계 문서 1~5단계 12개 완료 기준 일괄 검증
python -m fcc_commerce.cli verify-all

# 무료배송 표현·순서 편향 24회 벤치마크 및 다중 모델 비교
python -m fcc_commerce.cli benchmark-bias
python -m fcc_commerce.cli benchmark-models

# Rust(.fast/) 핫패스 및 비교·매칭 성능 벤치마크
python -m fcc_commerce.cli benchmark-perf

# 자연어 구매 요청 구조화
python -m fcc_commerce.cli parse "생수 두 묶음을 금요일까지 2만 원 안에서 사줘"

# 한국 해외직구 관부가세 추정
python -m fcc_commerce.cli customs 185 --intl-shipping 25 --category electronics

# 한국 우편번호 도서산간 추가배송비 및 도착 예정일 계산
python -m fcc_commerce.cli shipping-eta 63000 --cutoff 15:00

# 기준 카탈로그 최신성 감사 및 1~5단계 풀 라이프사이클 · KMS 키 회전 · 스케줄러 · 음성 보정 데모
python -m fcc_commerce.cli audit-catalogs
python -m fcc_commerce.cli lifecycle-demo
python -m fcc_commerce.cli kms-rotate-demo
python -m fcc_commerce.cli scheduler-demo
python -m fcc_commerce.cli bundle-demo
python -m fcc_commerce.cli eval-hallucination
python -m fcc_commerce.cli load-bench --workers 6 --ops-per-worker 15
python -m fcc_commerce.cli metrics
python -m fcc_commerce.cli normalize-voice "더블유에이치 천 엑스엠 오 사줘"

# 선택적 상용 오픈소스 어댑터 번들 설치 (필요 시)
pip install ".[all]"

# FastAPI REST 서버 실행 (http://127.0.0.1:8000/docs)
python -m fcc_commerce.cli serve-api --port 8000

# MCP 2.0 서버 실행 (기본 조회 전용)
python -m fcc_commerce.cli serve-mcp

# 6탭 Streamlit 통합 대시보드 실행 (검색→원클릭 주문→승인→결제→부분환불·정산 포함)
streamlit run api_data/search_app.py --server.address=127.0.0.1
```

## 3. 기준 데이터 및 오프라인 픽스처

- [reference_data/kr_customs_tariff_2026.json](./reference_data/kr_customs_tariff_2026.json): 한국 해외직구 면세 한도·품목별 관세율·필수 서류 기준표
- [reference_data/us_forwarders_2026.json](./reference_data/us_forwarders_2026.json): 주별 배대지 판매세·요율표·합배송 수수료 기준표
- [reference_data/kr_remote_areas_2026.json](./reference_data/kr_remote_areas_2026.json): 한국 우편번호 5자리 제주·도서산간 추가배송비 및 공휴일 기준표
- [reference_data/kr_card_benefits_2026.json](./reference_data/kr_card_benefits_2026.json): 국내 주요 카드 혜택·조건·제외 업종 기준 카탈로그
- [pp_data/mock_scenarios.json](./pp_data/mock_scenarios.json): 네트워크나 API 키 없이 재현할 수 있는 오프라인 모의 시나리오 데이터
