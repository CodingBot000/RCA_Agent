# ITBench-Lite와 GAIA MicroSS의 10분 전환 비교

두 소스를 같은 오프라인 배치에서 조사했다. ITBench-Lite SRE는 35개 스냅샷을 모두 확인했다. 트레이스와 정답 파일은 35건에 있었고, 발화 상태 알림 파일은 34건에 있었다. 발행처 실행 예제가 스냅샷 디렉터리 전체를 진단 입력으로 지정한다. 그 입력 앞에 붙일 별도의 10분 관측과 공식 하위 구간은 릴리스에서 확인되지 않아 35건을 제외했다. 알림의 `activeAt`으로 진단 시작을 다시 정하지 않았다. [공개 스냅샷](https://huggingface.co/datasets/ibm-research/ITBench-Lite) · [발행처 실행 예제](https://huggingface.co/spaces/ibm-research/ITBench-Lite/blob/main/download_run_scenario.ipynb)

GAIA MicroSS는 TVDiag의 공개 7월 사례 목록 1,099건을 전부 검사했다. TVDiag가 실제로 `post-data-10.pkl`로 내보내는 주입 후 10분이 공식 진단 관측이다. GAIA 원본의 열 개 서비스 트레이스에서 요청 처리 행을 추출해 1분 단위 요청 수, 평균 요청 지연, HTTP 4xx·5xx 비율을 집계했다. TVDiag 라벨은 트레이스에 같은 이름이 있는 인스턴스로 대조했다. 입력과 사전 관측 범위가 충분하지 않은 80건을 제외한 1,019건에 기존 규칙을 적용했다. 1,017건은 3분, 2건은 10분이었다. 두 전환 사례의 관측은 서로 겹치지 않았고 공식 구간에 다른 TVDiag 장애가 들어오지 않았다. [GAIA 원본](https://github.com/CloudWise-OpenSource/GAIA-DataSet/tree/238a9e24ae0b69e7e05dff112652a3fa62db88fd/MicroSS) · [TVDiag 구간 정의](https://github.com/WHU-AISE/TVDiag/blob/cf6f334887036f363807bac1b8995c3b6f47c5db/extractor/raw_process.py) · [진단 관측 사용 코드](https://github.com/WHU-AISE/TVDiag/blob/cf6f334887036f363807bac1b8995c3b6f47c5db/extractor/event_extractor.py)

| 소스 | 확인한 사례 | 기존 규칙 3분 | 기존 규칙 10분 | 기존 정답 후보 포함 | 급등 반영 정답 후보 포함 | 새로 포함 | 탈락 |
|---|---:|---:|---:|---:|---:|---:|---:|
| ITBench-Lite SRE | 35 | 0 | 0 | 산정 불가 | 산정 불가 | 0 | 0 |
| GAIA MicroSS / TVDiag | 1,099 | 1,017 | 2 | 1/2 | 0/2 | 0 | 1 |

비교는 같은 10분 관측에서 수행했다. 후보 수·전환 규칙은 유지했고, 평균 지연 점수에만 최대 양의 편차를 추가했다. 후보 결과와 정답을 파일로 나눠 봉인한 뒤 채점했다. 새 전환 표본 두 건에서 급등 반영으로 정답을 복구한 사례는 없고, 기존 후보에 들어 있던 한 건에서 정답이 빠졌다. 결과는 이 소규모 전환 표본의 관측으로 해석한다. 모델 요청과 새 비용은 0이다.

## 재현

발행처의 GAIA `MicroSS/trace` 분할 ZIP 32개와 TVDiag의 `data/gaia/label.csv`를 평가자 디렉터리에 수동으로 준비한다. 원본과 그 파생 기록은 저장소에 올리지 않는다. GAIA README의 라이선스 표기와 저장소 LICENSE 파일의 표기가 다르다. 아래 명령은 모두 로컬에서 실행한다.

```sh
uv run --locked --no-sync python scripts/join_gaia_trace.py <분할 ZIP 디렉터리> <새 통합 ZIP>
uv run --locked --no-sync python scripts/gaia_trace_series.py <통합 ZIP> <새 시계열 디렉터리>
uv run --locked --no-sync python -m scripts.compare_gaia_spikes classify <시계열 디렉터리> <label.csv> <새 결과 디렉터리>
uv run --locked --no-sync python -m scripts.compare_gaia_spikes score <결과 디렉터리>
```

[비교 명세](../docs/specs/external-spike-census.md)
