# LMS 강의영상 자동 수강 매크로

고려대학교 LMS(`mylms.korea.ac.kr`, Canvas + LearningX + kucom 플레이어)의 온라인 강의
영상을 **1배속으로 끝까지 자동 재생**하고, 끝나면 다음 영상으로 넘어가
**모든 주차의 미완료 영상을 자동으로 수강**합니다. 영상 완료마다 폰으로 진행 알림(출석 X/Y)을 보냅니다.

> ⚠️ **면책 / 책임 있는 사용**
> - 본인 계정으로, 본인의 수강/출결을 자동화하는 **개인용 도구**입니다.
> - 출결·진도 인정 정책은 학교·과목마다 다를 수 있습니다. 소속 기관의 학칙/이용약관을
>   확인하고 **본인 책임 하에** 사용하세요.
> - 처음에는 반드시 `--limit 1`로 1편만 돌려, 실제로 출결이 인정되는지 직접 확인하세요.

## 동작 원리 (왜 잘 되는가)

- 출결은 **최대 1배속 시청만 인정**되므로 항상 1.0배속으로 재생하고, **절대 seek(건너뛰기)
  하지 않아** 서버 시청시간을 자연스럽게 채웁니다.
- kucom 플레이어는 `<video>`가 여러 개라, **duration이 가장 긴 것**(=진짜 강의영상)을 자동 선택합니다.
- 인트로(4초) → "이어보기 Yes" 팝업 → "진도체크 시작 Ok" 팝업을 자동 처리합니다.
- 플레이어가 자주 멈추거나 iframe이 주기적으로 리로드돼도 **자동으로 재개/재획득**합니다.
- 각 항목의 학습상태를 확인해 **이미 완료된 영상은 건너뛰고**, 미완료만 시청합니다.

## 설치

요구사항: Python 3.11+, 데스크톱 Google Chrome.

```bash
git clone <이 저장소 URL>
cd lms-macro
pip install -r requirements.txt
playwright install chromium   # fallback용 (실제 Chrome 사용하지만 권장)
cp config.example.toml config.toml
```

> 실제 Chrome을 `channel="chrome"`로 구동합니다. 오픈소스 Chromium은 H.264/AAC 코덱이
> 빠져 영상이 안 나올 수 있어 시스템 Chrome을 씁니다.

## 설정 (`config.toml`)

`config.example.toml`을 복사한 뒤 최소 두 가지만 바꾸면 됩니다:

1. **`start_url`** — 자기 과목의 영상 항목 주소 하나
   (`.../courses/<코스번호>/modules/items/<항목번호>`, 아무 항목이나 OK)
2. **`ntfy_topic`**(선택) — 폰 알림을 원하면 남들이 추측 못 할 고유 문자열로 지정

| 항목 | 설명 | 기본 |
|------|------|------|
| `start_url` | 시작 영상 URL (전체 주차 자동 순회) | (예시값) |
| `speed` | 재생 속도 (출결 인정 위해 1.0 권장) | `1.0` |
| `mute` | 음소거 | `true` |
| `headless` | 창 숨김 (로그인/시청 필요해 false 유지) | `false` |
| `per_item_timeout_min` | 영상 1편 안전 타임아웃(분) | `180` |
| `stall_seconds` | 멈춤 감지 후 재시도 임계(초) | `40` |
| `resume_choice` | 이어보기 팝업 `yes`/`no` | `yes` |
| `ntfy_topic` | 폰 알림 ntfy 토픽 (비우면 끔) | `""` |
| `skip_non_video` | 영상 없는 항목 건너뛰기 | `true` |

## 사용법

### 1) 첫 로그인 (1회)

```bash
python macro.py --login
```

Chrome 창이 뜨면 LMS에 **직접 로그인**(SSO 포함). 로그인 완료를 자동 감지해 세션을
`.chrome-profile/`에 저장합니다(이후 재로그인 불필요, 며칠 뒤 만료되면 다시 한 번).

### 2) 먼저 1편만 검증 (강력 권장)

```bash
python macro.py --limit 1
```

1편을 자동 재생 → 다음으로 넘어가는지, **LMS '출결현황'에서 출석 인정되는지** 직접 확인하세요.

### 3) 전체 자동 수강 (모든 주차)

```bash
caffeinate -dimsu python macro.py
```

모든 주차의 미완료 영상을 순서대로 시청합니다. `caffeinate -dimsu`는 도는 동안 맥이
절전에 들어가지 않게 막고, 끝나면 자동 해제됩니다. (노트북이면 뚜껑은 열어두세요)

### 진단용 옵션

| 옵션 | 용도 |
|------|------|
| `--login` | 로그인/세션 저장만 |
| `--limit N` | 영상 N편만 시청 후 종료 |
| `--status` | 현재 항목 학습상태만 확인 |
| `--inspect` | 페이지 구조(frame/video/다음버튼) 진단 |
| `--modules` | 전체 주차 항목 목록 덤프 |
| `--attend` | 출결현황 페이지 구조 진단 |
| `--url <URL>` | 시작 URL 임시 지정 |

## 폰 알림 (ntfy)

1. 폰에 **ntfy** 앱 설치 (App Store / Play Store)
2. 앱에서 `config.toml`의 `ntfy_topic` 구독
3. 영상 완료마다 "✅ 제목 시청완료 — 출석 X/Y", 끝나면 "🏁 종료" 푸시

## 주의 / 한계

- **고려대 LMS + kucom 플레이어** 과목 기준입니다. 다른 플레이어(유튜브 임베드 등)나
  타 학교 Canvas는 셀렉터/로그인 방식이 달라 수정이 필요할 수 있습니다.
- SSO 세션은 며칠 뒤 만료될 수 있습니다 → 그때 `--login` 한 번만 다시.
- 그 Chrome 창은 실행 중 닫지 마세요(진도는 저장되니 닫혀도 재실행 시 이어집니다).

## 라이선스

MIT (LICENSE 참고)
