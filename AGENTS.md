# CVA-Loki · 압축을 푼 폴더에서 설치할 때

이 안내는 설치를 요청받은 경우에만 사용한다. 프로젝트 열기, 문서 읽기, 코드 검토만으로 설치하지 않는다. 설치만 요청받았으면 설치와 자체 검사에서 마친다. 방송 URL이나 모델 인증 정보를 요구하지 않는다. 실제 방송 수집·전사·작성·게시, 호스트 설정 변경, 다른 AI 호출을 설치 작업에 포함하지 않는다.

## 처음 설치

1. 현재 폴더에 `release-manifest.json`과 `install.py`가 함께 있는지 확인한다. 이 폴더를 읽기 전용으로 두고 루트 설치기를 사용한다. `skills/loki/runtime/install.py --mode setup`은 이미 확보한 스킬의 실행 환경을 준비할 때만 쓴다.
2. 사용자가 지정한 작성 환경을 우선한다. 지정이 없으면 현재 실행 중인 도구에 맞는 행 하나만 선택한다. 호스트를 판별할 수 없을 때만 대상 도구를 확인한다. 웹 채팅만으로는 로컬 명령을 실행할 수 없으므로 로컬 준비가 필요한 경우 [웹 팩 안내](docs/llm-guides/WEB_PACK_WORKFLOW.md)를 따른다.
3. Python 3.11 이상(3.12 권장), venv, 여유 공간, 필요한 네트워크와 실행 권한을 확인한다. Windows 스킬 실행에는 PowerShell 7.2 이상이 필요하다. 배포 폴더 밖에 사용자 소유 작업공간을 둔다. 같은 설치본·호스트의 정상 설치가 이미 있으면 재사용한다. 기존 작업공간과 원본은 보존하고 다른 설치본이나 호스트에는 새 위치를 사용한다.
4. 아래에서 **한 행만** 실행한다. 사용자가 다른 방식을 지정하지 않으면 기본 전체 기능과 장치 자동 선택을 유지한다. 환경에 따라 Python 실행 이름과 작업공간 경로를 조정한다. 설치 도중 다른 방식으로 자동 전환하지 않는다.

| 작성 환경 | 압축을 푼 폴더에서 실행 |
| --- | --- |
| Codex | `python install.py --workspace ../loki-workspace --mode skill --author-mode current_codex` |
| Claude Code | `python install.py --workspace ../loki-claude --mode skill --author-mode current_claude` |
| Antigravity | `python install.py --workspace ../loki-antigravity --mode skill --author-mode current_antigravity` |
| Gemini CLI | `python install.py --workspace ../loki-gemini --mode skill --author-mode current_gemini_cli` |
| ChatGPT Linux · ChatGPT Web | `python install.py --workspace ../loki-chatgpt --mode skill --author-mode current_chatgpt` |
| Claude Web | `python install.py --workspace ../loki-claude-web --mode skill --author-mode current_claude_web` |
| Gemini Web | `python install.py --workspace ../loki-gemini-web --mode skill --author-mode current_gemini_web` |
| 로컬 LLM | `python install.py --workspace ../loki-local --mode skill --author-mode current_local_llm` |

## 설치 결과

- 종료 코드와 작업공간의 `installation-result.json`에서 `status=PASS`, `doctor.status=ready`, 요청한 설치 모드·작성 환경·기능을 확인한다. 기본 Codex는 `author_mode`가 생략될 수 있다. 스킬 설치는 작업공간의 `.agents/skills/loki/SKILL.md`와 런타임 경로를 확인한다. 실패하면 실패 단계와 오류를 설명하고 기존 자료를 보존한다.
- 사용자에게 열어야 할 작업공간, 설치 예시 HTML(`selftest.report_paths.html`), 선택한 도구의 다음 행동을 알려 준다. 설치 검사는 합성 자료로 진행하므로 실제 방송을 요약했다고 보고하지 않는다.
- 실제 방송 처리는 별도 요청이 있을 때만 [호스트별 안내](README.md#multi-llm-workflows)와 설치한 스킬을 따른다. `$loki`와 URL을 보낸 뒤 `요약 시작`을 승인해 독립 세션으로 넘기는 절차는 Codex 전용이다. 다른 도구에 이 절차나 Codex 로그인을 요구하지 않는다.
