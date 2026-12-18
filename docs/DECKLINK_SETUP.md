# 덱링크(DeckLink) 설치 안내 — Play-Recoder

이 문서는 **Blackmagic DeckLink Duo 2** 로 SDI 녹화·프로그램 송출·모니터 출력을 하기 위한
준비 순서를 정리한 것입니다. 순서를 지키면 대부분 한 번에 됩니다.

> 요약: ① Desktop Video 설치 → ② Desktop Video Setup에서 커넥터 4개를 **개별 사용**으로
> → ③ **덱링크가 들어간 ffmpeg**를 정해진 위치에 두기 → ④ 설정 › 장치 점검에서 확인 →
> ⑤ 테스트 신호로 단자 대조.

---

## 1. 왜 따로 ffmpeg를 빌드해야 하나

- 덱링크 입출력은 FFmpeg의 `decklink` 장치로만 됩니다. 이 장치는 **비자유(nonfree)** 코드라
  `--enable-nonfree` 로 빌드한 ffmpeg에만 들어갑니다.
- 그래서 인터넷에 흔한 배포용 ffmpeg(gyan.dev essentials 등)에는 **덱링크가 없습니다.**
  Play-Recoder 릴리즈에 들어 있는 ffmpeg도 같은 이유로 덱링크가 없습니다.
- 비자유 빌드는 **재배포할 수 없습니다.** 저장소나 릴리즈에 올리면 라이선스 위반이므로,
  각 사용자가 자기 PC에서 직접 빌드해 쓰는 방식입니다. (Play-Recoder는 그 파일을
  건드리지 않고 그대로 씁니다.)

## 2. 준비물

| 준비물 | 설명 |
|---|---|
| DeckLink Duo 2 | 4개 커넥터(입력 2 / 출력 2)를 각각 따로 쓸 수 있는 카드 |
| Blackmagic Desktop Video | 드라이버 + Desktop Video Setup (블랙매직 공식 다운로드) |
| Blackmagic DeckLink SDK | `DeckLinkAPI` 헤더·라이브러리 (빌드에 필요) |
| FFmpeg 소스 | https://ffmpeg.org/download.html (n6 이상 권장) |
| MSYS2 (Windows) | mingw64 gcc, make, pkg-config, nasm/yasm, widl |
| MSYS2 코드덱·NVENC 패키지 | `mingw-w64-x86_64-x264`, `mingw-w64-x86_64-x265`, `mingw-w64-x86_64-lame`, `mingw-w64-x86_64-opus`, `mingw-w64-x86_64-ffnvcodec-headers` |

## 3. Windows에서 덱링크 ffmpeg 빌드 (MSYS2 mingw64)

> **확인 상태: 미확인.** 이 절차는 이번 작업 환경(Linux, Windows·덱링크 SDK 없음)에서 직접
> 빌드해 보지 못했습니다. 아래 명령은 FFmpeg 공식 문서·Blackmagic SDK 안내·MSYS2 패키지
> 정보를 바탕으로 정리한 것이므로 Windows에서 그대로 실행해 확인해야 합니다.

```bash
# MSYS2 mingw64 셸에서
# (미확인) x264·x265·MP3(lame)·Opus와 NVENC용 ffnvcodec 헤더를 함께 설치한다.
pacman -S --needed base-devel git mingw-w64-x86_64-toolchain \
    mingw-w64-x86_64-nasm mingw-w64-x86_64-yasm mingw-w64-x86_64-pkg-config \
    mingw-w64-x86_64-x264 mingw-w64-x86_64-x265 \
    mingw-w64-x86_64-lame mingw-w64-x86_64-opus \
    mingw-w64-x86_64-ffnvcodec-headers

# 1) DeckLink SDK: Blackmagic에서 받아 압축을 풉니다.
#    (예: C:/decklink-sdk) → C:/decklink-sdk/Win/include/DeckLinkAPI.idl 이 있어야 합니다.

# 1-1) (미확인) Windows SDK는 DeckLink API를 COM(IDL)로 제공하므로, FFmpeg가 쓰는
#      DeckLinkAPI.h와 DeckLinkAPI_i.c를 widl로 먼저 만든다.
cd /c/decklink-sdk/Win/include
widl -I/mingw64/x86_64-w64-mingw32/include -h -u DeckLinkAPI.idl
# → 같은 폴더에 DeckLinkAPI.h, DeckLinkAPI_i.c 가 생성된다.
#   (DeckLinkAPIVersion.h는 SDK에 원래 들어 있는 헤더다.)
#   widl이 없으면 MSYS2의 mingw-w64 binutils 설치를 확인한다.
ls -l DeckLinkAPI.idl DeckLinkAPI.h DeckLinkAPI_i.c DeckLinkAPIVersion.h

# 2) FFmpeg 소스
cd /c/src
git clone https://git.ffmpeg.org/ffmpeg.git
cd ffmpeg

./configure \
  --prefix=/c/ffmpeg-decklink \
  --enable-decklink \
  --enable-nonfree \
  --extra-cflags="-I/c/decklink-sdk/Win/include" \
  --extra-ldflags="-L/c/decklink-sdk/Win/lib/x64" \
  --enable-gpl --enable-nvenc --enable-libx264 --enable-libx265 \
  --enable-libmp3lame --enable-libopus --disable-doc

make -j"$(nproc)"
make install
```

