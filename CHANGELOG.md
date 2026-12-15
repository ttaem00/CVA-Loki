# 변경 기록

## 3.0.9.5

- 선택형 Nemotron 3 익명 화자 전환 보조를 추가했습니다. 모델을 직접 준비하고 `--nemotron-turns`를 지정하면 기존 F2 뒤에 검증된 전환 경계를 추가합니다.
- 새 작업의 `latest`는 `loki_3_0_9_5`를 선택합니다.

## 3.0.9.4

- **콘텐츠 정보 카드 품질 가드 & 카페 공식 링크 무개입 연동**: 로그인 안내·404·빈 껍데기(`새 콘텐츠`)·상점/단축 URL이 `content_cards.json`이나 용어집에 저장·오염되지 않도록 자동 승인 품질 게이트(`is_auto_approvable_content_draft`)와 호스트 필터를 추가했고, 일정 제안 직후 공식 URL·안내 링크를 무개입 수집하는 `auto_ingest_cafe_references`를 연결했습니다.
- **나무위키 줄바꿈·깊은 목차 파싱 및 카드 최신화 보강**: 다단 표·줄바꿈이 섞인 나무위키 본문(`_coalesce_broken_wiki_lines`)과 재수집 시 기존 `description`·`aliases` 갱신 일관성을 강화해 `CVA-Dayline v1.1.5`와 0-LLM으로 동기화됩니다.
- 새 작업의 `latest`는 `3.0.9.4`(`loki_3_0_9_4`)를 선택하며, 기존 `3.0.9.3` 이하 작업의 구체 버전·원자료·응답·예산·공개 태그는 그대로 유지합니다.

## 3.0.9.3

- **제로터치 콘텐츠 정보 카드 (`content_cards.json` · Chrome CDP 격리 읽기)**: 나무위키·공식 가이드 공개 링크를 방송 메모/컨텍스트에 붙여넣기만 하면 직접 HTTP 시도 후 필요 시 쿠키·저장소가 분리된 로컬 Chrome 임시 컨텍스트로 공개 본문 텍스트만 자동 추출하고(CAPTCHA/Turnstile 감지 시 즉시 중단), 개인정보·인젝션 문구를 제거한 뒤 자동 분류·승인(`content_cards.json`, 24시간 TTL 재사용)하여 작성자 입력 `content_context`와 보고서 `content_cards_used`에 연결합니다.
- **CVA-Dayline 양방향 0-LLM 연동 (`content_cards.json` ↔ `content_cards.export.json`)**: `context_pack_prepare.py`가 작업공간 공용 `content_cards.json`과 Dayline의 `content_cards.export.json`을 읽고 기록해, 첫 방송 Day 1부터 스트리머 서버/대회/합방 분류가 LLM 추가 호출 없이 자동 연결됩니다.
- **조건부 이전 요약 회고 (`search_prior_summaries`)**: 스트리머 서버·시리즈 맥락이나 이어지는 회차일 때만 시각/현재 인용 자격을 제거한 이전 요약을 최대 2회 배경 확인용으로 제공합니다.
- 새 작업의 `latest`는 `3.0.9.3`(`loki_3_0_9_3`)을 선택하며, 기존 `3.0.9.2` 이하 작업의 구체 버전·원자료·응답·예산·공개 태그는 그대로 유지합니다.

## 3.0.9.2

- 자동 작성은 후속 조회 여유까지 기존 요청 예산에 들어가는 방송의 전체 자막을 첫 요청에 포함합니다. 긴 방송은 시간대별로 이어지는 짧은 원문을 먼저 받고, Evidence World에서 원하는 구간이나 원문 순서를 계속 열 수 있습니다. 첫 조회부터 반응의 원인과 대사의 응수·결과를 함께 살핍니다.
- D2 초안은 따로 찾아갈 활동이나 선택이 실제로 시작되는 곳을 경계로 삼습니다. 최종 작성에서는 확인한 전환·응답·결과가 초안을 합치거나 줄이는 과정에서 빠졌는지 확인합니다.
- 가까운 채팅 반응은 대표 시각과 주변 대비 수치, 클립·메모와 함께 제공합니다. 자막·채팅·필요한 화면을 열어 반응의 대상과 처음 보는 사람에게 볼 만한 이유를 확인한 뒤 Point·Highlight·Span과 제목을 고릅니다. 근거 채팅 인용은 유지합니다.
- 방송 흐름을 정리한 뒤 시작 전 대기처럼 활동이 없다고 확인된 구간을 제외해도 방송 전체를 다시 조사하지 않습니다. 자료를 받지 못했거나 중요한 맥락이 남은 구간은 기존대로 후속 확인합니다.
- 새 작업의 latest는 3.0.9.2의 작성 지침을 선택합니다. 이전 작업은 시작할 때 기록된 구체 버전과 설정으로 재개합니다.

