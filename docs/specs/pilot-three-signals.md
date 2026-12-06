# 세 신호를 첫 요청에 넣는 개발 사례 검증

사용자가 요청한 개발 검증은 동일한 사례와 비용 한도를 사용한다. 이전 세 실모델 실행의 기록과 journal은 보존한다. 이 검증에는 별도 실행 승인, claim, journal, 결과 경로를 사용한다.

Agent는 모델을 호출하기 전에 동일 서비스와 사례 시간 범위에서 Metrics, Logs, Traces를 순서대로 한 번씩 조회한다. 각 결과는 현재 ObservationLimits와 증거 검증을 통과해야 한다. 세 조회를 도구 호출 한도 3회에 포함한다. 한 신호라도 비어 있거나 검증에 실패하면 모델 요청 전에 중단한다.

세 관측이 준비되면 첫 모델 요청을 가설 작성으로 보낸다. 범위·순서·신호·조회 인수·행 제한이 맞는지 호스트에서도 확인한다. 기존 근거 검증이 가설을 받아들이지 않으면 종료한다. 이 실험은 추가 모델 요청을 만들지 않는다.

준비 단계에서는 보호된 이전 파일과 journal들, 동일 사례, 최신 코드·이미지 및 Docker 엔진을 다시 대조한다. 새 journal 이름으로만 첫 실행을 시작할 수 있다. 승인과 키 전달은 [현재 프로젝트 승인 명세](pilot-project-approval.md)를 따른다.

회귀 검증은 세 조회와 단일 모델 요청 순서, 빈 신호에서 모델 호출 0건, 한도를 넘는 설정 차단, 기존 파일과 journal 보존 및 별도 일회성 실행을 다룬다.

같은 개발 사례의 Docker Mock에서 Metrics·Logs·Traces를 각각 조회하고 가설 요청 한 번으로 결과를 생성했다. 도구 호출 3회와 Mock 모델 호출 1회를 확인했다. `make check`와 `make harness-verify`는 각각 433개를 통과했다. 앞선 세 journal은 읽기 전용으로 직접 대조했다.

준비는 `python -m rca_agent.local_pilot --prepare-three-signals`로 수행한다. `--three-signals --chat-approved`는 기록된 프로젝트 승인을 적용한다. `--three-signals-status`는 결과와 journal을 읽기 전용으로 조회한다.
