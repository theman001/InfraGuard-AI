# ⚖️ 한국 법 자문 서비스

AI 기반 한국 법령 검색 및 법률 자문 플랫폼.  
Claude LLM + 국가법령정보 API + ChromaDB RAG를 결합한 웹 서비스.

---

## 🚀 빠른 시작 (Docker)

### 1. 저장소 클론

```bash
git clone <repo-url>
cd InfraGuard-AI
```

### 2. 환경변수 설정

```bash
cp .env.example .env
# .env 파일을 열어 ENCRYPTION_KEY 등 필수 항목 입력
```

`.env` 필수 항목:

| 변수 | 설명 |
|------|------|
| `ENCRYPTION_KEY` | API 키·OTP 시크릿 암호화용 Fernet 키 (필수, 없으면 시작하지 않음. 바꾸면 OTP 재등록 필요) |
| `LAW_OC_ID` | 국가법령정보 Open API OC ID (법령 수집에 필요) |
| `ADMIN_SETUP_TOKEN` | admin 최초 로그인 토큰 (선택, 없으면 서버 로그에 출력) |
| `POLICY_API_KEY` | `/policy` API 키 (API를 쓰면 필수, 없으면 모든 요청 거부) |
| `POLICY_API_BIND` | 8090을 여는 호스트 주소 (기본 `127.0.0.1`) |
| `DB_PATH` | SQLite DB 경로 (기본: `/app/db/app.db`) |
| `CHROMA_PATH` | ChromaDB 경로 (기본: `/app/data/chroma_db`) |

Fernet 키 생성:
```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### 3. 실행

```bash
docker compose up -d
```

브라우저에서 `http://localhost:8501` 접속.

### 4. 초기 설정

1. `admin` 계정으로 최초 로그인 → OTP 등록
   - 아이디에 `admin`을 입력하고 설정 토큰을 넣습니다. `ADMIN_SETUP_TOKEN`을 지정하지 않았다면 접속 화면을 연 뒤 `docker compose logs infra-guard | grep "설정 토큰"`으로 확인합니다.
   - 다른 사용자가 가입하면 **계정** 메뉴에서 **승인**해야 로그인할 수 있습니다.
2. **내 계정** → API 키 등록
   - 국가법령정보 API 키: https://open.law.go.kr 에서 발급
   - Claude API 키: https://console.anthropic.com 에서 발급
3. **법령 수집** 메뉴 → **수집 시작**  
   (법령 벡터 DB 초기 구축, 수 분 소요. 백그라운드에서 돌고, 이후에는 매월 1일 02:00에 자동 실행)

---

## 🔐 계정과 보안

- 아이디는 영문·숫자·밑줄 3~32자입니다.
- **OTP를 바꾸려면** 내 계정 → OTP 재등록 (지금 쓰는 코드가 필요합니다).
- **OTP를 잃어버리면** 관리자의 **계정** 메뉴 → **OTP 초기화**. 표시되는 코드를 본인에게 전달하면, 로그인 화면의 **OTP 재등록**에서 24시간 안에 한 번 쓸 수 있습니다.
- **유일한 admin이 OTP를 잃었거나 `ENCRYPTION_KEY`가 바뀐 경우**: DB에서 admin의 OTP를 지우면 설정 토큰으로 다시 들어갈 수 있습니다.
  ```bash
  docker compose exec infra-guard python -c "from core.db import get_conn
  with get_conn() as c: c.execute(\"UPDATE users SET totp_secret=NULL, totp_enabled=0 WHERE username='admin'\")"
  docker compose restart infra-guard
  ```
- **HTTPS**: 평문 HTTP에서는 OTP와 세션 쿠키가 그대로 지나갑니다. 신뢰할 수 없는 네트워크에서는 TLS 프록시를 켜세요.
  ```bash
  # .env: WEB_BIND=127.0.0.1, TLS_HOST=law.example.com (도메인이 없으면 생략 → 자체 서명)
  docker compose --profile tls up -d
  ```
  다른 프록시를 쓰는데 주소가 `http`로 보이면 `COOKIE_SECURE=1`을 설정합니다.
  다른 프록시는 `Host` 헤더를 그대로 넘기거나 `X-Forwarded-Host`를 붙여야 합니다. 그렇지 않으면 로그인 같은 요청이 403으로 거부됩니다.