## 3.0.9.1

- **HTML 다크모드 기본 표시 보정**: 단독 저장 HTML(`saved_report_html`), 공용 웹 진입 HTML(`entry_html`), 로컬 검토 UI 투영이 이전 세션의 자동 저장 라이트 키(`loki-design-theme-v1`)나 `localStorage` 차단 환경에서도 항상 다크모드로 먼저 열리도록 `loki-theme-explicit-v2` 명시 선택 키와 마운트 전 `visibility` 보정 및 `review.py` CSP(`font-src data:;`, `img-src data: 'self' https: http:;`)를 적용했습니다. 사용자가 테마 전환 버튼으로 바꾼 라이트/다크 선택은 계속 기억합니다.
- **4대 CLI 네이티브 플러그인·확장 및 LLM 배너·가이드 완성**: `.codex-plugin/plugin.json`(Codex), `plugin.json` + `cva-icon-512.png`(Antigravity), `.claude-plugin/{plugin,marketplace}.json`(Claude Code), `gemini-extension.json` + `rules/GEMINI.md`(Gemini CLI), `rules/AGENTS.md` 및 `docs/llm-guides/` 4종 가이드를 번들에 함께 수록하고 히어로 배너와 `README.md`를 멀티 LLM 기준으로 보완했습니다.
- **Web AI 분할 팩 · 무열람 보완 제출 · 로컬 LLM `--model auto` · 짧은 영상 검증 안정화**: `export-pack`이 업로드 제한에 맞춘 `<stem>_files/`(최대 8개 파일, 초대형 자막 최대 5파트 분할)를 함께 생성하며, `import-draft`는 미열람 인용 근거를 오프라인에서 보완해 제출합니다. `local_llm_author.py`는 `--model auto`와 `--config` 자동 탐색, `<think>` 제거 및 Ollama `num_ctx=32768`을 지원하고, `short_video_check.py`와 `<720p` Windows `PermissionError` 처리를 포함했습니다.
- 새 작업의 `latest`는 `3.0.9.1`(`loki_3_0_9_1`)을 선택하며, `3.0.9`의 작성 프롬프트(`evidence_retention_d2_v1`)·근거 세계 메커니즘·기존 `3.0.9` 이하 작업·공개 `v3.0.9` 태그와 ZIP은 그대로 보존합니다.

## 3.0.9

- **다중 LLM 작성자 지원**: 기존 `current_codex`·`current_chatgpt` 외에 `current_claude`, `current_antigravity`, `current_gemini_cli`, `current_gemini_web`, `current_claude_web`, `current_local_llm`을 작업공간 로컬 신원으로 정식 지원하며, `@google/gemini-cli` 확장(`gemini-extension.json`·`policies/loki-author.toml`)과 Ollama/vLLM용 3-Pass 로컬 실행기(`local_llm_author.py`)를 포함합니다.
- **3단계 실행 모드 (`LITE` 15분 / `NORMAL` 30분 / `FULL` 60분)**: `LITE`에서는 Warm-Only 벡터 색인으로 콜드 다운로드·CPU 지연을 없애고, `NORMAL`/`FULL`에서는 CHZZK 전체 채팅 체크포인트 수집 및 공개 클립·타임라인 댓글·채널 용어집을 비차단으로 수집합니다. `FULL`은 외부 LLM 없이 결정론적 5분 구간 힌트(`local_chunk_hints`)를 제공합니다.
- **작성 효율 및 품질 가드**: `author-input.json` 상단 `quick_contract`, `submit --validate-only` 무부작용 사전 검사(`unreconciled_note_reads` 경고 포함), `status --include-read-summary` 중복 읽기 방지 요약을 추가했습니다.
- **선택적 짧은 영상 검증 (`gemini-api-cli`)**: 정지 프레임과 자막만으로 판단이 어려운 짧은 구간(최대 60초)을 비차단으로 보조 확인하는 `editorial_short_video_check` 모듈을 추가했습니다(미설치·미인증 시 안전하게 건너뜀).
- **Web AI 및 크리에이터 내보내기**: `export-pack`(EvidenceWorld 클러스터·자막·`verify_result.py` ZIP), `import-draft`, 그리고 치지직/유튜브 타임라인 댓글(`comment`)·Premiere/Resolve 마커(`markers-csv`)·FCPXML(`fcpxml`) 내보내기를 제공합니다.
- 새 작업의 `latest`는 `3.0.9`(`loki_3_0_9`)를 선택합니다. 기존 `3.0.8.2` 이하 작업의 구체 버전·원문·응답·정산·공개 태그와 배포 파일은 그대로 보존합니다.

