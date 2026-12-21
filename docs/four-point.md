# 4단자(Kelvin) 저항 측정 페이지 — Keithley 2470

`/four-point` (구 서버 프로세스에서도 열리는 `/four-point.html`). 코드: `lgad_web/four_point.py`,
`static/four-point.{html,css,js}`, 테스트 `tests/test_four_point.py`, `tests/test_four_point_api.py`.

## 측정
- 배선(앞판): I1→FORCE HI, I2→FORCE LO, V1→SENSE HI, V2→SENSE LO. 바깥 패드 = V, 안쪽 패드 = I.
- 순서: 0 A → 전류마다 (+I, −I) × 반복 → 0 A. 각 단계: `:SOUR:CURR`, 안정화 대기, `:READ? "defbuffer1", READ, SOUR` × N, `:SOUR:CURR:VLIM:TRIP?`.
- R = (V₊ − V₋)/(I₊ − I₋) (소스 readback 전류 사용), 쌍별 R, 편차 (max−min)/|평균|, 오프셋 (V₊+V₋)/2, 0 A 전압.
- 2단자 비교: 같은 순서를 `:SENS:VOLT:RSEN OFF`로 측정(FORCE 단자 전압 = 시료 + 두 접촉 + 리드). 같은 시료 이름의 4단자 기록이 있으면 차이를 표시.
- 입력 범위: 전류 1 nA–1 µA(최대 5개), V limit 0.02–10 V(기본 1 V), 반복 1–10, 단계당 판독 1–20, NPLC 0.01–10, 대기 0.1–5 s.

## 안전 정책 (`output-off-front-terminals-restore-2wire-v1`)
1. `*IDN?`(MODEL 2470), `*LANG?`=SCPI 확인. 오류 큐의 이전 항목은 로그에 남기고 비움.
2. `:OUTP?`가 0이 아니면 아무것도 바꾸지 않고 거부.
3. 원래 상태 기록: `:ROUT:TERM?`, `:SOUR:FUNC?`, `:SENS:FUNC?`, `:SENS:VOLT:UNIT?`, `:SENS:VOLT:RSEN?`, `:SENS:CURR:RSEN?`. 이 조회로 SCPI 오류가 생기면 중단.
4. 출력 OFF 상태에서 필요하면 FRONT로 전환, 측정 설정(특히 `:SENS:VOLT:UNIT VOLT`) 후 모든 값 readback 확인. 하나라도 다르면 OUTPUT ON 없이 중단.
5. finally: `:SOUR:CURR 0`, `:OUTP OFF`, `:OUTP?`=0 확인(전송 오류 시 기존 transport의 검증된 재동기화 후 1회 재시도).
   OFF가 확인된 경우에만 `:SENS:VOLT:RSEN OFF`, `:SENS:CURR:RSEN OFF`, 원래 단자로 복귀하고 다시 확인.
   OFF가 확인되지 않으면 단자·Sense는 건드리지 않고 실패로 기록(앞판 확인 필요).

이유: 기존 I–V 초기화(`Keithley2470.initialize`, `hardware.py`의 `_initialize_smu`)는 단자와 RSEN을 건드리지 않는다.
4-wire가 켜진 채 남으면 다음 I–V가 연결되지 않은 SENSE 단자를 기준으로 전압을 조절할 수 있으므로,
종료 상태를 "원래 단자 + 2-wire"로 고정했다. 원래 RSEN이 ON이었더라도 OFF로 남긴다(측정 전 상태는 기록에 남음).

## GPIB 어댑터 무응답
`transport.py`에는 미완료 NI READ 회수(vendor STOP)와 `*IDN?` 재동기화는 있지만, 어댑터 초기화(`_init_chip`) 단계의
USB 타임아웃 복구는 없다. 이 페이지는 `open_resource`가 USB 타임아웃(errno 110 / `USBTimeoutError`)으로 실패할 때만
(아직 계측기에 GPIB 바이트를 보내기 전) 3923:709b를 USB 재설정, 3 s 대기 후 한 번 다시 연다. 체크박스로 끌 수 있다.
I–V/C–V/Resistance 페이지에는 이 복구가 없다.

## 저장
`data/four_point/<prefix>-YYYYMMDD-HHMMSS-<시료>.json` (`fourpt`/`twopt`, 시뮬레이션은 `sim-` 접두사). 명령줄 스크립트로 만든
기존 파일과 같은 키(`kind, sample_name, instrument, started_at, completed_at, wiring, v_limit_v, nplc, reads_per_step, cycles,
output_after, zero_current_v, results[], steps[]`)를 그대로 쓰고 `format_version: 2`, `mode, status, error, settle_s,
currents_a, instrument_before/after, settings_restored, adapter_usb_reset, front_panel_local, warnings, log, progress`를 추가.
측정 중에도 단계마다 원자적으로 갱신. 기존 파일은 읽기만 하고 결과를 다시 계산하지 않는다.

API: `GET /api/four-point/status|run|runs|runs.csv|runs/<id>|runs/<id>/csv`, `POST /api/four-point/measure|stop`.

## 소자 목록

- 페이지 오른쪽 위 패널에 소자 이름과 4단자/2단자 측정 여부, R(100 nA 값)을 보여 줍니다. 기본 7개는 NPLUS/NDEEP/PSTOP L395 W10·W5와 PPLUS L395 W10입니다.
- 이름은 `static/four-point.js`의 `DEFAULT_DEVICES`에 있습니다. 페이지의 "편집"으로 바꾸면 그 브라우저(localStorage `lgad-four-point-devices`)에만 저장됩니다.
- 상태는 `data/four_point/`의 기록에서 계산합니다. 대상은 실측(`mode=hardware`)·완료된 기록이고 이름은 대소문자·공백·`_`를 무시하고 맞춥니다.
  - ✅ 경고 없는 기록 중 가장 최근 것
  - ⚠ 경고 있는 기록뿐이면 가장 최근 것 (2단자의 `current_dependence`는 접촉 때문에 정상으로 봄)
  - ⬜ 기록 없음
- 이름을 누르면 시료 이름 칸에 들어가고, R을 누르면 그 기록을 엽니다.

## 미검증
- 실기기 경로 전체(페이지 → 2470). 테스트는 가짜 계측기와 시뮬레이션만 사용.
- `:SENS:CURR:RSEN?`/`OFF`, `:SENS:VOLT:NPLC?`, `:SOUR:FUNC?`/`:SENS:FUNC?` 응답 형식, `:ROUT:TERM REAR` 복귀.
- 앞판 LOCAL 복귀(GTL `0x3F, 0x20+addr, 0x01`, 기본 켬, 실패해도 측정 결과에는 영향 없음).
- USB 재설정 재시도.
