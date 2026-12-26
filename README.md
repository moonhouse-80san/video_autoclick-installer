# 동영상 강의용 오토클릭 (VideoAutoClick)

인터넷 강의·법정의무교육·연수 등에서 **동영상 재생이 멈추면 자동으로 다음 버튼을 눌러주는** Windows용 오토클릭 프로그램입니다.

현재 버전: **V4.0** (2026-12-26)

<img width="1024" height="596" alt="VideoAutoClick 메인 화면" src="https://github.com/user-attachments/assets/45314bef-d37e-4977-a7bb-bfcb49ca7465" />

## 📥 다운로드 및 설치 방법
1. [VideoAutoClick-Setup-3.0.exe 다운로드](https://github.com/moonhouse-80san/free/raw/master/VideoAutoClick-Setup-3.0.exe) (약 75.5MB)
   - 이 설치 파일은 2026-12-05에 다시 올라온 **V3.0 코드 빌드**입니다. V3.0.1 변경 사항은 들어 있지 않습니다.
   - **V3.0.1로 쓰려면** 아래 'V3.0.1 적용 방법'처럼 `vac` 폴더 파일을 덮어쓰거나, master 소스에서 `build_exe.bat` → `installer/VideoAutoClick.iss` 순서로 직접 빌드하세요.
   - 79MB 파일이라 릴리스 첨부로는 올릴 수 없어 `free` 저장소에 두었습니다. 릴리스 페이지: [V3.0.1 릴리스](https://github.com/moonhouse-80san/video_autoclick-installer/releases/tag/V3.0.1)
2. 내려받은 `VideoAutoClick-Setup-3.0.exe`를 실행해 설치한 뒤 **VideoAutoClick**을 실행합니다.
3. 프로그램이 실행되면 아래 순서로 설정합니다.
   - **감시 영역**: 동영상이 재생되는 부분을 `영역 드래그로 지정`으로 잡습니다.
   - **단계별 이미지**: 한 차시가 끝나면 나타나는 버튼을 `이미지 캡처`로 등록합니다. (강의마다 끝 화면이 다를 수 있어 최대 3단계까지 등록할 수 있고, 1번이 있으면 2·3번은 건너뜁니다.)
   - **AI 문제 풀기**(필요할 때): 왼쪽 패널의 `[AI 문제 풀기]` 탭에서 켜고 AI 제공자(Claude / Gemini)와 API 키를 넣습니다. 자세한 설정은 [사용설명서.txt](사용설명서.txt)를 보세요.
   - **감시 시작(`F8`)** 을 누르면 강의가 끝날 때마다 자동으로 다음 단계로 넘어갑니다.

## ✨ 주요 특징
- **정지 감지 실행**: 정해진 시간마다 누르는 방식이 아니라 동영상 움직임이 멈출 때만 동작해 시간 낭비와 오동작을 줄입니다.
- **이미지 기반 클릭**: 클릭할 버튼 위치를 이미지로 지정(작은 영역 캡처 권장)해 오작동을 방지합니다. 좌표 지정도 함께 쓸 수 있습니다.
- **AI 문제 풀기**: 영상 중간에 나오는 문제(객관식 최대 5지선다·OX)를 AI(Claude 또는 Gemini)가 읽고 정답 위치를 클릭합니다. 문제 영역이 바뀐 뒤 멈추면 AI가 "문제인지"부터 판단합니다.
- **화면 정지 자동 중지(초)**: 영상 화면이 설정 시간(기본 10초, 0=끔) 동안 전혀 안 바뀌면 감시를 스스로 멈추고 창을 띄우며 알림음을 냅니다.
- **대상 창 모드**: 동영상 창이 다른 창 뒤에 있어도 동작합니다. 다만 동영상 화면의 일부분은 보이도록 두어야 합니다.
- **다단계·순서 변경**: 여러 단계를 추가하고 마우스 드래그로 순서를 바꿀 수 있습니다.
- **접기 모드**: `접기`를 누르면 최소한의 정보만 띄워 둘 수 있습니다.

<img width="278" height="276" alt="VideoAutoClick 접기 화면" src="https://github.com/user-attachments/assets/ecae6f8f-e90f-4778-a553-85ce80e353eb" />

## 🆕 V3.0.1 변경 사항
V3.0 이후 달라진 점입니다.
- **AI 문제 풀기 방식 변경**: 문제 감지 이미지 등록을 없앴습니다. 문제 영역이 바뀐 뒤 화면이 멈추면 AI가 문제인지·정답인지 판단하고, 문제가 아닌 화면이면 클릭하지 않습니다.
- **대상 창 전체를 문제 영역으로 사용**(기본 켜짐)하거나 드래그로 영역을 지정할 수 있습니다.
- **같은 화면은 한 번만 질문**, 새 화면이 되면 새 문제로 풀이. **분당 AI 호출 6회 상한**으로 비용을 보호합니다.
- **다음/제출 버튼 이미지**를 등록해 정답 클릭 뒤 그 버튼을 찾아 누릅니다(최대 10초). 이미지가 없으면 '제출' 좌표를 사용합니다.
- 정답 후 화면이 넘어갈 때까지 일반 단계를 **최대 30초** 멈춥니다.
- `[AI 테스트]`가 "문제가 없는 화면"도 구분해 알려 줍니다.
- 설정 항목 변경: 문제 감지 이미지 삭제, `대상 창 전체 사용`(`use_window`)·`다음/제출 이미지`(`next_image`) 추가.

### V3.0.1 적용 방법
이미 설치해 쓰고 있다면 아래 파일만 덮어쓰면 됩니다.
- `vac/ai.py`, `vac/detector.py`, `vac/config.py`, `vac/engine.py`, `vac/gui.py`
- `tests/test_logic.py`, `사용설명서.txt`, `수정내용.txt`
- 기존 `config.json`의 문제 감지 이미지 설정은 더 이상 쓰지 않고, 문제 영역·정답 좌표는 그대로 유지됩니다.

자세한 수정 내역은 [`수정내용.txt`](수정내용.txt), 사용법은 [`사용설명서.txt`](사용설명서.txt)를 보세요.

## 🆕 Gemini API 선택 옵션 (확인 후 반영 예정)
- `[AI 문제 풀기]` → `⑤ AI 설정`에 **AI 제공자** 선택(Claude / Gemini)이 생겼습니다. 기본값은 기존과 같은 Claude입니다.
- Gemini를 고르면 Gemini API 키와 모델을 따로 저장합니다(`gemini_api_key`, `gemini_model`). 무료 키는 [Google AI Studio](https://aistudio.google.com/apikey)에서 발급받습니다.
- 기본 Gemini 모델은 `gemini-3.5-flash-lite`입니다. (무료 티어 있음. 2026-12-01부터 기존 `gemini-2.5-flash`는 이 모델로 자동 연결됩니다)
- Gemini는 Google Gemini REST API(`generateContent`)를 외부 SDK 없이 표준 라이브러리 `urllib.request`로 직접 호출합니다. 키는 `x-goog-api-key` 헤더로 보내 주소(로그)에 남지 않게 했고, 오류 메시지에서는 키를 `***`로 가립니다.
- 문제 판단·정답 JSON 형식, 같은 화면은 한 번만 질문, 분당 6회 상한, 시작 이미지·다음/제출 버튼 동작은 Claude와 똑같습니다.
- 기존 `config.json`과 호환됩니다. Claude만 쓸 때는 설정을 바꾸지 않아도 됩니다.
- 적용 파일: `vac/ai.py`, `vac/config.py`, `vac/engine.py`, `vac/gui.py`, `tests/test_logic.py`, `README.md`, `사용설명서.txt`, `수정내용.txt`

## 💻 요구 사항
- **설치 파일**: 64비트 Windows 10(1809) 이상. 실행 파일이 함께 들어 있어 Python은 필요 없습니다.
- **소스로 실행**: Windows 11, Python 3.10~3.12. `requirements.txt`(`mss`, `opencv-python-headless`, `numpy`)를 설치합니다.
  - 처음 한 번은 `실행하기.bat`을 더블클릭하면 라이브러리를 자동 설치합니다.
  - 실행 파일로 만들려면 `build_exe.bat`을 실행합니다(`dist\VideoAutoClick.exe` 생성).

## ⚠️ 참고 및 주의사항
- 동영상 화면 위에 다른 창이 덮여 있어도 동작하지만, **동영상 화면의 일부분은 보이도록** 두어야 합니다.
- AI 문제 풀기는 호출마다 API 비용(또는 Gemini 무료 티어 사용량)과 몇 초의 시간이 듭니다. 발급받은 API 키는 `config.json`에 저장되니 이 파일을 다른 사람에게 보내거나 GitHub에 올리지 마세요.
- AI도 틀릴 수 있고, 평가가 걸린 시험·과제를 자동으로 푸는 용도는 수강 규정 위반이 될 수 있습니다. 사용처를 확인하세요.
- 설치 파일은 서명되어 있지 않아 Windows SmartScreen 경고가 뜰 수 있습니다. `추가 정보 → 실행`을 선택하면 됩니다.
- 자세한 안내: [문하우스 안내 페이지](https://moonhouse.co.kr/utils/623259)