## 3.0.8.2

- 설치한 검토 UI에서 기존 보고서를 최신 결과 화면으로 읽습니다. 현재 저장 revision을 로컬 HTTP에서 투영하며 원본 Markdown·HTML·metadata와 과거 작성 버전을 보존합니다.
- 최신 화면의 스크립트·스타일·글꼴·이미지·JSON을 배포본에 함께 넣어 보고서 열기와 저장 후 재열기를 연결합니다.
- 하이라이트 표시 이미지는 충분한 저장 프레임을 먼저 재사용하고, 작은 프레임만 있으면 기존 제한 취득 경로로 보완합니다. 새 표시용 추출은 실제 컷 안의 짧은 구간을 사용하며 명시 이미지·관리자 수정·원문·컷·작성 응답과 정산을 보존합니다.
- 새 작업의 `latest`는 3.0.8.2를 선택합니다. 기존 3.0.8.1과 이전 작업의 구체 버전·결과·이력, 공개 태그와 배포 파일은 유지합니다.

## 3.0.8.1

- 이미지가 비어 있는 하이라이트에 실제 사용 구간 안의 검증된 프레임을 자동 배정합니다. 명시적으로 고른 이미지와 이미 확정한 결과는 보존합니다.
- 전달된 프레임이 없으면 같은 다시보기의 보존 영상에서 이미지를 추출하고, 저장 구간도 없으면 기존 취득 경로로 필요한 짧은 구간만 받습니다. 여러 하이라이트의 원본 검증은 같은 배치에서 함께 처리하며 모델 요청은 추가하지 않습니다.
- 검증된 이미지를 얻지 못하면 원시 작성 응답과 정산을 보존해 이미지 준비를 재개하며, 이미지 없는 최종본을 완료로 처리하지 않습니다. Point와 편집 구간, 원문과 저장된 3.0.8 작업의 버전·응답·정산은 바꾸지 않습니다.
- 새 작업의 `latest`는 3.0.8.1을 선택하며 기존 3.0.8의 작성·관찰·회복 동작을 유지합니다. 과거 공개 태그와 배포 파일은 보존합니다.

## 3.0.8

- 반복 작성 입력에서 재조회 가능한 관찰을 위치 참조로 전달하고 원문·반례·현재 초안을 보존합니다.
- 같은 작업의 정산된 응답을 재사용해 보류된 방송 흐름과 컷을 보완하고 검토본을 저장·재열기합니다.
- 기본 요약은 준비된 군집과 선택 자료를 사용하며 새 자동 군집 준비를 기다리지 않습니다.
- 기존 작업의 구체 버전·원본·정산과 관리자 개정을 보존합니다. 공개 배포 파일은 README의 v3.0.8 다운로드 링크에서 확인합니다.

## 3.0.7.2

- 치지직에 이어 공개 YouTube Live 다시보기와 SOOP VOD의 영상, 다시보기 채팅, 로컬 자막을 준비합니다.
- SOOP 분할 다시보기를 이어 붙이고 파트별 채팅을 전체 영상 시각으로 맞춥니다.
- 이전 배포와 기존 작업의 기록은 유지합니다.

## 3.0.7

- 피크·채팅 신호의 집계, 실제 발생에 따른 후보 선택과 시각·근거 연결을 보정했습니다.
- 원문 조회의 반복 검증 비용을 줄였습니다.
- 검색·관련 군집에서 원문을 열고, 기존 격자·프레임·로컬 멀티모달 탐색으로 확인하는 흐름을 연결했습니다.
- Point의 편집 중요도와 구체적인 이유를 색·라벨로 표시합니다. 피크 강도·선택·키보드 초점은 구분합니다.
- 보고서 저장·재열기와 두 뷰어에서 기존 값·ID·순서·시각·관계·구간·이미지를 보존합니다.
- 제품·패키지·플러그인·스킬과 새 작업의 `latest`를 3.0.7로 맞췄습니다. 이미 준비한 작업의 구체 버전과 결과 이력은 유지합니다.

설치는 [README](README.md#quickstart), 이전 배포는 [GitHub 릴리스](https://github.com/ttaem00/CVA-Loki/releases)에서 확인할 수 있습니다. 공개한 과거 태그와 배포 파일은 보존합니다.