---

## 🔌 법령 검색 API (n8n 연동)

LLM 호출 없이 법령 조문을 검색합니다. 모든 요청에 `X-API-Key` 헤더가 필요합니다.

```bash
curl -X POST http://127.0.0.1:8090/api/policy/search \
  -H "X-API-Key: $POLICY_API_KEY" -H "Content-Type: application/json" \
  -d '{"query": "개인정보 유출 통지", "n_results": 5}'
```

`query`는 1000자 이하, `n_results`는 1~20입니다. 기본 설정에서는 같은 호스트에서만 접속됩니다.
다른 서버에서 호출하려면 `POLICY_API_BIND`를 바꾸고, 키가 평문으로 지나가지 않도록 TLS 프록시나 터널을 사용하세요.

---

## 📂 볼륨 구조

```
# 컨테이너 내부           # 호스트 (기본값)
/app/db/app.db        ← ./db/app.db          (SQLite DB)
/app/data/chroma_db/  ← ./data/chroma_db/    (벡터 DB)
```

NAS 등 외부 경로로 변경하려면 `docker-compose.yml`의 `volumes` 섹션 수정:

```yaml
volumes:
  - /mnt/nas/infra-guard/db:/app/db
  - /mnt/nas/infra-guard/chroma_db:/app/data/chroma_db
```

---

## 🔄 업데이트

```bash
git pull
docker compose build --no-cache
docker compose up -d
```

이전 버전에서 올라올 때:

- `.env`에 `ENCRYPTION_KEY`가 없으면 시작하지 않습니다. 월간 자동 수집에는 `LAW_OC_ID`가 필요합니다. 관리자의 '내 계정' 키는 화면에서 직접 수집할 때만 씁니다.
- **법령 수집** → **다시 만들기**를 한 번 실행하세요. 법령 목록이 [기본값](data/laws_registry.json)으로 되돌아가고 전부 새로 받습니다(관리 화면에서 추가·수정한 법령은 사라집니다). 직접 관리한 목록을 지키려면 **강제 재수집**을 실행하세요(조문 줄바꿈이 반영됩니다).
- 화면이 Streamlit에서 새 웹 화면으로 바뀌었습니다. 다시 로그인해야 할 수 있고, 주소·포트·볼륨·`.env`는 그대로입니다.
- 판례·고시 검색은 공개 [법령 MCP](https://pubax.org/law/) 서버를 씁니다. 검색어와 법령 API 키(개인 키, 없으면 `LAW_OC_ID`)가 그 서버를 거칩니다. compose를 따로 관리하면서 `MCP_URL=http://korean-law-mcp:3000/mcp`를 넣어 두었다면 그 줄과 `depends_on`, `korean-law-mcp` 서비스를 지우세요. 직접 운영하려면 [docker-compose.yml](docker-compose.yml)의 `local-mcp` 구성을 참고하세요.
- git URL로 빌드하면(OMV 등) `up`만으로는 다시 빌드하지 않습니다. `docker compose build --pull`(OMV의 **Pull and Build**) 뒤에 `up`을 실행하세요.
- `/policy` 요청에는 `X-API-Key` 헤더가 필요합니다(n8n 설정 확인).
- 컨테이너는 `./db` 폴더 소유자의 권한으로 실행됩니다. 소유자가 root면 UID 10001로 바꿉니다.

---

## 🛠 기술 스택

- **Web**: FastAPI + Jinja2 (서버 렌더링, 빌드 도구 없음)
- **LLM**: Anthropic Claude (claude-sonnet-5-6)
- **RAG**: ChromaDB + sentence-transformers
- **법령 API**: 국가법령정보 공동활용 (open.law.go.kr)
- **DB**: SQLite
- **Auth**: TOTP (Google Authenticator)
- **PDF**: ReportLab

## 🧪 검사

로컬 실행은 `python -m web` (화면 8501, API 8090)입니다. 검사는 외부 API 키 없이 실행됩니다.

```bash
for t in critical security data accounts rag app deploy; do python -B test/test_$t.py; done
```

`requirements.lock`은 Docker 빌드용 고정 버전입니다. 다시 만드는 명령은 파일 머리말에 있습니다.
