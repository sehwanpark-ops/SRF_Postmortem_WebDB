# SRF Postmortem 구조 (2026-12-02)

## 한 줄 요약

**repo와 폴더는 하나, 런타임은 둘.** Postmortem 웹 UI와 MCP 서버는 같은 코어·같은 DB를
공유하는 두 개의 접근 채널이다. srf-mcp는 독립 프로젝트가 아니다.

```
SRF_Postmortem_WebDB/          ← 하나의 repo/폴더
├─ src/
│   ├─ web/                    웹 UI (FastAPI, 8050)
│   ├─ mcp_server/             MCP 도구 정의
│   ├─ features/               파형·보고서·quench 분석 (공용)
│   ├─ rag/                    검색 인덱스·SQL 도구 (공용)
│   └─ alarm/                  Archiver PV·t0 (공용)
├─ scripts/run_mcp.py          MCP transport/인증
├─ db/events.db                웹·MCP 공유 (MCP는 read-only)
├─ data/                       feature store, RAG index, models, waveforms
├─ config/                     glossary/physics/analysis JSON
├─ venv/                       웹 런타임
├─ venv-mcp/                   MCP 런타임
└─ .env / .env.mcp
```

## 채널

| 채널 | 프로세스 | 포트 | 공개 |
|---|---|---|---|
| 웹 UI | `srf-web` | 8050 | `postmortem.example.org` (Cloudflare) |
| MCP SSE | `srf-mcp` | 8765 | 사내망 전용 |
| MCP JSON | `srf-mcp-json` | 8766 | 사내망 전용 |

## 데이터 흐름

```
events.db ─┬─> 웹 UI
           ├─> MCP SQL 도구 (search/aggregate/get_event ...)
           ├─> RAG index (rag_ingest.py)
           └─> report/feature store (오프라인 빌드)

data/feature_store.sqlite3 ──> waveform/report/quench MCP 도구
data/rag/rag.sqlite3       ──> 검색 도구
data/models/e5-small       ──> dense 검색 (없으면 FTS/lexical fallback)
data/waveforms/<id>/*.jpg  ──> MCP image content / 웹 파형 뷰어
Archiver                    ──> PV 시계열 (MCP·웹 공통)
```

## 왜 분리하지 않는가

- MCP는 최신 `events.db`를 그대로 본다. 별도 클론/복제를 두면 동기화 지연이 생긴다.
- `resolve_t0`, 물리 해석, report 검색, quench 분석은 정확성 핵심 로직이다. 두 벌로 나누면
  한쪽만 수정되어 웹과 MCP가 다른 답을 낼 수 있다.
- DB 스키마와 도메인 규칙(`user_fault_type`, `hide_ms`, MS 기간 처리)이 함께 움직인다.
- 이미 프로세스·venv·systemd·포트는 분리되어 있어, 장애 격리와 재시작 독립성은 확보되어 있다.

## 배포 원칙

- 코드 변경은 `~/SRF_Postmortem_WebDB` 한 곳에서 `git pull --ff-only`.
- 웹: `venv/bin/python -m src.main --mode web`.
- MCP: `venv-mcp/bin/python scripts/run_mcp.py ...`.
- MCP 설정은 repo 루트의 `.env`(mode 640, ACL `appuser:r--`)에 둔다. 현재 이 파일에
  `RAG_*`와 `MCP_*`(Bearer/CIDR/passwordless) 키가 함께 있다.
- DB·data·config는 MCP에 read-only, `logs/`만 write.

## 서버 현재 상태 (2026-12-02)

- `~/srf-mcp` 디렉터리는 제거했다. 이전 내용은 `~/.archive/srf-mcp-20261202/`에 보관.
- `srf-mcp`, `srf-mcp-json` unit은 모두 `WorkingDirectory=<APP_HOME>/SRF_Postmortem_WebDB`,
  `ExecStart=<APP_HOME>/SRF_Postmortem_WebDB/venv-mcp/bin/python scripts/run_mcp.py ...`.
- 로그는 `~/SRF_Postmortem_WebDB/logs/mcp-sse.log`, `mcp-json.log`.
- `ssh srf-deploy status`는 단일 repo의 HEAD/status만 표시한다.

## 관련 문서

- `docs/MCP_SERVER_PLAN.md` — MCP 설계/도구
  통합 결정으로 대체되었다.