결과: `C:\ffmpeg-decklink\bin\ffmpeg.exe`, `ffprobe.exe`

빌드가 되었는지 확인 (미확인):

```bash
C:/ffmpeg-decklink/bin/ffmpeg.exe -devices 2>&1 | grep -i decklink
C:/ffmpeg-decklink/bin/ffmpeg.exe -encoders 2>&1 | grep -i nvenc
C:/ffmpeg-decklink/bin/ffmpeg.exe -encoders 2>&1 | grep -E 'libx264|libx265|libmp3lame|libopus'
```
- `-devices` 목록에 `decklink` 가 보이면 DeckLink 입출력이 들어간 것입니다 (`-muxers` 에도 `decklink`).
- `-encoders` 에 `h264_nvenc`/`hevc_nvenc` 가 보이면 NVENC가 들어간 것입니다.
  (보이지 않으면 `ffnvcodec-headers` 설치·`--enable-nvenc`·MSYS2 셸 환경을 확인하세요.)

> `Reference C++ library not found` 오류가 나면 SDK 경로(`Win/include`)와
> `--enable-decklink` 철자를 확인하세요.
> `DeckLinkAPI.h: No such file or directory` 이면 1-1의 widl 단계를 먼저 했는지,
> `DeckLinkAPI_i.c` 가 같은 폴더에 있는지 확인하세요.

## 4. 설치 순서 (이 순서를 지켜 주세요)

1. **Desktop Video 설치** — 재부팅 후 카드가 장치 관리자에 정상으로 보이는지 확인
2. **Desktop Video Setup 실행** → `Connectors`(커넥터) 탭에서 4개를 **각각 따로(Individual)**
   사용하도록 설정. (**SDI 1 = PGM 출력, SDI 2 = 하이퍼덱 입력, SDI 3 = 패스스루 출력, SDI 4 = 예비**)
3. **ffmpeg 배치** — 아래 중 한 가지
   - `C:\ffmpeg-decklink\bin\ffmpeg.exe` 를 Play-Recoder 폴더의 `ffmpeg.exe` 로 복사, 또는
   - Play-Recoder › ⚙ 설정 › **ffmpeg 경로**에 `C:\ffmpeg-decklink\bin\ffmpeg.exe` (또는 그 폴더) 지정
4. **⚙ 설정 › 장치 점검** 눌러 확인 — ffmpeg 버전, 덱링크 입력/출력 지원, 장치 이름,
   드라이버, 포트 배정, GPU가 한 번에 보입니다.
5. **포트 배정** — 1번 PGM 출력, 2번 하이퍼덱 입력(녹화 CH2),
   3번 패스스루 출력(2번 입력 그대로), 4번 예비(미사용). 입력과 출력에 같은 포트를 배정하면 **녹화를 끄지 않고
   화면에 경고만** 띄웁니다(한 포트를 동시에 입력·출력할 수는 없습니다).

## 5. 테스트 신호로 단자 대조

카드·케이블·모니터가 맞게 연결됐는지 확인하는 가장 빠른 방법입니다.

```bat
:: 1번 커넥터(PGM)로 컬러바를 내보낸다 (모니터에 컬러바가 보이면 정상)
ffmpeg -re -f lavfi -i "smptebars=size=1920x1080:rate=30000/1001" ^
  -vf setfield=tff -c:v rawvideo -pix_fmt uyvy422 -f decklink "DeckLink Duo 2 (1)"
```

- 신호가 나가면 그 커넥터는 **출력**으로 설정된 것입니다.
- 같은 명령을 `(2)`, `(3)`, `(4)` 로 바꿔 가며 어느 커넥터에 무엇이 나가는지 표로 적어 두면,
  이후 포트 배정이 확실해집니다.

장치 이름은 PC마다 다를 수 있습니다. 정확한 이름을 보려면:

```bat
ffmpeg -f decklink -list_devices 1 -i dummy
```

## 6. Play-Recoder에서의 연결 구조

