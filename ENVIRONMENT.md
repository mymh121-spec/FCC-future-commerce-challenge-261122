# FCC 실행 환경과 의존성

**가상 구매 시나리오는 Python 환경만 준비하면 API 키 없이 실행할 수 있습니다.** 기본 설치에는 Rust/Cargo, Docker, 외부 결제 계정이 필요하지 않습니다. 공개 판매처의 실제 상품을 검색할 때는 인터넷 연결이 필요합니다.

## 필수 의존성

| 항목 | 필요한 이유 |
|---|---|
| Python 3.10 이상, pip, venv | 프로젝트 설치와 CLI 실행에 사용합니다. [CI](.github/workflows/ci.yml)는 3.10, 3.11, 3.12에서 검사합니다. |
| [pyproject.toml](pyproject.toml)의 기본 패키지 | pip가 FastAPI, Uvicorn, SQLAlchemy, HTTPX, Streamlit, MCP 등 엔진과 화면에 필요한 패키지를 설치합니다. |
| 저장소의 기준표와 시나리오 | [reference_data](reference_data/)와 [pp_data](pp_data/)를 사용합니다. 배포용 휠에도 포함됩니다. |

## 기본 실행

저장소 루트에서 가상환경을 만듭니다. 아래는 Windows PowerShell 예시입니다. macOS와 Linux에서는 활성화 명령으로 `source .venv/bin/activate`를 사용합니다.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
python -m fcc_commerce.cli verify-all
```

검색 화면을 사용하려면 같은 환경에서 다음 명령을 실행합니다. 웹 브라우저에서 터미널에 표시되는 주소를 엽니다.

```sh
python -m streamlit run api_data/search_app.py --server.address=127.0.0.1
```

REST API가 필요한 경우 별도 터미널에서 같은 가상환경을 활성화하고 `python -m uvicorn fcc_commerce.api_server:app --host 127.0.0.1 --port 8000`을 실행합니다. `http://127.0.0.1:8000/health`에서 응답을 확인합니다.

## 선택 의존성

| 기능 | 추가로 준비할 항목 |
|---|---|
| 한국어 음성 검색 | `python -m pip install -r api_data/requirements-search.txt` 실행 후 [검색 안내](api_data/README.md)에 따라 한국어 Vosk 모델을 **현재 가상환경**의 `share/fcc-search/vosk-model-small-ko-0.22`에 풉니다. 녹음할 때 마이크 권한이 필요합니다. |
| 상품 페이지의 JavaScript 실행 | `python -m pip install -e ".[browser]"` 후 `python -m playwright install chromium`을 실행합니다. 정적 HTML 검증에는 필요하지 않습니다. |
| 가격 계산과 정렬 가속 | Rust 확장을 직접 빌드할 때 Rust/Cargo와 네이티브 빌드 도구가 필요합니다. 확장이 없으면 [Python 계산 함수](api_data/offer_pricing.py)를 사용합니다. `FAST_ANYTHING_DISABLE=1`로 Python 실행을 강제할 수 있습니다. |
| 구매자 프로필과 키 보관 | [로컬 저장소](api_data/buyer_local.py)는 Windows에서 DPAPI, Linux에서 libsecret 또는 Python keyring 백엔드를 사용합니다. Linux CI는 D-Bus와 GNOME Keyring을 함께 실행합니다. |
| 추가 기능과 배포 | [선택 패키지 목록](pyproject.toml)에서 `voice`(Whisper), `fuzzy`, `web3`, `scheduler`, `pii`, `postgres`, `optimize`, `semantic`, `resilience` 등을 선택합니다. PostgreSQL을 쓰려면 DB와 `FCC_DB_URL`도 준비합니다. [컨테이너 빌드](Dockerfile)에만 Docker가 필요합니다. |

## 외부 API와 키

[.env.example](.env.example)은 설정 이름을 확인하는 예시입니다. 사용할 항목만 실행 프로세스의 환경변수에 지정합니다. 실제 키나 구매자 DB를 Git에 올리지 않습니다.

| 기능 | 필요한 설정과 키가 없을 때의 동작 |
|---|---|
| [공개 판매처 검색](api_data/README.md) | 기본 검색은 키 없이 가능합니다. 판매처로 검색어가 전송되며, 번역 재검색 시 MyMemory에도 검색어를 보냅니다. |
| 마켓별 검색 | eBay는 `EBAY_CLIENT_ID`와 `EBAY_CLIENT_SECRET`, 라쿠텐은 `RAKUTEN_APP_ID`와 `RAKUTEN_ACCESS_KEY`, AliExpress는 `ALIEXPRESS_APP_KEY`와 `ALIEXPRESS_APP_SECRET`을 사용합니다. eBay에는 Browse 접근 권한과 한국 우편번호도 필요합니다. |
| 네이버 웹문서 검색 | `NAVER_HUB_CLIENT_ID`, `NAVER_HUB_CLIENT_SECRET`을 설정합니다. |
| 환율과 통관 | ECOS는 `ECOS_API_KEY` 없이도 샘플 키로 조회를 시도합니다. 관세청 통관 진행 조회에는 `UNIPASS_API_KEY`가 필요합니다. |
| LLM 요청 해석과 모델 비교 | `python -m pip install -e ".[llm]"`으로 SDK를 설치합니다. Gemini 요청 해석은 `FCC_ENABLE_LLM_PARSER=1`과 `GEMINI_API_KEY`를 사용합니다. 모델 비교에는 선택한 제공자의 `GEMINI_API_KEY`, `OPENAI_API_KEY` 또는 `ANTHROPIC_API_KEY`가 필요합니다. |
| 결제사 연동과 알림 | 토스, PayPal, Stripe, Slack, Telegram, Discord 중 연결할 서비스의 설정만 사용합니다. 모의 시나리오에는 실결제 키가 필요하지 않습니다. 서버 자체의 `FCC_API_KEY`는 외부 서비스 키와 별개입니다. |

## 설치 확인과 테스트

```sh
python -m pip check
python -m fcc_commerce.cli audit-catalogs
python -m pip install -e ".[dev]"
python -m pytest -q
```

앞의 두 명령으로 패키지와 카탈로그를 확인합니다. 뒤의 두 명령은 개발용 전체 검사입니다. Linux의 데스크톱 세션이 없는 환경에서는 [CI 실행 절차](.github/workflows/ci.yml)와 [키링 시작 스크립트](scripts/test_with_keyring.sh)를 참고합니다.

[README로 돌아가기](README.md)
