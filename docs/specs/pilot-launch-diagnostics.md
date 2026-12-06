# 파일럿 실행 전 상태 진단

OpenAI 모델 문서에서 GPT-6 Luna의 Responses 및 Structured Outputs 지원을 확인했다. 종료 공지에서 Luna는 GPT-5 Nano의 대체 모델로 안내된다. 현재 파일럿은 모델 요청 전 단계에서 중단된 것으로 확인되므로 기존 모델과 예산을 사용한다.

복구 준비 기록이 있고 시도가 시작되지 않은 경우 `--status`는 현재 코드, 입력, Docker 환경을 검증한 뒤 `RECOVERY_READY`와 journal 미생성을 표시한다. `--run`은 같은 상태에서 `RECOVERY_MODE_REQUIRED`를 반환한다. 실행 모드 `--recover`는 최종 문구 불일치나 입력 종료 시 `FINAL_CONSENT_NOT_GIVEN`을 반환한다. 복구 시작 이후 journal 부재는 기존 수동 검토 오류로 유지한다.

코드 변경으로 승인 binding이 바뀌면 오프라인 준비에서 원래 진단을 다시 검증하고 새 binding의 승인 기록을 별도로 저장할 수 있다. 원래 승인과 기록을 보존하고 미사용 복구에만 허용한다. 승인 기록은 전체 현재 binding과 연결하며 실행기의 별도 터미널 동의가 계속 적용된다.

회귀 테스트는 복구 준비 상태에서의 진단, 잘못된 실행 모드, 동의 불일치, 소비된 시도에서 journal 누락, 새 binding 기록과 원본 보존을 검증한다.

호출이 provider에 도달한 경우 인증(401), 권한(403), 모델 조회 실패(404 `model_not_found`), 쿼터(429 `insufficient_quota`), 속도 제한(그 외 429)을 구분한다. 본문에 있는 진단 문자열이나 키는 전달하지 않는다. 모델 조회 실패는 모델 이름과 프로젝트 접근 권한을 확인할 단서다.

로컬 `make check`와 `make harness-verify`는 417개를 통과했다. 시스템 CA TLS 확인은 HTTP 요청과 키 사용 없이 성공했다. 기존 기록과 모델 설정에서 실제 요청의 성공은 확인되지 않았다. [모델 문서](https://developers.openai.com/api/docs/models/gpt-6-luna), [서비스 종료 공지](https://developers.openai.com/api/docs/deprecations)
