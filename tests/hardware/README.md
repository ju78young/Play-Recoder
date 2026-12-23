# 실장비 시험 (HARDWARE_REQUIRED)

이 폴더는 **자동 시험 대상이 아닌 실장비 시험** 자리입니다. 자동 시험(`tests/unit`,
`tests/integration`, `tests/test_server.py`)과 결과를 섞어 표기하지 않습니다.

기본 실행에서는 `tests/hardware/test_phase5_hardware_required.py` 가 모두 **skip**
됩니다. 실장비 PC 에서 실제로 확인할 때만:

```bash
# Windows / macOS 실장비 PC
set PLAYRECODER_HARDWARE_TESTS=1        # PowerShell: $env:PLAYRECODER_HARDWARE_TESTS="1"
python -m pytest -q -m hardware tests/hardware
```

## Phase 5 SDI 출력 컨트롤러 — 수동 체크리스트

| ID | 항목 | 장비 | 절차 | 합격 기준 | 상태 |
| --- | --- | --- | --- | --- | --- |
| H5-01 | DeckLink Duo 2 4포트 배정 | DeckLink Duo 2 | `DeviceManager(devices=…)` 또는 `server.decklink_devices_detail()` 로 장치 목록 확인 후 `assign()` | 기본 1=pgm_out·2=rec_in·3=passthrough_out·4=none, `full_duplex=False`, 중복 출력 없음 | HARDWARE_REQUIRED |
| H5-02 | UltraStudio 4K Mini 풀듀플렉스 | UltraStudio 4K Mini | 같은 장치 1개만 연결하고 `assign()`·`start_pgm()` | pgm_out·rec_in 같은 장치, `full_duplex=True`, `screen_pvw=True`, 물리 PVW 없이 화면 PVW | HARDWARE_REQUIRED |
| H5-03 | PGM SDI 출력 시작·정지·확인 | DeckLink Duo 2 / UltraStudio | 실제 `DeckLinkAdapter(runner=…)` 연결 후 PGM 출력 → `confirm_output()` → `stop_pgm()` → `confirm_stopped()` | 모니터에 PGM 신호 출력·오디오 동기, 정지 후 장치 해제, `confirm_output` 이 실제 살아 있는 출력만 통과 | HARDWARE_REQUIRED |
| H5-04 | OutputOwnership 1:1 단일 소유자 | 실장비 + OutputOwnership | PGM 송출 중 다른 소유자(`other`)로 `pgm_video/pgm_audio` 인수 시도 | `existing_owner_not_released` 로 차단, 활성 SDI 싱크 1개·소유자 1명 유지 | HARDWARE_REQUIRED |
| H5-05 | PVW 독립 출력 | 4포트 Duo 2 (4번 pvw_out) | PGM 송출 중 `start_pvw(mode="sdi")` → `stop_pvw()` | PVW 출력이 PGM 화면·오디오·소유권을 바꾸지 않음, PGM 무중단 | HARDWARE_REQUIRED |
| H5-06 | SDI 케이블 분리·복구 | DeckLink / UltraStudio | PGM 송출 중 케이블·장치 분리 → `confirm_output()`·`recover()` → 재연결 | 분리 시 `confirm_output` 실패→ON_AIR 차단(fail-closed), 같은 소유자·같은 장치로 복구, 다른 엔진 상태 변경 없음 | HARDWARE_REQUIRED |
| H5-07 | 패스스루 출력 | Duo 2 2·3번 포트 | `Passthrough(runner=…)` 로 입력→출력 패스스루 | PGM 소유권과 독립, 입력 그대로 출력 | HARDWARE_REQUIRED |
| H5-08 | 미리보기 부하 격리 | 실장비 + 브라우저 다수 | PGM 송출 중 브라우저 미리보기 여러 창·저속 클라이언트로 부하 | `PreviewManager` drop-oldest 로 미리보기만 버림, PGM 프레임·지연 영향 0, 렌더 예외 격리 | HARDWARE_REQUIRED |
| H5-09 | Windows 설치형 실기 | Windows PC | `Play-Recoder-Setup-v<버전>.exe` 설치→실행→덮어 설치→제거 | `%LOCALAPPDATA%\Play-Recoder` 설치, 아이콘 선택, 설정·플레이리스트 보존, 제거 시 데이터 보존(기본 아니오) | HARDWARE_REQUIRED |
| H5-10 | 설치형 업데이트 안내 | Windows PC | 설치형에서 업데이트 확인·적용 시도 | 앱 안 zip 덮어쓰기 없이 `Play-Recoder-Setup-v<버전>.exe` 안내, `install_mode="installed"` 표시 | HARDWARE_REQUIRED |

## 주의

- 시뮬레이션 어댑터(`SimulatedDeckLinkAdapter`)·`NullDecoderFactory` 시험은 **소프트웨어
  논리 시험**이며 SDI 신호·립싱크·장치 복구를 검증하지 않습니다.
- 실장비 결과는 `docs/TEST_PLAN.md`·보고서에서 `HARDWARE_REQUIRED` 로 분리 표기합니다.
- 실제 장비의 IP·장비 비밀번호를 저장소·시험 코드에 적지 않습니다.