```
[스위처]  ProgramPlayer(타임라인·엔진 A/B) ─ PGM 버스 ─ ProgramOut ─→ 1번 SDI (PGM, 1080i59.94 uyvy422)
                                        │            └ ProgramFeed ─→ 브라우저 PGM 미리보기
                                        └ PVW 버스 ─→ 브라우저 PVW 미리보기 (SDI 출력 없음)
[SDI 입력] 2번 ← 하이퍼덱 SDI / 녹화 CH2 ─ PassthroughOut ─→ 3번 SDI (패스스루)
[예비] 4번 미사용
```

- 1번(PGM) 출력 프로세스는 **세션 내내 살아 있습니다.** TAKE는 두 엔진의 역할만 바꾸므로
  전환할 때 신호가 끊기거나 검게 뜨지 않습니다.
- PVW는 다음 항목의 **첫 프레임을 미리 디코딩해 둔 상태**로 기다리고, TAKE하면 그 첫 프레임부터 바로 재생합니다.
- 방송 표준은 ⚙ 설정 › **SDI 출력 규격**에서 고릅니다(기본 1080i59.94). PGM이 이 규격을 씁니다.
- v1.9.4부터 1080i59.94 출력에 1080i 29.97 소스를 넣으면 디인터레이스하지 않고 필드를
  그대로 보냅니다(BFF 소스는 TFF로 변환). 프로그레시브 출력·프레임레이트가 다른 소스·
  브라우저 미리보기는 디인터레이스를 유지합니다.

## 7. 자주 겪는 문제

| 증상 | 원인 / 해결 |
|---|---|
| 장치 점검에서 "덱링크 입력 없음" | 배포용 ffmpeg를 쓰고 있습니다. 덱링크 포함 빌드로 바꾸세요. |
| "장치가 보이지 않습니다" | Desktop Video 미설치, 커넥터 설정이 SDI In/Out으로 고정, 카드 미장착. |
| `Device is busy` / ffmpeg가 바로 죽음 | 같은 포트를 두 번 열었습니다(녹화 입력과 모니터 출력이 같은 포트 등). 포트 배정을 확인하세요. |
| 1080i로 안 나가고 1080p로 나감 | 방송 표준을 `1080i59.94`로 두세요. `setfield=tff` 로 TFF를 명시합니다. |
| 소리만 안 나감 | SDI 입력의 오디오 채널 매핑을 확인하세요(아래 8번). |
| 업데이트 후 녹화가 갑자기 안 됨 | 예전 버전의 문제입니다. v1.9.0부터는 사용자가 둔/덱링크 ffmpeg를 업데이트가 **덮어쓰지 않습니다.** |

## 8. MXF 다중 모노 오디오

방송용 MXF는 오디오가 **모노 트랙 여러 개**(1번=왼쪽, 2번=오른쪽)로 들어 있는 경우가 많습니다.
v1.9.0부터는 재생·SDI 출력에서 트랙 1·2를 **L/R로 매핑**합니다(⚙ 설정 › 오디오 트랙 처리).

## 9. NDI는 지원하지 않습니다

NDI 입력(`libndi_newtek`)은 FFmpeg 4.2(2019년)에서 **완전히 제거**되어, 어떤 최신 빌드에도
없습니다. 재생 탭의 NDI 버튼은 "지원 안 됨"으로 표시됩니다. NDI 신호가 필요하면
NDI→SDI 변환기로 SDI 입력에 물리거나, 별도 프로그램을 함께 쓰세요.

## 10. 실기 확인 체크리스트

[docs/DECKLINK_CHECKLIST.md](DECKLINK_CHECKLIST.md) 를 함께 보세요.
하드웨어 없이 확인한 항목과 실기에서 확인해야 하는 항목을 나눠 두었습니다.

## 11. macOS · UltraStudio 4K Mini · 1포트 장치

맥(Apple Silicon)에서는 `.app`/`.dmg` 로 빌드·설치하며, **Blackmagic Desktop Video** 와
**덱링크용 ffmpeg**(Homebrew `ffmpegdecklink` 의 `ffmpeg-dl`, 또는 직접 빌드한 ffmpeg)를 따로 둡니다.
UltraStudio 4K Mini(입력 1 + 출력 1 동시), UltraStudio Mini Recorder(입력 전용),
UltraStudio Mini Monitor(출력 전용)는 장치 방향을 자동으로 구분해 배정합니다.
자세한 설치·빌드·업데이트 방법은 **[docs/MACOS_SETUP.md](MACOS_SETUP.md)** 를 보세요.

- 덱링크 입출력이 들어 있는 빌드가 있으면 앱이 그것을 먼저 고릅니다.
- SDI 출력 규격은 `1080i59.94`(기본)·`1080p29.97`·`1080p59.94`·`720p59.94`·`2160p29.97`(4K UHD) 중에서 고릅니다.
- DeckLink Duo 2 4포트 배정과 Windows 동작은 그대로입니다.
